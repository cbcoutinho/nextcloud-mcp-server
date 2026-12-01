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
from collections import Counter
from dataclasses import dataclass
from pathlib import Path, PurePosixPath
from typing import Annotated, Any, Literal

import anyio
import pymupdf
from mcp.server.apps import ResourceCsp
from mcp.server.elicitation import AcceptedElicitation, ElicitationResult
from mcp.server.mcpserver import Context
from mcp.server.mcpserver.resolve import Elicit, Resolve
from mcp.types import CallToolResult, TextContent, ToolAnnotations
from nextcloud_client.webdav import normalize_etag
from pydantic import BaseModel, ConfigDict, Field, field_validator
from qdrant_client.models import FieldCondition, Filter, MatchValue, Range

from nextcloud_mcp_server.apps import app_tool, register_view
from nextcloud_mcp_server.auth.scope_authorization import check_scopes
from nextcloud_mcp_server.config import get_settings
from nextcloud_mcp_server.context import get_client
from nextcloud_mcp_server.document_processors._native_locks import (
    pymupdf_serialized,
)
from nextcloud_mcp_server.features import redaction_available
from nextcloud_mcp_server.links import browser_base, file_url
from nextcloud_mcp_server.providers.ner import NerError
from nextcloud_mcp_server.redaction import (
    ADDRESS,
    EMAIL,
    NI,
    PERSON,
    PHONE,
    Redactor,
    detect_entities,
    get_ner_client,
)
from nextcloud_mcp_server.vector.placeholder import (
    exclude_image_points,
    get_placeholder_filter,
)
from nextcloud_mcp_server.vector.qdrant_client import get_qdrant_client

logger = logging.getLogger(__name__)

_VIEWER_FILE = Path(__file__).with_name("view.html")
_VENDOR_DIR = Path(__file__).with_name("vendor") / "pdfjs"
# Whole-file cap for the paths that load a PDF into pymupdf: staging,
# detection, preview and save. Viewing reads in pages and has no cap.
MAX_BYTES = 25 * 1024 * 1024
# shortcut: provisional per-call cap for paged reads; set it from the measured
# host result limits (ADR-043 open question 1, Deck card #1779).
READ_PAGE_BYTES = 2 * 1024 * 1024
# apply_changes' scopes; open_document reports can.save from the same tuple.
SAVE_SCOPES = ("files.read", "files.write")
# Astrolabe validates chunk_index against the same bound.
MAX_CHUNK_INDEX = 1_000_000
# Chunks per page of the passage list; the view fetches the rest (ADR-043 §5).
PAGE_CHUNKS = 1000
# A term matching more than this is almost certainly a fragment ("D", "mother").
MAX_TERM_REGIONS = 100
WARN_TERM_REGIONS = 25
MIN_TERM_CHARS = 3
MAX_TERMS = 50
MAX_TERM_CHARS = 200
MAX_REGIONS = MAX_TERMS * MAX_TERM_REGIONS
# shortcut: linear -vN probe, and each taken name re-uploads the whole copy.
# Probe with get_file_info first if copies pile up.
MAX_COPY_SUFFIX = 100
# pymupdf's PDF_REDACT_* values (set at runtime, so invisible to type checkers).
REDACT_IMAGE_PIXELS = 2
REDACT_LINE_ART_IF_TOUCHED = 2
REDACT_TEXT_REMOVE = 0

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


class RedactTerm(BaseModel):
    model_config = ConfigDict(extra="forbid")
    text: str = Field(
        max_length=MAX_TERM_CHARS,
        description="Exact text as it appears in the document",
    )
    group: str | None = Field(
        default=None,
        max_length=60,
        description=(
            "Label to group this text under for review: a person ('Mother', "
            "'Person A'), a data type ('Phone numbers', 'Addresses') or a section, "
            "whichever fits the user's request."
        ),
    )


class ReviewButton(BaseModel):
    """One review shortcut; it only flips the viewer's group toggles."""

    model_config = ConfigDict(extra="forbid")
    label: str = Field(min_length=1, max_length=40)
    set: Literal["on", "off", "only"] = Field(
        description="'only' turns these groups on and every other group off"
    )
    groups: list[Annotated[str, Field(max_length=60)]] = Field(
        min_length=1, max_length=20, description="Group names as used in redact_text"
    )


class Review(BaseModel):
    """Model-described review controls; the viewer renders them as plain text."""

    model_config = ConfigDict(extra="forbid")
    heading: str | None = Field(default=None, max_length=60)
    buttons: list[ReviewButton] = Field(default_factory=list, max_length=6)


_Coord = Annotated[float, Field(allow_inf_nan=False)]


class Region(BaseModel):
    model_config = ConfigDict(extra="forbid")
    page: int = Field(ge=1)  # 1-based
    bbox: tuple[_Coord, _Coord, _Coord, _Coord]  # normalised 0..1, top-left origin

    @field_validator("bbox")
    @classmethod
    def _ordered_on_page(
        cls, v: tuple[float, float, float, float]
    ) -> tuple[float, float, float, float]:
        """Clamp to the page (a drag may overshoot an edge); refuse inverted boxes."""
        x0, y0, x1, y1 = (min(max(c, 0.0), 1.0) for c in v)
        if x0 >= x1 or y0 >= y1:
            raise ValueError("bbox must have x0 < x1 and y0 < y1 within the page")
        return x0, y0, x1, y1


class RedactChange(Region):
    """Remove everything under ``bbox`` (text, image pixels, touched line art)."""

    kind: Literal["redact"]


# One kind today. A new kind (highlight, comment, ...) becomes a member of a
# union discriminated on ``kind``: an additive schema change, no new tools.
Change = RedactChange
Changes = Annotated[list[Change], Field(min_length=1, max_length=MAX_REGIONS)]


def _counts(changes: list[Change]) -> dict[str, int]:
    return dict(Counter(c.kind for c in changes))


_NOUNS = {"redact": ("redaction", "redactions")}


def _describe(counts: dict[str, int]) -> str:
    """``{"redact": 3}`` -> ``"3 redactions"``."""
    return ", ".join(f"{n} {_NOUNS[kind][n != 1]}" for kind, n in counts.items())


async def _resolve(ctx: Context, file_id: int) -> tuple[Any, dict[str, Any]]:
    """The client plus the file's row; raises if the user can't reach it."""
    client = await get_client(ctx)
    rows = await client.webdav.find_files_by_ids([file_id])
    if not rows:
        raise ValueError(f"File {file_id} not found or not accessible")
    return client, rows[0]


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
)
async def open_document(
    ctx: Context,
    file_id: int,
    chunk_index: Annotated[int | None, Field(ge=0, le=MAX_CHUNK_INDEX)] = None,
    chunk_start: Annotated[int | None, Field(ge=0)] = None,
    chunk_end: Annotated[int | None, Field(ge=0)] = None,
    redact_text: Annotated[
        list[Annotated[str, Field(max_length=MAX_TERM_CHARS)] | RedactTerm] | None,
        Field(max_length=MAX_TERMS),
    ] = None,
    review: Review | None = None,
) -> CallToolResult:
    """Open an indexed file in the document viewer with its chunk layout.

    Returns title, path, page count and one line per indexed chunk
    tagged with its chunk index and page, e.g. "[c3 p2] Some text".
    ``chunk_index`` marks the chunk to focus. Or pass ``chunk_start`` and
    ``chunk_end``, a chunk's character offsets as search results and citation
    links carry them. The server resolves them to the chunk. ``focus_chunk`` in
    the result is the focused chunk, or null when nothing matches. With both,
    ``chunk_index`` wins.
    ``redact_text``: exact strings to propose for redaction (e.g. an ID number).
    Every occurrence is staged in the viewer for the user to review and accept.
    Matching is exact and case-insensitive, so prefer full distinctive phrases
    ("Jane Doe", "1 Example Street") over short common ones ("the school").
    Pass items as ``{"text": ..., "group": ...}``. ``group`` is the label to
    review the text under: a person ("Mother", "Person A"), a data type ("Phone
    numbers", "Addresses") or a section, whichever fits the user's request.
    The user accepts or rejects each group together. A text listed twice keeps
    its first group.
    ``review``: use it to shape the review controls when the user asks for a
    particular view, e.g. buttons such as "Keep only Person A" or "Turn off all
    phone numbers". Omit it otherwise.
    The user saves a redacted copy. The original is never changed.
    """
    if (chunk_start is None) != (chunk_end is None):
        raise ValueError("Pass chunk_start and chunk_end together")
    client, row = await _resolve(ctx, file_id)
    items = [RedactTerm(text=t) if isinstance(t, str) else t for t in redact_text or []]
    staging: _Staging | None = None
    if items:
        data, etag = await _download_pdf(client, row)
        staging = await anyio.to_thread.run_sync(_stage, data, items)
    else:
        info = await client.webdav.get_file_info(row["path"])
        if not info:
            logger.warning("No file info for %s; opening without an etag", row["path"])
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
    can_save, _missing = check_scopes(ctx, *SAVE_SCOPES)
    structured = {
        "file_id": file_id,
        "path": path,
        "title": title,
        "mime_type": row.get("content_type") or "",
        "page_count": first.get("page_count"),
        "focus_chunk": focus,
        "chunks": chunks,
        # This page of chunks starts at chunk_page.start. The view fetches the
        # others with read_document_chunks, from cursor 0 until next is null.
        "chunk_page": {"start": page_start, "next": next_cursor},
        "etag": etag,
        "staged_regions": staging.regions if staging else [],
        "review": review.model_dump(exclude_none=True) if review else None,
        # The viewer offers "Find personal data" only when the server can detect.
        "detect_available": redaction_available(get_settings()),
        # What the user may do (ADR-043 §3): the view hides controls whose
        # action is false. Same check as require_scopes on apply_changes.
        "can": {"save": can_save},
        # ADR-035 link to the file in Nextcloud; None without a browser base URL.
        "deep_link": file_url(browser_base(), file_id),
    }
    lines = _summary_lines(structured)
    if chunks and (page_start or next_cursor is not None):
        lines.append(
            f"Listed: chunks c{chunks[0]['index']} to c{chunks[-1]['index']} only. "
            "Pass chunk_index to list the page holding another chunk."
        )
    if staging:
        lines += _staging_lines(staging)
    lines += [
        f"[c{c['index']} p{c['page']}] {' '.join(str(c['text']).split())[:120]}"
        for c in chunks
    ]
    return _result("\n".join(lines), structured)


def _is_pdf(row: dict[str, Any]) -> bool:
    mime = (row.get("content_type") or "").lower()
    return "pdf" in mime or str(row.get("path", "")).lower().endswith(".pdf")


async def _download_pdf(client: Any, row: dict[str, Any]) -> tuple[bytes, str | None]:
    """The file's bytes and etag, refusing a non-PDF or an oversized file.

    The listed size is checked before downloading, the real one after.
    """
    if not _is_pdf(row):
        raise ValueError(f"{row['path']} is not a PDF; the viewer needs a PDF")
    if (row.get("size") or 0) > MAX_BYTES:
        raise ValueError(f"File is {row['size']} bytes; the cap is {MAX_BYTES}")
    data, _, etag = await client.webdav.read_file(row["path"])
    if len(data) > MAX_BYTES:
        raise ValueError(f"File is {len(data)} bytes; the cap is {MAX_BYTES}")
    return data, etag


@dataclass
class _Staging:
    texts: list[str]
    terms: list[str]
    regions: list[dict[str, Any]]
    hits: Counter[str]
    too_broad: set[str]


def _stage(
    pdf: bytes, items: list[RedactTerm], max_term_regions: int | None = None
) -> _Staging:
    """Find each term's regions, dropping fragments that match too much.

    ``max_term_regions`` (default MAX_TERM_REGIONS) guards against a model's
    over-broad term ("the"); detected identifiers are whole names and numbers,
    so detection raises it.
    """
    groups: dict[str, str] = {}
    for it in items:
        if it.group:
            groups.setdefault(it.text, it.group)
    texts = [it.text for it in items]
    terms = [t for t in texts if len(t.strip()) >= MIN_TERM_CHARS]
    found = _find_text(pdf, terms)
    hits = Counter(r["term"] for r in found)
    if max_term_regions is None:
        max_term_regions = MAX_TERM_REGIONS
    too_broad = {t for t, n in hits.items() if n > max_term_regions}
    regions = [
        {**r, "group": groups[r["term"]]} if r["term"] in groups else r
        for r in found
        if r["term"] not in too_broad
    ]
    return _Staging(texts, terms, regions, hits, too_broad)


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


def _staging_lines(st: _Staging) -> list[str]:
    """What was staged, plus each kind of term that was not, for the model."""
    missing = [t for t in st.terms if t not in st.hits]
    staged_terms = len(st.terms) - len(missing) - len(st.too_broad)
    lines = [
        f"Staged {len(st.regions)} region(s) for redaction in the viewer "
        f"({staged_terms} of {len(st.texts)} term(s) staged); the user must "
        "review and save them there.",
        "Regions per term (case-insensitive substring match): "
        + "; ".join(f"{t!r}: {st.hits[t]}" for t in st.terms if t in st.hits),
    ]
    broad = [t for t in st.terms if WARN_TERM_REGIONS < st.hits[t] <= MAX_TERM_REGIONS]
    notes = [
        (
            f"Broad terms (over {WARN_TERM_REGIONS} regions; likely matching more "
            "than intended, consider a longer phrase): ",
            broad,
        ),
        (
            f"Skipped (shorter than {MIN_TERM_CHARS} characters): ",
            [t for t in st.texts if len(t.strip()) < MIN_TERM_CHARS],
        ),
        (
            f"Not staged, too broad (over {MAX_TERM_REGIONS} regions each; use a "
            "longer, more specific phrase): ",
            sorted(st.too_broad),
        ),
        (
            "Not found in the document text (pass the exact text as it "
            "appears in the chunks below, not a description): ",
            missing,
        ),
    ]
    lines += [label + "; ".join(repr(t) for t in ts) for label, ts in notes if ts]
    return lines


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
    """Return up to ``length`` bytes (base64) of a PDF from ``offset``.

    The viewer reads the file in pages until ``offset + length`` reaches
    ``size``. Pass the ``etag`` open_document returned: if the file changed
    since, the result is a conflict error carrying the current etag.
    """
    client, row = await _resolve(ctx, file_id)
    if not _is_pdf(row):
        raise ValueError(f"{row['path']} is not a PDF; the viewer needs a PDF")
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
    mime_type = "application/pdf"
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


def _open_pdf(pdf: bytes) -> pymupdf.Document:
    """Open ``pdf``, turning an unreadable or locked file into a ValueError."""
    try:
        doc = pymupdf.open(stream=pdf, filetype="pdf")
    except Exception as e:  # pymupdf raises several types for bad input
        raise ValueError("Could not read the PDF") from e
    if doc.needs_pass:
        doc.close()
        raise ValueError("The PDF is password-protected")
    return doc


def _find_text(pdf: bytes, needles: list[str]) -> list[dict[str, Any]]:
    """Every hit of each needle as a normalised region (the model-proposes path)."""
    found = []
    with pymupdf_serialized(), _open_pdf(pdf) as doc:
        for page in doc:
            w, h = page.rect.width, page.rect.height
            for needle in needles:
                for hit in page.search_for(needle):
                    # Hits are in unrotated page space; the viewer draws the
                    # page as displayed, so normalise in displayed space.
                    r = hit * page.rotation_matrix
                    found.append(
                        {
                            "page": page.number + 1,
                            "bbox": [r.x0 / w, r.y0 / h, r.x1 / w, r.y1 / h],
                            "term": needle,
                        }
                    )
    return found


# Review group for each pattern-detected type; a person gets their own group.
_DETECT_GROUPS = {
    ADDRESS: "Addresses",
    EMAIL: "Email addresses",
    NI: "NI numbers",
    PHONE: "Phone numbers",
}


def _page_texts(pdf: bytes) -> list[str]:
    with pymupdf_serialized(), _open_pdf(pdf) as doc:
        return [page.get_text() for page in doc]


def _detected_terms(
    texts: list[str], names: set[str], addresses: set[str]
) -> list[RedactTerm]:
    """What the SAR redactor would replace in ``texts``, as review terms.

    Each person is one group, named by the longest form seen for them, holding
    every form found ("Jane Doe", "Doe", "J. Doe" when detected); other
    identifiers are grouped by type. Matching reuses the SAR export's rules
    (ADR-040): propagation, token expansion, role words never names.
    """
    found: list[tuple[str, str, str]] = []
    redactor = Redactor(names, addresses=addresses)
    for text in texts:
        redactor.redact(text, found=found)
    shown: dict[str, str] = {}
    for label, key, surface in found:
        if label == PERSON:
            # A PDF line break inside a name is a space to search_for.
            surface = " ".join(surface.split())
            if len(surface) > len(shown.get(key, "")):
                shown[key] = surface
    terms: dict[str, RedactTerm] = {}
    for label, key, surface in found:
        text = " ".join(surface.split())[:MAX_TERM_CHARS]
        group = shown[key] if label == PERSON else _DETECT_GROUPS[label]
        # First group wins, as in open_document: a surface is staged once.
        terms.setdefault(text.casefold(), RedactTerm(text=text, group=group[:60]))
    return list(terms.values())


@app_tool(
    VIEWER_URI,
    "files.read",
    visibility=["app"],
    title="Detect Personal Data",
    effect="read",
)
async def detect_personal_data(ctx: Context, file_id: int) -> CallToolResult:
    """Propose every personal identifier in the PDF for redaction. Nothing is written.

    Names and addresses come from the embedding gateway's NER, emails, phone
    numbers, NI numbers and UK postcodes from patterns: the SAR export's
    detector (ADR-040). Returns ``staged_regions`` like open_document's, grouped
    per person and per identifier type, for the user to review in the viewer.
    The tool result text carries counts only, never the detected text.
    Needs EMBEDDING_GATEWAY_URL. A page with no text layer yields nothing.
    """
    settings = get_settings()
    if not redaction_available(settings):
        return _error(
            "Personal-data detection needs the embedding gateway "
            "(EMBEDDING_GATEWAY_URL is not set)."
        )
    try:
        client, row = await _resolve(ctx, file_id)
        data, etag = await _download_pdf(client, row)
    except ValueError as e:  # not found, not a PDF, too large: written for the user
        return _error(str(e))
    try:
        texts = await anyio.to_thread.run_sync(_page_texts, data)
        names, addresses = await detect_entities(await get_ner_client(settings), texts)
        items = _detected_terms(texts, names, addresses)
        staging = await anyio.to_thread.run_sync(_stage, data, items, MAX_REGIONS)
    except NerError:
        logger.warning("NER failed for file %s", file_id, exc_info=True)
        return _error("Detection failed: the NER service did not answer. Try again.")
    except Exception:  # e.g. a corrupt PDF; pymupdf raises several types
        logger.warning("Detection failed for file %s", file_id, exc_info=True)
        return _error("Detection failed; try again.")
    # _stage leaves out a term with more than MAX_REGIONS hits. Leave out the rest
    # of its group too, so a person is never half-staged, and count it as dropped.
    group_of = {it.text: it.group for it in items}
    broad = {group_of[t] for t in staging.too_broad}
    regions = [r for r in staging.regions if r.get("group") not in broad]
    regions, dropped = _whole_groups(regions, MAX_REGIONS)
    dropped += len(broad)
    groups = Counter(r.get("group") for r in regions)
    text = (
        f"Detected {len(groups)} group(s), {len(regions)} region(s) staged for "
        "review in the viewer; nothing was changed."
    )
    if dropped:
        text += (
            f" {dropped} more group(s) did not fit the {MAX_REGIONS}-region "
            "limit and were left out whole."
        )
    return _result(
        text,
        {
            "file_id": file_id,
            "etag": etag,
            "staged_regions": regions,
            "groups": dict(groups),
            "dropped_groups": dropped,
        },
    )


def _whole_groups(
    regions: list[dict[str, Any]], limit: int
) -> tuple[list[dict[str, Any]], int]:
    """At most ``limit`` regions, keeping or dropping each group whole.

    Cutting the list by position could stage half of a person's mentions, which
    a reviewer would read as all of them. Groups are taken in order of first
    appearance; one that does not fit is skipped and a smaller later one may
    still fit. Returns the kept regions and the number of groups dropped.
    """
    sizes = Counter(r.get("group") for r in regions)
    kept_groups: set[str | None] = set()
    total = 0
    for group, n in sizes.items():
        if total + n <= limit:
            kept_groups.add(group)
            total += n
    kept = [r for r in regions if r.get("group") in kept_groups]
    return kept, len(sizes) - len(kept_groups)


def _redact(pdf: bytes, regions: list[Region]) -> bytes:
    with pymupdf_serialized(), _open_pdf(pdf) as doc:
        for r in regions:
            if not 1 <= r.page <= doc.page_count:
                raise ValueError(f"Page {r.page} out of range 1..{doc.page_count}")
            page = doc[r.page - 1]
            w, h = page.rect.width, page.rect.height
            x0, y0, x1, y1 = r.bbox
            # Regions are in displayed (rotated) space, as the viewer shows the
            # page; redaction annotations take unrotated page coordinates.
            shown = pymupdf.Rect(x0 * w, y0 * h, x1 * w, y1 * h)
            page.add_redact_annot(shown * page.derotation_matrix, fill=(0, 0, 0))
        for page in doc:
            # Scans are one page-sized image, so blank only the pixels under a
            # box (removing the image would drop the whole page). Line art the
            # box touches goes too.
            page.apply_redactions(
                images=REDACT_IMAGE_PIXELS,
                graphics=REDACT_LINE_ART_IF_TOUCHED,
                text=REDACT_TEXT_REMOVE,
            )
        # Metadata, XMP and attachments can repeat what was redacted; drop them.
        doc.set_metadata({})
        doc.del_xml_metadata()
        for name in doc.embfile_names():
            doc.embfile_del(name)
        return doc.tobytes(garbage=3, deflate=True)


def _apply(pdf: bytes, changes: list[Change]) -> bytes:
    """``pdf`` with every change applied, in memory. Dispatches on ``kind``."""
    if not changes:
        raise ValueError("No changes to apply")
    redactions: list[Region] = []
    for change in changes:
        match change.kind:
            case "redact":
                redactions.append(change)
            case kind:  # A new kind must be handled here, not silently dropped.
                raise ValueError(f"Unsupported change kind {kind!r}")
    return _redact(pdf, redactions)


async def _preview(ctx: Context, file_id: int, changes: list[Change]) -> CallToolResult:
    client, row = await _resolve(ctx, file_id)
    data, etag = await _download_pdf(client, row)
    out = await anyio.to_thread.run_sync(_apply, data, changes)
    counts = _counts(changes)
    return _result(
        f"Preview of {row['path']} with {_describe(counts)} applied; nothing saved.",
        {
            "mime_type": "application/pdf",
            "size": len(out),
            "data_b64": base64.b64encode(out).decode(),
            "etag": etag,
            "changes": counts,
        },
    )


@app_tool(
    VIEWER_URI,
    "files.read",
    visibility=["app"],
    title="Preview Changes",
    effect="read",
)
async def preview_changes(
    ctx: Context, file_id: int, changes: Changes
) -> CallToolResult:
    """Return the PDF with ``changes`` applied (base64), without saving it.

    ``changes`` items are ``{"kind": "redact", "page", "bbox"}`` (bbox
    normalised 0..1 in displayed page space, top-left origin).
    """
    return await _preview(ctx, file_id, changes)


def _default_name(src: str, n: int = 1) -> str:
    """``<stem>-redacted.pdf``, then ``-redacted-v2.pdf``… (mirrors SAR's -vN).

    "redacted" holds while redact is the only change kind; revisit with the next.
    """
    stem = PurePosixPath(src).stem
    return f"{stem}-redacted.pdf" if n == 1 else f"{stem}-redacted-v{n}.pdf"


def _target_path(src: str, name: str) -> str:
    """An explicit copy name: bare names land beside ``src``; paths are as given."""
    name = name.strip()
    parts = PurePosixPath(name).parts
    if not name or name.endswith("/") or "\\" in name or ".." in parts:
        raise ValueError(f"Invalid name {name!r}")
    if not name.lower().endswith(".pdf"):
        name += ".pdf"
    return name if "/" in name else str(PurePosixPath(src).parent / name)


class SaveConfirmation(BaseModel):
    confirm: bool = Field(
        description="Save a copy with the changes (the original is kept)"
    )
    name: str = Field(default="", description="File name for the copy (empty: default)")


async def _confirm_save(
    ctx: Context, file_id: int, name: str | None = None
) -> SaveConfirmation | Elicit[SaveConfirmation]:
    """Ask elicitation-capable hosts to confirm; others confirmed in their own UI.

    The framework renders Elicit as an InputRequiredResult (2026-07-28 MRTR) or
    a standalone elicitation/create on older revisions.
    """
    caps = ctx.client_capabilities
    if caps is None or caps.elicitation is None:
        logger.info("Saving a changed copy of file %s without a prompt", file_id)
        return SaveConfirmation(confirm=True, name=name or "")
    _, row = await _resolve(ctx, file_id)
    suggested = name or _default_name(row["path"])

    class Ask(SaveConfirmation):  # elicitation schemas need a plain-str default
        name: str = Field(default=suggested, description="File name for the copy")

    return Elicit(
        f"Save a copy of {PurePosixPath(row['path']).name}? "
        "The original is not changed.",
        Ask,
    )


def _copy_candidates(src: str, chosen: str, name: str | None) -> tuple[list[str], bool]:
    """Paths to try in order, and whether the name was explicit (no stepping).

    The elicitation form's unedited suggestion (no ``name`` was passed) is the
    default, so it still gets -vN; a name the caller passed is explicit.
    """
    explicit = chosen or None
    if name is None and explicit == _default_name(src):
        explicit = None
    if explicit:
        return [_target_path(src, explicit)], True
    parent = PurePosixPath(src).parent
    return [
        str(parent / _default_name(src, n)) for n in range(1, MAX_COPY_SUFFIX + 1)
    ], False


async def _write_copy(
    client: Any, candidates: list[str], out: bytes, explicit: bool
) -> str:
    """Create the first free candidate; never overwrites. Returns its path."""
    for path in candidates:
        # if_match=None sends If-None-Match: * -- create-only, never overwrites.
        written = await client.webdav.write_file(
            path, out, content_type="application/pdf"
        )
        status = written.get("status_code") or 0
        if status == 412 and explicit:
            raise ValueError(f"{path} already exists; choose another name")
        if status == 412:
            continue
        if not 200 <= status < 300:
            raise ValueError(
                written.get("message") or f"Save failed with HTTP {status}"
            )
        return path
    raise ValueError(f"No free name for the copy (tried up to {candidates[-1]})")


def _error(text: str) -> CallToolResult:
    return CallToolResult(content=[TextContent(type="text", text=text)], is_error=True)


def _conflict(current: str | None) -> CallToolResult:
    """The stale-etag error: the view tells it apart by ``conflict`` (ADR-043 §5)."""
    return CallToolResult(
        content=[
            TextContent(type="text", text="conflict: file changed since it was opened")
        ],
        structured_content={"conflict": True, "etag": current},
        is_error=True,
    )


async def _save(
    ctx: Context,
    file_id: int,
    changes: list[Change],
    etag: str,
    confirmation: ElicitationResult[SaveConfirmation],
    name: str | None,
) -> CallToolResult:
    if not isinstance(confirmation, AcceptedElicitation):
        return _error(f"Changes not saved: {confirmation.action}.")
    choice = confirmation.data
    if not choice.confirm:
        return _error("Changes not saved: not confirmed.")
    try:
        client, row = await _resolve(ctx, file_id)
        data, current = await _download_pdf(client, row)
        if current is None or normalize_etag(etag) != current:
            return _conflict(current)
        src = row["path"]
        out = await anyio.to_thread.run_sync(_apply, data, changes)
        candidates, explicit = _copy_candidates(src, choice.name, name)
        path = await _write_copy(client, candidates, out, explicit)
    except ValueError as e:
        return _error(str(e))
    except Exception:
        logger.warning(
            "Saving a changed copy of file %s failed", file_id, exc_info=True
        )
        return _error("Saving the copy failed; try again.")

    try:
        new_id = await client.webdav.get_fileid(path)
    except Exception:
        # The copy exists; erroring here would make a retry write -v2.
        logger.warning("Saved %s but could not read its file id", path, exc_info=True)
        new_id = None
    counts = _counts(changes)
    return _result(
        f"Saved a copy with {_describe(counts)} as {path}; the original {src} is unchanged.",
        {
            "file_id": int(new_id) if new_id else None,
            "source_file_id": file_id,
            "path": path,
            "changes": counts,
        },
    )


@app_tool(
    VIEWER_URI,
    *SAVE_SCOPES,
    visibility=["app"],
    title="Save a Changed Copy",
    effect="copy",  # create-only: see _copy_candidates and _write_copy
    annotations=ToolAnnotations(idempotent_hint=False, open_world_hint=True),
)
async def apply_changes(
    ctx: Context,
    file_id: int,
    changes: Changes,
    etag: str,
    confirmation: Annotated[
        ElicitationResult[SaveConfirmation], Resolve(_confirm_save)
    ],
    name: str | None = None,
) -> CallToolResult:
    """Save the file with ``changes`` applied as a NEW PDF. The original is never changed.

    ``changes`` items are ``{"kind": "redact", "page", "bbox"}``. A redacted
    copy also drops document metadata, XMP and embedded files. Hosts without
    elicitation are trusted to have confirmed in their own UI (the tool is
    app-only), and the write is create-only either way.
    The source must still be at ``etag`` (the version the user reviewed). With no
    ``name`` the copy is ``<stem>-redacted.pdf`` beside the original, stepping to
    ``-redacted-v2.pdf``… if taken. An explicit ``name`` (bare file name, or a
    path) must not exist yet. Accepting the form's suggested name unchanged
    counts as the default, so it steps too.
    """
    return await _save(ctx, file_id, changes, etag, confirmation, name)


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
            logger.warning("%s missing; viewer keeps the cdnjs tag", path)
            return m[0]
        if sri_digest(m["alg"], data) != m["sri"]:
            logger.error("%s does not match its pinned %s; not inlined", path, m["sri"])
            return m[0]
        if any(s in data.lower() for s in _UNINLINABLE):
            # They change how the HTML parser ends an inline <script>.
            logger.error("%s contains '</script' or '<!--'; not inlined", path)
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
                "%s unreadable; scanned pages may render blank", path, exc_info=True
            )
            return m[0]
        if sri_digest(m["alg"], data) != m["sri"]:
            logger.error(
                "%s does not match its pinned %s; not embedded", path, m["sri"]
            )
            return m[0]
        return m[0].replace(
            "></script>", f">{base64.b64encode(data).decode()}</script>"
        )

    return _WASM_TAG.sub(embed, html)


def _viewer_html() -> str:
    try:
        return _embed_vendored_wasm(_inline_vendored_scripts(_VIEWER_FILE.read_text()))
    except FileNotFoundError:
        logger.warning("%s missing; serving a placeholder viewer", _VIEWER_FILE)
        return "<!doctype html><p>Document viewer not installed.</p>"
