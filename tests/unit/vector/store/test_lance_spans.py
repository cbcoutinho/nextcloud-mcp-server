"""Vector store spans of the Lance writer (Deck card #2891).

Each queued write gets ``vector_store.lance.queue_wait`` and
``vector_store.lance.commit_wait`` in its document's trace; the commit-wait
span links to one ``vector_store.lance.batch`` root span per batch, whose
children are the ``vector_store.lance.commit`` spans. All data is invented.
"""

from __future__ import annotations

import threading

import anyio
import pytest
from opentelemetry.sdk.trace import TracerProvider
from opentelemetry.sdk.trace.export import SimpleSpanProcessor
from opentelemetry.sdk.trace.export.in_memory_span_exporter import InMemorySpanExporter
from opentelemetry.trace import StatusCode
from prometheus_client import REGISTRY

from nextcloud_mcp_server.observability import tracing
from nextcloud_mcp_server.observability.tracing import trace_operation
from nextcloud_mcp_server.vector import processor, write_pacing
from nextcloud_mcp_server.vector.store import (
    ChunkRecord,
    Eq,
    PayloadUpdate,
    SparseVector,
)
from nextcloud_mcp_server.vector.store.lance import Bm25Params, LanceVectorStore
from tests.unit._leak_patterns import assert_no_leak

pytestmark = pytest.mark.unit

DIM = 4
INVENTED_NAME = "Invented minutes - 2031.pdf"
INVENTED_USER = "invented-user-9"


def _chunk(i: int, doc: str) -> ChunkRecord:
    return ChunkRecord(
        id=i,
        payload={
            "doc_id": doc,
            "doc_type": "file",
            "user_id": INVENTED_USER,
            "title": INVENTED_NAME,
            "excerpt": f"invented text {i}",
        },
        dense=(1.0, float(i), 0.0, 0.0),
        sparse=SparseVector((i,), (1.0,)),
    )


@pytest.fixture
def exporter(monkeypatch) -> InMemorySpanExporter:
    exporter = InMemorySpanExporter()
    provider = TracerProvider()
    provider.add_span_processor(SimpleSpanProcessor(exporter))
    monkeypatch.setattr(tracing, "_tracer", provider.get_tracer(__name__))
    return exporter


@pytest.fixture
async def store(tmp_path):
    s = LanceVectorStore(
        str(tmp_path),
        "chunks",
        dense_dimension=DIM,
        image_dimension=DIM,
        bm25_params=Bm25Params(k=1.2, b=0.75, avg_len=256.0),
    )
    await s.ensure_ready()
    return s


def _named(exporter, name):
    return [s for s in exporter.get_finished_spans() if s.name == name]


def _assert_spans_clean(exporter) -> None:
    for span in exporter.get_finished_spans():
        texts = [span.name, str(span.status.description or "")]
        texts += [f"{k}={v}" for k, v in (span.attributes or {}).items()]
        for text in texts:
            assert_no_leak(text, INVENTED_NAME, INVENTED_USER)


async def _held_writes(store, writes, hold_seconds=0.2):
    """Run ``writes`` while ``Writer.exclusive`` holds the writer, so their
    ops queue up and commit in one batch once the hold ends."""
    release = threading.Event()

    async def hold():
        await store._writer.exclusive(release.wait)

    async with anyio.create_task_group() as tg:
        tg.start_soon(hold)
        await anyio.sleep(0.05)
        for write in writes:
            tg.start_soon(write)
        await anyio.sleep(hold_seconds)
        release.set()


def _upsert_in_document(store, doc: str, ids: list[int]):
    async def write():
        with trace_operation("vector_sync.process_document", {"doc": doc}):
            await processor._upsert_points(store, [_chunk(i, doc) for i in ids], {})

    return write


async def test_two_documents_share_one_batch_span(store, exporter):
    exporter.clear()
    await _held_writes(
        store,
        [
            _upsert_in_document(store, "101", [1, 2]),
            _upsert_in_document(store, "102", [3, 4, 5]),
        ],
    )
    [batch] = _named(exporter, "vector_store.lance.batch")
    assert batch.parent is None  # a trace of its own
    assert batch.attributes["vector_store.documents"] == 2
    assert batch.attributes["vector_store.rows"] == 5
    assert batch.attributes["vector_store.operations"] == 2
    assert batch.attributes["vector_store.backend"] == "lance"
    assert batch.attributes["vector_store.commits"] == 1
    assert batch.status.status_code is StatusCode.OK
    waits = _named(exporter, "vector_store.lance.commit_wait")
    assert len(waits) == 2
    for wait in waits:
        assert [link.context.span_id for link in wait.links] == [batch.context.span_id]
    [commit] = _named(exporter, "vector_store.lance.commit")
    assert commit.parent.span_id == batch.context.span_id
    assert commit.attributes["vector_store.commit.kind"] == "upsert"
    assert commit.attributes["vector_store.rows"] == 5
    assert commit.attributes["vector_store.rows_inserted"] == 5
    assert commit.attributes["vector_store.commit.split"] is False
    opens = _named(exporter, "vector_store.lance.open_table")
    assert any(o.parent.span_id == commit.context.span_id for o in opens)
    _assert_spans_clean(exporter)


async def test_queue_wait_holds_the_exclusive_time_and_covers_the_upsert(
    store, exporter
):
    exporter.clear()
    await _held_writes(store, [_upsert_in_document(store, "101", [1])], 0.3)
    [upsert] = _named(exporter, "vector_store.upsert")
    [queue] = _named(exporter, "vector_store.lance.queue_wait")
    [commit_wait] = _named(exporter, "vector_store.lance.commit_wait")
    [batch] = _named(exporter, "vector_store.lance.batch")
    assert queue.parent.span_id == upsert.context.span_id
    assert commit_wait.parent.span_id == upsert.context.span_id
    assert upsert.attributes["vector_store.backend"] == "lance"
    # The hold under Writer.exclusive falls in the queue wait.
    assert queue.end_time - queue.start_time >= 0.2e9
    assert queue.attributes["vector_store.batch.reason"] == "unmarked"
    # No gap between the two, and together they cover the upsert.
    assert queue.end_time == commit_wait.start_time
    assert commit_wait.links[0].context.span_id == batch.context.span_id
    assert batch.start_time >= queue.end_time - 1
    total = upsert.end_time - upsert.start_time
    uncovered = (queue.start_time - upsert.start_time) + (
        upsert.end_time - commit_wait.end_time
    )
    assert uncovered < 0.05 * total


async def test_a_failed_group_is_split_and_the_batch_fails(store, exporter):
    upsert = store._upsert

    def failing(chunks):
        if any(c.id == 13 for c in chunks):
            raise ValueError("invented failure quoting doc_id = '102'")
        return upsert(chunks)

    store._upsert = failing  # type: ignore[method-assign]
    exporter.clear()
    await _held_writes(
        store,
        [
            _upsert_in_document(store, "101", [11, 12]),
            _swallowing(_upsert_in_document(store, "102", [13])),
        ],
    )
    [batch] = _named(exporter, "vector_store.lance.batch")
    assert batch.status.status_code is StatusCode.ERROR
    assert batch.status.description == "ValueError"
    assert not batch.events  # no exception event, so no message
    # The group commit and its two halves.
    assert batch.attributes["vector_store.commits"] == 3
    commits = _named(exporter, "vector_store.lance.commit")
    assert len(commits) == 3
    split = [c for c in commits if c.attributes["vector_store.commit.split"]]
    assert len(split) == 2
    assert {c.attributes["vector_store.commit.result"] for c in split} == {
        "success",
        "failed",
    }
    failed = [
        w
        for w in _named(exporter, "vector_store.lance.commit_wait")
        if w.status.status_code is StatusCode.ERROR
    ]
    assert [w.status.description for w in failed] == ["ValueError"]
    # The new spans carry the exception type, never its message.
    for span in exporter.get_finished_spans():
        if span.name.startswith("vector_store.lance."):
            assert "102" not in str(span.status.description)


def _swallowing(write):
    async def run():
        with pytest.raises(ValueError):
            await write()

    return run


async def test_a_conflict_round_shows_on_the_commit_spans(store, exporter):
    from tests.unit.vector.store.test_lance_conflicts import OtherWriter

    await store.upsert_chunks([_chunk(1, "doc-a"), _chunk(2, "doc-a")])
    OtherWriter(store)
    exporter.clear()
    await store.update_payloads(
        [PayloadUpdate(changes={"mine": "x"}, filter=Eq("doc_id", "doc-a"))]
    )
    [batch] = _named(exporter, "vector_store.lance.batch")
    assert batch.attributes["vector_store.conflicts"] >= 1
    rounds = [
        (
            c.attributes["vector_store.commit.round"],
            c.attributes.get("vector_store.commit.result"),
        )
        for c in _named(exporter, "vector_store.lance.commit")
        if c.attributes["vector_store.commit.kind"] == "update"
    ]
    assert (1, "conflict") in rounds
    assert any(r >= 2 and result == "success" for r, result in rounds)


def _rows(kind: str) -> float:
    return (
        REGISTRY.get_sample_value(
            "mcp_vector_store_commit_rows_sum", {"store": "lance", "kind": kind}
        )
        or 0.0
    )


async def test_commit_rows_by_kind(store, exporter):
    upserted, deleted = _rows("upsert"), _rows("delete")
    await store.upsert_chunks([_chunk(i, "201") for i in (1, 2, 3)])
    await store.upsert_chunks([_chunk(4, "202")])
    exporter.clear()
    with write_pacing.document_in_flight():
        await store.delete_where(Eq("doc_id", "201"))
    assert _rows("upsert") - upserted == 4
    assert _rows("delete") - deleted == 3
    assert await store.count() == 1
    [commit] = _named(exporter, "vector_store.lance.commit")
    assert commit.attributes["vector_store.commit.kind"] == "delete"
    assert commit.attributes["vector_store.rows"] == 3


async def test_no_span_without_a_tracer(store, monkeypatch):
    monkeypatch.setattr(tracing, "_tracer", None)
    assert tracing.get_tracer() is None
    await store.upsert_chunks([_chunk(1, "301")])
    await store.delete_where(Eq("doc_id", "301"))
    assert await store.count() == 0


async def test_prepare_slot_wait_is_a_child_of_the_document_span(exporter, monkeypatch):
    monkeypatch.setattr(write_pacing, "_limiter", None)
    monkeypatch.setattr(write_pacing, "_limiter_slots", None)
    first_in = anyio.Event()
    release = anyio.Event()

    async def first():
        with trace_operation("vector_sync.process_document", {"doc": "1"}):
            async with write_pacing.prepare_slot(1, 5.0):
                first_in.set()
                await release.wait()

    async def second():
        await first_in.wait()
        with trace_operation("vector_sync.process_document", {"doc": "2"}):
            async with write_pacing.prepare_slot(1, 5.0):
                pass

    async with anyio.create_task_group() as tg:
        tg.start_soon(first)
        tg.start_soon(second)
        await first_in.wait()
        await anyio.sleep(0.1)
        release.set()
    docs = {
        s.attributes["doc"]: s for s in _named(exporter, "vector_sync.process_document")
    }
    waits = _named(exporter, "vector_sync.prepare_slot_wait")
    [waited] = [w for w in waits if w.parent.span_id == docs["2"].context.span_id]
    assert waited.attributes["vector_sync.prepare_slot.outcome"] == "acquired"
    assert waited.attributes["vector_sync.prepare_slot.slots"] == 1
    assert waited.end_time - waited.start_time >= 0.05e9
    async with write_pacing.prepare_slot(None, 1.0):
        pass
    assert (
        _named(exporter, "vector_sync.prepare_slot_wait")[-1].attributes[
            "vector_sync.prepare_slot.outcome"
        ]
        == "unlimited"
    )
