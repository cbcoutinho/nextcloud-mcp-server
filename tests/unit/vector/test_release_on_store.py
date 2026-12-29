"""``release_document_for_user`` on the store protocol (ADR-047, Deck card #2697).

Runs against the Qdrant store in local in-memory mode, put in place with the
store factory's override. All data is invented.
"""

from collections.abc import AsyncIterator

import pytest

from nextcloud_mcp_server.vector import sharing_state as ss
from nextcloud_mcp_server.vector.store import ChunkRecord, SparseVector, factory

pytestmark = [
    pytest.mark.unit,
    pytest.mark.filterwarnings("ignore:Payload indexes have no effect:UserWarning"),
]

DIM = 4


def _chunk(point_id: int, **payload) -> ChunkRecord:
    return ChunkRecord(
        id=point_id,
        payload=payload,
        dense=(1.0, 0.0, 0.0, 0.0),
        sparse=SparseVector((), ()),
    )


@pytest.fixture
async def store(monkeypatch) -> AsyncIterator:
    from qdrant_client import AsyncQdrantClient

    from nextcloud_mcp_server.vector import document_path_store
    from nextcloud_mcp_server.vector.store.qdrant import QdrantVectorStore

    async def _no_db():
        raise RuntimeError("no database in this test")

    monkeypatch.setattr(document_path_store.DocumentPathStore, "shared", _no_db)
    client = AsyncQdrantClient(location=":memory:")
    s = QdrantVectorStore(client, "release", dense_dimension=DIM)
    await s.ensure_ready()
    monkeypatch.setattr(factory, "_override", s)
    try:
        yield s
    finally:
        await client.close()


def _doc(doc_type: str, readers: list[str], stamp: str, doc_id: str = "9"):
    """Two real chunks and a placeholder of one document, plus another doc."""
    common = {
        "doc_id": doc_id,
        "doc_type": doc_type,
        "user_id": stamp,
        "owner_id": stamp,
        "acl_principals": [f"user:{r}" for r in readers],
        "is_placeholder": False,
    }
    return [
        _chunk(1, chunk_index=0, **common),
        _chunk(2, chunk_index=1, **common),
        _chunk(3, **{**common, "is_placeholder": True}),
        _chunk(
            4,
            doc_id="10",
            doc_type=doc_type,
            user_id=stamp,
            acl_principals=[f"user:{stamp}"],
            is_placeholder=False,
        ),
    ]


async def _points(store) -> dict:
    page = await store.list_chunks(limit=100)
    return {c.id: c.payload for c in page.chunks}


async def test_last_reader_leaving_deletes_every_point(store):
    await store.upsert_chunks(_doc("file", ["ana"], "ana"))
    await ss.release_document_for_user("9", "file", "ana")
    # Real chunks and the placeholder are gone; the other document stays.
    assert sorted(await _points(store)) == [4]


async def test_one_of_several_readers_leaving_keeps_the_others(store):
    await store.upsert_chunks(_doc("file", ["ana", "ben", "cy"], "ana"))
    await ss.release_document_for_user("9", "file", "ben")
    points = await _points(store)
    assert sorted(points) == [1, 2, 3, 4]
    for pid in (1, 2):
        assert points[pid]["acl_principals"] == ["user:ana", "user:cy"]
        # A file keeps its stamp: owner_id pins its path.
        assert points[pid]["user_id"] == "ana"
        assert points[pid]["owner_id"] == "ana"


async def test_release_of_a_file_owner_keeps_the_stamp(store):
    await store.upsert_chunks(_doc("file", ["ana", "ben"], "ana"))
    await ss.release_document_for_user("9", "file", "ana")
    points = await _points(store)
    assert points[1]["acl_principals"] == ["user:ben"]
    assert (points[1]["user_id"], points[1]["owner_id"]) == ("ana", "ana")


@pytest.mark.parametrize("doc_type", ["deck_card", "note"])
async def test_shared_text_stamp_goes_to_a_remaining_reader(store, doc_type):
    await store.upsert_chunks(_doc(doc_type, ["ana", "ben"], "ana"))
    await ss.release_document_for_user("9", doc_type, "ana")
    points = await _points(store)
    for pid in (1, 2):
        assert points[pid]["acl_principals"] == ["user:ben"]
        assert (points[pid]["user_id"], points[pid]["owner_id"]) == ("ben", "ben")


async def test_legacy_points_are_deleted_for_that_user_only(store):
    legacy = {"doc_id": "9", "doc_type": "file", "is_placeholder": False}
    await store.upsert_chunks(
        [
            _chunk(1, user_id="ana", **legacy),
            _chunk(2, user_id="ben", **legacy),
            _chunk(3, user_id="ana", doc_id="9", doc_type="note"),
            _chunk(4, user_id="ana", doc_id="10", doc_type="file"),
        ]
    )
    await ss.release_document_for_user("9", "file", "ana")
    # Only ana's points of file 9 go: by user_id, doc_id and doc_type.
    assert sorted(await _points(store)) == [2, 3, 4]


async def test_legacy_delete_selects_user_doc_and_type(monkeypatch):
    from unittest.mock import AsyncMock

    from nextcloud_mcp_server.vector import document_path_store
    from nextcloud_mcp_server.vector.store import ChunkPage, Eq, all_of

    async def _no_db():
        raise RuntimeError("no database in this test")

    monkeypatch.setattr(document_path_store.DocumentPathStore, "shared", _no_db)
    fake = AsyncMock()
    fake.list_chunks.return_value = ChunkPage([], None)
    monkeypatch.setattr(factory, "_override", fake)
    await ss.release_document_for_user("9", "file", "ana")
    fake.delete_where.assert_awaited_once_with(
        all_of(Eq("user_id", "ana"), Eq("doc_id", "9"), Eq("doc_type", "file"))
    )


async def test_release_twice_removes_nothing_more(store):
    await store.upsert_chunks(_doc("file", ["ana"], "ana"))
    await ss.release_document_for_user("9", "file", "ana")
    after_first = await _points(store)
    await ss.release_document_for_user("9", "file", "ana")
    assert await _points(store) == after_first
    assert sorted(after_first) == [4]
