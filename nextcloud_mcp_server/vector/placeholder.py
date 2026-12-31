"""Placeholder point management for Qdrant state tracking.

Placeholders are zero-vector points stored in Qdrant to track document processing
state. They prevent duplicate work by marking documents as "in-flight" during the
gap between scanner queuing and processor completion.

Architecture:
- Scanner writes placeholders when queuing documents for processing
- Processor deletes placeholders and writes real vectors after processing
- All user-facing queries filter out placeholders (is_placeholder: False)

Placeholders contain:
- Zero vectors (dimension from the embedding provider)
- is_placeholder: True flag (for filtering)
- status: "pending", "processing", "completed", "failed"
- modified_at, etag from source document
- queued_at timestamp
"""

import logging
import time
import uuid
from collections.abc import Sequence
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any

import anyio

from nextcloud_mcp_server.observability.metrics import (
    vector_placeholder_writes_total,
)
from nextcloud_mcp_server.providers import get_provider
from nextcloud_mcp_server.vector import payload_keys
from nextcloud_mcp_server.vector.store import (
    ChunkId,
    ChunkRecord,
    Eq,
    Filter,
    PayloadUpdate,
    SparseVector,
    VectorStore,
    all_of,
)
from nextcloud_mcp_server.vector.store.factory import get_vector_store
from nextcloud_mcp_server.vector.store.spans import delete_purpose

if TYPE_CHECKING:
    from nextcloud_mcp_server.vector.scan_snapshot import IndexSnapshot

logger = logging.getLogger(__name__)

# Stamped on every placeholder this Pod-process writes. A fresh UUID per
# process means a restarted Pod sees its predecessor's placeholders as
# "not mine" and deletes them in ``sweep_orphan_placeholders`` at startup,
# instead of waiting out the ``5 × VECTOR_SYNC_SCAN_INTERVAL`` staleness
# gate (~5h with the deployed 1h scan interval). Card #101.
_INSTANCE_ID = str(uuid.uuid4())


def _placeholder_selection(doc_id: str, doc_type: str, user_id: str) -> Filter:
    """This user's placeholder points of one document."""
    return all_of(
        Eq("user_id", user_id),
        Eq("doc_id", doc_id),
        Eq("doc_type", doc_type),
        Eq("is_placeholder", True),
    )


def _generate_placeholder_id(doc_type: str, doc_id: str) -> str:
    """Generate deterministic UUID for placeholder point.

    Args:
        doc_type: Document type (note, file, etc.)
        doc_id: Document ID

    Returns:
        UUID string for point ID
    """
    point_name = f"{doc_type}:{doc_id}:placeholder"
    return str(uuid.uuid5(uuid.NAMESPACE_DNS, point_name))


@dataclass(frozen=True)
class Placeholder:
    """One document's placeholder, as ``write_placeholder_points`` writes it."""

    doc_id: str
    doc_type: str
    user_id: str
    modified_at: int
    etag: str = ""
    file_path: str | None = None
    image_pending: bool = False


def _placeholder_record(p: Placeholder, dimension: int, queued_at: int) -> ChunkRecord:
    payload: dict[str, Any] = {
        "user_id": p.user_id,
        "doc_id": p.doc_id,
        "doc_type": p.doc_type,
        "is_placeholder": True,
        "status": "pending",
        "modified_at": p.modified_at,
        "etag": p.etag,
        "queued_at": queued_at,
        # Pod-process identity. ``sweep_orphan_placeholders`` uses
        # the (placeholder.instance_id != _INSTANCE_ID) predicate to
        # detect orphans from a crashed predecessor Pod.
        "instance_id": _INSTANCE_ID,
    }
    # Add file_path for files
    if p.doc_type == "file" and p.file_path:
        payload["file_path"] = p.file_path
    if p.image_pending:
        # A queued image that will get an image point (sync-status count).
        payload[payload_keys.IMAGE_PENDING] = True
    # Placeholder point: a zero dense vector and an empty sparse vector.
    return ChunkRecord(
        id=_generate_placeholder_id(p.doc_type, p.doc_id),
        payload=payload,
        dense=(0.0,) * dimension,
        sparse=SparseVector((), ()),
    )


async def write_placeholder_points(placeholders: Sequence[Placeholder]) -> None:
    """Write the placeholders of many documents with one ``upsert_chunks``.

    On a store whose commits take seconds (Lance on object storage), one
    call per document is far too slow. A new placeholder id is inserted and
    an existing one replaced, as with one call per document. Entries with the
    same placeholder id are sent once, as the last of them.

    Raises:
        Exception: If the store write fails; then none of them is written
            on a store that commits a call at once.
    """
    if not placeholders:
        return
    try:
        store = await get_vector_store()
        # Size the dense zero-vector to match the collection's dense slot, which
        # is always sized from the embedding provider (the collection carries a
        # real dense slot even for keyword-only docs, which just omit the vector).
        dimension = get_provider().get_dimension()
        queued_at = int(time.time())
        # One row per placeholder id: the id leaves out the user, so the same
        # document can appear twice in a group. The last entry wins.
        records = {
            r.id: r
            for r in (
                _placeholder_record(p, dimension, queued_at) for p in placeholders
            )
        }
        try:
            await store.upsert_chunks(list(records.values()))
        finally:
            vector_placeholder_writes_total.labels(
                store=getattr(store, "name", type(store).__name__)
            ).inc()
        logger.debug("Wrote %d placeholders", len(records))
    except Exception as e:
        logger.error("Failed to write %d placeholders: %s", len(placeholders), e)
        raise


async def write_placeholder_point(
    doc_id: str,
    doc_type: str,
    user_id: str,
    modified_at: int,
    etag: str = "",
    file_path: str | None = None,
    image_pending: bool = False,
) -> None:
    """Write a placeholder point to Qdrant to mark document as queued.

    This should be called by the scanner BEFORE queuing a document for processing.
    The placeholder prevents duplicate work if the scanner runs again before
    processing completes.

    Args:
        doc_id: Document ID (always str — see DocumentTask)
        doc_type: Document type (note, file, etc.)
        user_id: User ID who owns the document
        modified_at: Document modification timestamp
        etag: Document ETag (if available)
        file_path: File path (for files only)

    Raises:
        Exception: If Qdrant write fails
    """
    try:
        store = await get_vector_store()

        # Size the dense zero-vector to match the collection's dense slot, which
        # is always sized from the embedding provider (the collection carries a
        # real dense slot even for keyword-only docs, which just omit the vector).
        dimension = get_provider().get_dimension()

        point = _placeholder_record(
            Placeholder(
                doc_id=doc_id,
                doc_type=doc_type,
                user_id=user_id,
                modified_at=modified_at,
                etag=etag,
                file_path=file_path,
                image_pending=image_pending,
            ),
            dimension,
            int(time.time()),
        )
        await store.upsert_chunks([point])

        logger.debug(
            "Wrote placeholder for %s_%s (modified_at=%s)",
            doc_type,
            doc_id,
            modified_at,
        )

    except Exception as e:
        logger.error(
            "Failed to write placeholder for %s_%s: %s",
            doc_type,
            doc_id,
            e,
        )
        raise


async def query_document_metadata(
    doc_id: str,
    doc_type: str,
    user_id: str,
    snapshot: "IndexSnapshot | None" = None,
) -> dict | None:
    """Query Qdrant for this user's existing entry for a document.

    Returns:
    - the real indexed document's payload (``is_placeholder: False``), or
    - the placeholder's payload (``is_placeholder: True``) when it represents
      NEWER content than what is indexed (or nothing is indexed yet), or
    - ``None`` when the document is not in Qdrant at all.

    Placeholder and chunk points have different deterministic ids
    (``…:placeholder`` vs ``…:chunk:<i>``), so they COEXIST — while a document is
    being re-indexed, and afterwards if a scan wrote a placeholder that no
    subsequent index cleared. This used to be one unfiltered
    ``scroll(..., limit=1)``, which has no ordering: which of the two came back
    was decided by point-id order, i.e. a per-document coin flip.

    That was load-bearing. The scanner checks ``is_placeholder`` BEFORE it
    compares ``index_mode``/``modified_at`` (``vector/scanner.py``), so a
    fully-indexed, unchanged document whose leftover placeholder happened to sort
    first was read as "still queued", went stale after
    ``vector_sync_scan_interval * 5``, and was re-queued — every cycle, forever.
    For OCR-tier documents that is a full re-OCR on the burst GPU each time.

    Resolved explicitly instead of by luck, and NOT simply "prefer the real
    point": while a genuinely newer version is in flight, the placeholder is the
    authoritative state, and returning the stale indexed point instead would make
    the scanner re-queue an already-queued document on every pass. So the
    placeholder wins only when it is strictly newer; at equal or older
    ``modified_at`` it is stale bookkeeping and the index answers. Leftovers are
    cleared by the next successful index or dedup claim, so nothing is written
    from this read path.

    Args:
        doc_id: Document ID
        doc_type: Document type
        user_id: User ID
        snapshot: The scanner's one-pass read (local mode, GH #1941); when
            given, both lookups answer from it instead of scrolling.

    Returns:
        Payload dict if found, None otherwise
    """
    try:
        store = await get_vector_store()

        async def _first(is_placeholder: bool) -> dict | None:
            if snapshot is not None and snapshot.answers(doc_type):
                found = snapshot.by_user.get((user_id, doc_id, is_placeholder))
                return dict(found) if found is not None else None
            page = await store.list_chunks(
                all_of(
                    Eq("user_id", user_id),
                    Eq("doc_id", doc_id),
                    Eq("doc_type", doc_type),
                    Eq("is_placeholder", is_placeholder),
                ),
                limit=1,
            )
            if not page.chunks:
                return None
            return dict(page.chunks[0].payload)

        # Concurrent, not sequential: the two lookups are independent, and this
        # runs once per document per scan across every doc type — serializing
        # them would double this check's wall-clock latency on a hot path for no
        # reason. anyio task group per CLAUDE.md (never asyncio.gather). A
        # failure in either child surfaces as an ExceptionGroup, which is an
        # Exception, so the fail-open handler below still catches it.
        found: dict[bool, dict | None] = {}

        async def _load(is_placeholder: bool) -> None:
            found[is_placeholder] = await _first(is_placeholder)

        async with anyio.create_task_group() as tg:
            tg.start_soon(_load, False)
            tg.start_soon(_load, True)

        real = found[False]
        placeholder = found[True]

        if placeholder is None:
            return real
        if real is None:
            return placeholder
        # Both exist: the placeholder only speaks for content newer than what is
        # indexed. Equal modified_at means the index already covers the queued
        # version -- the leftover-placeholder case that drove the re-queue loop.
        if placeholder.get("modified_at", 0) > real.get("modified_at", 0):
            return placeholder
        return real

    except Exception as e:
        logger.warning(
            "Error querying document metadata for %s_%s: %s", doc_type, doc_id, e
        )
        return None


async def delete_placeholder_point(
    doc_id: str,
    doc_type: str,
    user_id: str,
) -> None:
    """Delete a placeholder point from Qdrant.

    This should be called by the processor BEFORE writing real vectors.
    We delete the placeholder to avoid duplicates, then write the real chunks.

    Args:
        doc_id: Document ID
        doc_type: Document type
        user_id: User ID

    Raises:
        Exception: If Qdrant delete fails
    """
    try:
        store = await get_vector_store()

        # Delete by filter (in case there are multiple chunks from old indexing)
        with delete_purpose("placeholder"):
            await store.delete_where(_placeholder_selection(doc_id, doc_type, user_id))

        logger.debug("Deleted placeholder for %s_%s", doc_type, doc_id)

    except Exception as e:
        logger.error(
            "Failed to delete placeholder for %s_%s: %s",
            doc_type,
            doc_id,
            e,
        )
        raise


async def update_placeholder_status(
    doc_id: str,
    doc_type: str,
    user_id: str,
    status: str,
) -> None:
    """Update the status field of a placeholder point.

    Status values:
    - "pending": Queued for processing
    - "processing": Currently being processed
    - "completed": Processing completed successfully
    - "failed": Processing failed

    Args:
        doc_id: Document ID
        doc_type: Document type
        user_id: User ID
        status: New status value

    Raises:
        Exception: If Qdrant update fails
    """
    try:
        store = await get_vector_store()

        payload: dict[str, Any] = {"status": status}
        if status in ("failed", "completed"):
            # No longer queued: out of image_pending, which counts image work
            # still to be paid for. A re-queue's placeholder write re-stamps it.
            payload[payload_keys.IMAGE_PENDING] = False
        # One document per processor task, so one call per task.
        await store.update_payloads(
            [
                PayloadUpdate(
                    payload,
                    filter=_placeholder_selection(doc_id, doc_type, user_id),
                )
            ]
        )

        logger.debug(
            "Updated placeholder status for %s_%s to '%s'",
            doc_type,
            doc_id,
            status,
        )

    except Exception as e:
        logger.warning(
            "Failed to update placeholder status for %s_%s: %s", doc_type, doc_id, e
        )
        # Don't raise - status updates are non-critical


# Batch size for the orphan-sweep scroll + delete loop. Big enough to
# keep round-trip count down, small enough that a single delete payload
# isn't unreasonable. Matches the order of magnitude of a per-tenant
# placeholder count (108 in the originating incident).
_ORPHAN_SWEEP_BATCH_SIZE = 100


async def sweep_orphan_placeholders(
    store: VectorStore,
    *,
    batch_size: int = _ORPHAN_SWEEP_BATCH_SIZE,
) -> tuple[int, int]:
    """Delete placeholder points written by a previous Pod-process.

    Scrolls all ``is_placeholder=true`` points in the collection,
    paginated. For each batch, partitions points by whether their
    ``instance_id`` payload field matches the current Pod's
    ``_INSTANCE_ID``. Orphans (different ``instance_id`` OR field
    absent — back-compat for placeholders written by pre-fix Pod
    versions) are deleted by point ID; own-Pod placeholders are
    left alone for the scanner's staleness gate to handle normally.

    Called once at Pod startup from ``app.starlette_lifespan`` —
    NOT periodically. The own-Pod path relies on the existing
    ``5 × VECTOR_SYNC_SCAN_INTERVAL`` gate; this helper only
    addresses the cross-Pod-restart gap. Card #101.

    Args:
        store: The configured vector store (``get_vector_store()``).
        batch_size: Scroll page size. Default 100 — small enough that
            a single delete payload is reasonable, large enough that
            round-trip count stays bounded for typical placeholder
            counts (~hundreds per tenant).

    Returns:
        ``(swept, kept)`` — number of placeholders deleted as orphans,
        and number left in place as belonging to the current Pod.
    """
    placeholders = Eq("is_placeholder", True)
    swept = 0
    kept = 0
    cursor: ChunkId | None = None

    while True:
        page = await store.list_chunks(placeholders, cursor, batch_size)
        cursor = page.next_cursor
        if not page.chunks:
            break

        orphan_ids: list[ChunkId] = []
        for point in page.chunks:
            payload = point.payload or {}
            # Dead-letter markers (vector/dead_letter.py) reuse is_placeholder=True
            # for the search exclusion but are DURABLE failure records, not
            # in-flight placeholders -- they carry no/foreign instance_id and must
            # survive a Pod restart, so never sweep them as orphans. Keyed on the
            # field's PRESENCE, not its value: a soft marker still counting index
            # failures towards VECTOR_SYNC_MAX_INDEX_FAILURES carries
            # dead_letter=False, and sweeping it would reset the count on every
            # Pod restart and restore the GH #1345 infinite retry loop.
            if payload.get("dead_letter") is not None:
                # Tenant-wide and always kept (not Pod-scoped); counted under
                # ``kept`` only because the sweep's tally has no separate bucket.
                kept += 1
                continue
            point_instance = payload.get("instance_id")
            if point_instance == _INSTANCE_ID:
                kept += 1
            else:
                orphan_ids.append(point.id)

        if orphan_ids:
            await store.delete_chunks(orphan_ids)
            swept += len(orphan_ids)

        # ``next_cursor is None`` marks the last page.
        if cursor is None:
            break

    return swept, kept
