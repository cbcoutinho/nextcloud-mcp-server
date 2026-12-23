"""The document pipeline keeps file names, paths and user ids out of its logs and spans.

Deck card #2362. The processor and the scanner are driven with an invented
user, path and file name; every log record they emit (its formatted message
and every value in ``record.__dict__``, so ``extra=`` fields too) must hold
none of them nor a file-name token, but must still carry the file id. The
``vector_sync.*`` spans must not carry the user id, and a document that fails
to index leaves one line with its ids, operation and error class, linked to
the ``vector_sync.process_document`` span by trace id.
"""

import logging
from collections.abc import Iterator
from unittest.mock import AsyncMock, MagicMock

import pytest
from opentelemetry import trace
from opentelemetry.sdk.trace import TracerProvider
from opentelemetry.sdk.trace.export import SimpleSpanProcessor
from opentelemetry.sdk.trace.export.in_memory_span_exporter import InMemorySpanExporter

from nextcloud_mcp_server.observability import tracing
from nextcloud_mcp_server.vector import processor, scanner
from nextcloud_mcp_server.vector.scanner import DocumentTask
from tests.unit._tenant_data import (
    FILE_NAME_TOKEN,
    INVENTED_FILE,
    INVENTED_FOLDER,
    INVENTED_PATH,
    INVENTED_USER,
    assert_no_leak,
)

pytestmark = pytest.mark.unit

FILE_ID = "48151623"
SECRETS = (INVENTED_USER, INVENTED_FOLDER, INVENTED_FILE, INVENTED_PATH)

_LOGGERS = ("nextcloud_mcp_server.vector",)


def _record_texts(record: logging.LogRecord) -> Iterator[str]:
    yield record.getMessage()
    for value in record.__dict__.values():
        yield str(value)
        yield repr(value)


def _assert_records_clean(records: list[logging.LogRecord]) -> None:
    assert records, "the driven code path logged nothing"
    for record in records:
        for text in _record_texts(record):
            assert_no_leak(text, *SECRETS)


def _assert_carries_file_id(records: list[logging.LogRecord], fragment: str) -> None:
    matching = [r for r in records if fragment in r.getMessage()]
    assert matching, f"no record with {fragment!r}: {[r.getMessage() for r in records]}"
    for record in matching:
        assert FILE_ID in record.getMessage(), record.getMessage()


@pytest.fixture
def exporter(monkeypatch) -> InMemorySpanExporter:
    exporter = InMemorySpanExporter()
    provider = TracerProvider()
    provider.add_span_processor(SimpleSpanProcessor(exporter))
    monkeypatch.setattr(tracing, "_tracer", provider.get_tracer(__name__))
    return exporter


def _file_task(**overrides) -> DocumentTask:
    fields = {
        "user_id": INVENTED_USER,
        "doc_id": FILE_ID,
        "doc_type": "file",
        "operation": "index",
        "modified_at": 0,
        "file_path": None,
        "etag": "etag-1",
    }
    fields.update(overrides)
    return DocumentTask(**fields)


def _patch_process_document(mocker, index_side_effect) -> None:
    mocker.patch.object(
        processor, "get_qdrant_client", AsyncMock(return_value=MagicMock())
    )
    mocker.patch.object(
        processor,
        "_discover_tagged_files",
        AsyncMock(
            return_value=[
                {
                    "id": int(FILE_ID),
                    "path": INVENTED_PATH,
                    "etag": "etag-1",
                    "size": 1234,
                    "_index_mode": "hybrid",
                }
            ]
        ),
    )
    mocker.patch.object(
        processor, "_filter_by_file_access", AsyncMock(side_effect=lambda _c, f, _s: f)
    )
    mocker.patch.object(processor, "allowed_doc_types", AsyncMock(return_value=None))
    mocker.patch.object(
        processor, "_index_document", AsyncMock(side_effect=index_side_effect)
    )
    mocker.patch.object(
        processor, "record_index_failure", AsyncMock(return_value=False)
    )


class _TraceIdHandler(logging.Handler):
    """Records the active span's trace id for each record, at emit time."""

    def __init__(self) -> None:
        super().__init__(level=logging.DEBUG)
        self.seen: list[tuple[logging.LogRecord, int]] = []

    def emit(self, record: logging.LogRecord) -> None:
        trace_id = trace.get_current_span().get_span_context().trace_id
        self.seen.append((record, trace_id))


# --- logs ------------------------------------------------------------------


async def test_process_document_logs_hold_no_tenant_data(mocker, caplog, exporter):
    caplog.set_level(logging.DEBUG, logger=_LOGGERS[0])
    _patch_process_document(mocker, RuntimeError("parser exploded"))

    with pytest.raises(RuntimeError):
        await processor.process_document(_file_task(), MagicMock(), max_retries=1)

    _assert_records_clean(caplog.records)
    _assert_carries_file_id(caplog.records, "Tag reconcile: indexing")
    reconcile = next(
        r for r in caplog.records if "Tag reconcile: indexing" in r.getMessage()
    )
    assert reconcile.file_id == int(FILE_ID)
    assert reconcile.file_ext == "pdf"


async def test_process_document_skip_and_delete_logs_hold_no_user(mocker, caplog):
    caplog.set_level(logging.DEBUG, logger=_LOGGERS[0])
    mocker.patch.object(
        processor, "get_qdrant_client", AsyncMock(return_value=MagicMock())
    )
    mocker.patch.object(
        processor, "allowed_doc_types", AsyncMock(return_value=frozenset({"note"}))
    )
    mocker.patch.object(processor, "release_document_for_user", AsyncMock())
    mocker.patch.object(processor, "clear_dead_letter", AsyncMock())

    # Index of an admin-disabled type, then a delete.
    await processor.process_document(
        _file_task(file_path=INVENTED_PATH), MagicMock(), max_retries=1
    )
    await processor.process_document(
        _file_task(operation="delete", file_path=INVENTED_PATH),
        MagicMock(),
        max_retries=1,
    )

    messages = [r.getMessage() for r in caplog.records]
    assert any("disabled by admin" in m for m in messages), messages
    assert any(m.startswith("Deleted file_") for m in messages), messages
    _assert_records_clean(caplog.records)


async def test_empty_download_logs_hold_no_path(caplog):
    caplog.set_level(logging.DEBUG, logger=_LOGGERS[0])
    source = MagicMock(size=0)

    processor.empty_download_result(
        _file_task(file_path=INVENTED_PATH, size_bytes=None), source, INVENTED_PATH
    )
    with pytest.raises(Exception, match="scanner saw 10 bytes") as excinfo:
        processor.empty_download_result(
            _file_task(file_path=INVENTED_PATH, size_bytes=10), source, INVENTED_PATH
        )

    assert_no_leak(str(excinfo.value), *SECRETS)
    _assert_records_clean(caplog.records)
    _assert_carries_file_id(caplog.records, "no bytes")
    _assert_carries_file_id(caplog.records, "Empty download")


async def test_parse_tier_escalation_log_holds_no_file_name(mocker, caplog):
    from nextcloud_mcp_server.document_processors.escalation import EscalateError

    caplog.set_level(logging.DEBUG, logger=_LOGGERS[0])
    source = MagicMock(content_type="image/png", filename=INVENTED_PATH)
    mocker.patch("nextcloud_mcp_server.vector.processor.record_document_escalation")

    with pytest.raises(EscalateError):
        await processor._parse_pdf_tier(
            MagicMock(), source, "fast", MagicMock(), options={"doc_id": FILE_ID}
        )

    _assert_records_clean(caplog.records)
    _assert_carries_file_id(caplog.records, "Escalating")


def _patch_scan(mocker) -> MagicMock:
    mocker.patch.object(
        scanner, "get_last_indexed_timestamp", AsyncMock(return_value=None)
    )
    mocker.patch.object(
        scanner, "get_qdrant_client", AsyncMock(return_value=MagicMock())
    )
    mocker.patch.object(scanner, "_scroll_doc_ids", AsyncMock(return_value=set()))

    async def _no_points(*_a, **_k):
        return
        yield

    mocker.patch.object(scanner, "_iter_all_points", _no_points)
    mocker.patch.object(
        scanner, "_get_enabled_apps_or_none", AsyncMock(return_value=None)
    )
    mocker.patch.object(scanner, "allowed_doc_types", AsyncMock(return_value=None))
    mocker.patch.object(
        scanner, "_enqueue_deletes_for_disabled_types", AsyncMock(return_value=0)
    )
    # Only files are scanned; every other app is skipped.
    mocker.patch.object(scanner, "_should_scan", return_value=False)
    mocker.patch.object(scanner, "_log_scan_skip", AsyncMock())
    mocker.patch.object(
        scanner,
        "_discover_tagged_files",
        AsyncMock(
            return_value=[
                {
                    "id": int(FILE_ID),
                    "path": INVENTED_PATH,
                    "etag": "etag-1",
                    "size": 1234,
                    "content_type": "application/pdf",
                    "last_modified_timestamp": 100,
                    "_index_mode": "hybrid",
                }
            ]
        ),
    )
    mocker.patch.object(
        scanner, "_filter_by_file_access", AsyncMock(side_effect=lambda _c, f, _s: f)
    )
    mocker.patch.object(
        scanner, "_local_mode_file_snapshot", AsyncMock(return_value=None)
    )
    store = MagicMock()
    store.upsert = AsyncMock(side_effect=RuntimeError("db down"))
    mocker.patch.object(
        scanner.DocumentPathStore, "shared", AsyncMock(return_value=store)
    )
    mocker.patch.object(scanner, "claim_existing_index", AsyncMock(return_value=False))
    mocker.patch.object(scanner, "is_dead_lettered", AsyncMock(return_value=False))
    # A real point, unchanged, indexed keyword-only: the scan re-queues it for
    # the hybrid tag ("index mode changed").
    mocker.patch.object(
        scanner,
        "query_document_metadata",
        AsyncMock(
            return_value={
                "modified_at": 100,
                "is_placeholder": False,
                "index_mode": "keyword",
            }
        ),
    )
    mocker.patch.object(scanner, "write_placeholder_point", AsyncMock())
    mocker.patch.dict(
        scanner._potentially_deleted, {(INVENTED_USER, FILE_ID, "file"): 1.0}
    )
    send_stream = MagicMock()
    send_stream.send = AsyncMock()
    return send_stream


async def test_scan_user_documents_logs_hold_no_tenant_data(mocker, caplog, exporter):
    caplog.set_level(logging.DEBUG, logger=_LOGGERS[0])
    send_stream = _patch_scan(mocker)

    await scanner.scan_user_documents(INVENTED_USER, send_stream, MagicMock())

    send_stream.send.assert_awaited_once()
    _assert_records_clean(caplog.records)
    for fragment in ("Per-user path upsert failed", "reappeared", "index mode changed"):
        _assert_carries_file_id(caplog.records, fragment)


# --- spans -----------------------------------------------------------------


def _assert_span_clean(span) -> None:
    assert "vector_sync.user_id" not in span.attributes
    for key, value in span.attributes.items():
        assert INVENTED_USER not in str(value), (key, value)
        assert FILE_NAME_TOKEN.search(str(value)) is None, (key, value)


async def test_process_document_span_has_no_user_id(mocker, exporter):
    _patch_process_document(mocker, None)

    await processor.process_document(
        _file_task(file_path=INVENTED_PATH), MagicMock(), max_retries=1
    )

    (span,) = [
        s
        for s in exporter.get_finished_spans()
        if s.name == "vector_sync.process_document"
    ]
    _assert_span_clean(span)
    assert span.attributes["vector_sync.doc_id"] == FILE_ID
    assert span.attributes["vector_sync.doc_type"] == "file"
    assert span.attributes["vector_sync.operation"] == "process"


async def test_scan_user_documents_span_has_no_user_id(mocker, exporter):
    send_stream = _patch_scan(mocker)

    await scanner.scan_user_documents(INVENTED_USER, send_stream, MagicMock())

    (span,) = [
        s
        for s in exporter.get_finished_spans()
        if s.name == "vector_sync.scan_user_documents"
    ]
    _assert_span_clean(span)
    assert span.attributes["vector_sync.operation"] == "scan"
    assert "vector_sync.scan_id" in span.attributes


# --- traceability ----------------------------------------------------------


class _IndexBoom(Exception):
    pass


async def test_failure_line_carries_ids_and_the_span_trace_id(mocker, exporter):
    _patch_process_document(mocker, _IndexBoom("could not index"))
    handler = _TraceIdHandler()
    proc_logger = logging.getLogger(processor.__name__)
    proc_logger.addHandler(handler)
    old_level = proc_logger.level
    proc_logger.setLevel(logging.DEBUG)
    try:
        with pytest.raises(_IndexBoom):
            await processor.process_document(
                _file_task(file_path=INVENTED_PATH), MagicMock(), max_retries=1
            )
    finally:
        proc_logger.removeHandler(handler)
        proc_logger.setLevel(old_level)

    failures = [(r, tid) for r, tid in handler.seen if r.levelno >= logging.WARNING]
    assert len(failures) == 1, [r.getMessage() for r, _ in failures]
    record, trace_id = failures[0]
    message = record.getMessage()
    for part in (FILE_ID, "file", "operation=index", "_IndexBoom"):
        assert part in message, message
    assert record.doc_id == FILE_ID
    assert record.doc_type == "file"
    assert record.operation == "index"
    assert record.error_class == "_IndexBoom"
    for text in _record_texts(record):
        assert_no_leak(text, *SECRETS)

    (span,) = [
        s
        for s in exporter.get_finished_spans()
        if s.name == "vector_sync.process_document"
    ]
    assert trace_id != 0
    assert trace_id == span.context.trace_id


async def test_setup_failure_also_leaves_one_failure_line(mocker, exporter, caplog):
    caplog.set_level(logging.DEBUG, logger=_LOGGERS[0])
    mocker.patch.object(
        processor,
        "get_qdrant_client",
        AsyncMock(side_effect=ConnectionError("qdrant unreachable")),
    )

    with pytest.raises(ConnectionError):
        await processor.process_document(
            _file_task(operation="delete", file_path=INVENTED_PATH), MagicMock()
        )

    failures = [r for r in caplog.records if r.levelno >= logging.WARNING]
    assert len(failures) == 1
    assert failures[0].error_class == "ConnectionError"
    assert failures[0].operation == "delete"
    assert failures[0].doc_id == FILE_ID
    _assert_records_clean(caplog.records)
