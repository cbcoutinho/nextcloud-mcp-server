"""Prepare slots and their deferral (ADR-047 §8, INGEST_PREPARE_SLOTS).

A fake processor stands in for fetch, parse and embedding; all data is
invented.
"""

from __future__ import annotations

import logging
from dataclasses import asdict
from types import SimpleNamespace
from typing import cast
from unittest.mock import AsyncMock

import anyio
import pytest
from procrastinate import JobContext
from procrastinate.jobs import Job
from prometheus_client import REGISTRY

import nextcloud_mcp_server.vector.queue.procrastinate as pq
from nextcloud_mcp_server.config import Settings
from nextcloud_mcp_server.vector import write_pacing
from nextcloud_mcp_server.vector.scanner import DocumentTask
from nextcloud_mcp_server.vector.store.lance.writer import UPSERT, Op, Writer

pytestmark = pytest.mark.unit


@pytest.fixture(autouse=True)
def _fresh_limiter(monkeypatch):
    monkeypatch.setattr(write_pacing, "_limiter", None)
    monkeypatch.setattr(write_pacing, "_limiter_slots", None)


def _deferrals() -> float:
    return REGISTRY.get_sample_value("mcp_ingest_prepare_deferrals_total") or 0.0


async def test_a_job_with_no_free_slot_is_deferred_before_any_work():
    work: list[str] = []
    holding = anyio.Event()
    release = anyio.Event()

    async def first() -> None:
        with write_pacing.document_in_flight():
            async with write_pacing.prepare_slot(1, 0.2):
                holding.set()
                await release.wait()

    async def second() -> None:
        with write_pacing.document_in_flight():
            async with write_pacing.prepare_slot(1, 0.2):
                work.append("fetch")

    before = _deferrals()
    async with anyio.create_task_group() as tg:
        tg.start_soon(first)
        await holding.wait()
        with pytest.raises(write_pacing.PrepareBusy) as raised:
            await second()
        release.set()
    assert work == []
    assert 30 <= raised.value.retry_in <= 60
    assert _deferrals() == before + 1


def _job(attempts: int, queue: str = pq.INGEST_QUEUE_FAST) -> Job:
    return Job(
        id=1,
        queue=queue,
        task_name=pq.INGEST_TASK_NAME,
        lock=None,
        queueing_lock=None,
        attempts=attempts,
    )


@pytest.mark.parametrize("attempts", [1, 5, 50])
def test_the_strategy_defers_on_the_same_queue_outside_the_transient_cap(attempts):
    strategy = pq.TieredEscalationStrategy(max_transient_attempts=5)
    exc = write_pacing.PrepareBusy(retry_in=write_pacing.prepare_retry_in())
    decision = strategy.get_retry_decision(
        exception=exc, job=_job(attempts, pq.INGEST_QUEUE_OCR)
    )
    assert decision is not None
    assert decision.queue is None  # stays on the job's own queue
    assert decision.retry_at is not None


def test_the_retry_delay_is_fixed_plus_jitter():
    delays = {write_pacing.prepare_retry_in() for _ in range(200)}
    assert min(delays) >= 30
    assert max(delays) <= 60
    assert len(delays) > 1


async def test_a_deferred_job_end_is_logged_as_deferred(monkeypatch, caplog):
    monkeypatch.setattr(pq, "_resolve_client", AsyncMock(return_value=AsyncMock()))
    monkeypatch.setattr(
        "nextcloud_mcp_server.vector.processor.process_document",
        AsyncMock(side_effect=write_pacing.PrepareBusy(retry_in=42)),
    )
    task = DocumentTask(
        user_id="alice", doc_id="17", doc_type="note", operation="index", modified_at=0
    )
    ctx = cast(
        JobContext, SimpleNamespace(job=SimpleNamespace(queue=pq.INGEST_QUEUE_FAST))
    )
    with caplog.at_level(logging.INFO, logger=pq.__name__):
        with pytest.raises(write_pacing.PrepareBusy):
            await pq.process_document_task(ctx, **asdict(task))
    ends = [r for r in caplog.records if r.getMessage().startswith("ingest.job_end")]
    assert ends[-1].getMessage().startswith("ingest.job_end outcome=deferred ")


class _Commit:
    def __call__(self, batch: list[Op]) -> None:
        for op in batch:
            op.done = True


@pytest.mark.parametrize(("slots", "expected"), [(2, 2), (None, 6)])
async def test_at_most_the_slots_prepare_at_once(slots, expected):
    writer = Writer(
        _Commit(),
        lambda: 1000,
        max_wait=lambda: 0.2,
        min_rows=lambda: 500,
    )
    preparing = [0]
    peak = [0]
    queued_peak = [0]

    async def job(n: int) -> None:
        with write_pacing.document_in_flight():
            async with write_pacing.prepare_slot(slots, 10.0):
                preparing[0] += 1
                peak[0] = max(peak[0], preparing[0])
                await anyio.sleep(0.05)
                preparing[0] -= 1
                write_pacing.release_prepare_slot()
                op = Op(UPSERT, [], rows=3, docs=frozenset({f"doc-{n}"}))
                async with anyio.create_task_group() as tg:
                    tg.start_soon(writer.submit, op)
                    await anyio.sleep(0)
                    queued_peak[0] = max(queued_peak[0], len(writer._queue))

    async with anyio.create_task_group() as tg:
        for n in range(6):
            tg.start_soon(job, n)
    assert peak[0] == expected
    if slots is not None:
        # Documents that finished preparing waited in the writer's queue
        # while others were still preparing.
        assert queued_peak[0] >= 1


async def test_a_job_waiting_for_a_slot_is_not_in_flight():
    holding = anyio.Event()
    release = anyio.Event()
    seen: list[int] = []

    async def first() -> None:
        with write_pacing.document_in_flight():
            async with write_pacing.prepare_slot(1, 5.0):
                holding.set()
                await release.wait()

    async def second() -> None:
        with write_pacing.document_in_flight():
            async with write_pacing.prepare_slot(1, 5.0):
                pass

    base = write_pacing.in_flight()
    async with anyio.create_task_group() as tg:
        tg.start_soon(first)
        await holding.wait()
        tg.start_soon(second)
        await anyio.sleep(0.05)
        seen.append(write_pacing.in_flight() - base)
        release.set()
    assert seen == [1]


# --- settings ----------------------------------------------------------------


def _settings(tmp_path, **kwargs) -> Settings:
    return Settings(
        vector_backend="lance",
        lance_table_uri=str(tmp_path),
        qdrant_collection="chunks",
        **kwargs,
    )


def test_prepare_setting_defaults(tmp_path):
    s = _settings(tmp_path)
    assert s.ingest_prepare_slots is None
    assert s.ingest_prepare_wait_seconds == 600


@pytest.mark.parametrize(
    ("field", "name", "value"),
    [
        ("ingest_prepare_slots", "INGEST_PREPARE_SLOTS", 0),
        ("ingest_prepare_slots", "INGEST_PREPARE_SLOTS", "many"),
        ("ingest_prepare_wait_seconds", "INGEST_PREPARE_WAIT_SECONDS", -1),
        ("ingest_prepare_wait_seconds", "INGEST_PREPARE_WAIT_SECONDS", "soon"),
    ],
)
def test_invalid_prepare_setting_stops_startup(tmp_path, field, name, value):
    with pytest.raises(ValueError, match=name):
        _settings(tmp_path, **{field: value})


def test_the_bound_on_time_in_doing_is_checked_at_startup(tmp_path):
    # 700 + 2 x 60 = 820 > 1600 / 2.
    values = {
        "ingest_prepare_wait_seconds": 700,
        "lance_write_max_wait": "60s",
        "ingest_doing_max_seconds": 1600,
    }
    with pytest.raises(ValueError, match="INGEST_PREPARE_WAIT_SECONDS") as raised:
        _settings(tmp_path, ingest_prepare_slots=2, **values)
    assert "LANCE_WRITE_MAX_WAIT" in str(raised.value)
    assert "INGEST_DOING_MAX_SECONDS" in str(raised.value)
    # Without prepare slots the prepare wait does not count.
    s = _settings(tmp_path, **values)
    assert s.ingest_prepare_slots is None
    s = _settings(tmp_path, ingest_prepare_slots="3")
    assert s.ingest_prepare_slots == 3


# --- an already indexed document releases its slot ---------------------------


async def test_an_already_indexed_document_frees_its_slot_for_its_writes(mocker):
    """With one slot, a dedup hit's placeholder delete (which may wait for a
    commit) runs without the slot, so the next job can start preparing."""
    from unittest.mock import MagicMock  # noqa: PLC0415

    from nextcloud_mcp_server.vector import processor  # noqa: PLC0415

    settings = SimpleNamespace(
        ingest_prepare_slots=1,
        ingest_prepare_wait_seconds=0.5,
        get_image_embedding_identity=lambda: None,
    )
    mocker.patch.object(processor, "get_settings", lambda: settings)
    claimed: list[str] = []

    async def claim(doc_id, *_args, **_kwargs):
        claimed.append(doc_id)
        return True

    mocker.patch.object(processor, "claim_existing_index", claim)
    first_waits = anyio.Event()
    first_may_go = anyio.Event()

    async def delete_placeholder(*, doc_id, **_kwargs):
        if doc_id == "101":
            first_waits.set()
            await first_may_go.wait()

    mocker.patch.object(processor, "delete_placeholder_point", delete_placeholder)

    def task(doc_id: str) -> DocumentTask:
        return DocumentTask(
            user_id="alice",
            doc_id=doc_id,
            doc_type="file",
            operation="index",
            modified_at=0,
            file_path=f"/Notes/Meeting notes {doc_id}.md",
            etag=f"etag-{doc_id}",
        )

    second_done = []

    async def job(doc_id: str) -> None:
        with write_pacing.document_in_flight():
            await processor._index_document(task(doc_id), MagicMock(), MagicMock())
        if doc_id == "102":
            second_done.append(first_may_go.is_set())

    async with anyio.create_task_group() as tg:
        tg.start_soon(job, "101")
        with anyio.fail_after(2):
            await first_waits.wait()
        try:
            with anyio.fail_after(2):
                await job("102")
        finally:
            first_may_go.set()
    assert claimed == ["101", "102"]
    # The second job ran its claim and finished while the first still waited.
    assert second_done == [False]
