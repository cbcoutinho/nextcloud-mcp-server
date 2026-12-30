"""Writes inside ``document_in_flight()`` on a store without the Lance
writer keep today's calls and order (ADR-047 §8). Data is invented."""

from __future__ import annotations

from types import SimpleNamespace

import pytest

from nextcloud_mcp_server.vector import processor, write_pacing
from nextcloud_mcp_server.vector.store import ChunkRecord, SparseVector

pytestmark = pytest.mark.unit


class RecordingStore:
    """A Qdrant-like store: no capabilities, no writer, records each call."""

    def __init__(self) -> None:
        self.calls: list[tuple[str, object]] = []

    async def upsert_chunks(self, chunks):
        self.calls.append(("upsert_chunks", [c.id for c in chunks]))

    async def delete_where(self, flt):
        self.calls.append(("delete_where", repr(flt)))

    async def delete_chunks(self, ids):
        self.calls.append(("delete_chunks", list(ids)))


async def _write(store: RecordingStore, monkeypatch) -> list[tuple[str, object]]:
    async def placeholder(**kwargs):
        store.calls.append(("delete_placeholder_point", kwargs["doc_id"]))

    monkeypatch.setattr(processor, "delete_placeholder_point", placeholder)
    task = SimpleNamespace(
        doc_id="Meeting notes 017.md", doc_type="file", user_id="alice"
    )
    points = [
        ChunkRecord(
            id=i,
            payload={"doc_id": task.doc_id, "chunk_index": i},
            dense=(1.0, 0.0),
            sparse=SparseVector((i,), (1.0,)),
        )
        for i in range(3)
    ]
    await processor.write_document_points(
        store,
        task,
        points,
        kept_chunks=3,
        content_type="text/markdown",
        image_written=False,
    )
    return store.calls


async def test_a_qdrant_like_store_keeps_its_calls_inside_a_document_job(
    monkeypatch,
):
    outside = await _write(RecordingStore(), monkeypatch)
    with write_pacing.document_in_flight():
        inside = await _write(RecordingStore(), monkeypatch)
    assert inside == outside
    assert [name for name, _ in inside][:2] == [
        "delete_placeholder_point",
        "upsert_chunks",
    ]
