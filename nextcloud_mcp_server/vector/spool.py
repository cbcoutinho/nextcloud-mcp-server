"""Spooled document downloads for the ingest path.

``read_file`` buffers a whole WebDAV response, so peak memory scaled with
document size: a 531 MB PDF OOMKilled a fast-tier worker mid-download, before
its size was ever evaluated. Streaming the body to a local file instead keeps
resident memory at one chunk regardless of how large the document is.

Lives in ``vector`` rather than ``document_processors`` because it needs the
Nextcloud client, and ``document_processors`` must not import ``vector`` (see
the layering note in ``document_processors/escalation.py``).
"""

from __future__ import annotations

import logging
from collections.abc import AsyncGenerator
from contextlib import asynccontextmanager
from typing import Any

from nextcloud_client.log_safety import describe_file

from nextcloud_mcp_server.document_source import (
    SpooledDocumentSource,
    spool_target,
)

logger = logging.getLogger(__name__)


@asynccontextmanager
async def spooled_document(
    nc_client: Any,  # NextcloudClient; typed loosely to avoid a client import
    file_path: str,
    *,
    spool_dir: str | None = None,
    max_bytes: int | None = None,
) -> AsyncGenerator[SpooledDocumentSource]:
    """Stream ``file_path`` to a spool file and yield it as a document source.

    The block owns the spool for its whole duration and removes it on exit,
    success or failure. Callers must therefore keep everything that touches the
    document -- parse, chunking, embedding, bbox extraction -- inside the block;
    nothing may hold the path afterwards.

    ``max_bytes`` aborts the transfer once the limit is exceeded. This is the
    guard that still holds when ``Content-Length`` is absent or untrue: the
    pre-flight size gate can only act on what the server advertised at scan
    time, whereas this acts on what actually arrives.
    """
    with spool_target(spool_dir) as target:
        written, content_type, etag = await nc_client.webdav.stream_to_file(
            file_path, target, max_bytes=max_bytes
        )
        logger.debug(
            "Spooled %s to %s (%s bytes, %s)",
            describe_file(None, file_path),
            target,
            written,
            content_type,
        )
        yield SpooledDocumentSource(
            spool_path=target,
            content_type=content_type,
            filename=file_path,
            _size=written,
            etag=etag,
        )


def download_ceiling(settings: Any) -> int | None:
    """Hard byte ceiling for a streamed download, or ``None`` when uncapped.

    The pre-flight gate acts on the size the server advertised at scan time;
    this acts on what actually arrives, so it still holds when Content-Length is
    absent or wrong. Sized generously above the parse cap -- its job is to stop
    a runaway transfer filling the spool volume, not to duplicate the cap.

    Lives here rather than in ``vector.processor`` so an interactive caller (the
    ``nc_webdav_read_file`` tool) can spool a document under the same ceiling
    without importing the ingest/procrastinate stack.
    """
    max_pdf_mb = settings.document_max_pdf_size_mb
    if not max_pdf_mb or max_pdf_mb <= 0:
        return None
    return int(max_pdf_mb * 1024 * 1024 * 2)
