"""The document pipeline logs a file by id and extension, never by name (#2362).

Each test drives a failure or escalation path of ``document_processors.registry``,
``document_processors.pymupdf``, ``document_processors.ocr`` or
``server.webdav`` with an invented file name, path and user, then checks every
captured record: the formatted message and every attribute value must hold
none of the invented values and no file-name token, and the message must name
the file by ``file_id=``.
"""

import logging
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock, patch

import anyio
import pytest
from mcp.server.mcpserver import MCPServer

from nextcloud_mcp_server.document_processors import ocr
from nextcloud_mcp_server.document_processors import registry as reg_mod
from nextcloud_mcp_server.document_processors.base import (
    DocumentProcessor,
    ProcessingResult,
)
from nextcloud_mcp_server.document_processors.pymupdf import PyMuPDFProcessor
from nextcloud_mcp_server.document_processors.registry import ProcessorRegistry
from nextcloud_mcp_server.document_source import SpooledDocumentSource
from nextcloud_mcp_server.server.webdav import configure_webdav_tools
from tests.unit._tenant_data import (
    FILE_NAME_TOKEN,
    INVENTED_FILE,
    INVENTED_PATH,
    INVENTED_USER,
    assert_no_leak,
)

pytestmark = pytest.mark.unit

FILE_ID = 4711


def _check_records(records: list[logging.LogRecord], expect: str) -> None:
    """No record leaks; at least one message carries ``expect`` (``file_id=..``)."""
    assert records, "no log records were captured"
    for record in records:
        message = record.getMessage()
        assert_no_leak(message, INVENTED_FILE, INVENTED_PATH)
        for key, value in record.__dict__.items():
            if key in {"msg", "args"}:
                continue  # covered by the formatted message
            text = repr(value)
            assert_no_leak(text, INVENTED_FILE, INVENTED_PATH)
            assert FILE_NAME_TOKEN.search(text) is None, (key, text)
    assert any(expect in r.getMessage() for r in records), [
        r.getMessage() for r in records
    ]


# --- registry ---------------------------------------------------------------


class _Fake(DocumentProcessor):
    def __init__(self, name: str, tier: str, text: str = "", success: bool = True):
        self._name = name
        self._tier = tier
        self._text = text
        self._success = success

    @property
    def name(self) -> str:
        return self._name

    @property
    def tier(self) -> str:
        return self._tier

    @property
    def supported_mime_types(self) -> set[str]:
        return {"application/pdf"}

    async def process(
        self, content, content_type, filename=None, options=None, progress_callback=None
    ):
        bounds = [{"page": 1, "start_offset": 0, "end_offset": len(self._text)}]
        return ProcessingResult(
            text=self._text,
            metadata={"page_count": 1, "page_boundaries": bounds},
            processor=self._name,
            success=self._success,
        )

    async def health_check(self) -> bool:
        return True


def _registry_settings(**overrides: Any) -> SimpleNamespace:
    values = {
        "document_tier1_engine": "pypdfium2",
        "document_classify_enabled": True,
        "document_ocr_enabled": True,
        "document_ocr_model": "mistral/mistral-ocr-latest",
        "document_ocr_min_text_quality": 0.5,
        "document_ocr_page_fraction": 0.5,
        "document_ocr_min_page_chars": 16,
        "document_ocr_detect_scanned": False,
        "document_glyph_corruption_ratio": 0.02,
        "document_max_pdf_size_mb": 0.0,
        "document_ocr_mode": "sync",
    }
    values.update(overrides)
    return SimpleNamespace(**values)


async def test_registry_escalation_and_failed_ocr_log_no_file_name(monkeypatch, caplog):
    monkeypatch.setattr(reg_mod, "get_settings", lambda: _registry_settings())
    r = ProcessorRegistry()
    r.register(_Fake("fast", "fast", text=""), priority=20)
    r.register(_Fake("ocr", "ocr", success=False), priority=5)
    caplog.set_level(logging.DEBUG, logger=reg_mod.__name__)

    await r.process(
        b"%PDF-1.7",
        "application/pdf",
        filename=INVENTED_FILE,
        options={"doc_id": str(FILE_ID), "user_id": INVENTED_USER},
    )

    records = [r for r in caplog.records if r.name == reg_mod.__name__]
    messages = [r.getMessage() for r in records]
    assert any(m.startswith("Escalating file_id=none ext=pdf") for m in messages)
    assert any("did not succeed for file_id=none ext=pdf" in m for m in messages)
    # The per-processor line has the id from the options.
    _check_records(records, f"file_id={FILE_ID} ext=pdf")


async def test_registry_oversize_logs_no_file_name(monkeypatch, caplog):
    monkeypatch.setattr(
        reg_mod,
        "get_settings",
        lambda: _registry_settings(document_max_pdf_size_mb=0.000001),
    )
    r = ProcessorRegistry()
    r.register(_Fake("fast", "fast", text="x"), priority=20)
    caplog.set_level(logging.DEBUG, logger=reg_mod.__name__)

    result = await r.process(b"%PDF-1.7", "application/pdf", filename=INVENTED_PATH)

    assert result.metadata["parse_failed_reason"] == "oversize"
    _check_records(caplog.records, "file_id=none ext=pdf")


# --- pymupdf ----------------------------------------------------------------


async def test_pymupdf_unreadable_document_logs_no_file_name(tmp_path, mocker, caplog):
    stub = SimpleNamespace(
        document_markdown_max_pages=150,
        document_pdf_graphics_limit=1000,
        document_parse_timeout_seconds=120.0,
        document_parse_mem_limit_mb=1536,
        document_parse_page_window=100,
        document_parse_process_slots=2,
    )
    mocker.patch(
        "nextcloud_mcp_server.document_processors.pymupdf.get_settings",
        return_value=stub,
    )
    spool = tmp_path / "nc-ingest-zeroes.bin"
    spool.write_bytes(b"\0" * 4096)
    source = SpooledDocumentSource(
        spool_path=spool, content_type="application/pdf", filename=INVENTED_FILE
    )
    caplog.set_level(logging.DEBUG, logger="nextcloud_mcp_server.document_processors")

    result = await PyMuPDFProcessor().process_source(
        source, {"doc_id": FILE_ID, "user_id": INVENTED_USER}
    )

    assert result.metadata["parse_failed_reason"] == "unreadable"
    _check_records(caplog.records, f"file_id={FILE_ID} ext=pdf")


# --- ocr --------------------------------------------------------------------


def _ocr_settings() -> SimpleNamespace:
    return SimpleNamespace(
        document_ocr_provider="auto",
        document_ocr_model="mistral/mistral-ocr-latest",
        document_ocr_timeout_seconds=180.0,
        document_ocr_mode="sync",
    )


@pytest.mark.parametrize(
    ("options", "expect"),
    [
        ({"doc_id": str(FILE_ID), "user_id": INVENTED_USER}, f"file_id={FILE_ID}"),
        (None, "file_id=none ext=pdf"),
    ],
)
async def test_ocr_backend_failure_logs_no_file_name(
    monkeypatch, caplog, options, expect
):
    class _BoomBackend:
        async def ocr(self, content, mime_type):
            raise RuntimeError("api down")

    monkeypatch.setattr(ocr, "get_settings", _ocr_settings)
    monkeypatch.setattr(ocr, "build_ocr_backend", lambda s, **kw: _BoomBackend())
    caplog.set_level(logging.DEBUG, logger=ocr.__name__)

    result = await ocr.OcrProcessor().process(
        b"%PDF-1.7", "application/pdf", filename=INVENTED_PATH, options=options
    )

    assert result.success is False
    _check_records(caplog.records, expect)


async def test_ocr_empty_document_logs_no_file_name(caplog):
    caplog.set_level(logging.DEBUG, logger=ocr.__name__)

    result = await ocr.OcrProcessor().process(
        b"", "application/pdf", filename=INVENTED_FILE
    )

    assert result.success is False
    _check_records(caplog.records, "file_id=none ext=pdf")


# --- server.webdav ----------------------------------------------------------


async def test_webdav_read_parse_failure_logs_no_path(mocker, caplog):
    client = SimpleNamespace(webdav=AsyncMock())

    async def stream_to_file(path, dest, *, max_bytes=None):
        await anyio.lowlevel.checkpoint()
        dest.write_bytes(b"%PDF-1.7 body")
        return 13, "application/pdf", "etag-1"

    client.webdav.stream_to_file = AsyncMock(side_effect=stream_to_file)
    client.webdav.get_fileid = AsyncMock(return_value=str(FILE_ID))

    async def get_client(ctx):
        return client

    async def excluded(*_, **__):
        return set()

    module = "nextcloud_mcp_server.server.webdav"
    mocker.patch(f"{module}.get_client", side_effect=get_client)
    mocker.patch(f"{module}.get_excluded_file_paths", side_effect=excluded)
    mocker.patch(f"{module}.astrolabe_browser_base", return_value="https://cloud.test")
    mocker.patch(
        f"{module}.get_settings",
        return_value=SimpleNamespace(
            document_read_timeout_seconds=None,
            document_spool_dir=None,
            document_max_pdf_size_mb=50.0,
            document_markdown_max_pages=150,
            document_parse_timeout_seconds=120.0,
            document_parse_mem_limit_mb=1536,
            document_parse_process_slots=2,
            webdav_write_max_mb=50.0,
        ),
    )
    mocker.patch(
        "nextcloud_mcp_server.utils.document_parser.is_parseable_document",
        return_value=True,
    )
    mocker.patch(
        "nextcloud_mcp_server.utils.document_parser.parse_document_source",
        side_effect=RuntimeError(f"cannot parse {INVENTED_PATH} of {INVENTED_USER}"),
    )

    mcp = MCPServer(name="test-webdav-logs")
    configure_webdav_tools(mcp)
    tools = {t.name: t for t in mcp._tool_manager.list_tools()}
    ctx = SimpleNamespace(
        request_context=SimpleNamespace(), report_progress=AsyncMock()
    )
    caplog.set_level(logging.DEBUG, logger=module)

    with patch(
        "nextcloud_mcp_server.auth.scope_authorization.get_settings",
        return_value=SimpleNamespace(enable_login_flow=False),
    ):
        result = await tools["nc_webdav_read_file"].fn(path=INVENTED_PATH, ctx=ctx)

    assert result.parse_status == "failed"
    records = [r for r in caplog.records if r.name == module]
    messages = [r.getMessage() for r in records]
    assert f"Failed to parse document file_id={FILE_ID} ext=pdf (RuntimeError)" in (
        messages
    )
    _check_records(records, f"file_id={FILE_ID} ext=pdf")
