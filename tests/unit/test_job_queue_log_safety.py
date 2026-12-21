"""Job-queue log lines keep only doc_id, doc_type and operation (Deck card #2362).

procrastinate's records carry the deferred ``DocumentTask``: its file path,
user and owner ids, metadata and etag. Both procrastinate loggers run at
WARNING with a keep-list filter, and the app logs each job's start and end.

The records below are built the way procrastinate 3.11.0 builds them: a real
``Job``, its ``log_context()`` in ``extra["job"]`` and its ``call_string`` in
an f-string message (``procrastinate/worker.py`` lines 157, 223 and 240), or a
list of contexts in ``extra["jobs"]`` (``procrastinate/jobs.py`` line 182).
"""

from __future__ import annotations

import logging
from dataclasses import asdict
from types import SimpleNamespace
from typing import cast
from unittest.mock import AsyncMock

import pytest
from procrastinate import JobContext
from procrastinate.jobs import Job

from nextcloud_mcp_server.observability.logging_config import (
    PROCRASTINATE_LOGGERS,
    ProcrastinateKeepListFilter,
    get_uvicorn_logging_config,
    install_procrastinate_filters,
)
from nextcloud_mcp_server.vector.queue import procrastinate as pq
from nextcloud_mcp_server.vector.scanner import DocumentTask
from tests.unit._leak_patterns import assert_no_leak

pytestmark = pytest.mark.unit

FILE_PATH = "Invented Folder/Quarterly report - long title.pdf"
USER = "invented-user-7"
OWNER = "invented-owner-9"
ETAG = "invented-etag-123"
SECRETS = (
    FILE_PATH,
    "Invented Folder",
    "Quarterly",
    USER,
    OWNER,
    ETAG,
    "invented-meta",
)


def _task() -> DocumentTask:
    return DocumentTask(
        user_id=USER,
        doc_id="4711",
        doc_type="file",
        operation="index",
        modified_at=1700000000,
        file_path=FILE_PATH,
        owner_id=OWNER,
        etag=ETAG,
        metadata={"note": "invented-meta"},
    )


def _job() -> Job:
    return Job(
        id=17,
        queue="ingest_fast",
        lock=None,
        queueing_lock=None,
        task_name="process_document",
        task_kwargs=asdict(_task()),
    )


def _record_text(record: logging.LogRecord) -> str:
    return f"{record.getMessage()} {sorted(vars(record).items())!r}"


@pytest.fixture
def procrastinate_loggers():
    saved = {
        name: (logging.getLogger(name).level, list(logging.getLogger(name).filters))
        for name in PROCRASTINATE_LOGGERS
    }
    install_procrastinate_filters()
    yield
    for name, (level, filters) in saved.items():
        logger = logging.getLogger(name)
        logger.setLevel(level)
        logger.filters[:] = filters


@pytest.mark.parametrize("level", [logging.WARNING, logging.ERROR])
def test_worker_outcome_record_keeps_only_the_doc_keys(
    procrastinate_loggers, caplog, level
):
    job = _job()
    try:
        raise RuntimeError(f"cannot read {FILE_PATH}")
    except RuntimeError as exc:
        error = exc
    with caplog.at_level(level, logger="procrastinate.worker"):
        logging.getLogger("procrastinate.worker").log(
            level,
            f"Job {job.call_string} ended with status: Error, lasted 0.1 s",  # noqa: G004 -- as procrastinate builds it
            extra={
                "action": "job_error",
                "worker": {"id": 1},
                "job": job.log_context(),
            },
            exc_info=error,
        )

    (record,) = caplog.records
    assert_no_leak(_record_text(record) + (record.exc_text or ""), *SECRETS)
    assert record.job["task_kwargs"] == {
        "doc_id": "4711",
        "doc_type": "file",
        "operation": "index",
    }
    message = record.getMessage()
    assert "process_document[17](doc_id='4711', doc_type='file'" in message
    assert "operation='index'" in message
    # The traceback stays for debugging, without the exception's message.
    assert record.exc_info is None
    assert "RuntimeError" in record.exc_text


def test_deferrer_record_keeps_only_the_doc_keys(procrastinate_loggers, caplog):
    with caplog.at_level(logging.WARNING, logger="procrastinate.jobs"):
        logging.getLogger("procrastinate.jobs").warning(
            "Deferred 1 job",
            extra={"action": "jobs_deferred", "jobs": [_job().log_context()]},
        )

    (record,) = caplog.records
    assert_no_leak(_record_text(record), *SECRETS)
    assert record.jobs[0]["task_kwargs"]["doc_id"] == "4711"
    assert record.getMessage() == "Deferred 1 job"


def test_message_that_cannot_be_cleaned_gets_the_fixed_text(
    procrastinate_loggers, caplog
):
    job = _job()
    with caplog.at_level(logging.ERROR, logger="procrastinate.worker"):
        logging.getLogger("procrastinate.worker").error(
            # Not the call_string: the filter cannot cut the path out of this.
            f"Job {job.id} failed on {FILE_PATH} for {USER}",  # noqa: G004
            extra={"action": "job_error", "job": job.log_context()},
        )

    (record,) = caplog.records
    assert record.getMessage() == (
        "job failed: task=process_document doc_id=4711 doc_type=file operation=index"
    )
    assert_no_leak(_record_text(record), *SECRETS)


def test_record_without_a_job_is_left_alone():
    record = logging.makeLogRecord({"msg": "Starting worker", "levelno": 30})
    assert ProcrastinateKeepListFilter().filter(record)
    assert record.getMessage() == "Starting worker"


def test_both_loggers_run_at_warning_in_both_configurations(procrastinate_loggers):
    loggers = get_uvicorn_logging_config()["loggers"]
    for name in PROCRASTINATE_LOGGERS:
        assert loggers[name]["level"] == "WARNING"
        assert "procrastinate_keep_list_filter" in loggers[name]["filters"]
        # The imperative (worker) path, installed by the fixture.
        assert logging.getLogger(name).level == logging.WARNING
        assert any(
            isinstance(f, ProcrastinateKeepListFilter)
            for f in logging.getLogger(name).filters
        )
    assert "expected_exception_filter" in loggers["procrastinate.worker"]["filters"]


def _ctx() -> JobContext:
    return cast(
        JobContext, SimpleNamespace(job=SimpleNamespace(queue=pq.INGEST_QUEUE_FAST))
    )


def _job_lines(caplog) -> list[logging.LogRecord]:
    return [r for r in caplog.records if r.getMessage().startswith("ingest.job_")]


def _assert_job_line(record: logging.LogRecord) -> None:
    assert record.name == pq.logger.name
    assert record.doc_id == "4711"
    assert record.doc_type == "file"
    assert record.operation == "index"
    assert record.file_id == 4711
    assert record.file_ext == "pdf"
    assert "file_id=4711 ext=pdf" in record.getMessage()
    assert_no_leak(_record_text(record), *SECRETS)


async def test_job_logs_start_and_end_on_success(monkeypatch, caplog):
    monkeypatch.setattr(pq, "_resolve_client", AsyncMock(return_value=AsyncMock()))
    monkeypatch.setattr(
        "nextcloud_mcp_server.vector.processor.process_document", AsyncMock()
    )
    with caplog.at_level(logging.INFO, logger=pq.logger.name):
        await pq.process_document_task(_ctx(), **asdict(_task()))

    start, end = _job_lines(caplog)
    assert start.getMessage().startswith("ingest.job_start")
    assert end.getMessage().startswith("ingest.job_end outcome=success")
    for record in (start, end):
        _assert_job_line(record)


async def test_job_logs_start_and_end_on_failure(monkeypatch, caplog):
    monkeypatch.setattr(pq, "_resolve_client", AsyncMock(return_value=AsyncMock()))
    monkeypatch.setattr(
        "nextcloud_mcp_server.vector.processor.process_document",
        AsyncMock(side_effect=RuntimeError(f"cannot read {FILE_PATH}")),
    )
    with (
        caplog.at_level(logging.INFO, logger=pq.logger.name),
        pytest.raises(RuntimeError),
    ):
        await pq.process_document_task(_ctx(), **asdict(_task()))

    start, end = _job_lines(caplog)
    assert start.getMessage().startswith("ingest.job_start")
    assert end.getMessage().startswith("ingest.job_end outcome=failed")
    assert end.levelno == logging.WARNING
    assert end.error_class == "RuntimeError"
    for record in (start, end):
        _assert_job_line(record)
