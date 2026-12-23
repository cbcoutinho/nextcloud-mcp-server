"""The text of a file, read from Nextcloud now. Needs no index.

For features that look at a document once, such as proposing a file name. Runs
the same parse pipeline as ``nc_webdav_read_file``, OCR included.
"""

import contextlib
import logging
from dataclasses import dataclass

import anyio.to_thread
import pymupdf
from nextcloud_client import NextcloudClient

from nextcloud_mcp_server.config import Settings, get_settings
from nextcloud_mcp_server.document_processors._isolation import (
    PdfParseFailed,
    slice_pdf_pages,
)
from nextcloud_mcp_server.document_processors._native_locks import pymupdf_serialized
from nextcloud_mcp_server.document_processors.classifier import classify_from_text
from nextcloud_mcp_server.document_processors.pypdfium2_fast import _extract
from nextcloud_mcp_server.document_source import (
    DocumentSource,
    SpooledDocumentSource,
    spool_target,
)
from nextcloud_mcp_server.utils.document_parser import (
    is_parseable_document,
    parse_document_source,
    summarize_parse,
)
from nextcloud_mcp_server.vector.spool import download_ceiling, spooled_document

logger = logging.getLogger(__name__)

_TEXT_BYTES = 200_000


@dataclass(frozen=True)
class FileText:
    text: str
    etag: str | None
    note: str = ""  # why the text is missing or incomplete


def _page_count(path: str) -> int:
    with pymupdf_serialized(), pymupdf.open(path, filetype="pdf") as doc:
        return doc.page_count


async def _first_pages(path: str, max_pages: int, settings: Settings) -> str | None:
    """The text layer of the first pages, or None when it needs the full pipeline
    (scanned, garbled or unreadable), judged as the pipeline judges it."""
    try:
        text, meta = await anyio.to_thread.run_sync(
            _extract, path, settings.document_parse_page_window, max_pages
        )
    except Exception:
        logger.warning("Reading the first pages directly failed", exc_info=True)
        return None
    judged = classify_from_text(
        text,
        meta["page_boundaries"],
        min_text_quality=settings.document_ocr_min_text_quality,
        min_page_chars=settings.document_ocr_min_page_chars,
        page_fraction=settings.document_ocr_page_fraction,
        glyph_corruption_ratio=settings.document_glyph_corruption_ratio,
    )
    return text if judged.recommended_tier == "fast" else None


async def read_file_text(
    nc: NextcloudClient, path: str, *, max_pages: int = 5
) -> FileText:
    """The file's text; a PDF's first ``max_pages`` only. The caller checks
    the file access policy. An unreadable file is empty text with a note."""
    settings = get_settings()
    async with spooled_document(
        nc,
        path,
        spool_dir=settings.document_spool_dir,
        max_bytes=download_ceiling(settings),
    ) as source:
        media = source.content_type.split(";")[0].strip().lower()
        if media.startswith("text/"):
            with source.open() as f:
                text = f.read(_TEXT_BYTES).decode("utf-8", errors="replace")
            return FileText(text, source.etag)
        if not is_parseable_document(media):
            return FileText("", source.etag, f"no text can be read from {media}")
        with contextlib.ExitStack() as scratch:
            parse: DocumentSource = source
            if media == "application/pdf":
                try:
                    pages = await anyio.to_thread.run_sync(
                        _page_count, str(source.path())
                    )
                except pymupdf.FileDataError:
                    return FileText("", source.etag, "the PDF could not be opened")
            # Slicing starts a process, which takes seconds, so only when the
            # first pages of a long PDF have no usable text layer.
            if media == "application/pdf" and pages > max_pages:
                text = await _first_pages(str(source.path()), max_pages, settings)
                if text is not None:
                    return FileText(text, source.etag)
                target = scratch.enter_context(
                    spool_target(settings.document_spool_dir)
                )
                try:
                    await slice_pdf_pages(
                        str(source.path()),
                        str(target),
                        1,
                        max_pages,
                        timeout_seconds=settings.document_parse_timeout_seconds,
                        mem_limit_mb=settings.document_parse_mem_limit_mb,
                        process_slots=settings.document_parse_process_slots,
                    )
                except PdfParseFailed:
                    return FileText("", source.etag, "the PDF could not be opened")
                parse = SpooledDocumentSource(
                    spool_path=target, content_type=media, filename=source.filename
                )
            result = await parse_document_source(parse)
            summary = summarize_parse(result, settings)
        text = result.text if summary.status == "parsed" else ""
        return FileText(text, source.etag, " ".join(summary.notes))
