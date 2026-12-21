"""Document-pipeline log lines name files by id and extension only (Deck card #2362).

Each case drives a real log call of the pipeline with an invented user, folder
and file name, and checks every captured record's message and ``extra``
fields: none of the invented values, no file-name token (C1), and the file id
where the caller knows it.
"""

from __future__ import annotations

import logging
from types import SimpleNamespace

import httpx2
import pytest

from nextcloud_mcp_server.document_processors.ocr import OcrProcessor
from nextcloud_mcp_server.document_processors.pymupdf import PyMuPDFProcessor
from nextcloud_mcp_server.document_processors.registry import ProcessorRegistry
from nextcloud_mcp_server.server import webdav as server_webdav
from nextcloud_mcp_server.vector import processor, scanner
from nextcloud_mcp_server.vector.scanner import DocumentTask
from tests.unit._leak_patterns import assert_no_leak

pytestmark = pytest.mark.unit

USER = "invented-user-7"
FOLDER = "Invented Folder"
FILE = "Quarterly report - long title.pdf"
PATH = f"/{FOLDER}/Sub Folder/{FILE}"
SECRETS = (USER, FOLDER, "Sub Folder", FILE, "Quarterly")

# Built-in LogRecord attributes; everything else on a record came from extra=.
_BUILTIN = set(vars(logging.makeLogRecord({}))) | {"message", "asctime"}


def _check(caplog, *, file_id: int | None) -> None:
    records = [r for r in caplog.records if r.name.startswith("nextcloud_mcp_server")]
    assert records, "the driven code logged nothing"
    for record in records:
        extra = {k: v for k, v in vars(record).items() if k not in _BUILTIN}
        assert_no_leak(f"{record.getMessage()} {extra!r}", *SECRETS)
    if file_id is not None:
        assert any(f"file_id={file_id}" in r.getMessage() for r in records)


async def test_scanner_tagged_discovery(mocker, caplog):
    settings = mocker.MagicMock()
    settings.vector_sync_tag = "vector-index"
    settings.vector_sync_keyword_tag = "vector-keyword"
    settings.indexable_mime_types = ("application/pdf",)
    row = {"id": 4711, "path": PATH, "etag": "e"}
    nc = mocker.MagicMock()
    nc.find_files_by_tag = mocker.AsyncMock(
        side_effect=[
            [dict(row)],
            [dict(row), {"id": 4712, "path": f"/{FOLDER}/b.docx"}],
        ]
    )

    with caplog.at_level(logging.DEBUG, logger=scanner.__name__):
        await scanner._discover_tagged_files(nc, settings)

    _check(caplog, file_id=4711)


def test_processor_empty_download(caplog):
    task = DocumentTask(
        user_id=USER,
        doc_id="4711",
        doc_type="file",
        operation="index",
        modified_at=0,
        file_path=PATH,
    )

    with caplog.at_level(logging.DEBUG, logger=processor.__name__):
        result = processor.empty_download_result(task, SimpleNamespace(size=0), PATH)

    assert result is not None
    _check(caplog, file_id=4711)


async def test_server_webdav_vanished_revision(mocker, caplog):
    request = httpx2.Request(
        "GET", f"https://cloud.example.test/remote.php/dav/files/{USER}{PATH}"
    )
    client = mocker.MagicMock()
    client.webdav.stream_to_file = mocker.AsyncMock(
        side_effect=httpx2.HTTPStatusError(
            f"Not found for url {request.url}",
            request=request,
            response=httpx2.Response(404, request=request),
        )
    )

    with caplog.at_level(logging.DEBUG, logger=server_webdav.__name__):
        result = await server_webdav._read_revision(
            client, PATH, 4711, {"size": 10, "is_current": True}, None
        )

    assert result == (None, None, "changed_during_read")
    _check(caplog, file_id=4711)


def test_registry_oversize_guard(mocker, caplog):
    settings = mocker.MagicMock(document_max_pdf_size_mb=1)

    with caplog.at_level(
        logging.DEBUG, logger="nextcloud_mcp_server.document_processors"
    ):
        result = ProcessorRegistry().oversize_result_for_size(
            5 * 1024 * 1024, PATH, settings
        )

    assert result is not None and not result.success
    _check(caplog, file_id=None)


async def test_pymupdf_unreadable_pdf(caplog):
    with caplog.at_level(
        logging.DEBUG, logger="nextcloud_mcp_server.document_processors"
    ):
        result = await PyMuPDFProcessor(extract_images=False).process(
            b"%PDF-1.7 not really a pdf", "application/pdf", filename=FILE
        )

    assert not result.success
    _check(caplog, file_id=None)


async def test_ocr_empty_document(caplog):
    with caplog.at_level(
        logging.DEBUG, logger="nextcloud_mcp_server.document_processors"
    ):
        result = await OcrProcessor().process(b"", "application/pdf", filename=PATH)

    assert not result.success
    _check(caplog, file_id=None)
