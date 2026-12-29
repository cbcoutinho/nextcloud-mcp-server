"""The tag-policy eviction on the store protocol (ADR-047, Deck card #2697).

``evict_document_for_all_readers`` deletes every point of one document, real
chunks and placeholders of any reader, and nothing of another document or doc
type. It runs against the Qdrant store in local in-memory mode.
"""

from collections.abc import AsyncIterator

import pytest

from nextcloud_mcp_server.vector.eviction import evict_document_for_all_readers
from nextcloud_mcp_server.vector.store import ChunkRecord, SparseVector, factory

pytestmark = [
    pytest.mark.unit,
    pytest.mark.filterwarnings("ignore:Payload indexes have no effect:UserWarning"),
]

DIM = 4

# Invented data: doc 7 (file) has two chunks for two readers plus a placeholder;
# a note with the same doc_id and another file must survive.
_ROWS = [
    (1, {"doc_id": "7", "doc_type": "file", "acl_principals": ["user:ana"]}),
    (2, {"doc_id": "7", "doc_type": "file", "acl_principals": ["user:ben"]}),
    (3, {"doc_id": "7", "doc_type": "file", "is_placeholder": True}),
    (4, {"doc_id": "7", "doc_type": "note", "acl_principals": ["user:ana"]}),
    (5, {"doc_id": "8", "doc_type": "file", "acl_principals": ["user:ana"]}),
]


@pytest.fixture
async def store(monkeypatch) -> AsyncIterator:
    from qdrant_client import AsyncQdrantClient

    from nextcloud_mcp_server.vector.store.qdrant import QdrantVectorStore

    client = AsyncQdrantClient(location=":memory:")
    s = QdrantVectorStore(client, "eviction", dense_dimension=DIM)
    await s.ensure_ready()
    await s.upsert_chunks(
        [
            ChunkRecord(
                id=i,
                payload=p,
                dense=(1.0, 0.0, 0.0, 0.0),
                sparse=SparseVector((), ()),
            )
            for i, p in _ROWS
        ]
    )
    monkeypatch.setattr(factory, "_override", s)
    try:
        yield s
    finally:
        await client.close()


async def _ids(store) -> list:
    page = await store.list_chunks(limit=100)
    return sorted(c.id for c in page.chunks)


async def test_eviction_deletes_only_that_document(store):
    await evict_document_for_all_readers("7", "file")
    assert await _ids(store) == [4, 5]


async def test_eviction_twice_removes_nothing_more(store):
    await evict_document_for_all_readers("7", "file")
    after_first = await _ids(store)
    await evict_document_for_all_readers("7", "file")
    assert await _ids(store) == after_first == [4, 5]


async def test_eviction_selects_by_doc_id_and_doc_type(monkeypatch):
    from unittest.mock import AsyncMock

    from nextcloud_mcp_server.vector.store import Eq, all_of

    fake = AsyncMock()
    monkeypatch.setattr(factory, "_override", fake)
    await evict_document_for_all_readers("7", "file")
    fake.delete_where.assert_awaited_once_with(
        all_of(Eq("doc_id", "7"), Eq("doc_type", "file"))
    )
