"""Regression guard for the never-converging ingest loop (Deck #1084 / #509).

Chunk point IDs are ``uuid5("<doc_type>:<doc_id>:chunk:<i>")`` — deterministic in
the chunk INDEX but blind to the chunk COUNT. So a document re-indexed into fewer
chunks than last time overwrites ``0..N-1`` and STRANDS every higher-index point,
which keeps the previous run's ``etag`` / ``index_mode`` / ``embedding_identity``.

Both "already indexed?" reads pick a single point via an unordered
``scroll(..., limit=1)``, so either can be handed an orphan and conclude the
document needs re-indexing — forever. In production that re-OCR'd the same 44
PDFs on the burst GPU every scan cycle, indefinitely.

``prune_stale_chunks`` closes it. These tests pin the two things that matter: the
range is anchored at the NEW chunk count, and a zero-point index never nukes a
good one.
"""

from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from nextcloud_mcp_server.vector.processor import prune_stale_chunks
from nextcloud_mcp_server.vector.store.types import And, Eq, Range

pytestmark = pytest.mark.unit


def _client() -> SimpleNamespace:
    """A fake store: only ``delete_where`` is used by the prune."""
    return SimpleNamespace(delete_where=AsyncMock())


def _conditions(selector: And) -> dict:
    """Flatten the store filter's AND children into {payload key: condition}."""
    assert isinstance(selector, And)
    return {c.field: c for c in selector.children}


async def test_prunes_chunks_above_the_new_count():
    """A 3-chunk re-index must delete chunk_index >= 3, and nothing below it."""
    client = _client()

    await prune_stale_chunks(
        client,
        doc_id="1001",
        doc_type="file",
        kept_chunks=3,
    )

    client.delete_where.assert_awaited_once()
    (selector,) = client.delete_where.await_args.args

    by_key = _conditions(selector)
    assert set(by_key) == {"doc_id", "doc_type", "chunk_index"}
    # Scoped to this document only — point IDs are user-agnostic, so a doc_id +
    # doc_type filter is the whole document across every reader.
    assert by_key["doc_id"] == Eq("doc_id", "1001")
    assert by_key["doc_type"] == Eq("doc_type", "file")
    # gte (not gt): chunk 3 is the first orphan when 3 chunks (0,1,2) were kept.
    # Unbounded above.
    assert by_key["chunk_index"] == Range("chunk_index", gte=3)


async def test_zero_chunks_never_deletes():
    """A zero-point 'success' must not wipe a previously good index.

    The point loop zips chunks with sparse_embeddings and zip truncates silently,
    so len(points) can legitimately reach 0 on a broken embedding batch. Pruning
    from 0 would delete every chunk the document has.
    """
    client = _client()

    await prune_stale_chunks(
        client,
        doc_id="1001",
        doc_type="file",
        kept_chunks=0,
    )

    client.delete_where.assert_not_awaited()


async def test_delete_failure_never_fails_the_index():
    """A transient Qdrant blip must not propagate out of a successful index.

    The caller sits inside process_document's retry loop, so raising here would
    re-download/re-parse/re-embed on every attempt and, once they're exhausted,
    dead-letter a file that is sitting correctly in the index — the very
    "re-processing forever" class this function exists to close. Orphans are
    harmless until a read happens to pick one, and the next prune clears them.
    """
    client = SimpleNamespace(
        delete_where=AsyncMock(side_effect=RuntimeError("store down"))
    )

    await prune_stale_chunks(
        client,
        doc_id="1001",
        doc_type="file",
        kept_chunks=3,
    )

    client.delete_where.assert_awaited_once()


async def test_single_chunk_document_still_prunes():
    """The common OCR shape: a doc that used to chunk long and now yields one."""
    client = _client()

    await prune_stale_chunks(
        client,
        doc_id="1002",
        doc_type="file",
        kept_chunks=1,
    )

    by_key = _conditions(client.delete_where.await_args.args[0])
    assert by_key["chunk_index"] == Range("chunk_index", gte=1)
