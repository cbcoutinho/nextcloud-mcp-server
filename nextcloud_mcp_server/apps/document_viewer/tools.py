"""MCP Apps document viewer.

Tools bound to ``ui://nextcloud-mcp/document-viewer.html``: open a file with its
indexed chunk geometry (optionally staging proposed redactions), and, app-only,
read its bytes, preview a typed list of changes (redactions today) in memory,
and save them as a NEW copy (etag-guarded, create-only; the original is never
changed). Geometry comes from the Qdrant payload (``chunk_bbox``,
``page_number``), never from server-side rasterising.
"""

import base64
import hashlib
import logging
import re
from pathlib import Path, PurePosixPath
from typing import Annotated, Any, Literal

from mcp.server.apps import ResourceCsp
from mcp.server.mcpserver import Context
from mcp.types import CallToolResult, TextContent
from nextcloud_client.log_safety import describe_file
from nextcloud_client.webdav import normalize_etag
from pydantic import Field
from qdrant_client.models import FieldCondition, Filter, MatchValue, Range

from nextcloud_mcp_server.apps import app_tool, inline_shared, register_view
from nextcloud_mcp_server.config import get_settings
from nextcloud_mcp_server.context import get_client
from nextcloud_mcp_server.document_processors.text import decode_text
from nextcloud_mcp_server.links import browser_base, file_url
from nextcloud_mcp_server.server.tag_exclusion import (
    file_access_policy,
    get_excluded_file_paths,
    is_path_excluded,
)
from nextcloud_mcp_server.utils.text_edit import (
    is_editable_text,
    normalize_content_type,
)
from nextcloud_mcp_server.vector.placeholder import (
    exclude_image_points,
    get_placeholder_filter,
)
from nextcloud_mcp_server.vector.qdrant_client import get_qdrant_client

logger = logging.getLogger(__name__)

_VIEWER_FILE = Path(__file__).with_name("view.html")
_VENDOR_DIR = Path(__file__).with_name("vendor") / "pdfjs"
# Whole-file cap for reading a text file in one piece; PDFs read in pages.
MAX_BYTES = 25 * 1024 * 1024
# shortcut: provisional per-call cap for paged reads; set it from the measured
# host result limits (ADR-043 open question 1, Deck card #1779).
READ_PAGE_BYTES = 2 * 1024 * 1024
# shortcut: provisional per-call cap for text pages, in characters; #1779 as above.
READ_TEXT_CHARS = 1_000_000
# Astrolabe validates chunk_index against the same bound.
MAX_CHUNK_INDEX = 1_000_000
# Chunks per page of the passage list; the view fetches the rest (ADR-043 §5).
PAGE_CHUNKS = 1000
# _viewer_html is defined below; the lambda defers the lookup to server start.
VIEWER_URI = register_view(
    "ui://nextcloud-mcp/document-viewer.html",
    lambda: _viewer_html(),
    title="Document viewer",
    # pdf.js is inlined from vendor/pdfjs (see its README). cdnjs stays declared
    # for the fallback, a vendored file missing or off its pin, on hosts that
    # honour it.
    csp=ResourceCsp(resource_domains=["https://cdnjs.cloudflare.com"]),
)


async def _resolve(ctx: Context, file_id: int) -> tuple[Any, dict[str, Any]]:
    """The client plus the file's row; raises if the user can't reach it.

    Also refuses a file that ``EXCLUDED_TAGS`` hides from the MCP tools, as
    ``nc_webdav_read_file`` does. A file mounted at several paths is refused
    when any of them is excluded. The message names only the id, so a denial
    gives away no path. It raises ``ValueError``, which the tools that report
    errors as results already turn into one.
    """
    client = await get_client(ctx)
    rows = await client.webdav.find_files_by_ids([file_id])
    if not rows:
        raise ValueError(f"File {file_id} not found or not accessible")
    # No requests when EXCLUDED_TAGS is empty: the lookup returns early.
    excluded = await get_excluded_file_paths(client.webdav)
    paths = [str(r.get("path", "")) for r in rows]
    if any(is_path_excluded(p, excluded) for p in paths):
        raise ValueError(
            f"Access denied: file {file_id} is tagged with an excluded tag"
        )
    # ALLOWED_TAGS: one allowed path is needed, and the answer for a file
    # outside the allowlist is the same as for a missing one.
    policy = await file_access_policy(client.webdav, excluded)
    if not policy.permits_any(paths):
        raise ValueError(f"File {file_id} not found or not accessible")
    return client, next(r for r, p in zip(rows, paths) if policy.permits(p))


def _result(text: str, structured: dict[str, Any]) -> CallToolResult:
    return CallToolResult(
        content=[TextContent(type="text", text=text)],
        structured_content=structured,
    )


@app_tool(
    VIEWER_URI,
    "files.read",
    title="Open Document",
    effect="read",
    # Any indexed file: a PDF renders as itself, anything else as its text.
    launch={"placement": "file_action", "label": "Open", "icon": "file-eye"},
)
async def open_document(
    ctx: Context,
    file_id: int,
    chunk_index: Annotated[int | None, Field(ge=0, le=MAX_CHUNK_INDEX)] = None,
    chunk_start: Annotated[int | None, Field(ge=0)] = None,
    chunk_end: Annotated[int | None, Field(ge=0)] = None,
) -> CallToolResult:
    """Open an indexed file in the document viewer with its chunk layout.

    Returns title, path, page count and one line per indexed chunk
    tagged with its chunk index and page, e.g. "[c3 p2] Some text".
    ``chunk_index`` marks the chunk to focus. Or pass ``chunk_start`` and
    ``chunk_end``, a chunk's character offsets as search results and citation
    links carry them. The server resolves them to the chunk. ``focus_chunk`` in
    the result is the focused chunk, or null when nothing matches. With both,
    ``chunk_index`` wins.
    """
    if (chunk_start is None) != (chunk_end is None):
        raise ValueError("Pass chunk_start and chunk_end together")
    client, row = await _resolve(ctx, file_id)
    info = await client.webdav.get_file_info(row["path"])
    if not info:
        logger.warning(
            "No file info for %s; opening without an etag",
            describe_file(file_id, row["path"]),
        )
    etag = normalize_etag((info or {}).get("etag"))
    focus = chunk_index
    if focus is None and chunk_start is not None and chunk_end is not None:
        focus = await _chunk_at(file_id, chunk_start, chunk_end)
    # The page holding the focus chunk comes first, wherever it sits.
    page_start = focus // PAGE_CHUNKS * PAGE_CHUNKS if focus is not None else 0
    first, chunks, next_cursor = await _chunk_page(file_id, page_start)
    if not chunks and page_start:
        # A focus past the last chunk (a stale link): list from the start, so
        # the title and page count still come from the index.
        page_start = 0
        first, chunks, next_cursor = await _chunk_page(file_id, 0)
    if not any(c["index"] == focus for c in chunks):
        focus = None
    path = row["path"]
    title = first.get("title") or PurePosixPath(path).name
    structured = {
        "file_id": file_id,
        "path": path,
        "title": title,
        "mime_type": row.get("content_type") or "",
        # How the view shows the file: pdf (pages), image, text, or null (no
        # preview, only the passages).
        "mode": _mode(row),
        "page_count": first.get("page_count"),
        "focus_chunk": focus,
        "chunks": chunks,
        # This page of chunks starts at chunk_page.start. The view fetches the
        # others with read_document_chunks, from cursor 0 until next is null.
        "chunk_page": {"start": page_start, "next": next_cursor},
        "etag": etag,
        # ADR-035 link to the file in Nextcloud; None without a browser base URL.
        "deep_link": file_url(browser_base(), file_id),
    }
    lines = _summary_lines(structured)
    if chunks and (page_start or next_cursor is not None):
        lines.append(
            f"Listed: chunks c{chunks[0]['index']} to c{chunks[-1]['index']} only. "
            "Pass chunk_index to list the page holding another chunk."
        )
    lines += [
        f"[c{c['index']} p{c['page']}] {' '.join(str(c['text']).split())[:120]}"
        for c in chunks
    ]
    return _result("\n".join(lines), structured)


def _conflict(current: str | None) -> CallToolResult:
    """The stale-etag error: the view tells it apart by ``conflict`` (ADR-043 §5)."""
    return CallToolResult(
        content=[
            TextContent(type="text", text="conflict: file changed since it was opened")
        ],
        structured_content={"conflict": True, "etag": current},
        is_error=True,
    )


def _is_pdf(row: dict[str, Any]) -> bool:
    mime = (row.get("content_type") or "").lower()
    return "pdf" in mime or str(row.get("path", "")).lower().endswith(".pdf")


def _is_image(row: dict[str, Any]) -> bool:
    return normalize_content_type(row.get("content_type")).startswith("image/")


def _mode(row: dict[str, Any]) -> Literal["pdf", "image", "text"] | None:
    """How the viewer shows the file. An SVG is an image here, not text."""
    if _is_pdf(row):
        return "pdf"
    if _is_image(row):
        return "image"
    if is_editable_text(row.get("content_type"), str(row.get("path", ""))):
        return "text"
    return None


def _summary_lines(sc: dict[str, Any]) -> list[str]:
    """The launch text's head: what the file is, where it lives, what's indexed."""
    lines = [sc["title"], f"Path: {sc['path']}"]
    if sc["deep_link"]:
        lines.append(f"Open in Nextcloud: {sc['deep_link']}")
    n = len(sc["chunks"])
    lines += [
        f"Pages: {sc['page_count'] or 'unknown'}",
        f"{n} indexed chunks" + ("" if n else f" ({_no_chunks_reason()})"),
    ]
    return lines


def _no_chunks_reason() -> str:
    if get_settings().vector_sync_enabled:
        return "file not indexed yet"
    return "no search index on this server"


_CHUNK_FIELDS = [
    "chunk_index",
    "chunk_start_offset",
    "chunk_end_offset",
    "page_number",
    "page_end",
    "page_count",
    "chunk_bbox",
    "excerpt",
    "title",
]


def _file_points(file_id: int, *conditions: Any) -> Filter:
    """One indexed file's points, narrowed by ``conditions``.

    Callers pass ``exclude_image_points()`` themselves, where the image-point
    guard test (ADR-042 §4) can see it.
    """
    return Filter(
        must=[
            get_placeholder_filter(),
            FieldCondition(key="doc_type", match=MatchValue(value="file")),
            FieldCondition(key="doc_id", match=MatchValue(value=str(file_id))),
            *conditions,
        ]
    )


async def _chunk_at(file_id: int, start: int, end: int) -> int | None:
    """The index of the chunk with exactly these offsets, or None.

    Only an exact match counts: after a re-index with different chunking a near
    match would focus the wrong passage, and None lets the view say the link is
    stale (ADR-043 §5). Points indexed without offsets never match.
    """
    if not get_settings().vector_sync_enabled:
        return None
    points, _ = await (await get_qdrant_client()).scroll(
        collection_name=get_settings().get_collection_name(),
        scroll_filter=_file_points(
            file_id,
            exclude_image_points(),
            FieldCondition(key="chunk_start_offset", match=MatchValue(value=start)),
            FieldCondition(key="chunk_end_offset", match=MatchValue(value=end)),
        ),
        limit=1,
        with_vectors=False,
        with_payload=["chunk_index"],
    )
    return (points[0].payload or {}).get("chunk_index") if points else None


async def _chunk_page(
    file_id: int, start: int
) -> tuple[dict[str, Any], list[dict[str, Any]], int | None]:
    """One page of a file's chunks: index ``start`` to ``start + PAGE_CHUNKS``.

    Returns the first chunk's payload, the page's chunks in index order, and
    the next page's cursor, or None after the last page. Without vector sync
    there is no index: no chunks, and the view renders the file without
    passage outlines (ADR-043 §2, problem 3).
    """
    if not get_settings().vector_sync_enabled:
        return {}, [], None
    qdrant = await get_qdrant_client()
    collection = get_settings().get_collection_name()
    end = start + PAGE_CHUNKS
    in_page = _file_points(
        file_id,
        exclude_image_points(),
        FieldCondition(key="chunk_index", range=Range(gte=start, lt=end)),
    )
    # Access was proven by _resolve; a deduplicated shared file can carry one
    # point per owner for the same chunk, so keep the first per chunk_index.
    # Those duplicates can overflow one scroll call, hence the loop.
    by_index: dict[int, dict[str, Any]] = {}
    offset = None
    while True:
        points, offset = await qdrant.scroll(
            collection_name=collection,
            scroll_filter=in_page,
            limit=PAGE_CHUNKS,
            offset=offset,
            with_vectors=False,
            with_payload=_CHUNK_FIELDS,
        )
        for p in points:
            payload = p.payload or {}
            by_index.setdefault(payload.get("chunk_index", -1), payload)
        if offset is None:
            break
    later, _ = await qdrant.scroll(
        collection_name=collection,
        scroll_filter=_file_points(
            file_id,
            exclude_image_points(),
            FieldCondition(key="chunk_index", range=Range(gte=end)),
        ),
        limit=1,
        with_vectors=False,
        with_payload=False,
    )
    chunks = [
        {
            "index": i,
            "page": pl.get("page_number"),
            "page_end": pl.get("page_end"),
            "start": pl.get("chunk_start_offset"),
            "end": pl.get("chunk_end_offset"),
            "bboxes": pl.get("chunk_bbox") or [],
            "text": pl.get("excerpt") or "",
        }
        for i, pl in sorted(by_index.items())
    ]
    # A sparse index can make the next page empty. The view then just makes one
    # more call, and the page after it ends the walk.
    return next(iter(by_index.values()), {}), chunks, end if later else None


@app_tool(
    VIEWER_URI,
    "files.read",
    visibility=["app"],
    title="Read Document Chunks",
    effect="read",
)
async def read_document_chunks(
    ctx: Context,
    file_id: int,
    cursor: Annotated[int, Field(ge=0, le=MAX_CHUNK_INDEX)] = 0,
) -> CallToolResult:
    """Return one page of a file's indexed chunks, from chunk index ``cursor``.

    ``next_cursor`` is the cursor of the following page, or null after the last.
    """
    await _resolve(ctx, file_id)
    _first, chunks, next_cursor = await _chunk_page(file_id, cursor)
    return _result(
        f"{len(chunks)} chunks from c{cursor}",
        {"chunks": chunks, "next_cursor": next_cursor},
    )


@app_tool(
    VIEWER_URI,
    "files.read",
    visibility=["app"],
    title="Read Document Bytes",
    effect="read",
)
async def read_document_bytes(
    ctx: Context,
    file_id: int,
    offset: Annotated[int, Field(ge=0)] = 0,
    length: Annotated[int, Field(ge=1, le=READ_PAGE_BYTES)] = READ_PAGE_BYTES,
    etag: str | None = None,
) -> CallToolResult:
    """Return up to ``length`` bytes (base64) of a PDF or image from ``offset``.

    The viewer reads the file in pages until ``offset + length`` reaches
    ``size``. Pass the ``etag`` open_document returned: if the file changed
    since, the result is a conflict error carrying the current etag.
    """
    client, row = await _resolve(ctx, file_id)
    mode = _mode(row)
    if mode not in ("pdf", "image"):
        raise ValueError(f"{row['path']} is not a PDF or an image")
    listed = row.get("size")
    if offset and listed is not None and offset >= listed:
        raise ValueError(f"offset {offset} is past the end ({listed} bytes)")
    data, size, current = await client.webdav.read_file_range(
        row["path"], offset, length
    )
    # Unlike _save, a missing etag is not a conflict here: a read changes
    # nothing, and a 416 (offset at or past the end) carries no etag.
    if etag is not None and current is not None and normalize_etag(etag) != current:
        return _conflict(current)
    if size is None:  # no Content-Range: fall back to the listed size
        size = listed if listed is not None else offset + len(data)
    if offset and offset >= size:
        # The listed size passed the check above, so the file shrank mid-read.
        if etag is not None:
            return _conflict(current)
        raise ValueError(f"offset {offset} is past the end ({size} bytes)")
    mime_type = (
        "application/pdf"
        if mode == "pdf"
        else normalize_content_type(row.get("content_type"))
    )
    return _result(
        f"{row['path']}: bytes {offset} to {offset + len(data)} of {size} ({mime_type})",
        {
            "mime_type": mime_type,
            "offset": offset,
            "length": len(data),
            "size": size,
            "etag": current,
            "data_b64": base64.b64encode(data).decode(),
        },
    )


@app_tool(
    VIEWER_URI,
    "files.read",
    visibility=["app"],
    title="Read Document Text",
    effect="read",
)
async def read_document_text(
    ctx: Context,
    file_id: int,
    offset: Annotated[int, Field(ge=0)] = 0,
    window: Annotated[int, Field(ge=1, le=READ_TEXT_CHARS)] = READ_TEXT_CHARS,
    etag: str | None = None,
) -> CallToolResult:
    """Return up to ``window`` characters of a text file from ``offset``.

    For files open_document reports with ``mode`` "text". Offsets count
    characters (Unicode code points) of the file decoded as the indexer decodes
    it (UTF-8 without a BOM, else cp1252, else latin-1), so the index's chunk
    offsets point into the same text. The viewer reads pages, advancing
    ``offset`` by each result's ``length``, until it reaches ``size``. Pass
    the ``etag`` open_document returned: if the file changed since, the
    result is a conflict error carrying the current etag.
    """
    client, row = await _resolve(ctx, file_id)
    if _mode(row) != "text":
        raise ValueError(f"{row['path']} is not a text file")
    if (row.get("size") or 0) > MAX_BYTES:
        raise ValueError(f"File is {row['size']} bytes; the cap is {MAX_BYTES}")
    # shortcut: each page downloads the whole file (capped above) to slice by
    # character; switch to ranged reads if large text files become common.
    data, _, current = await client.webdav.read_file(row["path"])
    if len(data) > MAX_BYTES:  # the listed size can be missing or stale
        raise ValueError(f"File is {len(data)} bytes; the cap is {MAX_BYTES}")
    # As in read_document_bytes, a missing current etag is not a conflict.
    if etag is not None and current is not None and normalize_etag(etag) != current:
        return _conflict(current)
    text, _ = decode_text(data)
    if offset and offset >= len(text):
        raise ValueError(f"offset {offset} is past the end ({len(text)} characters)")
    part = text[offset : offset + window]
    mime_type = normalize_content_type(row.get("content_type")) or "text/plain"
    return _result(
        f"{row['path']}: characters {offset} to {offset + len(part)} of {len(text)} ({mime_type})",
        {
            "mime_type": mime_type,
            "offset": offset,
            "length": len(part),
            "size": len(text),
            "etag": current,
            "text": part,
        },
    )


_SCRIPT_TAG = re.compile(
    r'<script\b[^>]*?\bsrc="(?P<url>https://cdnjs\.cloudflare\.com/[^"]*/(?P<name>[\w.-]+\.m?js))"'
    r'[^>]*?\bintegrity="(?P<sri>(?P<alg>sha256|sha384|sha512)-[A-Za-z0-9+/=]+)"[^>]*></script>'
)


def sri_digest(alg: str, data: bytes) -> str:
    """The SRI `integrity` value for `data` under `alg` (sha256/sha384/sha512)."""
    return f"{alg}-" + base64.b64encode(hashlib.new(alg, data).digest()).decode()


# "</script" ends an inline script early; "<!--" can make the parser skip the
# real end tag. sync_pdfjs.py refuses files containing either too.
_UNINLINABLE = (b"</script", b"<!--")


def _inline_vendored_scripts(html: str) -> str:
    """Swap each pinned cdnjs <script src> for the vendored copy, inline.

    Hosts don't reliably honour `_meta.ui.csp.resourceDomains` (claude.ai
    serves views with `script-src 'self' 'unsafe-inline' …` and blocks
    cdnjs), but every host must allow the view's own inline script. The tag's
    `integrity` hash stays the single pin: a vendored file that doesn't match
    it is refused and the cdnjs tag is left in place.
    """

    def inline(m: re.Match[str]) -> str:
        path = _VENDOR_DIR / m["name"]
        try:
            data = path.read_bytes()
        except FileNotFoundError:
            logger.warning("%s missing; viewer keeps the cdnjs tag", m["name"])
            return m[0]
        if sri_digest(m["alg"], data) != m["sri"]:
            logger.error(
                "%s does not match its pinned %s; not inlined", m["name"], m["sri"]
            )
            return m[0]
        if any(s in data.lower() for s in _UNINLINABLE):
            # They change how the HTML parser ends an inline <script>.
            logger.error("%s contains '</script' or '<!--'; not inlined", m["name"])
            return m[0]
        module = ' type="module"' if 'type="module"' in m[0] else ""
        return f"<script{module}>/* {m['name']} (vendored, {m['sri']}) */\n{data.decode()}\n</script>"

    return _SCRIPT_TAG.sub(inline, html)


# pdf.js's wasm image decoders, pinned by data blocks the viewer reads itself.
_WASM_TAG = re.compile(
    r'<script type="application/wasm" data-src="(?P<url>https://cdn\.jsdelivr\.net/npm/'
    r'pdfjs-dist@(?P<ver>[\w.-]+)/wasm/(?P<name>[\w.-]+\.wasm))"'
    r' integrity="(?P<sri>(?P<alg>sha256|sha384|sha512)-[A-Za-z0-9+/=]+)"></script>'
)


def _embed_vendored_wasm(html: str) -> str:
    """Fill each pinned wasm data block with the vendored file, base64.

    pdf.js 4+ decodes JPEG 2000 and JBIG2 images (most scans) with these and
    asks the viewer for them; a sandboxed view can't count on fetching them.
    An empty block (file missing or off its pin) leaves the viewer fetching
    `data-src`, which fails on claude.ai: scanned pages then render blank.
    """

    def embed(m: re.Match[str]) -> str:
        path = _VENDOR_DIR / m["name"]
        try:
            data = path.read_bytes()
        except OSError:
            logger.warning(
                "%s unreadable; scanned pages may render blank",
                m["name"],
                exc_info=True,
            )
            return m[0]
        if sri_digest(m["alg"], data) != m["sri"]:
            logger.error(
                "%s does not match its pinned %s; not embedded", m["name"], m["sri"]
            )
            return m[0]
        return m[0].replace(
            "></script>", f">{base64.b64encode(data).decode()}</script>"
        )

    return _WASM_TAG.sub(embed, html)


def inline_pdfjs(html: str) -> str:
    """Inline the vendored pdf.js scripts and embed its wasm decoders, for each
    pinned tag in ``html`` (as the document viewer's ``view.html`` writes them).
    A tag whose file is missing or off its pin is left as it is."""
    return _embed_vendored_wasm(_inline_vendored_scripts(html))


def _viewer_html() -> str:
    try:
        return inline_pdfjs(inline_shared(_VIEWER_FILE.read_text()))
    except FileNotFoundError:
        logger.warning("%s missing; serving a placeholder viewer", _VIEWER_FILE)
        return "<!doctype html><p>Document viewer not installed.</p>"
