"""Vector sync status counts on the store protocol (ADR-047 Part 1b).

The status surfaces (``/api/v1/vector-sync/status`` and the MCP sync-status
tool) count through :meth:`VectorStore.count` with store-neutral filters, so
they work on any backend. The periodic gauge publisher and the billing meter
(:mod:`nextcloud_mcp_server.vector.metrics_publisher`) count through the same
functions; ``exact=False`` lets the gauges take a cheaper estimate. The store
already hides its marker points from ``count``.
"""

from __future__ import annotations

import logging
from dataclasses import dataclass

import anyio

from nextcloud_mcp_server.vector import payload_keys
from nextcloud_mcp_server.vector.store.protocol import VectorStore
from nextcloud_mcp_server.vector.store.types import (
    Eq,
    Filter,
    IsEmpty,
    Not,
    all_of,
    any_of,
)

logger = logging.getLogger(__name__)

# The dead-letter marker key (vector/dead_letter.py), repeated here so this
# module imports no client code; tests/unit/vector/test_status_counts.py pins
# the two equal.
DEAD_LETTER_KEY = "dead_letter"


@dataclass(frozen=True)
class ImageCounts:
    """Image documents by state, for sync status (ADR-042 §5)."""

    pending: int = 0  # queued in-scope image files (placeholders)
    embedded: int = 0  # image points
    image_only: int = 0  # image points of files with no text points
    skipped: int = 0  # permanent skips, with or without text


async def count_indexed(store: VectorStore, *, exact: bool = True) -> tuple[int, int]:
    """``(documents, chunks)``: non-placeholder text chunks, and documents by
    their ``chunk_index == 0`` point."""
    chunks = await store.count(
        all_of(payload_keys.placeholder_filter(), payload_keys.exclude_image_points()),
        exact=exact,
    )
    documents = await store.count(
        all_of(
            payload_keys.placeholder_filter(),
            payload_keys.exclude_image_points(),
            Eq("chunk_index", 0),
        ),
        exact=exact,
    )
    return documents, chunks


async def count_hybrid_chunks(store: VectorStore, *, exact: bool = True) -> int:
    """Non-placeholder text chunks indexed in hybrid mode (dense-bearing)."""
    return await store.count(
        all_of(
            payload_keys.placeholder_filter(),
            payload_keys.exclude_image_points(),
            Eq(payload_keys.INDEX_MODE, payload_keys.INDEX_MODE_HYBRID),
        ),
        exact=exact,
    )


async def estimate_hybrid_vector_bytes(
    store: VectorStore, overhead: float, *, exact: bool = True
) -> tuple[int, int]:
    """``(hybrid_chunks, estimated_vector_bytes)``, as the client-based helper."""
    from nextcloud_mcp_server.observability.metrics import (  # noqa: PLC0415
        estimate_vector_bytes,
    )
    from nextcloud_mcp_server.providers import get_provider  # noqa: PLC0415

    hybrid_chunks = await count_hybrid_chunks(store, exact=exact)
    dim = get_provider().get_dimension()
    return hybrid_chunks, int(estimate_vector_bytes(hybrid_chunks, dim, overhead))


async def count_images(store: VectorStore, *, exact: bool = True) -> ImageCounts:
    """Image documents by state; every figure is one point per document.

    These counts target image points on purpose, so they carry no image
    exclusion.
    """
    image = Eq(payload_keys.VECTOR_KIND, payload_keys.VECTOR_KIND_IMAGE)
    filters: dict[str, Filter] = {
        "pending": all_of(
            Eq("is_placeholder", True), Eq(payload_keys.IMAGE_PENDING, True)
        ),
        "embedded": all_of(image),
        "image_only": all_of(image, Eq(payload_keys.IMAGE_ONLY, True)),
        # A skip recorded on chunk 0 or on a dead-letter marker, one per document.
        "skipped": all_of(
            Not(IsEmpty(payload_keys.IMAGE_SKIPPED_REASON)),
            any_of(Eq("chunk_index", 0), Eq(DEAD_LETTER_KEY, True)),
        ),
    }
    counts: dict[str, int] = {}

    async def _run(name: str, flt: Filter) -> None:
        counts[name] = await store.count(flt, exact=exact)

    async with anyio.create_task_group() as tg:
        for name, flt in filters.items():
            tg.start_soon(_run, name, flt)
    return ImageCounts(**counts)


async def count_images_or_zero(store: VectorStore) -> ImageCounts:
    """:func:`count_images`, zeros on failure (its own failure domain)."""
    try:
        return await count_images(store)
    except Exception as e:  # noqa: BLE001
        logger.warning("Failed to count image points: %s", e, exc_info=True)
        return ImageCounts()


async def count_dead_lettered(store: VectorStore, *, exact: bool = True) -> int:
    """Documents parked as permanently failed (``dead_letter == true``).

    One marker point per ``(doc_type, doc_id)``, so this counts documents.
    """
    return await store.count(Eq(DEAD_LETTER_KEY, True), exact=exact)
