"""Vector-sync spans hold no user id; a failed document links log to trace.

``vector_sync.user_id`` is not emitted, nor anything derived from the user id.
The failure line of a document that cannot be indexed carries doc_id,
doc_type, operation and the error class, and is emitted inside the
``vector_sync.process_document`` span, so the formatter's trace id links the
line to its trace (Deck card #2362).
"""

from __future__ import annotations

import hashlib
import logging

import pytest
from opentelemetry.sdk.trace import TracerProvider
from opentelemetry.sdk.trace.export import SimpleSpanProcessor
from opentelemetry.sdk.trace.export.in_memory_span_exporter import InMemorySpanExporter

from nextcloud_mcp_server.observability import tracing
from nextcloud_mcp_server.observability.tracing import get_trace_context
from nextcloud_mcp_server.vector import processor, scanner
from nextcloud_mcp_server.vector.scanner import DocumentTask

pytestmark = pytest.mark.unit

USER = "invented-user-7"


@pytest.fixture
def exporter(monkeypatch) -> InMemorySpanExporter:
    exporter = InMemorySpanExporter()
    provider = TracerProvider()
    provider.add_span_processor(SimpleSpanProcessor(exporter))
    monkeypatch.setattr(tracing, "_tracer", provider.get_tracer(__name__))
    return exporter


def _assert_no_user(span) -> None:
    attributes = dict(span.attributes)
    assert "vector_sync.user_id" not in attributes
    derived = {
        USER,
        USER.upper(),
        hashlib.sha256(USER.encode()).hexdigest(),
        hashlib.sha256(USER.encode()).hexdigest()[:16],
        hashlib.md5(USER.encode()).hexdigest(),  # noqa: S324 -- a derivative to rule out
    }
    for key, value in attributes.items():
        for candidate in derived:
            assert candidate not in str(value), key
    assert "user" not in " ".join(attributes).lower()


def _task() -> DocumentTask:
    return DocumentTask(
        user_id=USER,
        doc_id="4711",
        doc_type="file",
        operation="index",
        modified_at=0,
        file_path="Invented Folder/Quarterly report - long title.pdf",
    )


class _TraceCapture(logging.Handler):
    """Records the trace context active when each record is emitted."""

    def __init__(self) -> None:
        super().__init__()
        self.seen: list[tuple[logging.LogRecord, dict]] = []

    def emit(self, record: logging.LogRecord) -> None:
        self.seen.append((record, get_trace_context()))


async def _fail_document(mocker) -> _TraceCapture:
    mocker.patch.object(
        processor,
        "get_qdrant_client",
        mocker.AsyncMock(return_value=mocker.MagicMock()),
    )
    mocker.patch.object(
        processor, "allowed_doc_types", mocker.AsyncMock(return_value=None)
    )
    mocker.patch.object(
        processor, "_index_document", side_effect=RuntimeError("parser crashed")
    )
    capture = _TraceCapture()
    proc_logger = logging.getLogger(processor.__name__)
    proc_logger.addHandler(capture)
    try:
        with pytest.raises(RuntimeError):
            await processor.process_document(_task(), mocker.MagicMock(), max_retries=1)
    finally:
        proc_logger.removeHandler(capture)
    return capture


async def test_process_document_span_has_no_user(exporter, mocker):
    await _fail_document(mocker)

    (span,) = [
        s
        for s in exporter.get_finished_spans()
        if s.name == "vector_sync.process_document"
    ]
    assert span.attributes["vector_sync.doc_id"] == "4711"
    assert span.attributes["vector_sync.doc_type"] == "file"
    _assert_no_user(span)


async def test_scan_span_has_no_user(exporter, mocker):
    mocker.patch.object(
        scanner,
        "get_last_indexed_timestamp",
        mocker.AsyncMock(side_effect=RuntimeError("stop here")),
    )
    with pytest.raises(RuntimeError):
        await scanner.scan_user_documents(USER, mocker.MagicMock(), mocker.MagicMock())

    (span,) = [
        s
        for s in exporter.get_finished_spans()
        if s.name == "vector_sync.scan_user_documents"
    ]
    assert "vector_sync.scan_id" in span.attributes
    _assert_no_user(span)


async def test_failure_line_carries_ids_and_the_span_trace_id(exporter, mocker):
    capture = await _fail_document(mocker)

    failures = [
        (r, ctx)
        for r, ctx in capture.seen
        if r.getMessage().startswith("Failed to index")
    ]
    assert len(failures) == 1
    record, trace_context = failures[0]
    assert record.levelno == logging.ERROR
    assert record.name == processor.__name__
    assert record.doc_id == "4711"
    assert record.doc_type == "file"
    assert record.operation == "index"
    assert record.error_class == "RuntimeError"
    message = record.getMessage()
    assert "file_4711" in message
    assert "operation=index" in message
    assert "RuntimeError" in message
    assert USER not in message

    (span,) = [
        s
        for s in exporter.get_finished_spans()
        if s.name == "vector_sync.process_document"
    ]
    assert trace_context["trace_id"] == format(span.context.trace_id, "032x")
