"""Qdrant client wrapper."""

import functools
import inspect
import logging
from collections.abc import Coroutine
from typing import Any, cast

import anyio
import anyio.to_thread
from anyio import CapacityLimiter
from nextcloud_client.log_safety import sanitize_url
from qdrant_client import AsyncQdrantClient, models
from qdrant_client.http.exceptions import UnexpectedResponse
from qdrant_client.models import (
    Distance,
    PayloadSchemaType,
    PointStruct,
    TextIndexParams,
    TextIndexType,
    TokenizerType,
    VectorParams,
)

from nextcloud_mcp_server.config import get_settings
from nextcloud_mcp_server.providers import get_provider
from nextcloud_mcp_server.vector import payload_keys

logger = logging.getLogger(__name__)


# Payload fields filtered by exact-match in scanner/processor/placeholder/eviction
# and the chunk-context lookup path. Qdrant requires a payload index for any
# field used in a FieldCondition; without one, queries fail with HTTP 400
# ("Index required but not found") on instances that enforce strict-mode
# index-required filtering (Qdrant Cloud, network mode with strict settings).
# The three string fields (doc_id, user_id, doc_type) carry str values after
# producer normalization, so KEYWORD is the correct schema. is_placeholder is
# the bool used by ``get_placeholder_filter`` and ``delete_placeholder_point``
# (see vector/placeholder.py), so it gets BOOL. chunk_index is the int used by
# ``_get_chunk_by_index_from_qdrant`` and ``get_chunk_bbox_and_page_from_qdrant``
# (see search/context.py) — the always-indexed fast path that the offset-based
# fallback exists to avoid; it has to actually be indexed for that promise to
# hold on Qdrant Cloud strict mode. chunk_start_offset / chunk_end_offset are
# the ints used by the legacy offset fallback in the same module — pre-#75
# clients have no chunk_index payload, so the offset path still has to work
# (or 400 silently and return None on Qdrant Cloud strict mode).
_PAYLOAD_INDEX_FIELDS: dict[str, PayloadSchemaType] = {
    "doc_id": PayloadSchemaType.KEYWORD,
    "user_id": PayloadSchemaType.KEYWORD,
    # owner_id is the ACL-aware filter field: every search applies
    # MatchAny(key="owner_id", any=accessible_owners) (see
    # search/access_filter.py). Without a keyword index Qdrant full-scans the
    # collection to evaluate it — invisible at small scale, but a latency
    # regression at tens of thousands of points and an HTTP 400 on Qdrant
    # Cloud strict payload-validation mode. Mirrors the user_id treatment;
    # _ensure_payload_indexes is idempotent so existing collections migrate
    # at startup without operator intervention.
    "owner_id": PayloadSchemaType.KEYWORD,
    "doc_type": PayloadSchemaType.KEYWORD,
    # Every text read excludes image points with must_not vector_kind == image
    # (ADR-042 §4), so the field needs an index for strict mode.
    payload_keys.VECTOR_KIND: PayloadSchemaType.KEYWORD,
    # The image counts in sync status (ADR-042 §5) filter on these.
    payload_keys.IMAGE_SKIPPED_REASON: PayloadSchemaType.KEYWORD,
    payload_keys.IMAGE_ONLY: PayloadSchemaType.BOOL,
    payload_keys.IMAGE_PENDING: PayloadSchemaType.BOOL,
    "is_placeholder": PayloadSchemaType.BOOL,
    # dead_letter is the bool used by the durable terminal-failure marker lookup
    # (see vector/dead_letter.py: ``_dead_letter_filter`` ANDs
    # ``FieldCondition(key="dead_letter", match=True)`` onto the is_placeholder
    # condition). Qdrant strict mode requires an index for *every* field in a
    # filter, not just one, so reusing the is_placeholder index is not enough:
    # without a dead_letter index the scroll 400s ("Index required but not found
    # for dead_letter") on Qdrant Cloud / network mode. ``is_dead_lettered`` then
    # fail-opens to "process normally", so the scanner re-queues every file every
    # cycle and no document is ever recognised as dead-lettered — an ingest loop.
    # BOOL (the value is a literal True on every marker point); idempotent startup
    # migration like the fields above, so existing collections gain it with no
    # content re-index and no operator action.
    "dead_letter": PayloadSchemaType.BOOL,
    "chunk_index": PayloadSchemaType.INTEGER,
    "chunk_start_offset": PayloadSchemaType.INTEGER,
    "chunk_end_offset": PayloadSchemaType.INTEGER,
    # modified_at is the ADR-027 date-range filter field: searches apply
    # Range(key="modified_at", gte=..., lte=...) (see
    # search/access_filter.build_base_filter_conditions). Qdrant requires a
    # payload index to evaluate a Range efficiently — without one every dated
    # query full-scans the collection (and 400s on Qdrant Cloud strict mode).
    # INTEGER (not FLOAT): modified_at is an int Unix-second timestamp on every
    # point (vector/processor.py, vector/placeholder.py). _ensure_payload_indexes
    # is idempotent, so existing collections gain this index at startup with no
    # content re-index and no operator action.
    "modified_at": PayloadSchemaType.INTEGER,
    # file_path is the ADR-027 Phase 2 path filter field: searches apply
    # MatchText(key="file_path", text=path_prefix) (see
    # search/access_filter.build_base_filter_conditions). MatchText needs a TEXT
    # index on server Qdrant; the value is already on every file point
    # (processor.py, doc_type == "file" only), so this is a no-content-re-index
    # migration like modified_at. Local/embedded qdrant-client matches by
    # substring without an index, so dev stacks work without it too.
    "file_path": PayloadSchemaType.TEXT,
    # etag is the tenant-wide content-dedup key: the scanner/processor scroll for
    # a non-placeholder point matching (doc_id, doc_type, etag) to decide whether
    # a file's content is already indexed and reprocessing can be skipped (see
    # vector/sharing_state.find_indexed_content). KEYWORD for exact match; the
    # value is the Nextcloud etag already written to every point. Idempotent
    # startup migration like the fields above.
    "etag": PayloadSchemaType.KEYWORD,
    # acl_principals is the observed-access ACL set ("user:<uid>" entries). Search
    # ORs MatchAny(key="acl_principals", any=["user:<me>"]) so a deduplicated
    # shared point reaches every reader's candidate set (see
    # search/access_filter.build_ownership_filter); KEYWORD indexes match array
    # membership element-wise. Idempotent startup migration.
    "acl_principals": PayloadSchemaType.KEYWORD,
    # folder_ancestors is the ADR-033 Phase 3 folder-scope filter field (Deck
    # #740): a list of ancestor folder fileids on every file point. Search
    # resolves a path_prefix to a folder fileid and applies
    # MatchAny(key="folder_ancestors", any=[folder_id]) — a true left-anchored
    # containment (contrast the token/substring MatchText on file_path). KEYWORD
    # indexes match array membership element-wise, exactly like acl_principals.
    # Written forward-only on file points; Qdrant strict/server mode requires an
    # index for every filtered field, so the folder filter 400s without it.
    # Idempotent startup migration like the fields above — existing collections
    # gain the index with no content re-index (payload backfill populates values).
    "folder_ancestors": PayloadSchemaType.KEYWORD,
    # index_mode ("hybrid" | "keyword") is the per-document indexing mode written
    # to every non-placeholder point (payload_keys.INDEX_MODE). The vector-RAM
    # observability path (card #624) counts hybrid, dense-bearing chunks via
    # count_hybrid_chunks -> FieldCondition(key="index_mode", match="hybrid") in
    # the periodic metrics publisher AND the /vector-sync/status surfaces. Qdrant
    # strict/server mode requires a payload index for every filtered field, so
    # without this index that count 400s ("Index required but not found for
    # index_mode") — the metrics guard swallows it, but the RAM gauges and the
    # status hybrid_chunks/estimated_vector_bytes never populate. KEYWORD for the
    # exact string match; idempotent startup migration like the fields above, so
    # existing collections gain it with no content re-index and no operator action.
    "index_mode": PayloadSchemaType.KEYWORD,
}

# Chunk text, for the phrase filter of algorithm="exact" (search/exact.py).
# Phrase matching needs the index's positional data, hence params rather than
# the bare TEXT type. Gated by EXACT_MATCH_INDEX_ENABLED, and created without
# waiting: on a large collection the build takes a while, and exact searches
# scan until it is done rather than blocking startup.
#
# Kept on disk (Deck card #2911): in the benchmark of Deck card #2915
# (scripts/bench_excerpt_index.py) the in-memory index cost about 4 kB of
# resident memory per chunk, the on-disk one about 0.2 kB, at the price of a
# slower exact search. ``on_disk`` is deprecated upstream since Qdrant 1.19 in
# favour of ``memory``, but still honoured, and ``memory`` does not exist on
# 1.18. A later move to ``memory`` must handle a full rebuild: Qdrant treats a
# change of ``memory`` as incompatible and rebuilds the index from payload in
# every segment, while a change of ``on_disk`` alone only reloads sealed
# segments (see _switch_excerpt_index_to_disk).
_EXCERPT_INDEX = TextIndexParams(
    type=TextIndexType.TEXT,
    tokenizer=TokenizerType.WORD,
    lowercase=True,
    phrase_matching=True,
    on_disk=True,
)

# Sentinel point that records "this collection has been backfilled to str
# doc_id". Written after a successful pass of _backfill_doc_id_to_string so
# subsequent restarts can short-circuit the O(N) scroll. Carries no
# user_id/doc_id/doc_type, so production search filters (which always
# require user_id) never see it. In :memory: mode the sentinel does not
# survive a restart — the scroll runs every start, but is a no-op against
# an empty in-memory collection.
_DOC_ID_BACKFILL_SENTINEL_ID: str = "00000000-0000-0000-0000-d0c1d0d1d0c1"
_DOC_ID_BACKFILL_SENTINEL_PAYLOAD: dict[str, str] = {"_migration_marker": "doc_id_v1"}
# Public name for the store, which hides this point from chunk reads (ADR-047).
DOC_ID_BACKFILL_SENTINEL_ID = _DOC_ID_BACKFILL_SENTINEL_ID

# Singleton instance + init lock. The lock serialises concurrent first
# callers so the idempotent-but-expensive startup migration
# (``_backfill_doc_id_to_string`` + ``_ensure_payload_indexes``) only runs
# once per process. Steady-state callers hit the fast path above the lock
# and never acquire it. The lock is lazy-initialised inside
# ``get_qdrant_client`` rather than constructed at module import time:
# anyio's docs are explicit that synchronization primitives should be
# instantiated within an async context, and ``anyio_mode = "auto"`` in
# pyproject.toml means tests can run under trio where eager construction
# would fail. Construction is safe under cooperative multitasking — there
# is no ``await`` between the None-check and the assignment, so two
# coroutines cannot both create a lock.
_qdrant_client: AsyncQdrantClient | None = None
_qdrant_init_lock: anyio.Lock | None = None

# ADR-042: the named vector that holds image embeddings, next to "dense" and
# "sparse" in the same collection.
IMAGE_VECTOR_NAME = "image"

# ADR-042 §7: decided once per process, when the collection is first ensured
# (one process serves one collection). Ingest and query both gate on it, so it
# never changes between restarts and /api/v1/status may report it as stable.
_image_vector_ready = False
_NO_FLOOR = "IMAGE_SEARCH_SCORE_THRESHOLD is not set"


def image_vector_ready() -> bool:
    """True when this collection can store and search image embeddings.

    Requires a confirmed image model, a configured score floor and an ``image``
    vector of the model's width. Always False before :func:`get_qdrant_client`
    has run.
    """
    return _image_vector_ready


async def _provision_image_vector(
    client: AsyncQdrantClient,
    collection_name: str,
    existing: VectorParams | None,
    width: int,
) -> str | None:
    """Create the ``image`` vector, or check its size. Returns why it's unusable."""
    if existing is not None:
        if existing.size == width:
            return None
        return (
            f"the {IMAGE_VECTOR_NAME!r} vector has size {existing.size} but the "
            f"image model produces {width}; to switch models, delete it with "
            f"delete_vector_name({collection_name!r}, {IMAGE_VECTOR_NAME!r}) "
            "and restart (image files are re-queued automatically)"
        )
    try:
        await client.create_vector_name(
            collection_name,
            IMAGE_VECTOR_NAME,
            models.DenseVectorNameConfig(
                dense=models.DenseVectorConfig(size=width, distance=Distance.COSINE)
            ),
        )
    # Old server, auth or network: never fatal, text search must still start.
    except Exception as exc:  # noqa: BLE001
        # The traceback is what tells an old-server 404 from an auth failure.
        logger.warning("create_vector_name failed", exc_info=True)
        return (
            f"could not add the {IMAGE_VECTOR_NAME!r} vector (needs Qdrant "
            f">= 1.18; restart to retry): {exc}"
        )
    logger.info(
        "Added the %r vector (size=%s) to collection %s",
        IMAGE_VECTOR_NAME,
        width,
        collection_name,
    )
    return None


async def _ensure_image_vector(
    client: AsyncQdrantClient,
    collection_name: str,
    existing_vectors: dict[str, VectorParams],
) -> bool:
    """Confirm the image model and give the collection an ``image`` vector.

    Returns the collection's ``image_vector_ready``. Every reason it is False
    is logged in one line, so an operator sees the whole picture at once
    (ADR-042 step 3). Never raises: an optional feature that can't be
    provisioned must not stop text search from starting.
    """
    settings = get_settings()
    model = settings.image_embedding_model
    if model is None:
        return False  # Feature off: no vector, behaviour identical to before.

    reasons: list[str] = []
    width: int | None = None
    try:
        provider = get_provider()
        confirmed = await provider.confirm_image_embeddings()
        width = provider.get_image_dimension() if confirmed else None
    # A provider bug or network error must not stop text search from starting.
    except Exception as exc:  # noqa: BLE001
        logger.warning("image model confirmation failed", exc_info=True)
        reasons.append(f"confirming {model!r} failed: {exc}")
        width = None
    else:
        if not confirmed:
            reasons.append(
                f"{type(provider).__name__} did not confirm {model!r} as an image model"
            )
        elif not width:
            # Confirmed but no width: nothing to size the vector with, so it
            # must not read as ready over a vector that doesn't exist.
            reasons.append(f"{type(provider).__name__} reported no width for {model!r}")
            width = None
    if settings.image_search_score_threshold is None:
        # Only reason that is a warning, not an error: nothing is broken, the
        # operator just hasn't chosen a floor yet (no validated defaults ship).
        reasons.append(_NO_FLOOR)

    if width is not None and (
        reason := await _provision_image_vector(
            client, collection_name, existing_vectors.get(IMAGE_VECTOR_NAME), width
        )
    ):
        reasons.append(reason)

    if reasons:
        only_floor = reasons == [_NO_FLOOR]
        logger.log(
            logging.WARNING if only_floor else logging.ERROR,
            "Image embeddings are off for collection %s: %s",
            collection_name,
            "; ".join(reasons),
        )
        return False
    logger.info(
        "Image embeddings are on for collection %s (model=%s, size=%s)",
        collection_name,
        model,
        width,
    )
    return True


def _drive_local_coroutine(coro: Coroutine[Any, Any, Any]) -> Any:
    """Run an embedded-Qdrant coroutine to completion on the current thread.

    qdrant-client's local/in-memory backend (``AsyncQdrantLocal``) exposes an
    ``async def`` surface over purely synchronous, CPU-bound work: its
    coroutines never await real I/O, so they complete on the first ``send``
    (verified against qdrant-client 1.17). Driving one here — inside the worker
    thread dispatched by :func:`anyio.to_thread.run_sync` — is what moves that
    CPU work off the event loop.

    A genuine suspension would mean the backend started doing real async I/O,
    which a plain thread cannot drive correctly. Any real awaitable yields a
    non-``None`` object (an asyncio ``Future`` / a trio checkpoint), so the
    ``yielded is not None`` guard catches it and fails loudly rather than
    spinning or silently mis-driving the coroutine. Only a literal bare
    ``yield`` / ``yield None`` is treated as a non-suspension and re-driven —
    consistent with the local backend being purely synchronous. If a qdrant
    adapter ever starts inserting real checkpoints, prefer wrapping it in
    network mode over relaxing this guard.
    """
    try:
        while True:
            yielded = coro.send(None)
            if yielded is not None:
                coro.close()
                raise RuntimeError(
                    "embedded Qdrant coroutine suspended unexpectedly "
                    f"(yielded {yielded!r}); the thread-offload shim in "
                    "vector/store/qdrant/client.py assumes the local backend is "
                    "synchronous"
                )
    except StopIteration as exc:
        return exc.value


class _ThreadOffloadingQdrantClient:
    """Run embedded-Qdrant operations on a worker thread to free the event loop.

    qdrant-client's embedded backends — ``:memory:`` and ``path=`` local mode —
    execute every operation synchronously on the calling thread despite the
    ``AsyncQdrantClient`` surface (``AsyncQdrantLocal`` contains no
    ``to_thread``/executor offload). A single background scan of thousands of
    tagged files therefore pins the event loop on a CPU-constrained host, so
    ``/health/live`` / ``/health/ready`` probes and in-flight MCP requests stall
    until the scan finishes — the failure mode reported in issue #926.

    This proxy forwards attribute access to the wrapped client and offloads
    every coroutine-returning call to a worker thread, keeping the event loop
    responsive. A private ``CapacityLimiter(1)`` serialises those offloads:
    ``AsyncQdrantLocal`` is not safe for concurrent access, and today the
    single-threaded event loop is what implicitly serialises it — the limiter
    preserves that invariant once the work runs off-loop, while still letting
    the loop interleave health checks and other requests between operations.

    Network mode (``QDRANT_URL``) is never wrapped: there the client performs
    real non-blocking I/O and already yields to the event loop.
    """

    def __init__(self, inner: AsyncQdrantClient) -> None:
        self._inner = inner
        self._limiter = CapacityLimiter(1)

    def __getattr__(self, name: str) -> Any:
        # Only reached for names absent from the instance __dict__; ``_inner``
        # and ``_limiter`` resolve normally and never recurse through here.
        attr = getattr(self._inner, name)
        if not callable(attr):
            return attr

        @functools.wraps(attr)
        def _maybe_offload(*args: Any, **kwargs: Any) -> Any:
            result = attr(*args, **kwargs)
            if inspect.iscoroutine(result):
                return self._offload(result)
            return result

        return _maybe_offload

    async def _offload(self, coro: Coroutine[Any, Any, Any]) -> Any:
        return await anyio.to_thread.run_sync(
            _drive_local_coroutine, coro, limiter=self._limiter
        )


def _data_type(schema: PayloadSchemaType | TextIndexParams) -> PayloadSchemaType:
    return schema if isinstance(schema, PayloadSchemaType) else PayloadSchemaType.TEXT


def _existing_index_ok(
    field: str, wanted: PayloadSchemaType | TextIndexParams, existing: Any
) -> bool:
    """Whether an index already on ``field`` is the one we would build; warns
    when it is not.

    A pre-existing collection with ``doc_id`` indexed as INTEGER would
    otherwise silently survive, and searches using MatchValue(value="123")
    would keep failing with HTTP 400 on Qdrant Cloud strict mode. Compare via
    PayloadSchemaType equality; PayloadIndexInfo.data_type is the same enum we
    wrote with. A TEXT index built without the phrase matching we would add
    passes that check, but MatchPhrase cannot use it.
    """
    existing_type = getattr(existing, "data_type", None)
    if existing_type is not None and existing_type != _data_type(wanted):
        logger.warning(
            "Payload index on '%s' has wrong schema type "
            "(got %s, expected %s); searches filtering on this "
            "field will fail with HTTP 400 until the index is "
            "dropped and recreated. See docs/configuration.md "
            "for the recovery procedure.",
            field,
            getattr(existing_type, "name", existing_type),
            _data_type(wanted).name,
        )
        return False
    params = getattr(existing, "params", None)
    if (
        isinstance(wanted, TextIndexParams)
        and wanted.phrase_matching
        and not getattr(params, "phrase_matching", False)
    ):
        logger.warning(
            "Text index on '%s' has no phrase matching; exact searches "
            "scan instead. An operator must drop the index; the next "
            "restart then creates it with phrase matching. See "
            "docs/configuration.md.",
            field,
        )
        return False
    return True


def _excerpt_index_in_memory(field: str, existing: Any) -> bool:
    """Whether an existing ``excerpt`` index is still held in memory.

    An index with ``on_disk`` true is already where we want it. One with
    ``memory`` set was configured by an operator and is left alone (logged
    once at INFO). Anything else (``on_disk`` unset or false, no ``memory``)
    is the in-memory index of releases before Deck card #2911.
    """
    params = getattr(existing, "params", None)
    if getattr(params, "on_disk", None) is True:
        return False
    memory = getattr(params, "memory", None)
    if memory is not None:
        logger.info(
            "Text index on '%s' has memory=%s set explicitly; leaving it as it is.",
            field,
            getattr(memory, "value", memory),
        )
        return False
    return True


async def _switch_excerpt_index_to_disk(
    client: AsyncQdrantClient, collection_name: str, field: str
) -> None:
    """Move an existing in-memory ``excerpt`` index to disk, in place.

    A second ``create_payload_index`` whose schema differs only in
    ``on_disk`` is a compatible transition on Qdrant 1.18.2 to 1.21.0: sealed
    segments reload their index files in the new mode, appendable segments
    rebuild their small index from payload. The old index is not dropped
    first, so the field stays indexed throughout and a server in strict mode
    keeps serving exact searches. Repeating the call (several workers starting
    together) is harmless: once the stored schema says ``on_disk: true``
    Qdrant treats it as identical. A failure leaves the working in-memory
    index, so the field is not reported as missing; the next start retries.
    """
    logger.warning(
        "Text index on '%s' in '%s' is kept in memory; moving it to disk in the "
        "background. Exact searches keep working meanwhile. See "
        "docs/configuration.md.",
        field,
        collection_name,
    )
    try:
        await client.create_payload_index(
            collection_name=collection_name,
            field_name=field,
            field_schema=_EXCERPT_INDEX,
            wait=False,
        )
    except Exception as exc:  # noqa: BLE001 - the in-memory index still works
        logger.warning(
            "Could not move the text index on '%s' in '%s' to disk; it stays in "
            "memory and the next start retries: %s",
            field,
            collection_name,
            exc,
        )


async def _create_one_payload_index(
    client: AsyncQdrantClient,
    collection_name: str,
    field: str,
    schema_type: PayloadSchemaType | TextIndexParams,
    *,
    wait: bool = True,
) -> bool:
    """Create one payload index with per-field error containment.

    Returns True on success or benign 400 schema-conflict (caller treats as
    indexed). Returns False if the field should be added to the caller's
    failed-fields list. Never re-raises: the singleton in
    ``get_qdrant_client`` is already assigned by the time this runs, so
    propagating a network blip would leave the process holding a usable
    client with the migration silently incomplete.
    """
    try:
        await client.create_payload_index(
            collection_name=collection_name,
            field_name=field,
            field_schema=schema_type,
            wait=wait,
        )
        logger.info(
            "Created %s payload index on '%s'", _data_type(schema_type).name, field
        )
        return True
    except UnexpectedResponse as e:
        body = getattr(e, "content", b"") or b""
        body_text = body.decode("utf-8", errors="replace")
        # 400 is the expected schema-conflict path (index already exists
        # with a different type). Verified for Qdrant OSS, where an
        # idempotent re-create against a matching schema returns 200; if
        # Qdrant Cloud diverges and returns 400 for benign re-creates,
        # the WARNING below will fire on every restart against an
        # already-indexed collection — read the response body before
        # treating that as a real schema conflict. 5xx is unexpected —
        # keep the loop going so the remaining fields still get
        # attempted, but log at error so operators see it.
        if e.status_code == 400:
            logger.warning(
                "Schema conflict on payload index '%s': %s", field, body_text
            )
            # Treat schema conflict the same as a wrong-type index
            # discovered via `existing_schema` in `_ensure_payload_indexes`
            # (lines 195-206) — both are "the index present is not the
            # one we'd build", so the consolidated `Payload index
            # creation incomplete` summary should fire in both cases.
            # Without this, tenants whose payload_schema is hidden from
            # their JWT (Qdrant Cloud collection-scoped tokens) would
            # only see the per-field WARNING and miss the summary.
            return False
        logger.error(
            "Unexpected error creating payload index on '%s' (status %s): %s",
            field,
            e.status_code,
            body_text,
        )
        return False
    except Exception as exc:
        # Raw network / timeout failures (httpx2.ConnectError,
        # asyncio.TimeoutError, etc.) reach here — outside the HTTP-status
        # taxonomy that UnexpectedResponse covers. Same containment
        # rationale as above: one transient failure on one field must not
        # skip the rest, and the singleton in get_qdrant_client is already
        # assigned by this point so re-raising would leave the process
        # holding a usable client with the migration silently incomplete.
        logger.error(
            "Network error creating payload index on '%s'; "
            "field will remain unindexed until next successful restart: %s",
            field,
            exc,
        )
        return False


async def get_collection_or_none(
    client: AsyncQdrantClient, collection_name: str
) -> models.CollectionInfo | None:
    """Return ``get_collection(collection_name)``, or ``None`` when it is missing.

    ``get_collection`` (``GET /collections/{name}``) is the existence probe
    because a Qdrant Cloud key or JWT scoped to one collection is refused
    (403) on the cluster-level ``GET /collections`` and
    ``GET /collections/{name}/exists`` (``collection_exists()``) endpoints.

    "Missing" is a 404 ``UnexpectedResponse`` (network mode) or the local /
    in-memory client's ``ValueError("Collection ... not found")`` (see
    ``qdrant_client/local/async_qdrant_local.py``). Every other error,
    a 403 included, is raised.
    """
    try:
        return await client.get_collection(collection_name)
    except UnexpectedResponse as exc:
        if exc.status_code != 404:
            raise
        logger.debug("Collection '%s' not found (404).", collection_name)
    except ValueError as exc:
        # Match on the message so genuine programming bugs still propagate.
        if "not found" not in str(exc):
            raise
        logger.debug("Collection '%s' not found (local mode).", collection_name)
    return None


async def _ensure_payload_indexes(
    client: AsyncQdrantClient,
    collection_name: str,
    existing_schema: dict[str, Any] | None = None,
    *,
    exact_match_index: bool | None = None,
) -> None:
    """Create payload indexes for fields used in exact-match filters.

    Called by ``QdrantVectorStore.ensure_ready`` on every start. The
    ``excerpt`` text index is added when ``exact_match_index`` is true (the
    setting ``EXACT_MATCH_INDEX_ENABLED`` when None).

    Each entry in ``_PAYLOAD_INDEX_FIELDS`` is created with its declared
    schema type (KEYWORD for string fields, BOOL for ``is_placeholder``,
    INTEGER for ``chunk_index``). Skips fields that are already in
    ``existing_schema`` so routine restarts make no Qdrant write round-trips
    and emit no INFO log lines. Per-field error handling (schema conflicts,
    network errors) lives in ``_create_one_payload_index``; this loop is
    flat so a single transient failure on one field does not skip the rest.

    Args:
        client: Qdrant client instance.
        collection_name: Target collection.
        existing_schema: The collection's current ``payload_schema``. If
            ``None``, this function fetches it via ``get_collection``;
            callers that have already fetched the collection info (e.g.
            ``get_qdrant_client``'s dimension-validation step) should pass
            it through to avoid a duplicate round-trip.
    """
    # Mirror the broad swallow in `_backfill_doc_id_to_string`: the singleton
    # in `get_qdrant_client` is already assigned by the time this function
    # runs, so a transient `get_collection` failure (timeout, DNS blip)
    # propagating out would leave the process holding a usable client with
    # the migration silently skipped on every subsequent call. Log ERROR
    # (no traceback — this is an expected transient) and return; the next
    # process restart retries from scratch.
    if existing_schema is None:
        try:
            collection_info = await client.get_collection(collection_name)
        except Exception as exc:
            logger.error(
                "Failed to fetch collection info for '%s'; payload indexes not "
                "created. Will retry on next restart: %s",
                collection_name,
                exc,
            )
            return
        existing_schema = collection_info.payload_schema or {}

    fields: dict[str, PayloadSchemaType | TextIndexParams] = dict(_PAYLOAD_INDEX_FIELDS)
    if exact_match_index is None:
        exact_match_index = get_settings().exact_match_index_enabled
    if exact_match_index:
        fields["excerpt"] = _EXCERPT_INDEX
    failed_fields: list[str] = []
    for field, schema_type in fields.items():
        if field in existing_schema:
            existing = existing_schema[field]
            if not _existing_index_ok(field, schema_type, existing):
                # A mismatch must not be auto-repaired (operator
                # intervention only — see docs/configuration.md).
                failed_fields.append(field)
            elif schema_type is _EXCERPT_INDEX and _excerpt_index_in_memory(
                field, existing
            ):
                # The one in-place repair: only the storage mode differs, so
                # Qdrant reloads the index instead of rebuilding it.
                await _switch_excerpt_index_to_disk(client, collection_name, field)
            continue
        if not await _create_one_payload_index(
            client,
            collection_name,
            field,
            schema_type,
            wait=schema_type is not _EXCERPT_INDEX,
        ):
            failed_fields.append(field)

    # A single per-field ERROR line is easy to miss in startup noise. Surface
    # the partial-failure summary at WARNING so operators auditing the log
    # for the post-startup state see a single line listing every missing
    # index. See docs/configuration.md for the recovery procedure.
    if failed_fields:
        logger.warning(
            "Payload index creation incomplete on '%s' — fields without indexes: %s. "
            "Searches filtering on these fields will fail with HTTP 400 "
            "(`Index required but not found`) until the next successful restart.",
            collection_name,
            ", ".join(failed_fields),
        )


def _group_int_doc_ids(points: list[Any]) -> tuple[dict[str, list[Any]], int]:
    """Group point IDs whose payload carries an int doc_id, keyed by str(doc_id).

    Returns ``(by_value, scanned)`` where ``scanned`` is the total number of
    points inspected (str / missing payloads count toward scanned but are not
    grouped). Pulled out of ``_backfill_doc_id_to_string`` to keep that
    function's cognitive complexity within the project's limit.

    Point IDs widen to ``Any`` to satisfy the qdrant client's
    ``PointsSelector`` signature (UUID / int / str unions) without re-spelling
    the full type union here.
    """
    by_value: dict[str, list[Any]] = {}
    scanned = 0
    for point in points:
        scanned += 1
        # Qdrant client typing allows None payload even when with_payload was
        # requested; defensive default so the type checker is happy.
        payload = point.payload or {}
        value = payload.get("doc_id")
        if value is None or isinstance(value, str):
            continue
        # Strict type check: bool is a subclass of int in Python, so an
        # `isinstance(value, int)` guard would let `True`/`False` slip
        # through and be stringified to `"True"`/`"False"` — which the
        # keyword index would never match and the verification side
        # would later reject. Producers only ever write int or str;
        # anything else (bool, float, etc.) is a producer bug. Skip
        # and log loudly instead.
        if type(value) is not int:
            logger.warning(
                "Unexpected doc_id type %s on point %s; skipping rewrite",
                type(value).__name__,
                point.id,
            )
            continue
        by_value.setdefault(str(value), []).append(point.id)
    return by_value, scanned


async def _apply_backfill_writes(
    client: AsyncQdrantClient,
    collection_name: str,
    by_value: dict[str, list[Any]],
) -> int:
    """Apply one batched write for a page of stringified doc_ids; return rewritten count.

    ``wait=True`` is load-bearing for two reasons:

    1. It ensures each batch commits before the scroll loop advances to
       the next page (and before the sentinel is written by the caller
       after ``_backfill_doc_id_to_string`` returns). A crash mid-scroll
       leaves no sentinel, so the next restart re-scrolls — and that
       re-scroll only sees a deterministic, committed partial state when
       each batch was committed synchronously. Fire-and-forget writes
       would race the next scroll page against still-in-flight rewrites.
    2. ``_ensure_payload_indexes`` runs after this backfill returns and
       can only index already-committed payload values. Without
       ``wait=True``, the keyword index could be built over points whose
       payloads are still int values in flight to disk, leaving them
       silently invisible to ``FieldCondition`` filters.
    """
    if not by_value:
        return 0
    # One round trip per page: a batch of set-payload operations, one per
    # distinct value. Each only turns an int into the same value as a string,
    # so a repeated or overlapping run writes the same result.
    await client.batch_update_points(
        collection_name=collection_name,
        update_operations=[
            models.SetPayloadOperation(
                set_payload=models.SetPayload(
                    payload={"doc_id": str_val}, points=point_ids
                )
            )
            for str_val, point_ids in by_value.items()
        ],
        wait=True,
    )
    return sum(len(point_ids) for point_ids in by_value.values())


async def _backfill_doc_id_to_string(
    client: AsyncQdrantClient, collection_name: str, dimension: int
) -> None:
    """Rewrite legacy integer doc_id payloads to strings.

    Producers now uniformly write str(doc_id), but historical points may carry
    int values from before normalization. A KEYWORD index does not match int
    payloads, so any leftover int doc_ids would be silently invisible to
    filters. Scrolls all points once, converts in-place, and writes a
    sentinel point on success; subsequent restarts retrieve the sentinel
    and skip the scroll entirely. Idempotent in both directions (a second
    pass on a migrated collection short-circuits via the sentinel; a
    second pass with the sentinel manually deleted is the same zero-write
    scroll the first pass would do on an already-clean collection).

    Each scroll page with legacy values makes one ``batch_update_points``
    call, one set-payload operation per distinct value.

    Only called for **existing** collections (see the
    ``if collection_name in collection_names`` branch in
    ``get_qdrant_client``); brand-new collections skip the backfill since
    there can be no legacy int payloads in a freshly created collection.

    Args:
        client: Qdrant client instance.
        collection_name: Target collection.
        dimension: Dense-vector dimension for the sentinel point's vector,
            forwarded by ``get_qdrant_client`` from the embedding model.
            Required because the sentinel is upserted into an existing
            collection and must match the collection's vector schema.
    """
    # Sentinel guard: if the migration ran successfully against this
    # collection on a previous start, retrieve() returns the marker point
    # and we skip the scroll. Cheap single-key lookup vs. an O(N) scroll.
    sentinel = await client.retrieve(
        collection_name=collection_name,
        ids=[_DOC_ID_BACKFILL_SENTINEL_ID],
        with_payload=False,
        with_vectors=False,
    )
    if sentinel:
        logger.debug(
            "doc_id backfill sentinel found on '%s'; skipping scroll",
            collection_name,
        )
        return

    logger.info(
        "Running doc_id backfill on '%s' (one-time migration on first "
        "start after upgrade; subsequent restarts skip via sentinel)",
        collection_name,
    )

    rewritten = 0
    scanned = 0
    batch_num = 0
    # Qdrant scroll returns next_offset as PointId | None — keep it untyped here
    # so the qdrant client's full union (UUID/int/str/PointId) flows through.
    next_offset = None
    # Smaller than ``_DELETION_TRACKING_PAGE_SIZE = 1024`` in
    # ``vector/scanner.py`` because this is a read-write path: every batch
    # is followed by a ``set_payload`` upsert, and 256-point upserts are
    # the working size where Qdrant comfortably accepts writes without
    # timing out under load. The scanner-side scroll has no per-page write
    # round-trip, so it can use a larger page.
    batch_size = 256
    # Log progress every N batches so a long-running migration on a large
    # collection (≥ 50k points) doesn't look like a startup hang. At batch
    # size 256, every 20 batches ≈ 5 120 points scanned.
    progress_log_every = 20

    # A transient Qdrant failure mid-scroll (network blip, timeout) must not
    # crash startup. The singleton in get_qdrant_client is already assigned
    # by the time this runs, so re-raising here would leave the process in
    # a half-initialized state where the next call returns the cached
    # client and skips this migration entirely. Catch broadly, log the error
    # (no traceback — expected transient), and return without writing the
    # sentinel — the next process
    # restart will retry from scratch. The sentinel write is NOT covered by
    # this try/except: a failure there means the data migration succeeded
    # and only the short-circuit marker is missing, which is a different
    # (and milder) condition than a scroll failure.
    try:
        while True:
            points, next_offset = await client.scroll(
                collection_name=collection_name,
                limit=batch_size,
                offset=next_offset,
                with_payload=["doc_id"],
                with_vectors=False,
            )
            if not points:
                break

            batch_num += 1
            by_value, batch_scanned = _group_int_doc_ids(points)
            scanned += batch_scanned
            rewritten += await _apply_backfill_writes(client, collection_name, by_value)

            if batch_num % progress_log_every == 0:
                logger.info(
                    "doc_id backfill progress on '%s': scanned %d points, "
                    "rewrote %d so far",
                    collection_name,
                    scanned,
                    rewritten,
                )

            if next_offset is None:
                break
    except Exception as exc:
        logger.error(
            "doc_id backfill scroll failed on '%s'; will retry on next restart: %s",
            collection_name,
            exc,
        )
        return

    # Data backfill succeeded — write the sentinel so a future restart can
    # short-circuit. Empty sparse vector mirrors the placeholder.py
    # convention (vector/placeholder.py). The dense vector uses a single
    # non-zero element instead of all zeros: cosine distance is undefined
    # for the zero vector and Qdrant Cloud's strict mode rejects zero-vector
    # upserts. The sentinel still never participates in a search (no
    # user_id / doc_id / doc_type payload to match), so the exact value
    # doesn't matter — it just has to be normalisable.
    # A failure here is non-fatal: the data is correct; only the short-circuit
    # marker is missing, so the next restart will re-scroll an already-clean
    # collection (idempotent zero-write) before retrying the upsert.
    sentinel_dense = [1e-9] + [0.0] * (dimension - 1)
    sentinel_point = PointStruct(
        id=_DOC_ID_BACKFILL_SENTINEL_ID,
        vector={
            "dense": sentinel_dense,
            "sparse": models.SparseVector(indices=[], values=[]),
        },
        payload=dict(_DOC_ID_BACKFILL_SENTINEL_PAYLOAD),
    )
    try:
        await client.upsert(
            collection_name=collection_name,
            points=[sentinel_point],
            wait=True,
        )
    except Exception as exc:
        logger.warning(
            "doc_id backfill data succeeded on '%s' but sentinel write failed; "
            "next restart will re-scroll (idempotent zero-write on clean collection): %s",
            collection_name,
            exc,
        )
        return

    if rewritten:
        logger.info(
            "doc_id backfill complete on '%s': rewrote %d/%d int payloads to str",
            collection_name,
            rewritten,
            scanned,
        )
    else:
        logger.info(
            "doc_id backfill complete on '%s': %d points scanned, none required "
            "rewriting (collection already in str form)",
            collection_name,
            scanned,
        )


def opened_qdrant_client() -> AsyncQdrantClient | None:
    """The shared client once :func:`get_qdrant_client` has assigned it, else
    None. Takes no lock, builds nothing and does no I/O."""
    return _qdrant_client


async def get_qdrant_client() -> AsyncQdrantClient:
    """
    Get singleton Qdrant client instance.

    Automatically creates collection on first use if it doesn't exist.

    Supports three Qdrant modes:
    - Network mode: QDRANT_URL set (e.g., http://qdrant:6333)
    - In-memory mode: QDRANT_LOCATION=:memory: (default if nothing configured)
    - Persistent local mode: QDRANT_LOCATION=/path/to/data

    Returns:
        Configured AsyncQdrantClient instance

    Raises:
        Exception: If Qdrant connection fails or collection creation fails
    """
    global _qdrant_client, _qdrant_init_lock, _image_vector_ready

    # Fast path: already initialized — skip lock acquisition for the
    # steady-state hot path (every MCP tool call after first start).
    if _qdrant_client is not None:
        return _qdrant_client

    # Lazy-create the init lock on first cold-start. Safe under cooperative
    # multitasking: there is no ``await`` between the None-check and the
    # assignment, so two coroutines cannot both reach the construction.
    # See the rationale on _qdrant_init_lock for why eager construction
    # would break under the trio backend.
    if _qdrant_init_lock is None:
        _qdrant_init_lock = anyio.Lock()

    # Slow path: serialise concurrent first-callers so the idempotent-but-
    # expensive startup migration (``_backfill_doc_id_to_string`` +
    # ``_ensure_payload_indexes``) runs exactly once. Without this lock,
    # parallel cold-start callers would all enter the init block, run the
    # migration N times, and emit duplicate "skip-because-exists" warnings
    # from the index helper — annoying log noise but not data corruption.
    async with _qdrant_init_lock:
        # Double-checked: another waiter may have initialized while we
        # blocked on the lock.
        if _qdrant_client is None:
            settings = get_settings()

            # Build the client into a local ``provisional`` and only publish
            # it to the global ``_qdrant_client`` after the migration awaits
            # below have all completed. The fast-path check at the top of
            # this function reads ``_qdrant_client`` without the lock, so
            # publishing the constructed-but-unmigrated client would let a
            # concurrent caller short-circuit the lock and fire a filtered
            # search before ``_ensure_payload_indexes`` runs — that search
            # would 400 with "Index required but not found".
            provisional: AsyncQdrantClient

            # Detect mode and initialize client accordingly
            if settings.qdrant_url:
                # Network mode
                logger.info(
                    "Using Qdrant network mode: %s", sanitize_url(settings.qdrant_url)
                )
                provisional = AsyncQdrantClient(
                    url=settings.qdrant_url,
                    api_key=settings.qdrant_api_key,
                    timeout=30,
                )
            elif settings.qdrant_location:
                # Local mode (either :memory: or persistent path)
                if settings.qdrant_location == ":memory:":
                    logger.info("Using Qdrant in-memory mode: :memory:")
                    provisional = AsyncQdrantClient(":memory:")
                else:
                    # Persistent local mode - use path parameter
                    logger.info(
                        "Using Qdrant persistent mode: %s", settings.qdrant_location
                    )
                    provisional = AsyncQdrantClient(path=settings.qdrant_location)
            else:
                # Should not happen due to __post_init__ validation, but handle gracefully
                logger.warning("No Qdrant mode configured, defaulting to :memory:")
                provisional = AsyncQdrantClient(":memory:")

            # Embedded Qdrant (``:memory:`` / ``path=``) runs every operation
            # synchronously on the calling thread, so without this each call —
            # including the O(N) startup backfill scroll below and every later
            # scan/search query — would block the event loop and stall health
            # checks on a CPU-constrained host (issue #926). Offload local-mode
            # work to a worker thread. Network mode (mirrors the ``if
            # settings.qdrant_url`` branch above) already does non-blocking I/O
            # and is left untouched.
            #
            # Wrap here, before the ``_backfill_doc_id_to_string`` /
            # ``_ensure_payload_indexes`` migrations below, so that the O(N)
            # startup scroll runs off the event loop too — not just steady-state
            # scan/search queries.
            if not settings.qdrant_url:
                provisional = cast(
                    AsyncQdrantClient, _ThreadOffloadingQdrantClient(provisional)
                )

            # Get collection name (auto-generated from deployment ID + model)
            collection_name = settings.get_collection_name()

            # The collection always carries a real dense slot sized from the
            # embedding model; keyword-only documents share this collection and
            # simply omit the dense vector per-point. When no real provider is
            # configured the embedding provider resolves to the local
            # SimpleProvider (deterministic, no network), so this stays correct
            # for airgapped deployments that only ever use the keyword tag.
            provider = get_provider()

            # Detect dimension dynamically (Ollama/Bedrock/gateway providers
            # only learn it from the service).
            if hasattr(provider, "_detect_dimension"):
                await provider._detect_dimension()  # type: ignore[call-non-callable]  # ty: ignore[not-callable]

            expected_dimension = provider.get_dimension()

            # Existence check folded into the get_collection() call; see
            # ``get_collection_or_none`` for why ``collection_exists()`` is
            # not used.
            logger.debug("Fetching collection '%s' details...", collection_name)
            collection_info = await get_collection_or_none(provisional, collection_name)

            if collection_info is not None:
                # Collection exists - validate dimensions
                logger.debug(
                    "Collection '%s' found, validating dimensions...", collection_name
                )
                # Handle both named vectors (dict) and legacy single vector
                vectors = collection_info.config.params.vectors
                if isinstance(vectors, dict):
                    actual_dimension = vectors["dense"].size
                else:
                    # Type narrowing: vectors must be VectorParams if not dict
                    assert isinstance(vectors, VectorParams)
                    actual_dimension = vectors.size

                # Validate dimension matches
                if actual_dimension != expected_dimension:
                    raise ValueError(
                        f"Dimension mismatch for collection '{collection_name}':\n"
                        f"  Expected: {expected_dimension} (from embedding model "
                        f"'{settings.get_embedding_model_name()}')\n"
                        f"  Found: {actual_dimension}\n"
                        f"This usually means you changed the embedding model.\n"
                        f"Solutions:\n"
                        f"  1. Delete the old collection: Collection will be recreated with new dimensions\n"
                        f"  2. Set QDRANT_COLLECTION to use a different collection name\n"
                        f"  3. Revert to the original embedding model"
                    )

                logger.info(
                    "Using existing Qdrant collection: %s (dimension=%s, model=%s)",
                    collection_name,
                    actual_dimension,
                    settings.get_embedding_model_name(),
                )

                # Existing collections may pre-date the doc_id normalization /
                # payload-index work. Backfill here, before
                # ``QdrantVectorStore.ensure_ready`` repairs the payload indexes
                # (called at every start), so the indexes are built over the
                # string values written here.
                await _backfill_doc_id_to_string(
                    provisional, collection_name, expected_dimension
                )

            else:
                # Collection doesn't exist - create it
                embedding_model = settings.get_embedding_model_name()
                logger.info(
                    "Collection '%s' not found, creating with dimension=%s, model=%s...",
                    collection_name,
                    expected_dimension,
                    embedding_model,
                )
                await provisional.create_collection(
                    collection_name=collection_name,
                    vectors_config={
                        "dense": VectorParams(
                            size=expected_dimension,
                            distance=Distance.COSINE,
                        ),
                    },
                    sparse_vectors_config={
                        "sparse": models.SparseVectorParams(
                            index=models.SparseIndexParams(
                                on_disk=False,
                            )
                        ),
                    },
                )
                logger.info(
                    "Created Qdrant collection: %s\\n  Dense vector dimension: %s\\n  Dense embedding model: %s\\n  Sparse vectors: BM25 (for hybrid search)\\n  Distance: COSINE\\nBackground sync will index all documents with dense + sparse vectors.",
                    collection_name,
                    expected_dimension,
                    embedding_model,
                )
                # Payload indexes: created by ``QdrantVectorStore.ensure_ready``.

            # ADR-042 step 3: decided before publishing, so no caller can see
            # the client with the flag still unset. A new collection takes the
            # same in-place add as an existing one (one code path).
            # ponytail: on a Qdrant < 1.18 server a NEW collection therefore
            # gets no image vector either; create it in create_collection if
            # old servers matter.
            existing_vectors = (
                collection_info.config.params.vectors
                if collection_info is not None
                and isinstance(collection_info.config.params.vectors, dict)
                else {}
            )
            _image_vector_ready = await _ensure_image_vector(
                provisional, collection_name, existing_vectors
            )

            # Publish only after the migration awaits completed. From this
            # point on, fast-path callers may short-circuit the lock and
            # use the client. The payload indexes are not created here:
            # ``QdrantVectorStore.ensure_ready`` creates the missing ones
            # afterwards, at every start, so a caller outside the app startup
            # must call it before relying on them.
            _qdrant_client = provisional

    # Lock released. ``_qdrant_client`` is guaranteed non-None here:
    # either the fast path returned earlier, the lock-protected branch
    # set it, or a sibling waiter set it before we got the lock.
    assert _qdrant_client is not None
    return _qdrant_client
