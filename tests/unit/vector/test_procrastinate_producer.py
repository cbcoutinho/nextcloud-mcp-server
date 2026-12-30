"""Unit tests for the procrastinate ingest producer + task (Deck #183).

Uses procrastinate's in-memory connector so no live Postgres is required.
"""

from dataclasses import asdict
from types import SimpleNamespace
from typing import cast
from unittest.mock import AsyncMock, patch

import pytest
from procrastinate import App, JobContext, testing
from procrastinate.periodic import PeriodicDeferrer

import nextcloud_mcp_server.vector.queue.procrastinate as pq
from nextcloud_mcp_server.vector import payload_keys
from nextcloud_mcp_server.vector.scanner import DocumentTask

pytestmark = pytest.mark.unit


def _ctx(queue: str = pq.INGEST_QUEUE_FAST) -> JobContext:
    """Minimal JobContext stand-in: the task only reads ``context.job.queue``."""
    return cast(JobContext, SimpleNamespace(job=SimpleNamespace(queue=queue)))


@pytest.fixture
def app():
    """An App bound to the in-memory connector with the ingest tasks."""
    return pq.build_app(testing.InMemoryConnector())


def _task(doc_id="42", doc_type="note", operation="index"):
    return DocumentTask(
        user_id="alice",
        doc_id=doc_id,
        doc_type=doc_type,
        operation=operation,
        modified_at=100,
        etag="etag-abc",
    )


class TestProcrastinateTaskProducer:
    async def test_send_defers_with_correct_job_shape(self, app):
        async with app.open_async():
            producer = pq.ProcrastinateTaskProducer(app)
            await producer.send(_task())

        jobs = list(app.connector.jobs.values())
        assert len(jobs) == 1
        job = jobs[0]
        assert job["task_name"] == pq.INGEST_TASK_NAME
        # New jobs are deferred onto the cheapest tier's queue.
        assert job["queue_name"] == pq.INGEST_QUEUE_FAST
        assert job["queueing_lock"] == "alice:note:42"
        assert job["lock"] is None  # no execution lock (crash-deadlock guard)
        assert job["args"]["doc_id"] == "42"
        assert job["args"]["etag"] == "etag-abc"

    async def test_duplicate_send_is_deduped(self, app):
        async with app.open_async():
            producer = pq.ProcrastinateTaskProducer(app)
            await producer.send(_task())
            # Same doc again → AlreadyEnqueued, swallowed; still one job.
            await producer.send(_task())
        assert len(app.connector.jobs) == 1

    async def test_distinct_docs_create_separate_jobs(self, app):
        async with app.open_async():
            producer = pq.ProcrastinateTaskProducer(app)
            await producer.send(_task(doc_id="1"))
            await producer.send(_task(doc_id="2"))
        assert len(app.connector.jobs) == 2

    def test_clone_returns_self(self, app):
        producer = pq.ProcrastinateTaskProducer(app)
        assert producer.clone() is producer

    async def test_connect_opens_pool_and_drain_closes(self, app, monkeypatch):
        # connect() resolves the process-wide app; point it at our in-memory one.
        monkeypatch.setattr(pq, "get_procrastinate_app", lambda: app)

        producer = await pq.ProcrastinateTaskProducer.connect()
        # `await app.open_async()` must actually open the connector (regression
        # guard for the await-vs-`async with` form on the long-lived pool).
        assert app.connector.states == ["open_async"]

        # An open pool means send() works end-to-end.
        await producer.send(_task())
        assert len(app.connector.jobs) == 1

        await producer.drain()
        assert "closed_async" in app.connector.states


class TestProcessDocumentTask:
    async def test_runs_pipeline_and_closes_client(self, monkeypatch):
        captured = {}

        fake_client = AsyncMock()

        async def fake_resolve(user_id):
            captured["user_id"] = user_id
            return fake_client

        async def fake_process(task, nc_client, *, max_retries, tier):
            captured["task"] = task
            captured["nc_client"] = nc_client
            captured["max_retries"] = max_retries
            captured["tier"] = tier

        monkeypatch.setattr(pq, "_resolve_client", fake_resolve)
        monkeypatch.setattr(
            "nextcloud_mcp_server.vector.processor.process_document", fake_process
        )

        # Calling the Task runs its wrapped function in-process. The job is on the
        # ocr queue, so the queue-aware task must derive tier="ocr".
        await pq.process_document_task(
            _ctx(pq.INGEST_QUEUE_OCR),
            user_id="alice",
            doc_id="42",
            doc_type="note",
            operation="index",
            modified_at=100,
            etag="e1",
        )

        assert captured["user_id"] == "alice"
        assert isinstance(captured["task"], DocumentTask)
        assert captured["task"].doc_id == "42"
        assert captured["task"].etag == "e1"
        # index_mode omitted from the call defaults to hybrid, so jobs enqueued by
        # an older producer (before the field existed) still run.
        assert captured["task"].index_mode == payload_keys.INDEX_MODE_HYBRID
        # Worker disables the in-process retry loop; durable retry is the queue's.
        assert captured["max_retries"] == 1
        # Tier is derived from the job's queue (escalation enabled by default).
        assert captured["tier"] == "ocr"
        fake_client.close.assert_awaited_once()

    async def test_index_mode_threaded_into_rebuilt_task(self, monkeypatch):
        """A keyword-mode job must rebuild a DocumentTask carrying that mode, so the
        pipeline embeds sparse-only (not the hybrid default)."""
        captured = {}
        fake_client = AsyncMock()

        async def fake_resolve(user_id):
            return fake_client

        async def fake_process(task, nc_client, *, max_retries, tier):
            captured["task"] = task

        monkeypatch.setattr(pq, "_resolve_client", fake_resolve)
        monkeypatch.setattr(
            "nextcloud_mcp_server.vector.processor.process_document", fake_process
        )

        await pq.process_document_task(
            _ctx(),
            user_id="alice",
            doc_id="42",
            doc_type="file",
            operation="index",
            modified_at=100,
            index_mode=payload_keys.INDEX_MODE_KEYWORD,
        )
        assert captured["task"].index_mode == payload_keys.INDEX_MODE_KEYWORD

    async def test_every_field_round_trips_and_unknown_fields_are_ignored(
        self, monkeypatch
    ):
        """The producer defers ``**asdict(task)``: the worker must rebuild an
        equal DocumentTask from it (a dropped field once failed 100% of jobs),
        and ignore a field a newer producer adds rather than fail the job."""
        captured = {}

        async def fake_process(task, nc_client, *, max_retries, tier):
            captured["task"] = task

        monkeypatch.setattr(pq, "_resolve_client", AsyncMock(return_value=AsyncMock()))
        monkeypatch.setattr(
            "nextcloud_mcp_server.vector.processor.process_document", fake_process
        )
        sent = DocumentTask(
            user_id="alice",
            doc_id="42",
            doc_type="file",
            operation="index",
            modified_at=100,
            file_path="/a.png",
            etag="e",
            owner_id="bob",
            index_mode=payload_keys.INDEX_MODE_KEYWORD,
            size_bytes=7,
            content_type="image/png",
        )
        await pq.process_document_task(_ctx(), **asdict(sent), added_later="x")
        assert captured["task"] == sent

    async def test_pipeline_error_propagates_and_closes_client(self, monkeypatch):
        # A non-credential failure must propagate (so procrastinate's
        # RetryStrategy picks it up) and still close the client via finally.
        fake_client = AsyncMock()

        async def fake_resolve(user_id):
            return fake_client

        async def fake_process(task, nc_client, *, max_retries, tier):
            raise RuntimeError("transient qdrant failure")

        monkeypatch.setattr(pq, "_resolve_client", fake_resolve)
        monkeypatch.setattr(
            "nextcloud_mcp_server.vector.processor.process_document", fake_process
        )

        with pytest.raises(RuntimeError, match="transient qdrant failure"):
            await pq.process_document_task(
                _ctx(),
                user_id="alice",
                doc_id="42",
                doc_type="note",
                operation="index",
                modified_at=100,
            )
        fake_client.close.assert_awaited_once()

    async def test_skips_on_missing_credentials(self, monkeypatch):
        from nextcloud_mcp_server.vector.oauth_sync import NotProvisionedError

        async def fake_resolve(user_id):
            raise NotProvisionedError("no app password")

        called = False

        async def fake_process(*args, **kwargs):
            nonlocal called
            called = True

        monkeypatch.setattr(pq, "_resolve_client", fake_resolve)
        monkeypatch.setattr(
            "nextcloud_mcp_server.vector.processor.process_document", fake_process
        )

        # Returns cleanly (job succeeds as a no-op); pipeline never runs.
        await pq.process_document_task(
            _ctx(),
            user_id="ghost",
            doc_id="9",
            doc_type="note",
            operation="index",
            modified_at=0,
        )
        assert called is False


class TestReclaimStalledJobs:
    async def test_reclaims_each_stalled_job(self):
        from datetime import datetime, timezone

        retried: list[int] = []
        retry_ats: list[datetime] = []

        class Job:
            def __init__(self, id):
                self.id = id

        class FakeManager:
            async def get_stalled_jobs(
                self, queue=None, seconds_since_heartbeat=0, nb_seconds=None
            ):
                # Reclaim sweeps EVERY queue (Deck #323), so no queue filter.
                assert queue is None
                return [Job(1), Job(2), Job(None)]  # None id is skipped

            async def retry_job_by_id_async(self, job_id, retry_at):
                assert isinstance(retry_at, datetime)
                retried.append(job_id)
                retry_ats.append(retry_at)

        class FakeApp:
            job_manager = FakeManager()

        class Ctx:
            app = FakeApp()

        before = datetime.now(tz=timezone.utc)
        await pq.reclaim_stalled_ingest_jobs(cast(JobContext, Ctx()), timestamp=0)
        assert retried == [1, 2]
        # Reclaimed jobs are staggered into the future (default 30s) rather than
        # retried at now(), so a systemic outage doesn't thundering-herd.
        assert all((ra - before).total_seconds() >= 25 for ra in retry_ats)

    async def test_queueing_lock_collision_discards_orphan_and_continues(self):
        """A retry that trips the ``queueing_lock`` unique index (the scanner
        already re-queued the doc) must NOT abort the sweep: the orphan is
        dropped and the remaining stalled jobs are still reclaimed."""
        from procrastinate.exceptions import UniqueViolation
        from procrastinate.jobs import Status

        retried: list[int] = []
        finished: list[tuple[int, Status, bool]] = []

        class Job:
            def __init__(self, id):
                self.id = id

        class FakeManager:
            async def get_stalled_jobs(
                self, queue=None, seconds_since_heartbeat=0, nb_seconds=None
            ):
                return [Job(1), Job(2), Job(3)]

            async def retry_job_by_id_async(self, job_id, retry_at):
                retried.append(job_id)
                # Jobs 1 and 3 collide with a live todo sibling; 2 reclaims fine.
                if job_id in (1, 3):
                    raise UniqueViolation(
                        constraint_name="procrastinate_jobs_queueing_lock_idx_v1",
                        queueing_lock=f"user:file:{job_id}",
                    )

            async def finish_job_by_id_async(self, job_id, status, delete_job):
                finished.append((job_id, status, delete_job))

        class FakeApp:
            job_manager = FakeManager()

        class Ctx:
            app = FakeApp()

        # Must not raise even though two of three jobs collide.
        await pq.reclaim_stalled_ingest_jobs(cast(JobContext, Ctx()), timestamp=0)

        assert retried == [1, 2, 3]  # every job attempted; sweep never aborted
        # Colliding orphans are deleted (delete_job=True) so they leave `doing`;
        # ABORTED names the intentional dedup discard (delete makes it non-persisted).
        assert finished == [
            (1, Status.ABORTED, True),
            (3, Status.ABORTED, True),
        ]

    async def test_non_queueing_lock_unique_violation_is_not_discarded(self):
        """A UniqueViolation from a DIFFERENT constraint is not a proven duplicate,
        so the orphan must NOT be deleted — it's isolated + counted like any other
        error, and the sweep continues."""
        from procrastinate.exceptions import UniqueViolation

        retried: list[int] = []
        finished: list[int] = []

        class Job:
            def __init__(self, id):
                self.id = id

        class FakeManager:
            async def get_stalled_jobs(
                self, queue=None, seconds_since_heartbeat=0, nb_seconds=None
            ):
                return [Job(1), Job(2)]

            async def retry_job_by_id_async(self, job_id, retry_at):
                retried.append(job_id)
                if job_id == 1:
                    raise UniqueViolation(
                        constraint_name="some_other_constraint", queueing_lock=None
                    )

            async def finish_job_by_id_async(self, job_id, status, delete_job):
                finished.append(job_id)

        class FakeApp:
            job_manager = FakeManager()

        class Ctx:
            app = FakeApp()

        await pq.reclaim_stalled_ingest_jobs(cast(JobContext, Ctx()), timestamp=0)

        assert retried == [1, 2]  # sweep continued past the unrelated violation
        assert finished == []  # job 1 NOT deleted — its constraint wasn't the lock idx

    async def test_generic_error_on_one_job_does_not_abort_sweep(self):
        """An arbitrary per-job error (e.g. a transient connector error) is logged
        and counted, never aborting the sweep or the other jobs' reclaim."""
        retried: list[int] = []

        class Job:
            def __init__(self, id):
                self.id = id

        class FakeManager:
            async def get_stalled_jobs(
                self, queue=None, seconds_since_heartbeat=0, nb_seconds=None
            ):
                return [Job(1), Job(2), Job(3)]

            async def retry_job_by_id_async(self, job_id, retry_at):
                retried.append(job_id)
                if job_id == 2:
                    raise RuntimeError("transient connector error")

        class FakeApp:
            job_manager = FakeManager()

        class Ctx:
            app = FakeApp()

        # Must not raise; jobs 1 and 3 still get reclaimed despite 2 erroring.
        await pq.reclaim_stalled_ingest_jobs(cast(JobContext, Ctx()), timestamp=0)
        assert retried == [1, 2, 3]


class TestGetIngestJobCounts:
    async def test_aggregates_stats_rows(self):
        class FakeManager:
            async def list_queues_async(self, queue=None, **kwargs):
                # Counts now aggregate across all managed queues (Deck #323), so
                # the helper lists every queue and filters by name itself.
                assert queue is None
                # procrastinate flattens per-status stats into top-level keys.
                return [
                    {
                        "name": "ingest-fast",
                        "jobs_count": 4,
                        "todo": 3,
                        "doing": 1,
                        "succeeded": 0,
                        "failed": 0,
                        "cancelled": 0,
                        "aborted": 0,
                    },
                    {
                        "name": "ingest-ocr",
                        "jobs_count": 2,
                        "todo": 0,
                        "doing": 0,
                        "succeeded": 0,
                        "failed": 2,
                        "cancelled": 0,
                        "aborted": 0,
                    },
                    {
                        # An unmanaged queue must NOT pollute ingest counts.
                        "name": "some-other-queue",
                        "jobs_count": 9,
                        "todo": 9,
                        "doing": 0,
                        "succeeded": 0,
                        "failed": 0,
                        "cancelled": 0,
                        "aborted": 0,
                    },
                ]

        class FakeApp:
            job_manager = FakeManager()

        counts = await pq.get_ingest_job_counts(cast(App, FakeApp()))
        assert counts["todo"] == 3  # only ingest-* queues, not some-other-queue
        assert counts["doing"] == 1
        assert counts["failed"] == 2
        assert counts["succeeded"] == 0

        by_queue = await pq.get_ingest_job_counts_by_queue(cast(App, FakeApp()))
        assert set(by_queue) == {"ingest-fast", "ingest-ocr"}
        assert by_queue["ingest-fast"]["todo"] == 3
        assert by_queue["ingest-ocr"]["failed"] == 2


async def test_scheduled_reclaim_runs_before_older_document_jobs(app):
    """A long backlog must not starve the reclaim (Deck #2869)."""
    async with app.open_async():
        await pq.ProcrastinateTaskProducer(app).send(_task())
        (reclaim,) = app.periodic_registry.periodic_tasks.values()
        await PeriodicDeferrer(registry=app.periodic_registry).defer_jobs(
            [(reclaim, 300)]
        )
        worker_id = await app.job_manager.register_worker()
        queues = [pq.INGEST_QUEUE_FAST, pq.INGEST_QUEUE_MAINTENANCE]
        fetched = [
            await app.job_manager.fetch_job(queues=queues, worker_id=worker_id)
            for _ in range(2)
        ]

    assert [job.queue for job in fetched] == [
        pq.INGEST_QUEUE_MAINTENANCE,
        pq.INGEST_QUEUE_FAST,
    ]


def test_build_app_for_url_disables_psycopg_prepared_statements():
    """The procrastinate connector MUST disable psycopg auto-prepared statements
    (``prepare_threshold=None``) so it is safe behind the pgbouncer transaction-mode
    pooler (Deck #424): per-client ``_pg3_N`` statement names otherwise collide over
    the shared server connections, abort transactions, and exhaust the server pool."""
    with patch.object(pq, "PsycopgConnector") as mock_conn:
        pq.build_app_for_url("postgresql+psycopg://u:p@h:5432/db")
    mock_conn.assert_called_once()
    assert mock_conn.call_args.kwargs["kwargs"] == {"prepare_threshold": None}


def test_get_procrastinate_app_disables_psycopg_prepared_statements(monkeypatch):
    """The process-wide App builds the same prepared-statement-safe connector."""
    monkeypatch.setattr(pq, "_app", None)  # reset the module singleton before/after
    monkeypatch.setattr(pq, "get_procrastinate_conninfo", lambda: "host=h dbname=db")
    with patch.object(pq, "PsycopgConnector") as mock_conn:
        pq.get_procrastinate_app()
    monkeypatch.setattr(pq, "_app", None)  # don't leak a mock-backed singleton
    mock_conn.assert_called_once()
    assert mock_conn.call_args.kwargs["kwargs"] == {"prepare_threshold": None}


async def test_a_prepare_deferral_leaves_doing_and_the_backstop_still_reclaims(app):
    """A job deferred for a prepare slot is back in ``todo``, so the
    time-in-``doing`` sweep cannot return it; a job left in ``doing`` past
    the backstop is still returned (ADR-047 §8)."""
    from nextcloud_mcp_server.vector import write_pacing  # noqa: PLC0415

    async with app.open_async():
        producer = pq.ProcrastinateTaskProducer(app)
        await producer.send(_task(doc_id="1"))
        await producer.send(_task(doc_id="2"))
        worker_id = await app.job_manager.register_worker()
        manager = app.job_manager
        deferred = await manager.fetch_job(
            queues=[pq.INGEST_QUEUE_FAST], worker_id=worker_id
        )
        stuck = await manager.fetch_job(
            queues=[pq.INGEST_QUEUE_FAST], worker_id=worker_id
        )
        assert deferred is not None and stuck is not None
        decision = pq.TieredEscalationStrategy(
            max_transient_attempts=5
        ).get_retry_decision(
            exception=write_pacing.PrepareBusy(retry_in=40), job=deferred
        )
        assert decision is not None
        await manager.retry_job(deferred, retry_at=decision.retry_at)
        by_started = await manager.get_stalled_jobs(nb_seconds=0)

    ids = {job.id for job in by_started}
    assert deferred.id not in ids
    assert stuck.id in ids
