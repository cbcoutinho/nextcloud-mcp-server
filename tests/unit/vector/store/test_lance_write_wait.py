"""Batched writes that may wait (ADR-047 §8 "Batched writes").

Ingest document jobs mark their writes with ``document_in_flight()``; the
Lance writer may then hold a batch back for more documents. The writer
tests below use a recording fake commit and short real waits; the first
test writes a real local-folder table. All data is invented.
"""

from __future__ import annotations

import time
from types import SimpleNamespace

import anyio
import pytest
from prometheus_client import REGISTRY

from nextcloud_mcp_server.vector import write_pacing
from nextcloud_mcp_server.vector.processor import cleanup_selection
from nextcloud_mcp_server.vector.store import ChunkRecord, SparseVector
from nextcloud_mcp_server.vector.store.lance import Bm25Params, LanceVectorStore
from nextcloud_mcp_server.vector.store.lance.writer import UPSERT, Op, Writer

pytestmark = pytest.mark.unit

DIM = 4


def _chunk(i: int, doc: str, index: int) -> ChunkRecord:
    return ChunkRecord(
        id=i,
        payload={
            "doc_id": doc,
            "doc_type": "file",
            "user_id": "alice",
            "chunk_index": index,
            "excerpt": f"meeting notes {i}",
            "etag": "e",
        },
        dense=(1.0, float(i), 0.0, 0.0),
        sparse=SparseVector((i,), (1.0,)),
    )


# --- many documents share few commits (a real table) -------------------------


async def test_two_hundred_documents_share_few_commits(tmp_path):
    store = LanceVectorStore(
        str(tmp_path),
        "chunks",
        dense_dimension=DIM,
        image_dimension=DIM,
        bm25_params=Bm25Params(k=1.2, b=0.75, avg_len=256.0),
        write_max_wait_seconds=5.0,
        write_min_rows=60,
    )
    await store.ensure_ready()
    before = store._ds()
    versions_before = before.version
    fragments_before = len(before.get_fragments())
    docs, chunks, in_flight = 200, 3, 20
    limiter = anyio.CapacityLimiter(in_flight)

    async def write(n: int) -> None:
        doc = f"Meeting notes {n:03d}.md"
        async with limiter:
            with write_pacing.document_in_flight():
                await store.upsert_chunks(
                    [_chunk(n * 10 + k, doc, k) for k in range(chunks)]
                )
                task = SimpleNamespace(doc_id=doc, doc_type="file", user_id="alice")
                await store.delete_where(
                    cleanup_selection(task, kept_chunks=chunks, drop_image=True)
                )

    async with anyio.create_task_group() as tg:
        for n in range(docs):
            tg.start_soon(write, n)

    after = store._ds()
    new_versions = after.version - versions_before
    new_fragments = len(after.get_fragments()) - fragments_before
    print(f"new versions: {new_versions}, new fragments: {new_fragments}")
    ids = [c.id for c in await store.get_chunks(list(range(docs * 10)))]
    assert sorted(ids) == sorted(n * 10 + k for n in range(docs) for k in range(chunks))
    assert len(ids) == len(set(ids))
    assert new_versions <= docs / 5
    assert new_fragments <= docs / 5


# --- the wait rules (a fake commit) -----------------------------------------


class Recorder:
    """A commit that records each batch and when it started."""

    def __init__(self) -> None:
        self.batches: list[tuple[list[Op], float]] = []

    def __call__(self, batch: list[Op]) -> None:
        self.batches.append((list(batch), time.monotonic()))
        for op in batch:
            op.done = True


def _op(doc: str, rows: int = 3, *, may_wait: bool = True) -> Op:
    return Op(UPSERT, [], rows=rows, docs=frozenset({doc}), may_wait=may_wait)


def _writer(rec: Recorder, *, in_flight: int, **kw) -> tuple[Writer, list[int]]:
    count = [in_flight]
    w = Writer(
        rec,
        lambda: kw.get("max_rows", 1000),
        max_wait=lambda: kw.get("max_wait", 0.0),
        min_rows=lambda: kw.get("min_rows", 500),
        queue_max_rows=lambda: kw.get("queue_max_rows"),
        in_flight=lambda: count[0],
    )
    return w, count


def _batches(reason: str) -> float:
    return (
        REGISTRY.get_sample_value(
            "mcp_vector_store_batches_total", {"store": "lance", "reason": reason}
        )
        or 0.0
    )


async def test_a_lone_document_commits_at_once():
    rec = Recorder()
    w, _ = _writer(rec, in_flight=1, max_wait=30.0)
    before = _batches("all_waiting")
    start = time.monotonic()
    await w.submit(_op("a"))
    assert time.monotonic() - start < 1.0
    assert len(rec.batches) == 1
    assert _batches("all_waiting") == before + 1


async def test_a_document_waits_at_most_max_wait_for_another_in_flight():
    rec = Recorder()
    w, _ = _writer(rec, in_flight=2, max_wait=0.4)
    before = _batches("max_wait")
    start = time.monotonic()
    await w.submit(_op("a"))
    took = time.monotonic() - start
    assert 0.35 <= took < 2.0
    assert _batches("max_wait") == before + 1


async def test_min_rows_commits_at_once():
    rec = Recorder()
    w, _ = _writer(rec, in_flight=5, max_wait=30.0, min_rows=10)
    before = _batches("min_rows")
    start = time.monotonic()
    await w.submit(_op("a", rows=12))
    assert time.monotonic() - start < 1.0
    assert _batches("min_rows") == before + 1


async def test_two_documents_in_flight_share_one_batch():
    rec = Recorder()
    w, _ = _writer(rec, in_flight=2, max_wait=30.0)
    start = time.monotonic()
    async with anyio.create_task_group() as tg:
        tg.start_soon(w.submit, _op("a"))
        await anyio.sleep(0.1)
        tg.start_soon(w.submit, _op("b"))
    assert time.monotonic() - start < 2.0
    assert [len(b) for b, _ in rec.batches] == [2]


async def test_an_unmarked_write_commits_at_once_and_takes_the_waiting_along():
    rec = Recorder()
    w, _ = _writer(rec, in_flight=5, max_wait=30.0)
    before = _batches("unmarked")
    start = time.monotonic()
    async with anyio.create_task_group() as tg:
        tg.start_soon(w.submit, _op("a"))
        tg.start_soon(w.submit, _op("b"))
        await anyio.sleep(0.1)
        assert rec.batches == []
        # A scanner placeholder write: no marker.
        await w.submit(_op("placeholder", rows=1, may_wait=False))
    assert time.monotonic() - start < 2.0
    assert [len(b) for b, _ in rec.batches] == [3]
    assert _batches("unmarked") == before + 1


async def test_a_cancelled_waiter_is_committed_without_waiting_for_the_deadline():
    rec = Recorder()
    w, _ = _writer(rec, in_flight=5, max_wait=30.0)
    before = _batches("cancelled")
    op = _op("a")
    start = time.monotonic()
    with anyio.move_on_after(0.2):
        await w.submit(op)
    assert op.done
    assert time.monotonic() - start < 2.0
    assert [b for b, _ in rec.batches] == [[op]]
    assert _batches("cancelled") == before + 1


async def test_a_cancelled_waiter_ends_the_wait_of_its_batch_mates():
    rec = Recorder()
    w, _ = _writer(rec, in_flight=5, max_wait=30.0)
    other = _op("b")
    start = time.monotonic()
    async with anyio.create_task_group() as tg:
        tg.start_soon(w.submit, other)
        await anyio.sleep(0.05)
        with anyio.move_on_after(0.1):
            await w.submit(_op("a"))
    assert other.done
    assert time.monotonic() - start < 2.0


async def test_max_wait_zero_never_waits():
    rec = Recorder()
    w, _ = _writer(rec, in_flight=50, max_wait=0.0)
    start = time.monotonic()
    for doc in "abc":
        await w.submit(_op(doc))
    assert time.monotonic() - start < 1.0
    assert len(rec.batches) == 3


# --- the queue limit ---------------------------------------------------------


async def test_marked_writes_beyond_the_queue_limit_wait_for_room():
    rec = Recorder()
    w, _ = _writer(rec, in_flight=4, max_wait=0.3, min_rows=10, queue_max_rows=10)
    peak = [0]
    original = w._set_gauge

    def gauge() -> None:
        peak[0] = max(peak[0], w.queued_rows())
        original()

    w._set_gauge = gauge  # type: ignore[method-assign]
    ops = [_op(d, rows=4) for d in "abcd"]
    async with anyio.create_task_group() as tg:
        for op in ops:
            tg.start_soon(w.submit, op)
    assert all(op.done for op in ops)
    assert peak[0] <= 10
    assert len(rec.batches) >= 2
    sample = REGISTRY.get_sample_value(
        "mcp_vector_store_write_queue_rows", {"store": "lance"}
    )
    assert sample == 0


async def test_a_large_op_is_admitted_alone_and_unmarked_writes_never_wait():
    rec = Recorder()
    w, _ = _writer(rec, in_flight=3, max_wait=0.3, min_rows=10, queue_max_rows=10)
    big = _op("big", rows=25)
    await w.submit(big)
    assert [b for b, _ in rec.batches] == [[big]]
    rec.batches.clear()
    start = time.monotonic()
    async with anyio.create_task_group() as tg:
        tg.start_soon(w.submit, _op("a", rows=9))
        await anyio.sleep(0.05)
        # Over the limit, but unmarked: queued at once, and it ends the wait.
        await w.submit(_op("scan", rows=5, may_wait=False))
    assert time.monotonic() - start < 0.25
    assert [len(b) for b, _ in rec.batches] == [2]


async def test_wait_and_commit_rows_metrics_are_recorded():
    def count(name: str) -> float:
        return REGISTRY.get_sample_value(name, {"store": "lance"}) or 0.0

    waits = count("mcp_vector_store_write_wait_seconds_count")
    rows = count("mcp_vector_store_commit_rows_sum")
    rec = Recorder()
    w, _ = _writer(rec, in_flight=1, max_wait=1.0)
    await w.submit(_op("a", rows=7))
    assert count("mcp_vector_store_write_wait_seconds_count") == waits + 1
    assert count("mcp_vector_store_commit_rows_sum") == rows + 7


def test_document_in_flight_marks_and_counts():
    assert not write_pacing.may_wait()
    base = write_pacing.in_flight()
    with write_pacing.document_in_flight():
        assert write_pacing.may_wait()
        assert write_pacing.in_flight() == base + 1
        assert _op("a").may_wait is True
    assert write_pacing.in_flight() == base
    assert Op(UPSERT, [], rows=1).may_wait is False


# --- settings ----------------------------------------------------------------


def _settings(path, **kwargs):
    from nextcloud_mcp_server.config import Settings

    return Settings(
        vector_backend="lance",
        lance_table_uri=str(path),
        qdrant_collection="chunks",
        **kwargs,
    )


def test_write_wait_setting_defaults(tmp_path):
    s = _settings(tmp_path)
    assert s.lance_write_max_wait_seconds() == 10
    assert s.lance_write_min_rows == 500
    assert s.lance_write_queue_max_rows == 5000


def test_write_max_wait_zero_turns_waiting_off(tmp_path):
    s = _settings(tmp_path, lance_write_max_wait="0")
    assert s.lance_write_max_wait_seconds() == 0


@pytest.mark.parametrize(
    ("field", "name", "value"),
    [
        ("lance_write_max_wait", "LANCE_WRITE_MAX_WAIT", "-1"),
        ("lance_write_max_wait", "LANCE_WRITE_MAX_WAIT", "soon"),
        ("lance_write_min_rows", "LANCE_WRITE_MIN_ROWS", -5),
        ("lance_write_min_rows", "LANCE_WRITE_MIN_ROWS", 0),
        ("lance_write_queue_max_rows", "LANCE_WRITE_QUEUE_MAX_ROWS", -1),
        ("lance_write_min_rows", "LANCE_WRITE_MIN_ROWS", 1001),
        ("lance_write_queue_max_rows", "LANCE_WRITE_QUEUE_MAX_ROWS", 999),
    ],
)
def test_invalid_write_wait_setting_stops_startup(tmp_path, field, name, value):
    with pytest.raises(ValueError, match=name):
        _settings(tmp_path, **{field: value})
