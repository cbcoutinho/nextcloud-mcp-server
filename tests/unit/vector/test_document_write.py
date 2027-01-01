"""The store calls of one document write (Deck card #2825, ADR-047 §8).

Recording fake stores, all data invented.
"""

import logging
from dataclasses import dataclass, field
from types import SimpleNamespace
from typing import Any

import pytest
from prometheus_client import REGISTRY

from nextcloud_mcp_server.vector import placeholder as placeholder_mod
from nextcloud_mcp_server.vector import processor
from nextcloud_mcp_server.vector.placeholder import Placeholder
from nextcloud_mcp_server.vector.store import ChunkRecord, Or
from nextcloud_mcp_server.vector.store.types import DocumentWriteResult

pytestmark = pytest.mark.unit

TASK = SimpleNamespace(doc_id="41", doc_type="file", user_id="alice")


@dataclass
class Recorder:
    """A store that records its calls; ``capabilities`` only when given."""

    calls: list[tuple[str, Any]] = field(default_factory=list)
    fail: set[str] = field(default_factory=set)

    async def upsert_chunks(self, chunks):
        self.calls.append(("upsert_chunks", len(chunks)))
        if "upsert_chunks" in self.fail:
            raise OSError("upsert refused")

    async def delete_where(self, filter):
        self.calls.append(("delete_where", filter))
        if "delete_where" in self.fail:
            raise OSError("delete refused")

    async def delete_chunks(self, ids):
        self.calls.append(("delete_chunks", list(ids)))

    async def write_document(self, upserts, cleanup, *, attributes=None):
        # Only a store stating combined_cleanup_delete is asked for it.
        self.calls.append(("write_document", ([len(u) for u in upserts], cleanup)))
        if "upsert_chunks" in self.fail:
            raise OSError("upsert refused")
        if cleanup is None:
            return DocumentWriteResult(delete="none")
        if "delete_where" in self.fail:
            return DocumentWriteResult(delete="failed", error=OSError("delete refused"))
        return DocumentWriteResult(delete="done")


def _combined(rows: int = 2) -> Recorder:
    store = Recorder()
    store.capabilities = SimpleNamespace(  # type: ignore[attr-defined]
        upsert_batch_rows=rows, combined_cleanup_delete=True
    )
    return store


def _points(n: int) -> list[ChunkRecord]:
    return [
        ChunkRecord(id=i, payload={"doc_id": "41", "chunk_index": i}) for i in range(n)
    ]


async def _write(store, n: int = 5) -> None:
    await processor.write_document_points(
        store,
        TASK,
        _points(n),
        kept_chunks=n,
        content_type="image/png",
        image_written=False,
    )


@pytest.fixture(autouse=True)
def image_vectors_on(monkeypatch):
    monkeypatch.setattr(processor, "image_vector_ready", lambda: True)


def _deletes() -> float:
    labels = {"operation": "delete", "status": "error"}
    return REGISTRY.get_sample_value("mcp_qdrant_operations_total", labels) or 0.0


async def test_a_store_without_the_flag_keeps_todays_four_calls(monkeypatch):
    store = Recorder()

    async def same_store():
        return store

    monkeypatch.setattr(placeholder_mod, "get_vector_store", same_store)
    await _write(store, n=250)  # the default batch is 100 rows
    names = [name for name, _ in store.calls]
    assert names == [
        "delete_where",
        "upsert_chunks",
        "upsert_chunks",
        "upsert_chunks",
        "delete_chunks",
        "delete_where",
    ]
    assert [n for name, n in store.calls if name == "upsert_chunks"] == [100, 100, 50]
    assert "write_document" not in names


async def test_a_store_with_the_flag_writes_the_document_in_one_call():
    store = _combined(rows=2)
    await _write(store, n=5)
    [(name, (slices, selection))] = store.calls
    assert name == "write_document"
    assert slices == [2, 2, 1]
    assert isinstance(selection, Or)
    assert len(selection.children) == 3  # placeholder, image point, prune


async def test_a_failed_upsert_raises_and_deletes_nothing():
    store = _combined()
    store.fail.add("upsert_chunks")
    with pytest.raises(OSError, match="upsert refused"):
        await _write(store)
    assert [name for name, _ in store.calls] == ["write_document"]


async def test_a_failed_cleanup_is_logged_counted_and_not_raised(caplog):
    store = _combined(rows=10)
    store.fail.add("delete_where")
    before = _deletes()
    with caplog.at_level(logging.WARNING, logger=processor.logger.name):
        await _write(store)
    assert _deletes() == before + 1
    warnings = [r for r in caplog.records if r.levelno == logging.WARNING]
    assert len(warnings) == 1
    assert "superseded by the write of file_41" in caplog.text
    assert [name for name, _ in store.calls] == ["write_document"]


async def test_placeholder_writes_are_counted_once_per_call(monkeypatch):
    store = Recorder()
    store.name = "fake"  # type: ignore[attr-defined]

    async def same_store():
        return store

    monkeypatch.setattr(placeholder_mod, "get_vector_store", same_store)
    monkeypatch.setattr(
        placeholder_mod,
        "get_provider",
        lambda: SimpleNamespace(get_dimension=lambda: 4),
    )

    def count() -> float:
        return (
            REGISTRY.get_sample_value(
                "mcp_vector_placeholder_writes_total", {"store": "fake"}
            )
            or 0.0
        )

    before = count()
    items = [
        Placeholder(doc_id=str(i), doc_type="note", user_id="alice", modified_at=1)
        for i in range(3)
    ]
    await placeholder_mod.write_placeholder_points(items)
    await placeholder_mod.write_placeholder_points([])  # never reaches the store
    assert count() == before + 1
    assert [name for name, _ in store.calls] == ["upsert_chunks"]
