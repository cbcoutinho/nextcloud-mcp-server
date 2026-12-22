"""Job-queue log records keep only doc_id, doc_type and operation (Deck card #2362).

procrastinate 3.11.0 puts the deferred task's arguments into its records: the
``call_string`` in the message and ``job``/``jobs`` in ``extra`` (see the
comment above ``JobArgsFilter`` in ``observability/logging_config.py``). The
records here are produced by procrastinate's own ``Worker._log_job_outcome``
and ``JobDeferrer._log_after_defer_jobs``, so the shape is the installed one.

The app logs job start and end itself, from ``process_document_task``.
"""

import logging
import time
from dataclasses import asdict
from types import SimpleNamespace
from typing import cast
from unittest.mock import AsyncMock

import pytest
from procrastinate import App, JobContext, testing
from procrastinate import jobs as pjobs
from procrastinate import worker as pworker
from procrastinate.job_context import JobResult

import nextcloud_mcp_server.vector.queue.procrastinate as pq
from nextcloud_mcp_server.observability.logging_config import (
    JobArgsFilter,
    configure_component_loggers,
    get_uvicorn_logging_config,
)
from nextcloud_mcp_server.vector.scanner import DocumentTask
from tests.unit._tenant_data import (
    INVENTED_PATH,
    INVENTED_USER,
    assert_no_leak,
)

pytestmark = pytest.mark.unit

OWNER = "invented-owner-3"
ETAG = "etag-invented-91"
META = {"board_title": "Invented Board"}
DROPPED = (INVENTED_USER, OWNER, ETAG, "Invented Board", "1700000000")


def _task() -> DocumentTask:
    return DocumentTask(
        user_id=INVENTED_USER,
        doc_id="4711",
        doc_type="file",
        operation="index",
        modified_at=1700000000,
        file_path=INVENTED_PATH,
        metadata=META,  # type: ignore[arg-type]
        etag=ETAG,
        owner_id=OWNER,
    )


def _job() -> pjobs.Job:
    return pjobs.Job(
        id=17,
        queue="ingest_fast",
        lock=None,
        queueing_lock=None,
        task_name="process_document",
        task_kwargs=asdict(_task()),
    )


class _Capture(logging.Handler):
    def __init__(self) -> None:
        super().__init__(logging.DEBUG)
        self.records: list[logging.LogRecord] = []

    def emit(self, record: logging.LogRecord) -> None:
        self.records.append(record)


@pytest.fixture
def capture():
    """A handler with the keep-list filter on both procrastinate loggers.

    On the handler, as in the logging config: the worker's own lines come from
    a child logger (``procrastinate.worker.worker``) and reach it by propagation.
    """
    handler = _Capture()
    handler.addFilter(JobArgsFilter())
    loggers = [
        logging.getLogger(n) for n in ("procrastinate.worker", "procrastinate.jobs")
    ]
    saved = [(lg.level, lg.propagate) for lg in loggers]
    for lg in loggers:
        lg.addHandler(handler)
        lg.setLevel(logging.DEBUG)
        lg.propagate = False
    yield handler
    for lg, (level, propagate) in zip(loggers, saved, strict=True):
        lg.removeHandler(handler)
        lg.setLevel(level)
        lg.propagate = propagate


def _assert_clean(record: logging.LogRecord) -> None:
    emitted = " ".join(f"{k}={v!r}" for k, v in vars(record).items())
    assert_no_leak(record.getMessage(), *DROPPED)
    assert_no_leak(emitted, *DROPPED)
    for key in ("file_path", "user_id", "owner_id", "metadata", "etag"):
        assert f"'{key}'" not in emitted
        assert f"{key}=" not in record.getMessage()


def _worker() -> pworker.Worker:
    return pworker.Worker(app=App(connector=testing.InMemoryConnector()), wait=False)


def _context(worker: pworker.Worker) -> JobContext:
    return JobContext(
        app=worker.app,
        job=_job(),
        start_timestamp=time.time(),
        abort_reason=lambda: None,
    )


@pytest.mark.parametrize(
    ("job_retry", "level"),
    [(None, logging.ERROR), (object(), logging.INFO)],
    ids=["error", "error_to_retry"],
)
def test_worker_outcome_record_keeps_only_the_job_identity(capture, job_retry, level):
    worker = _worker()
    worker._log_job_outcome(
        status=pjobs.Status.FAILED,
        context=_context(worker),
        job_result=JobResult(start_timestamp=1.0, end_timestamp=2.0),
        job_retry=job_retry,  # type: ignore[arg-type]
    )

    (record,) = capture.records
    assert record.levelno == level
    _assert_clean(record)
    assert record.job["task_kwargs"] == {
        "doc_id": "4711",
        "doc_type": "file",
        "operation": "index",
    }
    message = record.getMessage()
    assert (
        "process_document[17](doc_id='4711', doc_type='file', operation='index')"
        in (message)
    )


def test_deferrer_record_cleans_every_job(capture):
    deferrer = pjobs.JobDeferrer(job_manager=AsyncMock(), job=_job())
    deferrer._log_after_defer_jobs([_job(), _job()])

    (record,) = capture.records
    _assert_clean(record)
    assert all(j["task_kwargs"]["doc_id"] == "4711" for j in record.jobs)


def test_message_that_cannot_be_cleaned_gets_the_fixed_text(capture):
    # The worker re-formats a call string, so the original no longer matches.
    worker = _worker()
    context = _context(worker)
    worker.logger.error(
        "Job %s blew up with %s",
        context.job.task_kwargs,
        INVENTED_PATH,
        extra=worker._log_extra(action="job_error", context=context, job_result=None),
    )

    (record,) = capture.records
    assert record.getMessage() == (
        "job failed: task=process_document doc_id=4711 doc_type=file operation=index"
    )
    _assert_clean(record)


def test_call_string_without_job_context_gets_the_fixed_text(capture):
    text = _job().call_string
    logging.getLogger("procrastinate.worker").warning("Waiting for %s", text)

    (record,) = capture.records
    assert record.getMessage() == (
        "job warning: task=process_document doc_id=4711 doc_type=file operation=index"
    )
    _assert_clean(record)


def test_record_without_job_arguments_is_untouched(capture):
    logging.getLogger("procrastinate.worker").warning("Worker stopping: %s", "sigterm")

    (record,) = capture.records
    assert record.getMessage() == "Worker stopping: sigterm"


def test_both_loggers_are_configured_at_warning():
    saved = {
        n: logging.getLogger(n).level
        for n in ("procrastinate.jobs", "procrastinate.worker")
    }
    try:
        configure_component_loggers("DEBUG")
        for name in saved:
            assert logging.getLogger(name).level == logging.WARNING
    finally:
        for name, level in saved.items():
            logging.getLogger(name).setLevel(level)

    config = get_uvicorn_logging_config()
    loggers = config["loggers"]
    for name in saved:
        assert loggers[name]["level"] == "WARNING"
        assert "job_args_filter" in loggers[name]["filters"]
        for handler in loggers[name]["handlers"]:
            assert "job_args_filter" in config["handlers"][handler]["filters"]
    assert "expected_exception_filter" in loggers["procrastinate.worker"]["filters"]


def test_records_of_other_loggers_pass_untouched():
    record = logging.LogRecord(
        "nextcloud_mcp_server.app", logging.ERROR, __file__, 1, "%s", ("x(y=1)",), None
    )
    assert JobArgsFilter().filter(record)
    assert record.getMessage() == "x(y=1)"


# --- the app's own job start and end lines ----------------------------------


def _ctx() -> JobContext:
    return cast(
        JobContext, SimpleNamespace(job=SimpleNamespace(queue=pq.INGEST_QUEUE_FAST))
    )


def _job_lines(caplog) -> list[logging.LogRecord]:
    return [r for r in caplog.records if r.getMessage().startswith("ingest.job_")]


def _assert_job_line(record: logging.LogRecord) -> None:
    assert record.name == pq.__name__
    assert (record.doc_id, record.doc_type, record.operation) == (
        "4711",
        "file",
        "index",
    )
    assert (record.file_id, record.file_ext) == (4711, "pdf")
    assert "doc_id=4711 doc_type=file operation=index file_id=4711 ext=pdf" in (
        record.getMessage()
    )
    _assert_clean(record)


async def test_job_logs_start_and_success(monkeypatch, caplog):
    monkeypatch.setattr(pq, "_resolve_client", AsyncMock(return_value=AsyncMock()))
    monkeypatch.setattr(
        "nextcloud_mcp_server.vector.processor.process_document", AsyncMock()
    )
    with caplog.at_level(logging.INFO, logger=pq.__name__):
        await pq.process_document_task(_ctx(), **asdict(_task()))

    start, end = _job_lines(caplog)
    assert start.getMessage().startswith("ingest.job_start ")
    assert end.getMessage().startswith("ingest.job_end outcome=success ")
    assert end.outcome == "success"
    for record in (start, end):
        _assert_job_line(record)


async def test_job_logs_start_and_failure(monkeypatch, caplog):
    monkeypatch.setattr(pq, "_resolve_client", AsyncMock(return_value=AsyncMock()))
    monkeypatch.setattr(
        "nextcloud_mcp_server.vector.processor.process_document",
        AsyncMock(side_effect=ValueError("boom")),
    )
    with caplog.at_level(logging.INFO, logger=pq.__name__):
        with pytest.raises(ValueError, match="boom"):
            await pq.process_document_task(_ctx(), **asdict(_task()))

    start, end = _job_lines(caplog)
    assert end.levelno == logging.WARNING
    assert end.outcome == "failure"
    assert end.error_class == "ValueError"
    assert "error_class=ValueError" in end.getMessage()
    for record in (start, end):
        _assert_job_line(record)


@pytest.mark.parametrize(
    ("field", "value"),
    [("user_id", "al"), ("owner_id", "7"), ("modified_at", 42)],
    ids=["short_user", "short_owner", "number"],
)
def test_short_and_numeric_dropped_values_are_caught(capture, field, value):
    worker = _worker()
    context = _context(worker)
    context.job.task_kwargs[field] = value
    worker.logger.error(
        "Job failed for %s",
        value,
        extra=worker._log_extra(action="job_error", context=context, job_result=None),
    )

    (record,) = capture.records
    assert record.getMessage() == (
        "job failed: task=process_document doc_id=4711 doc_type=file operation=index"
    )


def test_short_dropped_value_inside_a_word_is_not_a_leak(capture):
    worker = _worker()
    context = _context(worker)
    context.job.task_kwargs["user_id"] = "al"
    worker.logger.warning(
        "Worker stalled",
        extra=worker._log_extra(action="job_error", context=context, job_result=None),
    )

    (record,) = capture.records
    assert record.getMessage() == "Worker stalled"


async def test_cancelled_job_is_not_logged_as_a_failure(monkeypatch, caplog):
    import asyncio

    monkeypatch.setattr(pq, "_resolve_client", AsyncMock(return_value=AsyncMock()))
    monkeypatch.setattr(
        "nextcloud_mcp_server.vector.processor.process_document",
        AsyncMock(side_effect=asyncio.CancelledError()),
    )
    with caplog.at_level(logging.INFO, logger=pq.__name__):
        with pytest.raises(asyncio.CancelledError):
            await pq.process_document_task(_ctx(), **asdict(_task()))

    _, end = _job_lines(caplog)
    assert end.levelno == logging.INFO
    assert end.outcome == "cancelled"
    _assert_job_line(end)
