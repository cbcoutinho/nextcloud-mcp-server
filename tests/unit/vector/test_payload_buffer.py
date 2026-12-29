"""The scanner's payload buffer (Deck card #2697, ADR-047).

Runs against the Qdrant store in local in-memory mode, wrapped in a proxy
that records the reads and writes the buffer makes. All data is invented.
"""

from __future__ import annotations

import logging
import time
from collections.abc import AsyncIterator
from typing import Any

import anyio
import pytest

from nextcloud_mcp_server.vector import payload_buffer as pb
from nextcloud_mcp_server.vector.payload_buffer import REREAD_FIELDS, PayloadBuffer
from nextcloud_mcp_server.vector.store import (
    ChunkRecord,
    Eq,
    PayloadUpdate,
    SparseVector,
    all_of,
)

pytestmark = [
    pytest.mark.unit,
    pytest.mark.filterwarnings("ignore:Payload indexes have no effect:UserWarning"),
]

DIM = 4


class RecordingStore:
    """Delegates to a real store; records list_chunks and update_payloads."""

    def __init__(self, inner):
        self.inner = inner
        self.reads: list[dict[str, Any]] = []
        self.writes: list[list[PayloadUpdate]] = []
        self.fail_writes = False
        self.hang_writes = False

    async def list_chunks(self, filter=None, cursor=None, limit=100, **kwargs):
        page = await self.inner.list_chunks(filter, cursor, limit, **kwargs)
        self.reads.append({"limit": limit, "returned": len(page.chunks), **kwargs})
        return page

    async def update_payloads(self, updates):
        self.writes.append(list(updates))
        if self.hang_writes:
            await anyio.sleep(60)
        if self.fail_writes:
            raise RuntimeError("store down")
        await self.inner.update_payloads(updates)


@pytest.fixture
async def store() -> AsyncIterator[RecordingStore]:
    from qdrant_client import AsyncQdrantClient

    from nextcloud_mcp_server.vector.store.qdrant import QdrantVectorStore

    client = AsyncQdrantClient(location=":memory:")
    s = QdrantVectorStore(client, "buffer", dense_dimension=DIM)
    await s.ensure_ready()
    try:
        yield RecordingStore(s)
    finally:
        await client.close()


_next_id = iter(range(1, 1_000_000))


def _chunk(**payload) -> ChunkRecord:
    return ChunkRecord(
        id=next(_next_id),
        payload=payload,
        dense=(1.0, 0.0, 0.0, 0.0),
        sparse=SparseVector((), ()),
    )


def _doc(
    doc_id: str,
    readers: list[str],
    *,
    doc_type: str = "file",
    chunks: int = 2,
    modified_at: int = 100,
    placeholder: bool = True,
) -> list[ChunkRecord]:
    common = {
        "doc_id": doc_id,
        "doc_type": doc_type,
        "user_id": readers[0],
        "acl_principals": [f"user:{r}" for r in readers],
        "is_placeholder": False,
        "modified_at": modified_at,
        "excerpt": "invented text",
    }
    points = [_chunk(chunk_index=i, **common) for i in range(chunks)]
    if placeholder:
        points.append(_chunk(**{**common, "is_placeholder": True}))
    return points


async def _payloads(store: RecordingStore, doc_id: str) -> list[dict]:
    page = await store.inner.list_chunks(Eq("doc_id", doc_id), limit=1000)
    return [c.payload for c in page.chunks]


def _real(payloads: list[dict]) -> list[dict]:
    return [p for p in payloads if not p["is_placeholder"]]


async def test_two_buffered_readers_of_one_document_are_both_kept(store):
    """AC-3."""
    await store.inner.upsert_chunks(_doc("1", ["alice"]))
    buf = PayloadBuffer(store)
    buf.add_reader("1", "file", "user:bob")
    buf.add_reader("1", "file", "user:carol")

    assert await buf.flush() == 1

    assert len(store.writes) == 1
    for p in _real(await _payloads(store, "1")):
        assert p["acl_principals"] == ["user:alice", "user:bob", "user:carol"]


async def test_flush_rereads_readers_so_concurrent_changes_count(store):
    """AC-16: another task adds dave and releases alice before the flush."""
    await store.inner.upsert_chunks(_doc("1", ["alice", "erin"]))
    buf = PayloadBuffer(store)
    buf.add_reader("1", "file", "user:bob")

    await store.inner.update_payloads(
        [
            PayloadUpdate(
                {"acl_principals": ["user:erin", "user:dave"]},
                filter=all_of(Eq("doc_id", "1"), Eq("is_placeholder", False)),
            )
        ]
    )
    await buf.flush()

    for p in _real(await _payloads(store, "1")):
        # Sorted union, as the per-document writes stored it.
        assert p["acl_principals"] == ["user:bob", "user:dave", "user:erin"]
    # One re-read for the batch (no fallback read: chunk 0 was found).
    assert len(store.reads) == 1


async def test_stale_modified_at_is_not_written_and_gone_documents_get_no_update(
    store,
):
    """AC-27."""
    await store.inner.upsert_chunks(_doc("1", ["alice"], modified_at=500))
    await store.inner.upsert_chunks(_doc("2", ["alice"], modified_at=100))
    buf = PayloadBuffer(store)
    buf.set_modified_at("1", "file", 400)  # older than the store's 500
    buf.set_modified_at("2", "file", 300)  # newer than the store's 100
    buf.add_reader("3", "file", "user:bob")  # no points at all

    assert await buf.flush() == 1

    (updates,) = store.writes
    assert len(updates) == 1
    assert updates[0].changes == {"modified_at": 300}
    assert {p["modified_at"] for p in _real(await _payloads(store, "1"))} == {500}
    assert {p["modified_at"] for p in _real(await _payloads(store, "2"))} == {300}
    assert await _payloads(store, "3") == []


async def test_no_change_means_no_write(store):
    await store.inner.upsert_chunks(_doc("1", ["alice", "bob"]))
    buf = PayloadBuffer(store)
    buf.add_reader("1", "file", "user:bob")

    assert await buf.flush() == 0
    assert store.writes == []


async def test_reread_reads_one_record_per_document(store):
    """AC-28: many-chunk documents plus one image-only file."""
    for doc_id in ("1", "2", "3"):
        await store.inner.upsert_chunks(_doc(doc_id, ["alice"], chunks=50))
    await store.inner.upsert_chunks(
        [
            _chunk(
                doc_id="4",
                doc_type="file",
                user_id="alice",
                acl_principals=["user:alice"],
                is_placeholder=False,
                image_only=True,
            )
        ]
    )
    buf = PayloadBuffer(store)
    for doc_id in ("1", "2", "3", "4"):
        buf.add_reader(doc_id, "file", "user:bob")

    assert await buf.flush() == 4

    assert len(store.reads) == 1
    (read,) = store.reads
    assert read["returned"] == 4
    assert read["with_vectors"] is False
    assert tuple(read["fields"]) == REREAD_FIELDS
    assert set(REREAD_FIELDS) == {
        "doc_id",
        "doc_type",
        "acl_principals",
        "user_id",
        "modified_at",
    }
    for doc_id in ("1", "2", "3", "4"):
        for p in _real(await _payloads(store, doc_id)):
            assert p["acl_principals"] == ["user:alice", "user:bob"]


async def test_flush_makes_every_chunk_agree_on_the_chunk_zero_list(store):
    """AC-29: chunk 0 holds a reader that later chunks lack."""
    points = _doc("1", ["alice"], chunks=3)
    points[0] = ChunkRecord(
        id=points[0].id,
        payload={**points[0].payload, "acl_principals": ["user:alice", "user:x"]},
        dense=points[0].dense,
        sparse=points[0].sparse,
    )
    await store.inner.upsert_chunks(points)
    buf = PayloadBuffer(store)
    buf.add_reader("1", "file", "user:new")

    await buf.flush()

    lists = {tuple(p["acl_principals"]) for p in _real(await _payloads(store, "1"))}
    assert lists == {("user:alice", "user:new", "user:x")}


async def test_legacy_document_uses_the_one_point_fallback(store):
    """AC-30: no chunk_index and no acl_principals; user_id is the reader."""
    await store.inner.upsert_chunks(
        [
            _chunk(doc_id="7", doc_type="note", user_id="alice", is_placeholder=False),
            _chunk(doc_id="7", doc_type="note", user_id="alice", is_placeholder=False),
        ]
    )
    buf = PayloadBuffer(store)
    buf.add_reader("7", "note", "user:bob")

    assert await buf.flush() == 1

    # The batch read found nothing; one extra read limited to one point.
    assert [r["limit"] for r in store.reads] == [pb._REREAD_PAGE_SIZE, 1]
    assert store.reads[1]["fields"] == list(REREAD_FIELDS)
    for p in await _payloads(store, "7"):
        assert p["acl_principals"] == ["user:alice", "user:bob"]


async def test_field_changes_and_readers_go_in_one_call(store):
    await store.inner.upsert_chunks(_doc("1", ["alice"]))
    await store.inner.upsert_chunks(_doc("2", ["alice"]))
    buf = PayloadBuffer(store)
    buf.set_fields("1", "file", {"file_path": "/old.txt"})
    buf.set_fields("1", "file", {"file_path": "/new.txt", "folder_ancestors": [3]})
    buf.add_reader("1", "file", "user:bob")
    buf.set_fields("2", "file", {"file_path": "/other.txt"})

    assert await buf.flush() == 2

    assert len(store.writes) == 1
    for p in _real(await _payloads(store, "1")):
        assert p["file_path"] == "/new.txt"
        assert p["folder_ancestors"] == [3]
        assert p["acl_principals"] == ["user:alice", "user:bob"]
    # Placeholders are not touched, as with the old real-only writes.
    (ph,) = [p for p in await _payloads(store, "1") if p["is_placeholder"]]
    assert "folder_ancestors" not in ph


def test_computed_keys_cannot_be_set_directly():
    buf = PayloadBuffer(object())  # ty: ignore[invalid-argument-type]
    with pytest.raises(ValueError):
        buf.set_fields("1", "file", {"acl_principals": ["user:x"]})


async def test_cap_marks_the_buffer_full(store):
    buf = PayloadBuffer(store, cap=2)
    buf.add_reader("1", "file", "user:a")
    assert not buf.full
    assert await buf.flush_if_full() == 0
    buf.add_reader("2", "file", "user:a")
    assert buf.full


async def test_failed_flush_logs_and_does_not_raise(store, caplog):
    await store.inner.upsert_chunks(_doc("1", ["alice"]))
    store.fail_writes = True
    buf = PayloadBuffer(store)
    buf.add_reader("1", "file", "user:bob")

    with caplog.at_level(logging.WARNING, logger=pb.__name__):
        assert await buf.flush() == 0

    assert "Payload flush of 1 document(s) failed" in caplog.text
    assert len(buf) == 0
    for p in _real(await _payloads(store, "1")):
        assert p["acl_principals"] == ["user:alice"]


async def test_flush_on_cancel_gives_up_at_the_deadline(store, caplog):
    """AC-31 (the buffer's part): a hanging store cannot hold up a cancel."""
    await store.inner.upsert_chunks(_doc("1", ["alice"]))
    await store.inner.upsert_chunks(_doc("2", ["alice"]))
    store.hang_writes = True
    buf = PayloadBuffer(store)
    buf.add_reader("1", "file", "user:bob")
    buf.add_reader("2", "file", "user:bob")

    started = time.monotonic()
    with caplog.at_level(logging.WARNING, logger=pb.__name__):
        with anyio.fail_after(10):
            with anyio.CancelScope() as scope:
                try:
                    scope.cancel()
                    await anyio.sleep(30)
                finally:
                    await buf.flush_on_cancel(deadline=0.2)

    assert scope.cancelled_caught  # the cancellation still propagated
    assert time.monotonic() - started < 5
    assert "dropped 2 update(s)" in caplog.text
    assert len(store.writes) == 1  # the flush did start before the deadline
