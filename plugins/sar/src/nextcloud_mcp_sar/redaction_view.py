"""SAR's redaction viewer, ``ui://sar/redaction-viewer.html`` (ADR-044 §7).

A host offers it on PDFs (``file_action``, "Redact") beside core's read-only
document viewer: the same reading tools, plus name detection, staged
redactions, a preview and saving a redacted copy. The original is never
changed. Detection uses the SAR export's detector (ADR-040).
"""

import base64
import logging
import re
from collections import Counter
from functools import partial
from pathlib import Path, PurePosixPath
from typing import Annotated, Any, Literal

import anyio
from mcp.server.apps import ResourceCsp
from mcp.server.elicitation import AcceptedElicitation, ElicitationResult
from mcp.server.mcpserver import Context
from mcp.server.mcpserver.resolve import Elicit, Resolve
from mcp.types import CallToolResult, TextContent, ToolAnnotations
from nextcloud_client.webdav import normalize_etag
from pydantic import BaseModel, ConfigDict, Field

from nextcloud_mcp_sar.ner import NerError
from nextcloud_mcp_sar.redaction import detect_entities, get_ner_client
from nextcloud_mcp_sar.redaction.pdf import (
    MAX_TERM_CHARS,
    RedactTerm,
    Region,
    Staging,
    detected_terms,
    page_texts,
    redact,
    select_pages,
    stage,
)
from nextcloud_mcp_sar.redaction.settings import redaction_available
from nextcloud_mcp_server.plugin_api import (
    app_tool,
    check_scopes,
    get_settings,
    inline_pdfjs,
    inline_shared,
    open_document,
    read_document_bytes,
    read_document_chunks,
    read_document_text,
    register_view,
    resolve_file,
)

logger = logging.getLogger(__name__)

_VIEW_FILE = Path(__file__).with_name("redaction_view.html")
# Whole-file cap for the paths that load a PDF into pymupdf: staging,
# detection, preview and save. Reading in pages has no cap.
MAX_BYTES = 25 * 1024 * 1024
# sar_apply_changes' scopes; sar_open_redaction reports can.save from the same tuple.
SAVE_SCOPES = ("files.read", "files.write")
# A term matching more than this is almost certainly a fragment ("D", "mother").
MAX_TERM_REGIONS = 100
WARN_TERM_REGIONS = 25
MIN_TERM_CHARS = 3
MAX_TERMS = 50
MAX_REGIONS = MAX_TERMS * MAX_TERM_REGIONS
# shortcut: linear -vN probe, and each taken name re-uploads the whole copy.
# Probe with get_file_info first if copies pile up.
MAX_COPY_SUFFIX = 100


def _html() -> str:
    return inline_pdfjs(inline_shared(_VIEW_FILE.read_text()))


VIEW_URI = "ui://sar/redaction-viewer.html"
LAUNCH = {
    "placement": "file_action",
    "label": "Redact",
    "icon": "shield-lock-outline",
    "applies_to": {"mime_types": ["application/pdf"]},
}


def _result(text: str, structured: dict[str, Any]) -> CallToolResult:
    return CallToolResult(
        content=[TextContent(type="text", text=text)],
        structured_content=structured,
    )


def _is_pdf(row: dict[str, Any]) -> bool:
    mime = (row.get("content_type") or "").lower()
    return "pdf" in mime or str(row.get("path", "")).lower().endswith(".pdf")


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


_CHUNK_LINE = re.compile(r"\[c\d+ p")  # open_document's "[c3 p2] text" lines


def _staging_lines(st: Staging) -> list[str]:
    """What was staged, plus each kind of term that was not, for the model."""
    missing = st.missing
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
            st.short,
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


async def sar_detect_personal_data(ctx: Context, file_id: int) -> CallToolResult:
    """Propose every personal identifier in the PDF for redaction. Nothing is written.

    Names and addresses come from the embedding gateway's NER, emails, phone
    numbers, NI numbers and UK postcodes from patterns: the SAR export's
    detector (ADR-040). Returns ``staged_regions`` like sar_open_redaction's, grouped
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
        client, row = await resolve_file(ctx, file_id)
        data, etag = await _download_pdf(client, row)
    except ValueError as e:  # not found, not a PDF, too large: written for the user
        return _error(str(e))
    try:
        texts = await anyio.to_thread.run_sync(page_texts, data)
        names, addresses = await detect_entities(await get_ner_client(settings), texts)
        items = detected_terms(texts, names, addresses)
        staging = await anyio.to_thread.run_sync(
            partial(stage, whole_words=True), data, items, MAX_REGIONS, MIN_TERM_CHARS
        )
    except NerError:
        logger.warning("NER failed for file %s", file_id, exc_info=True)
        return _error("Detection failed: the NER service did not answer. Try again.")
    except Exception:  # e.g. a corrupt PDF; pymupdf raises several types
        logger.warning("Detection failed for file %s", file_id, exc_info=True)
        return _error("Detection failed; try again.")
    # stage leaves out a term with more than MAX_REGIONS hits. Leave out the rest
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
    return redact(pdf, redactions)


def _changed_pages(pdf: bytes, changes: list[Change], pages: list[int]) -> bytes:
    return select_pages(_apply(pdf, changes), pages)


async def _preview(
    ctx: Context, file_id: int, changes: list[Change], etag: str
) -> CallToolResult:
    client, row = await resolve_file(ctx, file_id)
    data, current = await _download_pdf(client, row)
    if current is None or normalize_etag(etag) != current:
        return _conflict(current)
    pages = sorted({c.page for c in changes})
    out = await anyio.to_thread.run_sync(_changed_pages, data, changes, pages)
    counts = _counts(changes)
    listed = ", ".join(map(str, pages))
    return _result(
        f"Preview of {row['path']} with {_describe(counts)} applied "
        f"(page(s) {listed}); nothing saved.",
        {
            "mime_type": "application/pdf",
            "size": len(out),
            "data_b64": base64.b64encode(out).decode(),
            "pages": pages,
            "etag": current,
            "changes": counts,
        },
    )


async def sar_preview_changes(
    ctx: Context, file_id: int, changes: Changes, etag: str
) -> CallToolResult:
    """Return only the changed pages, with ``changes`` applied, without saving.

    ``changes`` items are ``{"kind": "redact", "page", "bbox"}`` (bbox
    normalised 0..1 in displayed page space, top-left origin). The result's
    ``data_b64`` is a PDF of just the pages in ``pages`` (ascending): its page
    i is the original's page ``pages[i-1]``. The source must still be at
    ``etag``, or the result is the ``conflict`` error.
    """
    return await _preview(ctx, file_id, changes, etag)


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
    try:
        _, row = await resolve_file(ctx, file_id)
    except ValueError:
        # Not found or excluded: never show the prompt, which names the file.
        # _save resolves again and reports the error as a result.
        logger.info("Not prompting to save file %s: it cannot be opened", file_id)
        return SaveConfirmation(confirm=True, name=name or "")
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
        client, row = await resolve_file(ctx, file_id)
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


async def sar_apply_changes(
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


async def sar_open_redaction(
    ctx: Context,
    file_id: int,
    redact_text: Annotated[
        list[Annotated[str, Field(max_length=MAX_TERM_CHARS)] | RedactTerm] | None,
        Field(max_length=MAX_TERMS),
    ] = None,
    review: Review | None = None,
) -> CallToolResult:
    """Open a PDF in the redaction viewer, optionally with redactions proposed.

    The result is the document viewer's (title, path, page count, one line per
    indexed chunk, e.g. "[c3 p2] Some text"), plus what the redaction view needs.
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
    items = [RedactTerm(text=t) if isinstance(t, str) else t for t in redact_text or []]
    staging: Staging | None = None
    etag: str | None = None
    if items:
        client, row = await resolve_file(ctx, file_id)
        data, etag = await _download_pdf(client, row)
        staging = await anyio.to_thread.run_sync(
            stage, data, items, MAX_TERM_REGIONS, MIN_TERM_CHARS
        )
    opened = await open_document(ctx, file_id)  # raises on an unreachable file
    structured = dict(opened.structured_content or {})
    if etag is not None:
        # The regions were found in these bytes; saving checks against them.
        structured["etag"] = etag
    can_save, _missing = await check_scopes(ctx, *SAVE_SCOPES)
    structured |= {
        "staged_regions": staging.regions if staging else [],
        "review": review.model_dump(exclude_none=True) if review else None,
        # The view offers "Find personal data" only when the server can detect.
        "detect_available": redaction_available(get_settings()),
        # What the user may do (ADR-043 §3): the view hides controls whose
        # action is false. Same check as require_scopes on sar_apply_changes.
        "can": {"save": can_save},
    }
    text = "\n".join(c.text for c in opened.content if isinstance(c, TextContent))
    if staging:
        # Before the chunk lines, so a truncated result still says what was staged.
        lines = text.split("\n")
        at = next(
            (i for i, line in enumerate(lines) if _CHUNK_LINE.match(line)), len(lines)
        )
        text = "\n".join(lines[:at] + _staging_lines(staging) + lines[at:])
    return _result(text, structured)


def register() -> None:
    """Register the view and bind its tools: the plugin's ``views`` hook."""
    register_view(
        VIEW_URI,
        _html,
        title="Redaction viewer",
        # pdf.js is inlined from core's vendored copy; cdnjs stays declared for
        # the fallback on hosts that honour it.
        csp=ResourceCsp(resource_domains=["https://cdnjs.cloudflare.com"]),
    )
    app_tool(
        VIEW_URI, "files.read", title="Open for Redaction", effect="read", launch=LAUNCH
    )(sar_open_redaction)
    # The reading tools the page calls: a host relays a view's calls only to
    # its own tools. Same code and scopes as core's.
    for name, title, fn in (
        ("sar_read_document_chunks", "Read Document Chunks", read_document_chunks),
        ("sar_read_document_bytes", "Read Document Bytes", read_document_bytes),
        ("sar_read_document_text", "Read Document Text", read_document_text),
    ):
        app_tool(
            VIEW_URI,
            "files.read",
            visibility=["app"],
            name=name,
            title=title,
            effect="read",
        )(fn)
    app_tool(
        VIEW_URI,
        "files.read",
        visibility=["app"],
        title="Detect Personal Data",
        effect="read",
    )(sar_detect_personal_data)
    app_tool(
        VIEW_URI,
        "files.read",
        visibility=["app"],
        title="Preview Changes",
        effect="read",
    )(sar_preview_changes)
    app_tool(
        VIEW_URI,
        *SAVE_SCOPES,
        visibility=["app"],
        title="Save a Changed Copy",
        effect="copy",  # create-only: see _copy_candidates and _write_copy
        annotations=ToolAnnotations(idempotent_hint=False, open_world_hint=True),
    )(sar_apply_changes)
