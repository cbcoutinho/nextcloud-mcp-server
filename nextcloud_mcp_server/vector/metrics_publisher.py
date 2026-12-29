"""Periodic publisher for vector-sync outstanding-work + corpus-size gauges.

Why a dedicated task instead of updating the gauges inline? The per-loop update
of ``mcp_vector_sync_queue_size`` only runs in the single-user consumer
(``processor_task``). The multi-user consumer (``oauth_processor_task``) drains
the same queue but never touched the gauge, so in multi-user deployments the
gauge read 0 while the live anyio buffer held thousands of pending documents
(observed on a multi-user tenant: gauge 0 for 24h vs 2214 pending in the status
endpoint). This task publishes the *same* ``get_ingest_pending()`` figure the
``/api/v1/vector-sync/status`` endpoint serves, on a fixed cadence, independent
of which consumer drains the queue and of the queue backend (anyio buffer depth
or procrastinate ``todo+doing``).

It also publishes corpus size split into documents vs chunks. ``indexed_chunks``
is every non-placeholder point; ``indexed_documents`` is the distinct document
count, obtained exactly and cheaply by counting the ``chunk_index=0`` point each
document has (both fields are payload-indexed), avoiding a Qdrant facet pass.
"""

from __future__ import annotations

import logging
import uuid
from datetime import date, datetime, time, timedelta, timezone
from typing import Any

import anyio
from anyio.abc import TaskStatus
from qdrant_client import AsyncQdrantClient
from qdrant_client.models import (
    FieldCondition,
    Filter,
    IsEmptyCondition,
    MatchValue,
    PayloadField,
)

from nextcloud_mcp_server.config import get_settings
from nextcloud_mcp_server.observability.metrics import (
    CHUNK_DENSITY_BUCKETS,
    density_bucket_index,
    estimate_vector_bytes,
    update_ingest_queue_depth,
    update_qdrant_chunk_density_snapshot,
    update_vector_sync_dead_lettered_documents,
    update_vector_sync_estimated_vector_bytes,
    update_vector_sync_image_points,
    update_vector_sync_indexed_chunks,
    update_vector_sync_indexed_documents,
    update_vector_sync_pending_documents,
    update_vector_sync_qdrant_vector_bytes,
    update_vector_sync_qdrant_vectors,
    update_vector_sync_queue_size,
)
from nextcloud_mcp_server.providers import get_provider
from nextcloud_mcp_server.usage import UsageEvent, UsageEventStore
from nextcloud_mcp_server.vector import payload_keys
from nextcloud_mcp_server.vector.dead_letter import DEAD_LETTER_KEY
from nextcloud_mcp_server.vector.ingest_status import get_ingest_pending
from nextcloud_mcp_server.vector.qdrant_client import (
    get_qdrant_client,
    image_vector_ready,
)
from nextcloud_mcp_server.vector.status_counts import ImageCounts
from nextcloud_mcp_server.vector.store.qdrant.store import to_qdrant_condition

logger = logging.getLogger(__name__)


# Qdrant forms of the store-neutral filters in ``payload_keys``, for this
# module's direct Qdrant counts until it moves onto the store (Part 1d). They
# lived in ``vector/placeholder.py``, which no longer imports ``qdrant_client``.
def exclude_image_points() -> Filter:
    """``must`` condition that drops image points and keeps text points.

    Text points carry no ``vector_kind``, and a ``must_not`` on a ``match``
    keeps points that lack the field. Derived from the store-neutral filter,
    so the two cannot drift.
    """
    condition = to_qdrant_condition(payload_keys.exclude_image_points())
    if not isinstance(condition, Filter):
        raise TypeError(f"expected a Qdrant Filter, got {condition!r}")
    return condition


def get_placeholder_filter() -> FieldCondition:
    """Condition that leaves out placeholder points (``is_placeholder``).

    Derived from the store-neutral filter, so the two cannot drift.
    """
    condition = to_qdrant_condition(payload_keys.placeholder_filter())
    if not isinstance(condition, FieldCondition):
        raise TypeError(f"expected a Qdrant FieldCondition, got {condition!r}")
    return condition


async def count_indexed(
    qdrant_client: AsyncQdrantClient, collection: str, *, exact: bool = True
) -> tuple[int, int]:
    """Return ``(documents, chunks)`` indexed in the collection.

    ``chunks`` is every non-placeholder point; ``documents`` is the distinct
    document count via the ``chunk_index=0`` point each document carries (no
    facet needed). Excludes in-flight placeholder points.

    ``exact`` is forwarded to Qdrant ``count``: the periodic gauge publisher
    passes ``exact=False`` so the every-N-seconds refresh stays O(1)-ish on
    large tenants, while the on-demand status endpoint keeps the default
    ``exact=True`` for an accurate user-facing figure.
    """
    chunks_result = await qdrant_client.count(
        collection_name=collection,
        count_filter=Filter(must=[get_placeholder_filter(), exclude_image_points()]),
        exact=exact,
    )
    docs_result = await qdrant_client.count(
        collection_name=collection,
        count_filter=Filter(
            must=[
                get_placeholder_filter(),
                FieldCondition(key="chunk_index", match=MatchValue(value=0)),
                # Image points carry no chunk_index today; excluded explicitly
                # so the count doesn't depend on that staying true.
                exclude_image_points(),
            ]
        ),
        exact=exact,
    )
    return docs_result.count, chunks_result.count


async def count_images(
    qdrant_client: AsyncQdrantClient, collection: str, *, exact: bool = True
) -> ImageCounts:
    """Count image documents. Every figure is one point per document.

    A skipped file with text records the skip on its text points (counted by
    their ``chunk_index == 0`` point); a textless one on its dead-letter marker.
    """

    async def _count(flt: Filter) -> int:
        return (
            await qdrant_client.count(
                collection_name=collection, count_filter=flt, exact=exact
            )
        ).count

    def _match(key: str, value: Any) -> FieldCondition:
        return FieldCondition(key=key, match=MatchValue(value=value))

    image = _match(payload_keys.VECTOR_KIND, payload_keys.VECTOR_KIND_IMAGE)
    filters = {
        "pending": Filter(
            must=[
                _match("is_placeholder", True),
                _match(payload_keys.IMAGE_PENDING, True),
            ]
        ),
        "embedded": Filter(must=[image]),
        "image_only": Filter(must=[image, _match(payload_keys.IMAGE_ONLY, True)]),
        # With no ``must``, Qdrant requires at least one ``should`` to match: a
        # skip recorded on chunk 0 or on a dead-letter marker, one per document.
        # Pinned on a real server by test_count_images_on_a_server.
        "skipped": Filter(
            must_not=[
                IsEmptyCondition(
                    is_empty=PayloadField(key=payload_keys.IMAGE_SKIPPED_REASON)
                )
            ],
            should=[_match("chunk_index", 0), _match(DEAD_LETTER_KEY, True)],
        ),
    }
    counts: dict[str, int] = {}

    async def _run(name: str, flt: Filter) -> None:
        counts[name] = await _count(flt)  # distinct keys per task

    # Concurrent: this runs on every status poll.
    async with anyio.create_task_group() as tg:
        for name, flt in filters.items():
            tg.start_soon(_run, name, flt)
    return ImageCounts(**counts)


async def count_images_or_zero(
    qdrant_client: AsyncQdrantClient, collection: str
) -> ImageCounts:
    """:func:`count_images` for the status surfaces, zeros on failure.

    Its own failure domain: an image-count error (e.g. an index the startup
    migration hasn't created yet) must not also zero the text figures.
    """
    try:
        return await count_images(qdrant_client, collection)
    except Exception as e:  # noqa: BLE001
        logger.warning("Failed to count image points: %s", e, exc_info=True)
        return ImageCounts()


async def count_hybrid_chunks(
    qdrant_client: AsyncQdrantClient, collection: str, *, exact: bool = True
) -> int:
    """Return the number of hybrid (dense-bearing) chunks in the collection.

    Only ``index_mode == hybrid`` points carry a dense vector; keyword-index
    points are sparse-only and cost no dense-vector RAM. This is the count that
    drives the RAM estimate. Excludes in-flight placeholder points.
    """
    result = await qdrant_client.count(
        collection_name=collection,
        count_filter=Filter(
            must=[
                get_placeholder_filter(),
                exclude_image_points(),
                FieldCondition(
                    key=payload_keys.INDEX_MODE,
                    match=MatchValue(value=payload_keys.INDEX_MODE_HYBRID),
                ),
            ]
        ),
        exact=exact,
    )
    return result.count


async def count_dead_lettered(
    qdrant_client: AsyncQdrantClient, collection: str, *, exact: bool = True
) -> int:
    """Return the number of documents parked as permanently-failed.

    One tombstone point per ``(doc_type, doc_id)`` (``mark_dead_letter`` upserts
    a deterministic ID), so this counts documents, not chunks. ``dead_letter`` is
    payload-indexed -- required, since Qdrant strict mode rejects a filter on an
    unindexed field.
    """
    result = await qdrant_client.count(
        collection_name=collection,
        count_filter=Filter(
            must=[FieldCondition(key=DEAD_LETTER_KEY, match=MatchValue(value=True))]
        ),
        exact=exact,
    )
    return result.count


async def estimate_hybrid_vector_bytes(
    qdrant_client: AsyncQdrantClient,
    collection: str,
    overhead: float,
    *,
    exact: bool = True,
) -> tuple[int, int]:
    """Return ``(hybrid_chunks, estimated_vector_bytes)`` for the collection.

    Single source of truth for the dense-vector RAM figure surfaced by the MCP
    tool and the ``/api/v1/vector-sync/status`` HTTP route, so the two can't
    drift. ``overhead`` is ``settings.vector_ram_hnsw_overhead_factor``;
    ``estimated_vector_bytes`` is ``hybrid_chunks * dim * 4 * overhead`` (card
    #624), rounded to an int for the response payloads.
    """
    hybrid_chunks = await count_hybrid_chunks(qdrant_client, collection, exact=exact)
    dim = get_provider().get_dimension()
    estimated = int(estimate_vector_bytes(hybrid_chunks, dim, overhead))
    return hybrid_chunks, estimated


async def publish_vector_sync_metrics(
    task_producer: Any, document_receive_stream: Any
) -> None:
    """Compute and publish one snapshot of the vector-sync gauges.

    Never raises: a metrics refresh must not disturb the ingest pipeline. Each
    figure is published independently so a failure in one (e.g. Qdrant briefly
    unreachable) does not block the others.
    """
    settings = get_settings()

    # Outstanding work — the same figure the status endpoint serves, so the
    # Prometheus gauge and the Astrolabe UI never disagree.
    try:
        pending = await get_ingest_pending(
            task_producer=task_producer,
            document_receive_stream=document_receive_stream,
            ingest_queue=settings.ingest_queue,
        )
        update_vector_sync_pending_documents(pending.pending)
        # Keep the legacy gauge meaningful on every consumer path, not just the
        # single-user one — existing dashboards/alerts reference it.
        update_vector_sync_queue_size(pending.pending)
        # Per-tier-queue depth (Deck #323): None on the memory backend (no-op).
        update_ingest_queue_depth(pending.job_counts_by_queue)
    except Exception as exc:  # noqa: BLE001 — metrics must not break ingest
        logger.warning("Failed to publish pending-documents gauge: %s", exc)

    # Corpus size — documents and chunks separately (the chunk fan-out makes a
    # single "indexed" number ambiguous).
    try:
        qdrant_client = await get_qdrant_client()
        # Approximate is plenty for a gauge refreshed every few seconds and keeps
        # the cost bounded on large tenants; the status endpoint counts exactly.
        documents, chunks = await count_indexed(
            qdrant_client, settings.get_collection_name(), exact=False
        )
        update_vector_sync_indexed_documents(documents)
        update_vector_sync_indexed_chunks(chunks)
    except Exception as exc:  # noqa: BLE001 — metrics must not break ingest
        logger.warning("Failed to publish indexed-corpus gauges: %s", exc)

    # Dense-vector RAM footprint (card #624) — the real hybrid-search cost driver
    # that source-byte billing does not capture. Two independent views so the
    # deterministic estimate can be validated against Qdrant's own reported count:
    #   * estimate  = OUR hybrid chunk count (payload filter) * dim * 4 * overhead
    #   * actuals   = Qdrant vectors_count (get_collection) * dim * 4 * overhead
    # Separate try/except so a Qdrant hiccup here never blocks the gauges above.
    try:
        qdrant_client = await get_qdrant_client()
        collection = settings.get_collection_name()
        dim = get_provider().get_dimension()
        overhead = settings.vector_ram_hnsw_overhead_factor

        hybrid_chunks = await count_hybrid_chunks(
            qdrant_client, collection, exact=False
        )
        update_vector_sync_estimated_vector_bytes(
            estimate_vector_bytes(hybrid_chunks, dim, overhead)
        )

        # Qdrant's own reported count as an independent reality check.
        # ``vectors_count`` is optional/deprecated in the client model (often None);
        # ``getattr`` keeps this robust across client versions and falls back to
        # ``points_count``. It aggregates all named vectors / includes non-dense
        # points, so it is a coarse upper bound, not a clean dense-only figure —
        # the gap vs the estimate is the drift signal, not a bug.
        info = await qdrant_client.get_collection(collection)
        qdrant_count = getattr(info, "vectors_count", None)
        if qdrant_count is None:
            qdrant_count = info.points_count or 0
        update_vector_sync_qdrant_vectors(qdrant_count)
        update_vector_sync_qdrant_vector_bytes(
            estimate_vector_bytes(qdrant_count, dim, overhead)
        )
    except Exception as exc:  # noqa: BLE001 — metrics must not break ingest
        logger.warning("Failed to publish vector-RAM gauges: %s", exc)

    # Permanently-failed documents. Published from here (the scraped, long-lived
    # backend) because the worker-side counters never reach Prometheus — see the
    # gauge's definition in observability/metrics.py. Own try/except so a Qdrant
    # hiccup counting tombstones cannot suppress the gauges above.
    try:
        qdrant_client = await get_qdrant_client()
        # Exact: this is a small, bounded population (one point per failed
        # document) and an approximate count that drifts to 0 would silence the
        # alert this gauge exists to raise.
        update_vector_sync_dead_lettered_documents(
            await count_dead_lettered(
                qdrant_client, settings.get_collection_name(), exact=True
            )
        )
    except Exception as exc:  # noqa: BLE001 — metrics must not break ingest
        logger.warning("Failed to publish dead-lettered-documents gauge: %s", exc)

    # Indexed image points, next to the image-search hit counter (ADR-042 §6).
    if image_vector_ready():
        try:
            qdrant_client = await get_qdrant_client()
            images = await count_images(
                qdrant_client, settings.get_collection_name(), exact=False
            )
            update_vector_sync_image_points(images.embedded)
        except Exception as exc:  # noqa: BLE001 — metrics must not break ingest
            logger.warning(
                "Failed to publish image-points gauge: %s", exc, exc_info=True
            )


async def vector_sync_metrics_task(
    task_producer: Any,
    document_receive_stream: Any,
    shutdown_event: anyio.Event,
    *,
    task_status: TaskStatus = anyio.TASK_STATUS_IGNORED,
) -> None:
    """Publish the vector-sync gauges every ``vector_sync_metrics_refresh_interval``.

    Spawned in every deployment mode and queue backend so the outstanding-work
    and corpus gauges are accurate regardless of which consumer drains the queue.
    ``document_receive_stream`` is None in postgres mode — ``get_ingest_pending``
    falls back to the procrastinate job counts there.
    """
    settings = get_settings()
    interval = settings.vector_sync_metrics_refresh_interval
    logger.info("Vector-sync metrics publisher started (interval=%ss)", interval)
    task_status.started()

    while not shutdown_event.is_set():
        await publish_vector_sync_metrics(task_producer, document_receive_stream)
        # Sleep until the next refresh or until shutdown, whichever comes first.
        with anyio.move_on_after(interval):
            await shutdown_event.wait()


async def compute_chunk_density_snapshot(
    qdrant_client: AsyncQdrantClient,
    collection: str,
    *,
    max_documents: int,
    page_size: int = 1000,
) -> tuple[
    dict[str, tuple[list[float], float]], dict[str, int], bool, dict[str, float]
]:
    """Tally the current-corpus chunk-density distribution by scrolling Qdrant.

    Iterates the ``chunk_index == 0`` point of every non-placeholder document
    (one point per document — the same trick ``count_indexed`` uses), reading only
    ``total_chunks``, ``source_bytes`` and ``doc_type`` from the payload. For each
    document carrying a usable source size it computes
    ``total_chunks / (source_bytes / 1e6)`` and increments the matching
    per-``doc_type`` bucket (edges = ``CHUNK_DENSITY_BUCKETS`` + a ``+Inf``
    overflow slot). Documents with no usable ``source_bytes`` (payload predates the
    key, or a non-positive value) are tallied in ``uncovered`` instead of silently
    shrinking the histogram.

    Returns ``(per_doc_type, uncovered, truncated, source_bytes_totals)`` shaped for
    ``update_qdrant_chunk_density_snapshot``: ``per_doc_type`` maps
    ``doc_type -> (bucket_counts, gsum)``, ``uncovered`` maps ``doc_type -> count``,
    ``truncated`` is True when the scan stopped at ``max_documents`` (partial
    snapshot), and ``source_bytes_totals`` maps ``doc_type -> sum(source_bytes)`` over
    exactly the covered documents (same forward-only set as the histogram — docs
    counted in ``uncovered`` are excluded), enabling a corpus-weighted (byte-weighted)
    density in Grafana. Errors propagate to the best-effort caller.
    """
    n_slots = len(CHUNK_DENSITY_BUCKETS) + 1
    bucket_counts: dict[str, list[float]] = {}
    gsums: dict[str, float] = {}
    source_bytes_totals: dict[str, float] = {}
    uncovered: dict[str, int] = {}
    scanned = 0
    truncated = False
    offset = None

    doc_filter = Filter(
        must=[
            get_placeholder_filter(),
            FieldCondition(key="chunk_index", match=MatchValue(value=0)),
        ]
    )

    while True:
        points, offset = await qdrant_client.scroll(
            collection_name=collection,
            scroll_filter=doc_filter,
            with_payload=["total_chunks", payload_keys.SOURCE_BYTES, "doc_type"],
            with_vectors=False,
            limit=page_size,
            offset=offset,
        )
        for point in points:
            payload = point.payload or {}
            doc_type = payload.get("doc_type") or "unknown"
            total_chunks = payload.get("total_chunks")
            source_bytes = payload.get(payload_keys.SOURCE_BYTES)
            # bool is an int subclass — exclude it so a stray True can't meter as
            # 1. The isinstance checks are inline (not hoisted into a bool) so the
            # type checker narrows total_chunks/source_bytes for the division.
            if (
                isinstance(total_chunks, int)
                and not isinstance(total_chunks, bool)
                and total_chunks > 0
                and isinstance(source_bytes, (int, float))
                and not isinstance(source_bytes, bool)
                and source_bytes > 0
            ):
                density = total_chunks / (source_bytes / 1_000_000)
                counts = bucket_counts.setdefault(doc_type, [0.0] * n_slots)
                counts[density_bucket_index(density)] += 1
                gsums[doc_type] = gsums.get(doc_type, 0.0) + density
                source_bytes_totals[doc_type] = (
                    source_bytes_totals.get(doc_type, 0.0) + source_bytes
                )
            else:
                uncovered[doc_type] = uncovered.get(doc_type, 0) + 1
        scanned += len(points)
        # Qdrant's end-of-scroll signal (offset is None) is authoritative and is
        # checked FIRST: reaching it means the whole collection was covered, so it
        # is never truncated — even if the final page pushed ``scanned`` to/over
        # the cap. Only when there is genuinely more to fetch (offset not None)
        # AND we have already retrieved *strictly more* than the cap do we stop
        # early and flag truncation. This tolerates one page of slop and avoids a
        # false positive when the collection size lands exactly on the cap: Qdrant
        # returns a non-None next offset even when the following scroll would come
        # back empty, so ``offset is not None`` alone is not proof of more data.
        if offset is None:
            break
        if scanned > max_documents:
            truncated = True
            break

    per_doc_type = {dt: (bucket_counts[dt], gsums[dt]) for dt in bucket_counts}
    return per_doc_type, uncovered, truncated, source_bytes_totals


async def publish_chunk_density_snapshot() -> None:
    """Compute and publish one current-corpus chunk-density snapshot.

    Never raises: a metrics refresh must not disturb ingest. On any failure the
    previously published snapshot simply remains until the next successful pass.
    """
    settings = get_settings()
    try:
        qdrant_client = await get_qdrant_client()
        (
            per_doc_type,
            uncovered,
            truncated,
            source_bytes_totals,
        ) = await compute_chunk_density_snapshot(
            qdrant_client,
            settings.get_collection_name(),
            max_documents=settings.vector_density_snapshot_max_documents,
        )
        update_qdrant_chunk_density_snapshot(
            per_doc_type,
            uncovered=uncovered,
            truncated=truncated,
            source_bytes=source_bytes_totals,
        )
        if truncated:
            logger.warning(
                "Chunk-density snapshot hit the %s-document scan cap; the "
                "published distribution covers only a prefix of the collection",
                settings.vector_density_snapshot_max_documents,
            )
    except Exception as exc:  # noqa: BLE001 — metrics must not break ingest
        logger.warning("Failed to publish chunk-density snapshot: %s", exc)


async def vector_density_snapshot_task(
    shutdown_event: anyio.Event,
    *,
    task_status: TaskStatus = anyio.TASK_STATUS_IGNORED,
) -> None:
    """Publish the current-corpus chunk-density snapshot on a slow cadence.

    Separate from ``vector_sync_metrics_task`` because the collection scroll is
    materially heavier than the ``count()``-based gauges, so it runs on its own
    (longer) ``vector_density_snapshot_interval``. Spawned only when both vector
    sync and the snapshot are enabled (see app startup wiring).
    """
    settings = get_settings()
    interval = settings.vector_density_snapshot_interval
    logger.info("Chunk-density snapshot publisher started (interval=%ss)", interval)
    task_status.started()

    while not shutdown_event.is_set():
        await publish_chunk_density_snapshot()
        # Sleep until the next snapshot or until shutdown, whichever comes first.
        with anyio.move_on_after(interval):
            await shutdown_event.wait()


# Metric name for the retention (storage) meter. Distinct from the ingest-flow
# metrics recorded in vector/processor.py: this is a STOCK — what is retained
# right now — so a month of daily readings sums to chunk-DAYS, the integral of a
# changing corpus. Summing bytes_stored instead would count a re-indexed document
# again on every pass and measure churn, not retention.
#
# CROSS-REPO: this is a NEW metric name. Per migration 007, the control-plane
# rollup silently ignores a metric its catalog does not know, so it bills nothing
# until the CP catalog + Stripe meter learn ``chunks_stored`` too. The mode split
# rides in the event metadata and the rollup currently groups by (day, metric)
# only, so both modes bill as one line until the CP groups on index_mode as well.
CHUNKS_STORED_METRIC = "chunks_stored"


def _stock_event_id(index_mode: str, on_date: date) -> str:
    """Return the deterministic event id for one mode's reading on one day.

    ``usage_events`` inserts are ``ON CONFLICT (event_id) DO NOTHING``
    (usage/store.py), so deriving the id from (metric, mode, UTC date) makes the
    daily snapshot idempotent: a pod that restarts five times in a day still
    contributes exactly one reading per mode. Without this every restart would
    add another reading and silently inflate the billed chunk-days.

    Uses ``NAMESPACE_DNS`` with a distinguishing prefix, matching the other
    uuid5 id builders in this package (``placeholder.py``, ``dead_letter.py``).
    These ids live in a different space entirely — the ``usage_events`` primary
    key rather than Qdrant point ids — so the shared namespace costs nothing.
    """
    return str(
        uuid.uuid5(
            uuid.NAMESPACE_DNS,
            f"{CHUNKS_STORED_METRIC}:{index_mode}:{on_date.isoformat()}",
        )
    )


async def record_storage_stock(on_date: date | None = None) -> None:
    """Record one day's retained-chunk count, split by index mode.

    Counts are **exact** (unlike the every-few-seconds gauges, which trade
    accuracy for cost): this runs once a day and the figure is billable.

    Keyword chunks are derived as ``total - hybrid`` rather than counted
    separately — one fewer Qdrant round-trip, and the two figures cannot drift
    apart into a total that disagrees with its own parts.

    Never raises: metering is best-effort and must not disturb the ingest
    pipeline (same contract as ``publish_vector_sync_metrics``).
    """
    settings = get_settings()
    if not settings.usage_metering_enabled:
        return

    reading_date = on_date or datetime.now(timezone.utc).date()
    try:
        qdrant_client = await get_qdrant_client()
        collection = settings.get_collection_name()
        # count_indexed returns (documents, chunks); only the chunk total is
        # billable here -- documents are a display figure.
        _, total_chunks = await count_indexed(qdrant_client, collection, exact=True)

        # A never-indexed tenant records nothing rather than zero-value billing
        # rows, matching the chunk_count guard in record_indexing_usage
        # (vector/processor.py). Checked BEFORE the hybrid count so an empty
        # tenant costs one Qdrant round-trip instead of three.
        if total_chunks <= 0:
            return

        hybrid = await count_hybrid_chunks(qdrant_client, collection, exact=True)
        # Clamp: the two counts are separate round-trips, so an upsert landing
        # between them could otherwise yield a negative keyword count.
        #
        # Deliberate tradeoff: in that same race the clamp also lets
        # hybrid + keyword exceed the total_chunks the first query observed, so a
        # day's reading can overstate by the handful of chunks written between
        # the two counts. Bounded by that window and re-read from scratch the
        # next day, which is why it is preferred over a transaction: an exact
        # snapshot would mean holding a consistent read across two counts on a
        # collection that is being written to continuously.
        keyword = max(0, total_chunks - hybrid)

        # Stamp the reading at midnight UTC of the day it describes, so a pod
        # that wakes at an arbitrary hour still lands the row on the right day
        # for the control plane's date_trunc()-based rollup.
        occurred_at = datetime.combine(reading_date, time.min, tzinfo=timezone.utc)
        # Skip zero-value rows: a single-mode tenant would otherwise accumulate a
        # no-op row for the unused mode every day forever. Matches the
        # ``if bytes_ingested > 0`` guards in record_indexing_usage. Absence and
        # an explicit zero mean the same thing to a SUM, so nothing is lost.
        events = [
            UsageEvent(
                metric=CHUNKS_STORED_METRIC,
                value=count,
                metadata={"index_mode": mode},
                occurred_at=occurred_at,
                event_id=_stock_event_id(mode, reading_date),
            )
            for mode, count in (
                (payload_keys.INDEX_MODE_HYBRID, hybrid),
                (payload_keys.INDEX_MODE_KEYWORD, keyword),
            )
            if count > 0
        ]
        store = await UsageEventStore.shared()
        await store.record_usage_events(events, enabled=True)
        logger.info(
            "Recorded retention snapshot for %s: %d hybrid + %d keyword chunks",
            reading_date.isoformat(),
            hybrid,
            keyword,
        )
    except Exception as exc:  # noqa: BLE001 — metering must not break ingest
        logger.warning("Failed to record storage-stock usage events: %s", exc)


def _next_reading_delay(now: datetime, interval: float) -> float:
    """Seconds to sleep before the next reading.

    Aligns to the next UTC midnight so readings land one per calendar day
    instead of drifting across days on every restart, capped at ``interval`` so
    a shortened interval stays testable.

    The ``1.0`` floor is applied **last**, so it covers both ways the delay can
    collapse to zero: standing exactly on the midnight boundary, and an operator
    setting the interval to 0. Either would spin the task re-recording (and,
    thanks to the idempotent event id, re-dropping) the same day's reading —
    harmless billing-wise, but needless Qdrant load.

    Pure so the boundary behaviour can be tested without patching the clock or
    the sleep primitive.
    """
    next_midnight = datetime.combine(
        now.date() + timedelta(days=1), time.min, tzinfo=timezone.utc
    )
    return max(1.0, min(interval, (next_midnight - now).total_seconds()))


async def usage_stock_task(
    shutdown_event: anyio.Event,
    *,
    task_status: TaskStatus = anyio.TASK_STATUS_IGNORED,
) -> None:
    """Record the billable retention snapshot once per UTC day.

    Spawned only when usage metering and vector sync are both on (see app
    startup wiring). Takes a reading immediately on start so a fresh pod is
    represented on the day it comes up, then aligns to the **UTC day boundary**
    rather than sleeping a fixed interval from process start: a restart-driven
    drift would otherwise walk the reading across days, and two readings landing
    in one calendar day would be dropped by the idempotent event id anyway.
    """
    settings = get_settings()
    interval = settings.usage_stock_snapshot_interval
    logger.info("Usage stock snapshot task started (interval=%ss)", interval)
    task_status.started()

    while not shutdown_event.is_set():
        await record_storage_stock()
        delay = _next_reading_delay(datetime.now(timezone.utc), interval)
        with anyio.move_on_after(delay):
            await shutdown_event.wait()
