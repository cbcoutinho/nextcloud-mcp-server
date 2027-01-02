import base64
import contextlib
import dataclasses
import functools
import logging
import posixpath
from typing import TYPE_CHECKING, Annotated, Any, Literal, Optional

import anyio
from anyio.to_thread import run_sync
from httpx2 import HTTPStatusError
from mcp.server.mcpserver import Context, MCPServer
from mcp.server.mcpserver.exceptions import ToolError
from mcp.types import ToolAnnotations
from nextcloud_client.comments import (
    COMMENT_MAX_LENGTH,
    is_blank_comment,
    measured_length,
)
from nextcloud_client.log_safety import describe_file
from nextcloud_client.webdav import (
    OversizeDownload,
    VersionLabelRejected,
    like_predicate,
    normalize_etag,
    xml_text_problem,
)
from pydantic import Field

from nextcloud_mcp_server.astrolabe_links import astrolabe_browser_base
from nextcloud_mcp_server.auth import require_scopes
from nextcloud_mcp_server.config import get_settings
from nextcloud_mcp_server.context import get_client
from nextcloud_mcp_server.features import documents_installed
from nextcloud_mcp_server.links import file_url, with_links
from nextcloud_mcp_server.models import (
    CopyResourceResponse,
    CreateFileCommentResponse,
    DirectoryListing,
    FileComment,
    FileInfo,
    ListFileCommentsResponse,
    MoveResourceResponse,
    ReadFileResponse,
    SearchFilesResponse,
    WriteFileResponse,
)
from nextcloud_mcp_server.models.webdav import (
    DiffRange,
    DiffVersionsResponse,
    EditFileResponse,
    FileEdit,
    FilesByTagResponse,
    FileTagsResponse,
    FileVersion,
    GrepContextLine,
    GrepFileMatch,
    GrepFileResponse,
    ListTagsResponse,
    ListTrashResponse,
    ListVersionsResponse,
    ParseStatus,
    ReadVersionResponse,
    RestoreFromTrashResponse,
    RestoreVersionResponse,
    SetVersionLabelResponse,
    SystemTag,
    TagFileResponse,
    TrashEntry,
    VersionDiffSide,
)
from nextcloud_mcp_server.observability.metrics import instrument_tool
from nextcloud_mcp_server.server.tag_exclusion import (
    FileAccessPolicy,
    file_access_policy,
    get_excluded_file_paths,
    protected_tag_names,
    resolve_tool_file_info,
)
from nextcloud_mcp_server.server.webdav_download import (
    configure_webdav_download_tools,
)
from nextcloud_mcp_server.server.webdav_image import configure_webdav_image_tools
from nextcloud_mcp_server.utils.text_edit import (
    EditError,
    GrepQueryError,
    GrepResult,
    LineRangeError,
    LineWindow,
    NotUtf8Error,
    TextEdit,
    apply_edits,
    check_grep_query,
    grep_lines,
    is_editable_text,
    line_window,
    normalize_content_type,
    unified_diff,
)
from nextcloud_mcp_server.utils.version_diff import (
    DIFF_MAX_CONTEXT_LINES,
    DIFF_MAX_INPUT_BYTES,
    DIFF_RANGES_DEFAULT_LIMIT,
    DIFF_RANGES_MAX_LIMIT,
    ChangedRange,
    compare_revisions,
)

if TYPE_CHECKING:  # pragma: no cover - import cycle / lazy-import guard
    from nextcloud_client import NextcloudClient

    from nextcloud_mcp_server.document_source import DocumentSource

logger = logging.getLogger(__name__)

_DOCUMENTS_HINT = "Install it with: pip install 'nextcloud-mcp-server[documents]'"
# What the ``documents`` extra would parse (utils.document_parser
# .is_parseable_document), checked without importing it. Only these get the
# install hint, so a JSON or XML file -- returned raw either way -- doesn't point
# at an extra that would not change anything. test_webdav_tools_exclusion.py
# fails if a processor starts declaring a type this does not cover.
_DOCUMENT_TYPE_PREFIXES = (
    "application/pdf",
    "application/msword",
    "application/rtf",
    "application/epub+zip",
    "application/x-msg",
    "application/vnd.openxmlformats-officedocument.",
    "application/vnd.oasis.opendocument.",
    "application/vnd.ms-",
    "message/rfc822",
    # Images are parsed only by the OCR tier, which also needs configuring, but
    # its client comes from the same extra -- so the hint is deliberately broad.
    "image/",
)

# move_resource/copy_resource return (rather than raise) on these, since they
# are conditions a caller reacts to rather than transport failures. They are
# what makes ``success`` False on the typed response.
_WEBDAV_CONFLICT_STATUSES = frozenset({404, 409, 412})

#: Ceiling on the bytes an unparsed file may contribute to one MCP response.
#: Base64 inflates by ~4/3 and the whole thing lands in a model's context, so a
#: large binary is not merely expensive to return -- it is unusable once it
#: arrives. Past this the response carries the file's metadata and says why the
#: content is absent. A constant rather than a setting: the useful bound is the
#: client's context, not anything an operator knows better.
RAW_CONTENT_MAX_BYTES = 5 * 1024 * 1024

#: Bounds for nc_webdav_grep_file. The file is downloaded whole before it is
#: searched, so its size bounds the transfer; the time limit bounds the scan
#: (the matcher checks it per line and per occurrence, since a worker thread
#: cannot be cancelled); the response limit keeps many long excerpts from
#: filling a model's context. Constants, like RAW_CONTENT_MAX_BYTES: the useful
#: bounds are the client's, not anything an operator knows better.
GREP_MAX_FILE_BYTES = 20 * 1024 * 1024
GREP_TIME_LIMIT_SECONDS = 10.0
GREP_MAX_RESPONSE_BYTES = 64 * 1024
GREP_MAX_QUERY_CHARS = 500


def _stamp_url(response: ReadFileResponse, url: str | None) -> ReadFileResponse:
    """Attach the Files-app link to a response, in place.

    Stamped after the fact rather than passed into every ``ReadFileResponse(...)``
    in this module: the read path builds one at five separate sites, and a
    constructor argument that one of them forgets reverts silently to None (the
    failure mode ``test_semantic_result_field_parity.py`` exists to catch in the
    semantic tool). Every return goes through here instead, so a sixth site
    added later is linked by construction rather than by remembering to.
    """
    response.url = url
    return response


#: Stand-in for "to the last page" when page_end is omitted. The slice worker
#: clamps to the real page count, so any value past it behaves the same.
_LAST_PAGE = 2**31 - 1


async def _slice_pages(
    source: "DocumentSource",
    path: str,
    page_start: int | None,
    page_end: int | None,
    settings: Any,
    scratch: contextlib.AsyncExitStack,
) -> tuple["DocumentSource", int, int, int, list[str]]:
    """Cut the requested pages of a spooled PDF into their own spool file.

    Returns ``(slice_source, first, last, page_count, notes)``, pages 1-based and
    inclusive. The slice file's lifetime is bound to ``scratch``.

    Slicing BEFORE the pipeline, rather than teaching each tier to take a page
    range, means every tier (fast, structured, OCR) parses only these pages with
    no change of its own, the markdown page gate counts the requested pages
    rather than the whole document, and per-page bookkeeping such as the
    under-extraction recovery stays index-aligned. Page numbers in the result are
    slice-relative and are shifted back by the caller.

    Raises ``ToolError`` for a start past the end, ``PdfParseFailed`` when the
    document cannot be sliced at all.
    """
    from nextcloud_mcp_server.document_processors._isolation import (  # noqa: PLC0415
        slice_pdf_pages,
    )
    from nextcloud_mcp_server.document_source import (  # noqa: PLC0415
        SpooledDocumentSource,
        spool_target,
    )

    first = page_start or 1
    target = scratch.enter_context(spool_target(settings.document_spool_dir))
    page_count = await slice_pdf_pages(
        str(source.path()),
        str(target),
        first,
        page_end or _LAST_PAGE,
        timeout_seconds=settings.document_parse_timeout_seconds,
        mem_limit_mb=settings.document_parse_mem_limit_mb,
        process_slots=settings.document_parse_process_slots,
    )
    if first > page_count:
        raise ToolError(
            f"page_start={first} is past the end of {path!r}, which has "
            f"{page_count} page(s)."
        )
    last = min(page_end or page_count, page_count)
    notes = []
    if page_end is not None and page_end > page_count:
        notes.append(
            f"page_end={page_end} is past the end of the document, so pages "
            f"{first}-{last} of {page_count} are returned."
        )
    slice_source = SpooledDocumentSource(
        spool_path=target,
        content_type=source.content_type,
        filename=source.filename,
        etag=getattr(source, "etag", None),
    )
    return slice_source, first, last, page_count, notes


async def _raw_response(
    source: "DocumentSource",
    path: str,
    parse_status: ParseStatus,
    notes: list[str],
    *,
    parse_tier: str | None = None,
    parse_processor: str | None = None,
    parsing_metadata: dict | None = None,
) -> ReadFileResponse:
    """Return the file itself: decoded text, or base64 bytes.

    Reads back from the spool rather than from a download buffer held across the
    parse -- that buffer is what used to make peak memory scale with document
    size -- and stops at :data:`RAW_CONTENT_MAX_BYTES` so the "we could not parse
    it" fallback cannot itself blow up the response.

    Peak here is bounded accordingly: on the only path that reaches this with a
    parse behind it (a FAILED parse), the failed result carries no text, so what
    is resident is one capped read. A successful parse returns its text directly
    and never calls this.

    The read runs on a worker thread: it is a synchronous disk read that would
    otherwise stall every other request on this event loop.
    """
    size = source.size
    content_type = source.content_type
    # Genuinely optional: only a streamed (spooled) source carries the origin's
    # etag; an in-memory one has no transport response to have read it from.
    etag = getattr(source, "etag", None)

    def _read_capped() -> bytes | None:
        if size > RAW_CONTENT_MAX_BYTES:
            return None
        with source.open() as fh:
            return fh.read()

    content = await run_sync(_read_capped)

    if content is None:
        return ReadFileResponse(
            path=path,
            content="",
            content_type=content_type,
            size=size,
            parse_status=parse_status,
            parse_tier=parse_tier,
            parse_processor=parse_processor,
            parse_notes=[
                *notes,
                f"The file itself ({size / (1024 * 1024):.1f} MB) is too large to "
                f"return inline; download it from Nextcloud directly.",
            ],
            parsing_metadata=parsing_metadata,
            etag=etag,
        )

    if content_type.startswith("text/"):
        try:
            return ReadFileResponse(
                path=path,
                content=content.decode("utf-8"),
                content_type=content_type,
                size=size,
                parse_status=parse_status,
                parse_tier=parse_tier,
                parse_processor=parse_processor,
                parse_notes=notes,
                parsing_metadata=parsing_metadata,
                etag=etag,
            )
        except UnicodeDecodeError:
            # Mislabelled text/*: fall through and hand back the bytes.
            pass

    return ReadFileResponse(
        path=path,
        content=base64.b64encode(content).decode("ascii"),
        content_type=content_type,
        size=size,
        encoding="base64",
        content_format="base64",
        parse_status=parse_status,
        parse_tier=parse_tier,
        parse_processor=parse_processor,
        parse_notes=notes,
        parsing_metadata=parsing_metadata,
        etag=etag,
    )


async def _line_range_response(
    source: "DocumentSource",
    path: str,
    start: int,
    end: int | None,
    *,
    numbered: bool,
    parse_status: ParseStatus,
) -> ReadFileResponse:
    """Return lines ``start`` to ``end`` of a spooled text file.

    Iterates the spool line by line, so only the window is held in memory and a
    long log file can be read in parts. The window is capped at
    :data:`RAW_CONTENT_MAX_BYTES` like any other inline content, even when a
    single line is bigger than that (minified JSON): that line is returned cut
    off, ``line_end`` names it, and ``parse_notes`` says so.

    Raises:
        ToolError: ``start`` lies past the end, or the window is not UTF-8.
    """

    def _read() -> LineWindow:
        with source.open() as fh:
            return line_window(
                fh, start, end, numbered=numbered, max_bytes=RAW_CONTENT_MAX_BYTES
            )

    try:
        window = await run_sync(_read)
    except LineRangeError as e:
        raise ToolError(f"{e} ({path!r})") from e
    except UnicodeDecodeError as e:
        raise ToolError(
            f"{path!r} is not UTF-8 text, so it cannot be read by lines. Read it "
            f"without line_start/line_end."
        ) from e

    limit_mb = RAW_CONTENT_MAX_BYTES // (1024 * 1024)
    more_lines = window.last < window.total and (end is None or window.last < end)
    notes = []
    if window.last_line_cut:
        # The window holds a single, incomplete line. Pointing at the next
        # line is right, since the rest of this one cannot be fetched by range.
        notes.append(
            f"Line {window.last} is longer than the {limit_mb} MB one response "
            f"can carry, so only its start is returned and the rest of it is "
            f"cut off."
            + (
                f" The lines after it start at line_start={window.last + 1}."
                if more_lines
                else ""
            )
        )
    elif window.truncated:
        notes.append(
            f"Only lines {window.first}-{window.last} fit into one response "
            f"({limit_mb} MB). Continue with line_start={window.last + 1}."
        )
    return ReadFileResponse(
        path=path,
        content=window.content,
        content_type=source.content_type,
        size=source.size,
        parse_status=parse_status,
        parse_notes=notes,
        line_start=window.first,
        line_end=window.last,
        total_lines=window.total,
        # getattr for the same reason as in _raw_response: only a spooled
        # source carries the origin's etag, the DocumentSource type does not.
        etag=getattr(source, "etag", None),
    )


def _not_editable_message(path: str, content_type: str | None) -> str:
    """Why ``nc_webdav_edit_file`` refuses ``path``, and what to do instead."""
    media_type = normalize_content_type(content_type)
    what = f"content type {media_type!r}" if media_type else "no content type"
    # For a generic type (octet-stream) the file name decides, so show it.
    extension = posixpath.splitext(posixpath.basename(path))[1]
    if extension:
        what += f" and the extension {extension!r}"
    return (
        f"{path!r} has {what}, which nc_webdav_edit_file does not edit. It only "
        "edits plain UTF-8 text files such as Markdown, YAML, JSON, configuration "
        "files and source code, because a text edit would corrupt a PDF, an "
        "Office or OpenDocument file, an image, audio, video or an archive. To "
        "replace the whole file, use nc_webdav_write_file."
    )


def _as_int(raw: Any) -> Optional[int]:
    """DAV numbers arrive as text; a non-numeric one costs that field, not the row."""
    try:
        return int(raw)
    except (TypeError, ValueError):
        return None


def _file_version(v: dict[str, Any]) -> FileVersion:
    """Shape one client-layer version entry into the MCP model.

    An absent label or author reaches here as ``""`` (an empty DAV element) or
    ``None`` (the backend does not record it); both mean "not set".
    """
    return FileVersion(
        version_id=v["version_id"],
        size=_as_int(v.get("size")),
        modified=v.get("modified"),
        content_type=v.get("content_type") or None,
        revision_etag=v.get("revision_etag"),
        label=v.get("label") or None,
        author=v.get("author") or None,
        is_current=v.get("is_current"),
    )


async def _access_policy(client: "NextcloudClient") -> FileAccessPolicy:
    """This call's ``EXCLUDED_TAGS``/``ALLOWED_TAGS`` policy.

    Resolves the excluded paths through this module's
    ``get_excluded_file_paths``, so the request count with ``ALLOWED_TAGS``
    empty is unchanged.
    """
    excluded = await get_excluded_file_paths(client.webdav)
    return await file_access_policy(client.webdav, excluded)


def _refuse_protected_tag(tag: str) -> None:
    """Refuse a tag named in ``ALLOWED_TAGS`` or ``EXCLUDED_TAGS``.

    Only while ``ALLOWED_TAGS`` is set: attaching an allowed tag, or removing
    an excluded one, would let the caller widen its own access.
    """
    if tag.strip().casefold() in protected_tag_names():
        raise ToolError(
            f"Tag {tag!r} controls file access for this server and cannot be "
            "attached or removed through it"
        )


async def _resolve_file_id(client: "NextcloudClient", path: str) -> int:
    """Resolve ``path`` to the numeric file ID the DAV collections are keyed by.

    Shared by the comment and tag tools so the excluded-tag guard and the
    does-it-exist check cannot drift between them.

    Raises:
        ToolError: If the path is excluded by tag, resolves to nothing, or
            resolves to something that is not a numeric file id.
    """
    policy = await _access_policy(client)
    policy.check(path)

    file_id = await client.webdav.get_fileid(path)
    if file_id is None:
        raise ToolError(f"File not found: {path!r}")
    try:
        return int(file_id)
    except ValueError:
        # Nextcloud always reports a numeric oc:fileid; anything else means the
        # PROPFIND response shape changed, and a clear refusal beats a
        # ValueError from deep inside the URL we would have built with it.
        raise ToolError(
            f"Unexpected non-numeric file id {file_id!r} for {path!r}"
        ) from None


async def _resolve_file_info(client: "NextcloudClient", path: str) -> dict[str, Any]:
    """Like :func:`_resolve_file_id`, but return the file's DAV properties.

    The version tools need the live file's ``last_modified`` (to tell which
    listed version is the current one) and ``etag`` alongside its id, and one
    Depth-0 PROPFIND answers all three.

    Raises:
        ToolError: If the path is excluded by tag, does not exist, or the
            server's answer carries no file id.
    """
    return await resolve_tool_file_info(
        client.webdav, path, f"{path!r} is a folder; only files have versions"
    )


_NotComparedReason = Literal["too_large", "content_missing", "changed_during_read"]

_NOT_COMPARED_MESSAGES: dict[_NotComparedReason, str] = {
    "too_large": (
        f"Version {{vid}} is larger than the {DIFF_MAX_INPUT_BYTES} byte limit "
        f"for a comparison. Read it, or a line range of it, with "
        f"nc_webdav_read_version."
    ),
    "content_missing": (
        "Version {vid} has no stored content (it may have expired). The current "
        "content is never used in its place."
    ),
    "changed_during_read": (
        "The file changed while version {vid} was read. List its versions again."
    ),
}


async def _read_revision(
    client: "NextcloudClient",
    path: str,
    file_id: Any,
    match: dict[str, Any],
    live_etag: str | None,
) -> tuple[bytes | None, str | None, _NotComparedReason | None]:
    """Download one listed revision in full for a comparison.

    Returns ``(content, content_type, None)``, or ``(None, None, reason)`` when
    the complete content cannot be had. Never substitutes the current content
    for a missing historical one.
    """
    from nextcloud_mcp_server.document_source import (  # noqa: PLC0415
        spool_target,
    )

    listed_size = _as_int(match.get("size"))
    if listed_size is not None and listed_size > DIFF_MAX_INPUT_BYTES:
        return None, None, "too_large"
    try:
        with spool_target(get_settings().document_spool_dir) as target:
            if match["is_current"]:
                try:
                    _, content_type, etag = await client.webdav.stream_to_file(
                        path, target, max_bytes=DIFF_MAX_INPUT_BYTES
                    )
                except HTTPStatusError as e:
                    if e.response.status_code == 404:
                        # Resolved a moment ago, gone now: deleted or moved
                        # between the PROPFIND and the download.
                        logger.debug(
                            "Current revision of %s vanished (HTTP %s)",
                            describe_file(file_id, path),
                            e.response.status_code,
                        )
                        return None, None, "changed_during_read"
                    raise
                # As in nc_webdav_read_version: newer bytes under the listed
                # current id would answer a different question.
                expected = normalize_etag(live_etag)
                if expected and normalize_etag(etag) != expected:
                    return None, None, "changed_during_read"
            else:
                try:
                    _, content_type, _ = await client.webdav.stream_version_to_file(
                        file_id,
                        match["version_id"],
                        target,
                        max_bytes=DIFF_MAX_INPUT_BYTES,
                    )
                except HTTPStatusError as e:
                    if e.response.status_code == 404:
                        logger.debug(
                            "Version %s of %s has no stored content (HTTP %s)",
                            match["version_id"],
                            describe_file(file_id, path),
                            e.response.status_code,
                        )
                        return None, None, "content_missing"
                    raise
            content = await run_sync(target.read_bytes)
    except OversizeDownload:
        return None, None, "too_large"
    return content, content_type, None


def _range_page(
    ranges: tuple[ChangedRange, ...] | None,
    detail: str,
    offset: int,
    limit: int,
) -> dict[str, Any]:
    """The ``ranges`` response fields for one page (none in unified mode).

    The page is a slice of the full list, so joined pages equal the unpaged
    list. Undiffable content has no ranges and no total.
    """
    if detail != "ranges" or ranges is None:
        return {}
    page = ranges[offset : offset + limit]
    return {
        "ranges": [DiffRange(**dataclasses.asdict(r)) for r in page],
        "range_total": len(ranges),
        "offset": offset,
        "has_more": offset + len(page) < len(ranges),
    }


def _diff_side(
    match: dict[str, Any],
    content: bytes | None,
    content_type: str | None,
    live_etag: str | None,
) -> VersionDiffSide:
    is_current = bool(match["is_current"])
    return VersionDiffSide(
        version_id=match["version_id"],
        is_current=is_current,
        modified=match.get("modified"),
        size=len(content) if content is not None else None,
        content_type=content_type or match.get("content_type") or None,
        revision_etag=match.get("revision_etag"),
        # Only a verified read of the current revision may carry the live
        # ETag, so a historical id is never mistaken for a write precondition.
        etag=live_etag if is_current and content is not None else None,
        label=match.get("label") or None,
        author=match.get("author") or None,
    )


def configure_webdav_tools(mcp: MCPServer):
    # WebDAV file system tools
    @mcp.tool(
        title="List Files and Directories",
        annotations=ToolAnnotations(
            read_only_hint=True,
            open_world_hint=True,
        ),
    )
    @require_scopes("files.read")
    @with_links
    @instrument_tool
    async def nc_webdav_list_directory(
        ctx: Context, path: str = ""
    ) -> DirectoryListing:
        """List files and directories in the specified NextCloud path.

        When ``EXCLUDED_TAGS`` is configured: raises ``ToolError`` if the
        listed path itself is tagged (or sits inside a tagged folder),
        and otherwise omits any tagged children from the listing. The
        early guard is consistent with the mutating tools and avoids a
        round-trip to Nextcloud for a known-excluded path.

        Args:
            path: Directory path to list (empty string for root directory)

        Returns:
            DirectoryListing with files, total_count, directories_count, files_count, and total_size
        """
        client = await get_client(ctx)

        # Resolve once and use for both the path-itself guard and the
        # children filter below.
        policy = await _access_policy(client)
        # With ALLOWED_TAGS set, the folders above an allowed folder may be
        # listed (and listed in), so a client can navigate down to it.
        policy.check(path, navigable=True)

        items = await client.webdav.list_directory(path)

        # Filter out child files/folders carrying an excluded tag, and those
        # neither allowed nor above an allowed folder.
        if policy.active:
            items = [i for i in items if policy.is_navigable(i.get("path", ""))]

        # Convert to FileInfo models
        file_infos = [FileInfo(**item) for item in items]

        # Calculate metadata
        directories_count = sum(1 for f in file_infos if f.is_directory)
        files_count = sum(1 for f in file_infos if not f.is_directory)
        total_size = sum(f.size or 0 for f in file_infos if not f.is_directory)

        return DirectoryListing(
            path=path,
            files=file_infos,
            total_count=len(file_infos),
            directories_count=directories_count,
            files_count=files_count,
            total_size=total_size,
        )

    @mcp.tool(
        title="Read File",
        annotations=ToolAnnotations(
            read_only_hint=True,
            open_world_hint=True,
        ),
    )
    @require_scopes("files.read")
    @instrument_tool
    async def nc_webdav_read_file(
        path: str,
        ctx: Context,
        parse_document: Literal["auto", "markdown", "raw"] = "auto",
        page_start: int | None = None,
        page_end: int | None = None,
        line_start: int | None = None,
        line_end: int | None = None,
        line_numbers: bool = False,
    ) -> ReadFileResponse:
        """Read the content of a file from NextCloud.

        For photos, screenshots and other images, use nc_webdav_view_image
        instead: it shows you the image itself, while this tool returns it as
        base64 text or OCR output.

        When the user or the client needs the original bytes of a non-text
        file (a ZIP archive, an Office document, a PDF, an image) rather than
        its text, use nc_webdav_download_file: it returns a resource link the
        client reads itself, so the bytes never pass through your context.

        Raises ``ToolError`` when ``EXCLUDED_TAGS`` is configured and the
        file (or an ancestor folder) carries an excluded system tag.

        Args:
            path: Full path to the file to read
            parse_document: How to handle a document (PDF, DOCX, image, ...):

                - ``"auto"`` (default): extract its text. Cheapest route that
                  works -- a PDF with a good text layer is read directly, and a
                  scanned one escalates to OCR when the server has OCR enabled.
                - ``"markdown"``: additionally reconstruct structure (headings,
                  tables) rather than returning a flat text layer. Costs a
                  second, slower parse and is bounded by a page ceiling, when it
                  cannot be honoured the response says so instead of pretending.
                - ``"raw"``: do not parse. Text files are decoded, anything else
                  comes back base64-encoded.

                Files no processor handles (plain text, JSON, archives) are
                unaffected by this argument.
            page_start: PDF only. First page to read (1-based). Omit it, and
                page_end, to read the whole document. Use a range for a long
                PDF: only those pages are parsed and returned, which is faster
                and keeps the response to a size you can use. The markdown page
                ceiling then counts only the requested pages.
            page_end: PDF only. Last page to read (1-based, inclusive). Omitted
                means through the last page. A value past the end is clamped to
                the last page and noted in parse_notes. Neither argument can be
                combined with parse_document="raw".
            line_start: Text files only. First line to read (1-based). Use a
                line range to look at part of a long text file instead of
                loading all of it, for example to find the passage to change
                with nc_webdav_edit_file. Cannot be combined with page_start or
                page_end.
            line_end: Text files only. Last line to read (1-based, inclusive).
                Omitted means through the last line. A value past the end is
                clamped. ``total_lines`` in the response says how long the file
                is. A single line longer than the response limit is returned
                cut off, and parse_notes says so.
            line_numbers: Prefix each returned line with its number and a tab,
                for a line-range read. Strip that prefix again before quoting
                text in nc_webdav_edit_file.

        Returns:
            ``ReadFileResponse``. Alongside ``path``/``content``/``content_type``/
            ``size``/``etag`` it always describes what you are actually holding:

            - ``parse_status``: ``parsed`` / ``failed`` / ``skipped`` /
              ``not_applicable``.
            - ``content_format``: ``markdown``, ``text`` or ``base64``.
            - ``parse_tier`` / ``parse_processor``: which extraction tier
              produced the content (``fast``, ``structured``, ``ocr``).
            - ``parse_notes``: **if this is non-empty, tell the user what
              degraded** (OCR unavailable, structure not reconstructed, size cap,
              parse failure) rather than presenting the content as the complete
              document.
            - ``etag``: pass this back into ``nc_webdav_write_file``'s
              ``if_match`` when writing this same path later, so a manual edit
              made elsewhere in the meantime (e.g. in the Nextcloud web UI) is
              detected as a conflict instead of silently overwritten.
            - ``url``: a link that opens the file in Nextcloud. Offer it when
              reporting on the file, and especially when ``parse_notes`` says
              the extraction degraded.
            - ``page_count``: total pages in a parsed PDF. With ``page_start``/
              ``page_end`` (the pages actually returned) it tells you whether
              more remains to read.
        """
        paged = page_start is not None or page_end is not None
        if paged:
            if parse_document == "raw":
                raise ToolError(
                    "page_start/page_end select pages to parse, so they cannot be "
                    "combined with parse_document='raw'."
                )
            for name, value in (("page_start", page_start), ("page_end", page_end)):
                if value is not None and value < 1:
                    raise ToolError(
                        f"Invalid page range: {name}={value}, but pages are "
                        f"numbered from 1."
                    )
            if (
                page_start is not None
                and page_end is not None
                and page_end < page_start
            ):
                raise ToolError(
                    f"Invalid page range: page_end={page_end} precedes "
                    f"page_start={page_start}."
                )

        lined = line_start is not None or line_end is not None
        if lined:
            if paged:
                raise ToolError(
                    "A read takes either a page range (PDFs) or a line range "
                    "(text files), not both."
                )
            for name, value in (("line_start", line_start), ("line_end", line_end)):
                if value is not None and value < 1:
                    raise ToolError(
                        f"Invalid line range: {name}={value}, but lines are "
                        f"numbered from 1."
                    )
            if (
                line_start is not None
                and line_end is not None
                and line_end < line_start
            ):
                raise ToolError(
                    f"Invalid line range: line_end={line_end} precedes "
                    f"line_start={line_start}."
                )

        client = await get_client(ctx)

        # Block reads of paths carrying an excluded tag.
        policy = await _access_policy(client)
        policy.check(path)

        # Nextcloud's /f/ route needs the fileid, and a WebDAV GET does not
        # return one -- only a PUT sends OC-FileId -- so it costs a Depth-0
        # PROPFIND. Negligible beside the download-and-parse that follows, and
        # skipped entirely when no browser-reachable base URL is configured,
        # since there would be nothing to build a link from. Resolved once here
        # rather than at each of the five sites that build the response.
        #
        # Fail-open on purpose: the link is a convenience, the content is the
        # tool's job. A PROPFIND that 403s, times out or returns unparseable XML
        # must cost the caller its link, never its read -- so the lookup is
        # caught broadly (get_fileid raises HTTPStatusError, RequestError or
        # ParseError depending on how it goes wrong) and logged rather than
        # propagated. The read that follows surfaces any real access problem
        # with a far better error than this lookup could.
        browser_base = astrolabe_browser_base()
        url = None
        file_id: str | None = None
        if browser_base:
            try:
                file_id = await client.webdav.get_fileid(path)
                url = file_url(browser_base, file_id)
            except Exception as e:
                logger.debug(
                    "No file link for %s: fileid lookup failed (%s)",
                    describe_file(file_id, path),
                    type(e).__name__,
                )

        # Imported lazily so server startup never loads the document-parsing
        # stack (document_processors -> pymupdf -> _isolation). That stack is an
        # ingest-layer concern and, before this, broke Windows startup via a
        # Unix-only ``import resource`` (#877). It is only needed when a file is
        # actually read and parsed.
        #
        # Imported as a MODULE, not by name: this tool has a parameter called
        # ``parse_document``, and ``from ... import parse_document`` would rebind
        # it and silently discard the caller's choice.
        from nextcloud_client.webdav import OversizeDownload  # noqa: PLC0415

        from nextcloud_mcp_server.vector.spool import (  # noqa: PLC0415
            download_ceiling,
            spooled_document,
        )

        # Parsing needs the optional ``documents`` extra. Without it every file
        # is returned as it is, and a document says which extra would parse it.
        parsing = documents_installed()
        if parsing:
            from nextcloud_mcp_server.document_processors._isolation import (  # noqa: PLC0415
                PdfParseFailed,
            )
            from nextcloud_mcp_server.utils import document_parser  # noqa: PLC0415
        elif paged:
            raise ToolError(
                "page_start/page_end need PDF parsing, which this server does "
                f"not have installed. {_DOCUMENTS_HINT}"
            )

        settings = get_settings()
        ceiling = download_ceiling(settings)

        # Stream the document to a spool file instead of buffering the whole
        # response: this tool runs in the API role, which is not sized to hold a
        # multi-hundred-MB document in memory, and the tiered pipeline parses
        # straight from the path (page-windowed) once it is there. The ceiling is
        # the same one ingest streams under, so a runaway transfer is aborted
        # rather than filling the disk. The block owns the spool file: everything
        # that touches the document must happen inside it. ``scratch`` owns any
        # page-range slice of it, and exits first.
        try:
            async with (
                spooled_document(
                    client,
                    path,
                    spool_dir=settings.document_spool_dir,
                    max_bytes=ceiling,
                ) as source,
                contextlib.AsyncExitStack() as scratch,
            ):
                content_type = source.content_type
                etag = source.etag

                if lined:
                    if (
                        parsing
                        and parse_document != "raw"
                        and document_parser.is_parseable_document(content_type)
                    ):
                        raise ToolError(
                            f"line_start/line_end apply to text files, and {path!r} "
                            f"is {content_type!r}. Use page_start/page_end for a "
                            f"PDF, or read it without a range."
                        )
                    return _stamp_url(
                        await _line_range_response(
                            source,
                            path,
                            line_start or 1,
                            line_end,
                            numbered=line_numbers,
                            parse_status=(
                                "skipped"
                                if parse_document == "raw"
                                else "not_applicable"
                            ),
                        ),
                        url,
                    )

                # What the pipeline parses: the whole spool, or just the pages
                # asked for. ``source`` stays the whole file for the raw fallback.
                parse_source: "DocumentSource" = source
                page_range: tuple[int, int] | None = None
                page_count: int | None = None
                range_notes: list[str] = []
                if paged:
                    if content_type != "application/pdf":
                        raise ToolError(
                            f"page_start/page_end apply to PDFs only, and {path!r} "
                            f"is {content_type!r}. Read it without a page range."
                        )
                    try:
                        (
                            parse_source,
                            first,
                            last,
                            page_count,
                            range_notes,
                        ) = await _slice_pages(
                            source, path, page_start, page_end, settings, scratch
                        )
                    except PdfParseFailed as e:
                        return _stamp_url(
                            await _raw_response(
                                source,
                                path,
                                "failed",
                                [
                                    f"The requested pages could not be extracted "
                                    f"({e.reason}: {e}); the raw file is returned "
                                    f"instead."
                                ],
                            ),
                            url,
                        )
                    page_range = (first, last)

                async def _parse_failed(notes: list[str], **kwargs: Any):
                    """Raw fallback for a failed parse, scoped to what was asked for.

                    ``parse_source`` is the slice on a range read (else the whole
                    file), so a caller who asked for pages 5-10 gets those pages
                    back rather than the entire document, and is told so.
                    """
                    response = await _raw_response(
                        parse_source, path, "failed", range_notes + notes, **kwargs
                    )
                    if page_range is not None:
                        response.page_count = page_count
                        response.page_start, response.page_end = page_range
                        response.parse_notes.append(
                            f"The raw content is a PDF of pages {page_range[0]}-"
                            f"{page_range[1]} only, not the whole document."
                        )
                    return _stamp_url(response, url)

                if (
                    parsing
                    and parse_document != "raw"
                    and document_parser.is_parseable_document(content_type)
                ):
                    # Optional interactive cap (ADR-032): bound the SYNCHRONOUS
                    # parse so a slow VLM/OCR convert returns the raw file quickly
                    # instead of blocking past the MCP client's own timeout.
                    # Disabled (None) -> nullcontext. Only wraps this interactive
                    # tool; the async ingest/worker path is never bounded here.
                    read_cap = settings.document_read_timeout_seconds
                    cap_ctx = (
                        anyio.fail_after(read_cap)
                        if read_cap is not None
                        else contextlib.nullcontext()
                    )
                    try:
                        logger.info(
                            "Parsing document %s (mode=%s)",
                            describe_file(file_id, path, content_type=content_type),
                            parse_document,
                        )
                        with cap_ctx:
                            result = await document_parser.parse_document_source(
                                parse_source,
                                prefer_markdown=(parse_document == "markdown"),
                                progress_callback=ctx.report_progress,
                            )
                    except TimeoutError as e:
                        # Caught before the generic Exception (subclass-first). When
                        # the cap is set this is our anyio.fail_after tripping; when
                        # it is None the TimeoutError bubbled from a backend's own
                        # anyio timeout (e.g. the Mistral OCR path).
                        note = (
                            f"Parsing was aborted after {read_cap}s "
                            f"(DOCUMENT_READ_TIMEOUT_SECONDS); the raw file is "
                            f"returned instead."
                            if read_cap is not None
                            else f"Parsing timed out ({e}); the raw file is returned "
                            f"instead."
                        )
                        logger.warning(
                            "Parsing document %s timed out (%s)",
                            describe_file(file_id, path),
                            type(e).__name__,
                        )
                        return await _parse_failed([note])
                    except Exception as e:
                        logger.warning(
                            "Failed to parse document %s (%s)",
                            describe_file(file_id, path),
                            type(e).__name__,
                        )
                        return await _parse_failed(
                            [
                                f"Parsing failed ({type(e).__name__}: {e}); the "
                                f"raw file is returned instead."
                            ]
                        )

                    summary = document_parser.summarize_parse(
                        result,
                        settings,
                        markdown_requested=(parse_document == "markdown"),
                    )
                    if summary.status == "failed":
                        # An unsuccessful parse is never reported as content: hand
                        # back the raw file with the reason attached.
                        return await _parse_failed(
                            summary.notes,
                            parse_tier=summary.tier,
                            parse_processor=summary.processor,
                            parsing_metadata=result.metadata,
                        )
                    metadata = result.metadata or {}
                    if page_range is not None:
                        # The slice numbers its pages from 1. Shift them back so
                        # citations and highlights point at the real pages.
                        for boundary in metadata.get("page_boundaries") or []:
                            if isinstance(boundary.get("page"), int):
                                boundary["page"] += page_range[0] - 1
                    else:
                        page_count = metadata.get("page_count")
                    return _stamp_url(
                        ReadFileResponse(
                            path=path,
                            content=result.text,
                            content_type=content_type,
                            size=source.size,
                            parsed=True,
                            parse_status="parsed",
                            parse_tier=summary.tier,
                            parse_processor=summary.processor,
                            content_format=summary.content_format,
                            parse_notes=range_notes + summary.notes,
                            parsing_metadata=result.metadata,
                            page_count=page_count,
                            page_start=page_range[0] if page_range else None,
                            page_end=page_range[1] if page_range else None,
                            etag=etag,
                        ),
                        url,
                    )

                status: ParseStatus = (
                    "skipped" if parse_document == "raw" else "not_applicable"
                )
                notes = []
                if (
                    not parsing
                    and parse_document != "raw"
                    and content_type.startswith(_DOCUMENT_TYPE_PREFIXES)
                ):
                    notes.append(
                        "Text extraction for this file type is not installed on "
                        f"this server, so the raw file is returned. {_DOCUMENTS_HINT}"
                    )
                return _stamp_url(await _raw_response(source, path, status, notes), url)
        except OversizeDownload as e:
            # The transfer was aborted mid-flight, so there is no file left to
            # describe -- not even its content type. Say that plainly rather than
            # returning an empty response that reads like an empty document.
            raise ToolError(
                f"{path!r} was not downloaded: it exceeds the {ceiling} byte "
                f"transfer ceiling for a single read (twice "
                f"DOCUMENT_MAX_PDF_SIZE_MB). {e}"
            ) from e

    @mcp.tool(
        title="Search Text in File",
        annotations=ToolAnnotations(
            read_only_hint=True,
            open_world_hint=True,
        ),
    )
    @require_scopes("files.read")
    @instrument_tool
    async def nc_webdav_grep_file(
        path: str,
        query: Annotated[str, Field(min_length=1, max_length=GREP_MAX_QUERY_CHARS)],
        ctx: Context,
        context_lines: Annotated[int, Field(ge=0, le=5)] = 2,
        max_matches: Annotated[int, Field(ge=1, le=200)] = 50,
    ) -> GrepFileResponse:
        """Find an exact string in one text file and return only the matching lines.

        Use this when you already know which file holds a value and need to
        find it without reading the whole file, then read around a match with
        nc_webdav_read_file's line_start/line_end. It searches the file's
        current content, not the search index. To find which files contain
        something, use nc_webdav_search_files or the semantic search instead.

        The query is a literal, case-sensitive string on a single line: no
        regex, no wildcards. Punctuation, whitespace and backslashes must
        match exactly. Overlapping occurrences are all reported. Plain UTF-8
        text files only (Markdown, text, JSON, YAML, CSV, source code, ...).
        Line endings and a byte-order mark are not part of any line.

        Raises ``ToolError`` when the file does not exist, is not a plain
        UTF-8 text file, is larger than the search limit, or carries an
        excluded tag (``EXCLUDED_TAGS``), and for a query with a line break.

        Args:
            path: Full path of the file to search
            query: The exact text to find, at most one line
            context_lines: Lines of context to return before and after each
                match (0-5)
            max_matches: Most occurrences to return (1-200)

        Returns:
            ``GrepFileResponse``. Each match has its 1-based ``line`` and
            ``column``, the part of the line around it (``text``, starting at
            ``text_column``, ``clipped`` if the line is longer) and context
            lines. **Only when ``scan_complete`` is true does an empty
            ``matches`` mean the text is not in the file.** ``truncated`` means
            more occurrences exist than were returned. ``stop_reason`` says
            why the search stopped early. ``etag`` identifies the content
            searched.
        """
        # Checked before the download; grep_lines checks again.
        try:
            check_grep_query(query)
        except GrepQueryError as e:
            raise ToolError(str(e)) from e

        client = await get_client(ctx)

        # Same EXCLUDED_TAGS / ALLOWED_TAGS check as nc_webdav_read_file.
        policy = await _access_policy(client)
        policy.check(path)

        # Imported lazily for the same reason as in nc_webdav_read_file.
        from nextcloud_mcp_server.vector.spool import (  # noqa: PLC0415
            download_ceiling,
            spooled_document,
        )

        settings = get_settings()
        ceiling = download_ceiling(settings)
        max_bytes = min(GREP_MAX_FILE_BYTES, ceiling or GREP_MAX_FILE_BYTES)

        try:
            async with spooled_document(
                client,
                path,
                spool_dir=settings.document_spool_dir,
                max_bytes=max_bytes,
            ) as source:
                # An all-ASCII PDF decodes as UTF-8 too, so the type decides,
                # with the same allow-list as nc_webdav_edit_file.
                if not is_editable_text(source.content_type, path):
                    raise ToolError(
                        f"{path!r} is {source.content_type or 'of unknown type'!r}, "
                        "not a plain text file, so it cannot be searched line by "
                        "line. Read it with nc_webdav_read_file instead."
                    )

                def _search() -> GrepResult:
                    with source.open() as fh:
                        return grep_lines(
                            fh,
                            query,
                            context=context_lines,
                            max_matches=max_matches,
                            max_bytes=GREP_MAX_RESPONSE_BYTES,
                            time_limit=GREP_TIME_LIMIT_SECONDS,
                        )

                try:
                    result = await run_sync(_search)
                except NotUtf8Error as e:
                    raise ToolError(
                        f"{path!r} is not UTF-8 text ({e}), so it cannot be "
                        "searched. Nothing was searched past that line."
                    ) from e
                etag = source.etag
                size = source.size
        except OversizeDownload as e:
            raise ToolError(
                f"{path!r} is too large to search: it exceeds {max_bytes} bytes. "
                "Read it in parts with nc_webdav_read_file's line_start/line_end."
            ) from e
        except HTTPStatusError as e:
            if e.response.status_code == 404:
                raise ToolError(f"File not found: {path!r}") from e
            raise ToolError(
                f"Failed to read {path!r} for searching: HTTP {e.response.status_code}"
            ) from e

        notes = []
        if result.stop_reason == "time_limit":
            notes.append(
                f"The search stopped after {GREP_TIME_LIMIT_SECONDS}s at line "
                f"{result.lines_scanned}; the rest of the file was not searched."
            )
        elif result.truncated:
            limit = (
                f"max_matches={max_matches}"
                if result.stop_reason == "match_limit"
                else "the response size limit"
            )
            # The first occurrence left out is on the line the search stopped
            # at, which can be the line of the last returned match.
            notes.append(
                f"More occurrences exist than {limit} allows. The next one is on "
                f"line {result.lines_scanned}, after the last returned match; "
                f"read on from line {result.lines_scanned} with "
                "nc_webdav_read_file, or search for a more specific string."
            )

        return GrepFileResponse(
            path=path,
            query=query,
            etag=etag,
            size=size,
            matches=[
                GrepFileMatch(
                    line=m.line,
                    column=m.column,
                    text=m.text,
                    text_column=m.text_column,
                    clipped=m.clipped,
                    before=[
                        GrepContextLine(line=c.line, text=c.text, clipped=c.clipped)
                        for c in m.before
                    ],
                    after=[
                        GrepContextLine(line=c.line, text=c.text, clipped=c.clipped)
                        for c in m.after
                    ],
                )
                for m in result.matches
            ],
            match_count=len(result.matches),
            lines_scanned=result.lines_scanned,
            scan_complete=result.scan_complete,
            truncated=result.truncated,
            stop_reason=result.stop_reason,
            notes=notes,
        )

    @mcp.tool(
        title="Write File",
        annotations=ToolAnnotations(
            # Not idempotent: the write is fail-closed. A create (no if_match)
            # succeeds once then returns 412 ("already exists") on repeat, and
            # an if_match overwrite is invalidated by its own success (the etag
            # changes) -- mirroring nc_notes_update_note's etag-guarded update.
            idempotent_hint=False,
            open_world_hint=True,
        ),
    )
    @require_scopes("files.write")
    @instrument_tool
    async def nc_webdav_write_file(
        path: str,
        content: str,
        ctx: Context,
        content_type: str | None = None,
        if_match: str | None = None,
    ) -> WriteFileResponse:
        """Write content to a file in NextCloud.

        To change part of an existing text file, use nc_webdav_edit_file
        instead: it takes only the passage to replace, not the whole file.

        Writes are **fail-closed**: an existing file is never silently
        overwritten. What happens depends on ``if_match`` (see below).

        Raises ``ToolError`` when ``EXCLUDED_TAGS`` is configured and the
        target path (or an ancestor folder) carries an excluded system tag,
        when the decoded content exceeds ``WEBDAV_WRITE_MAX_MB``, when the
        write conflicts with a concurrent edit or an existing/missing file
        (412), or when the file is locked by another client (423) -- see
        ``if_match`` below.

        Args:
            path: Full path where to write the file
            content: File content (text or base64 for binary)
            content_type: MIME type (auto-detected if not provided, use 'type;base64' for binary)
            if_match: Controls overwrite safety.
                - Omit (``None``) to **create a new file**: the write fails
                  with a ``ToolError`` if the path already exists. To change an
                  existing file you must first read it with
                  ``nc_webdav_read_file`` and pass the etag it returned.
                - Pass that **etag** to overwrite the file only if it has not
                  changed since you read it. If someone edited it in the
                  meantime (e.g. in the Nextcloud web UI) the write fails --
                  re-read and retry deliberately rather than looping.
                - Pass the literal ``"*"`` to **force-overwrite** an existing
                  file unconditionally (fails if the file does not exist).

        Returns:
            ``WriteFileResponse`` with ``path``, ``status_code``, ``size``,
            ``created`` (True when a new file was created, i.e. HTTP 201, False
            when an existing file was overwritten, i.e. HTTP 204) and ``etag``.

            ``etag`` is the file as just written — pass it straight back as
            ``if_match`` on the next write to chain edits without an intervening
            read. It is ``None`` when the server did not return one (some
            proxies strip it). Re-read the file to obtain it in that case.
        """
        client = await get_client(ctx)

        # Block writes to excluded paths.
        policy = await _access_policy(client)
        policy.check(path)

        # Handle base64 encoded content
        if content_type and "base64" in content_type.lower():
            content_bytes = base64.b64decode(content)
            content_type = content_type.replace(";base64", "")
        else:
            content_bytes = content.encode("utf-8")

        # Pre-flight size gate: a single-shot PUT built from one in-memory MCP
        # tool argument has no chunked/streaming path, so fail fast with a
        # clear error rather than risk a timeout or OOM on a huge file.
        max_mb = get_settings().webdav_write_max_mb
        if max_mb:
            size_mb = len(content_bytes) / (1024 * 1024)
            if size_mb > max_mb:
                raise ToolError(
                    f"Refusing to write {path!r}: {size_mb:.1f} MB exceeds the "
                    f"configured WEBDAV_WRITE_MAX_MB ({max_mb} MB). Upload the "
                    "file through the Nextcloud web UI instead, or raise "
                    "WEBDAV_WRITE_MAX_MB if this size is expected."
                )

        result = await client.webdav.write_file(
            path, content_bytes, content_type, if_match=if_match
        )
        # write_file returns (rather than raises) on 412/423 -- known
        # conflict statuses the caller must react to, mirroring
        # move_resource/copy_resource. Raise here so they surface exactly
        # like any other actionable failure of this tool.
        status_code = result.get("status_code")
        if status_code in (412, 423):
            raise ToolError(f"{result['message']} ({path!r})")
        # 201 Created for a new file (create-only / If-None-Match), 204 No
        # Content when an existing file was overwritten (If-Match).
        return WriteFileResponse(
            path=path,
            status_code=status_code,
            created=status_code == 201,
            size=len(content_bytes),
            etag=result.get("etag"),
        )

    @mcp.tool(
        title="Edit File",
        annotations=ToolAnnotations(
            # NOT idempotent (ADR-017 update): a repeat no longer finds
            # old_string and fails, and every successful edit changes the etag.
            idempotent_hint=False,
            open_world_hint=True,
        ),
    )
    @require_scopes("files.write")
    @instrument_tool
    async def nc_webdav_edit_file(
        path: str,
        edits: Annotated[list[FileEdit], Field(min_length=1, max_length=100)],
        ctx: Context,
        if_match: str | None = None,
    ) -> EditFileResponse:
        """Change part of a text file in place, by exact text replacement.

        Prefer this over nc_webdav_write_file for changing an existing text
        file: send only the passage to replace and its replacement, not the
        whole file. Plain UTF-8 text files only, such as Markdown (including
        Collectives pages), YAML, JSON, XML, CSV, configuration files and
        source code. PDFs, Office and OpenDocument files, images other than
        SVG, audio, video and archives are refused, because a text edit would
        corrupt them. Replace those as a whole with nc_webdav_write_file.

        Each edit replaces ``old_string`` with ``new_string``. ``old_string``
        must match the file exactly, including whitespace, indentation and
        line breaks, and must occur exactly once unless ``replace_all`` is
        true, so quote enough surrounding text to make it unique. Strip the
        line-number prefix if you copied the text from a read with
        line_numbers. To delete text, use an empty ``new_string``.

        Several edits are applied in order, each to the result of the previous
        one, and saved as a single change (one new file version). If any edit
        cannot be applied, nothing is saved and the error says which one and
        why.

        The file is read and written back guarded by its etag, so a change
        made elsewhere at the same moment is never overwritten. Pass
        ``if_match`` (an etag from nc_webdav_read_file) to also refuse the edit
        if the file changed since you read it. Windows line endings (CRLF) and
        a byte-order mark are kept as they are.

        Raises ``ToolError`` when the file does not exist, is not a plain UTF-8
        text file, is larger than ``WEBDAV_WRITE_MAX_MB``, carries an excluded
        tag, is locked, changed concurrently, or when an edit cannot be applied.

        Args:
            path: Full path of the file to edit
            edits: Replacements, applied in order. Each has ``old_string``,
                ``new_string`` and optionally ``replace_all``.
            if_match: Optional etag from an earlier read. The edit fails if
                the file has changed since.

        Returns:
            ``EditFileResponse`` with the new ``etag``, the number of
            ``replacements`` and a unified ``diff`` of the change, to check it
            without re-reading the file.
        """
        client = await get_client(ctx)

        policy = await _access_policy(client)
        policy.check(path)

        # Imported lazily for the same reason as in nc_webdav_read_file: the
        # spool helpers live in the ingest layer, which startup must not load.
        from nextcloud_mcp_server.vector.spool import (  # noqa: PLC0415
            download_ceiling,
            spooled_document,
        )

        settings = get_settings()
        # The edited file is written back in one PUT, so the write limit is
        # also the useful download limit: a bigger file could not be saved.
        max_mb = settings.webdav_write_max_mb
        max_bytes = int(max_mb * 1024 * 1024) if max_mb else download_ceiling(settings)

        try:
            async with spooled_document(
                client,
                path,
                spool_dir=settings.document_spool_dir,
                max_bytes=max_bytes,
            ) as source:
                content_type = source.content_type
                etag = source.etag

                # Before anything is decoded or read into memory. UTF-8 validity
                # is no proof of text: an all-ASCII PDF decodes, and an edit
                # would shift the offsets in its xref table. The type is the
                # download's Content-Type. The check is an allow-list rather
                # than is_parseable_document, which depends on which document
                # processors this deployment registered.
                if not is_editable_text(content_type, path):
                    raise ToolError(_not_editable_message(path, content_type))

                def _read_all() -> bytes:
                    with source.open() as fh:
                        return fh.read()

                original = await run_sync(_read_all)
        except OversizeDownload as e:
            limit = (
                f"WEBDAV_WRITE_MAX_MB ({max_mb} MB)"
                if max_mb
                else f"the {max_bytes} byte download ceiling"
            )
            raise ToolError(
                f"{path!r} is too large to edit: it exceeds {limit}."
            ) from e
        except HTTPStatusError as e:
            if e.response.status_code == 404:
                raise ToolError(f"File not found: {path!r}") from e
            raise ToolError(
                f"Failed to read {path!r} for editing: HTTP {e.response.status_code}"
            ) from e

        if etag is None:
            # Without an etag the write-back could not be made conditional,
            # and an edit that might clobber a concurrent change is refused.
            raise ToolError(
                f"Nextcloud returned no ETag for {path!r} (a proxy may strip "
                "it), so the edit cannot be protected against concurrent "
                "changes. Use nc_webdav_write_file instead."
            )
        if if_match is not None and normalize_etag(if_match) != etag:
            raise ToolError(
                f"{path!r} has changed since you read it. Read it again and "
                "base the edit on the current content."
            )

        try:
            before = original.decode("utf-8")
        except UnicodeDecodeError as e:
            raise ToolError(
                f"{path!r} is not a UTF-8 text file, so it cannot be edited by "
                "text replacement. Use nc_webdav_write_file to replace it."
            ) from e

        try:
            result = apply_edits(
                before,
                [TextEdit(e.old_string, e.new_string, e.replace_all) for e in edits],
            )
        except EditError as e:
            raise ToolError(f"{e} Nothing was changed in {path!r}.") from e

        updated = result.text.encode("utf-8")
        if max_mb and len(updated) > max_mb * 1024 * 1024:
            raise ToolError(
                f"The edited {path!r} would exceed WEBDAV_WRITE_MAX_MB "
                f"({max_mb} MB). Nothing was changed."
            )

        write = await client.webdav.write_file(
            path, updated, content_type, if_match=etag
        )
        status_code = write.get("status_code")
        if status_code == 412:
            raise ToolError(
                f"{path!r} was changed by someone else while it was being "
                "edited. Nothing was saved. Read it again and retry."
            )
        if status_code == 423:
            raise ToolError(f"{write['message']} ({path!r})")

        diff, diff_truncated = unified_diff(before, result.text, path)
        return EditFileResponse(
            path=path,
            etag=write.get("etag"),
            edits_applied=len(edits),
            replacements=result.replacements,
            size=len(updated),
            diff=diff,
            diff_truncated=diff_truncated,
        )

    @mcp.tool(
        title="Create Directory",
        annotations=ToolAnnotations(
            idempotent_hint=True,  # Creating existing dir returns 405 = same end state
            open_world_hint=True,
        ),
    )
    @require_scopes("files.write")
    @instrument_tool
    async def nc_webdav_create_directory(path: str, ctx: Context):
        """Create a directory in NextCloud.

        Raises ``ToolError`` when ``EXCLUDED_TAGS`` is configured and the
        target path lies inside a folder carrying an excluded system tag.

        Args:
            path: Full path of the directory to create

        Returns:
            Dict with status_code (201 for created, 405 if already exists)
        """
        client = await get_client(ctx)

        # Block directory creation at or inside excluded paths.
        policy = await _access_policy(client)
        if policy.is_excluded(path):
            raise ToolError(
                f"Access denied: {path!r} is or is inside a path tagged "
                "with an excluded tag"
            )
        policy.check(path)

        return await client.webdav.create_directory(path)

    @mcp.tool(
        title="Delete File or Directory",
        annotations=ToolAnnotations(
            destructive_hint=True,  # Permanently deletes data
            idempotent_hint=True,  # Deleting deleted resource = same end state
            open_world_hint=True,
        ),
    )
    @require_scopes("files.write")
    @instrument_tool
    async def nc_webdav_delete_resource(path: str, ctx: Context):
        """Delete a file or directory in NextCloud.

        Raises ``ToolError`` when ``EXCLUDED_TAGS`` is configured and the
        target path, an ancestor folder or anything inside it carries an
        excluded system tag.

        Args:
            path: Full path of the file or directory to delete

        Returns:
            Dict with status_code indicating result (404 if not found)
        """
        client = await get_client(ctx)

        # Block deletion of excluded files/directories.
        policy = await _access_policy(client)
        policy.check(path)
        policy.check_contents(path)

        return await client.webdav.delete_resource(path)

    @mcp.tool(
        title="Move or Rename File",
        annotations=ToolAnnotations(
            idempotent_hint=False,  # Moving changes source and dest
            open_world_hint=True,
        ),
    )
    @require_scopes("files.write")
    @instrument_tool
    async def nc_webdav_move_resource(
        source_path: str,
        destination_path: str,
        ctx: Context,
        overwrite: bool = False,
        if_destination_match: str | None = None,
    ) -> MoveResourceResponse:
        """Move or rename a file or directory in NextCloud.

        Raises ``ToolError`` when ``EXCLUDED_TAGS`` is configured and either
        the source or destination path (or one of their ancestor folders)
        carries an excluded system tag, or either has an excluded entry
        anywhere inside it.

        Args:
            source_path: Full path of the file or directory to move
            destination_path: New path for the file or directory
            overwrite: Whether to overwrite the destination if it exists (default: False)
            if_destination_match: Optional ETag of the destination (from
                nc_webdav_read_file or nc_webdav_write_file). The move then
                replaces the destination only if it is still that exact version,
                so ``overwrite=True`` cannot clobber a file someone else changed
                in the meantime. Requires ``overwrite=True``. ``"*"`` is not
                accepted. Files only — a directory destination always fails the
                check with 412.

        Returns:
            ``MoveResourceResponse``. ``success`` is
            False for the known conflicts — 404 when the source does not
            exist, 412 when the destination exists and ``overwrite`` is
            False, 409 for a missing parent — with ``message`` explaining
            which. Other failures raise.
        """
        client = await get_client(ctx)

        # Block moves involving excluded paths on either side.
        policy = await _access_policy(client)
        if policy.is_excluded(source_path):
            raise ToolError(
                f"Access denied: source {source_path!r} is tagged with an excluded tag"
            )
        if policy.is_excluded(destination_path):
            raise ToolError(
                f"Access denied: destination {destination_path!r} is or is "
                "inside a path tagged with an excluded tag"
            )
        policy.check(source_path)
        policy.check(destination_path)
        policy.check_contents(source_path)
        # An overwrite replaces the destination, deleting what is inside it.
        policy.check_contents(destination_path)

        result = await client.webdav.move_resource(
            source_path,
            destination_path,
            overwrite,
            if_destination_match=if_destination_match,
        )
        status_code = result.get("status_code")
        return MoveResourceResponse(
            success=status_code not in _WEBDAV_CONFLICT_STATUSES,
            status_code=status_code,
            message=result.get("message"),
            source_path=source_path,
            destination_path=destination_path,
            overwrite=overwrite,
        )

    @mcp.tool(
        title="Copy File or Directory",
        annotations=ToolAnnotations(
            idempotent_hint=False,  # Creates new resource each time
            open_world_hint=True,
        ),
    )
    @require_scopes("files.write")
    @instrument_tool
    async def nc_webdav_copy_resource(
        source_path: str,
        destination_path: str,
        ctx: Context,
        overwrite: bool = False,
        if_destination_match: str | None = None,
    ) -> CopyResourceResponse:
        """Copy a file or directory in NextCloud.

        Raises ``ToolError`` when ``EXCLUDED_TAGS`` is configured and either
        the source or destination path (or one of their ancestor folders)
        carries an excluded system tag, or either has an excluded entry
        anywhere inside it.

        Args:
            source_path: Full path of the file or directory to copy
            destination_path: Destination path for the copy
            overwrite: Whether to overwrite the destination if it exists (default: False)
            if_destination_match: Optional ETag of the destination (from
                nc_webdav_read_file or nc_webdav_write_file). The copy then
                replaces the destination only if it is still that exact version,
                so ``overwrite=True`` cannot clobber a file someone else changed
                in the meantime. Requires ``overwrite=True``. ``"*"`` is not
                accepted. Files only — a directory destination always fails the
                check with 412.

        Returns:
            ``CopyResourceResponse``. ``success`` is
            False for the known conflicts — 404 when the source does not
            exist, 412 when the destination exists and ``overwrite`` is
            False, 409 for a missing parent — with ``message`` explaining
            which. Other failures raise.
        """
        client = await get_client(ctx)

        # Block copies involving excluded paths on either side.
        policy = await _access_policy(client)
        if policy.is_excluded(source_path):
            raise ToolError(
                f"Access denied: source {source_path!r} is tagged with an excluded tag"
            )
        if policy.is_excluded(destination_path):
            raise ToolError(
                f"Access denied: destination {destination_path!r} is or is "
                "inside a path tagged with an excluded tag"
            )
        policy.check(source_path)
        policy.check(destination_path)
        policy.check_contents(source_path)
        # An overwrite replaces the destination, deleting what is inside it.
        policy.check_contents(destination_path)

        result = await client.webdav.copy_resource(
            source_path,
            destination_path,
            overwrite,
            if_destination_match=if_destination_match,
        )
        status_code = result.get("status_code")
        return CopyResourceResponse(
            success=status_code not in _WEBDAV_CONFLICT_STATUSES,
            status_code=status_code,
            message=result.get("message"),
            source_path=source_path,
            destination_path=destination_path,
            overwrite=overwrite,
        )

    @mcp.tool(
        title="Search Files",
        annotations=ToolAnnotations(
            read_only_hint=True,
            open_world_hint=True,
        ),
    )
    @require_scopes("files.read")
    @with_links
    @instrument_tool
    async def nc_webdav_search_files(
        ctx: Context,
        scope: str = "",
        name_pattern: str | None = None,
        mime_type: str | None = None,
        only_favorites: bool = False,
        limit: int | None = None,
    ) -> SearchFilesResponse:
        """Search for files in NextCloud using WebDAV SEARCH.

        This is a high-level search tool that supports common search patterns.
        For more complex queries, use the specific search tools.

        Args:
            scope: Directory path to search in (empty string for user root)
            name_pattern: File name pattern (supports % wildcard, e.g., "%.txt" for all text files)
            mime_type: MIME type to filter by (supports % wildcard, e.g., "image/%" for all images)
            only_favorites: If True, only return favorited files
            limit: Maximum number of results to return

        Returns:
            SearchFilesResponse with list of matching files
        """
        client = await get_client(ctx)

        # Resolve once and use for both the scope guard and the result filter.
        policy = await _access_policy(client)
        if scope and policy.is_excluded(scope):
            raise ToolError(
                f"Access denied: scope {scope!r} is tagged with an excluded tag"
            )
        if scope:
            policy.check(scope, navigable=True)

        # Build where conditions based on filters
        conditions = []

        if name_pattern:
            conditions.append(like_predicate("d:displayname", name_pattern))

        if mime_type:
            conditions.append(like_predicate("d:getcontenttype", mime_type))

        if only_favorites:
            conditions.append(
                """
                <d:eq>
                    <d:prop>
                        <oc:favorite/>
                    </d:prop>
                    <d:literal>1</d:literal>
                </d:eq>
            """
            )

        # Combine conditions with AND if multiple
        if len(conditions) > 1:
            where_conditions = f"""
                <d:and>
                    {"".join(conditions)}
                </d:and>
            """
        elif len(conditions) == 1:
            where_conditions = conditions[0]
        else:
            where_conditions = None

        # Include extended properties
        properties = [
            "displayname",
            "getcontentlength",
            "getcontenttype",
            "getlastmodified",
            "resourcetype",
            "getetag",
            "fileid",
            "favorite",
        ]

        results = await client.webdav.search_files(
            scope=scope,
            where_conditions=where_conditions,
            properties=properties,
            limit=limit,
        )

        # Filter out tagged-excluded paths from the result set.
        if policy.active:
            results = [r for r in results if policy.permits(r.get("path", ""))]

        # Convert to FileInfo models
        file_infos = [FileInfo(**result) for result in results]

        # Build filters applied dict
        filters = {}
        if name_pattern:
            filters["name_pattern"] = name_pattern
        if mime_type:
            filters["mime_type"] = mime_type
        if only_favorites:
            filters["only_favorites"] = True

        return SearchFilesResponse(
            results=file_infos,
            total_found=len(file_infos),
            scope=scope,
            filters_applied=filters if filters else None,
        )

    @mcp.tool(
        title="Find Files by Name",
        annotations=ToolAnnotations(
            read_only_hint=True,
            open_world_hint=True,
        ),
    )
    @require_scopes("files.read")
    @with_links
    @instrument_tool
    async def nc_webdav_find_by_name(
        pattern: str, ctx: Context, scope: str = "", limit: int | None = None
    ) -> SearchFilesResponse:
        """Find files by name pattern in NextCloud.

        Args:
            pattern: Name pattern to search for (supports % wildcard)
            scope: Directory path to search in (empty string for user root)
            limit: Maximum number of results to return

        Returns:
            SearchFilesResponse with list of matching files
        """
        client = await get_client(ctx)
        policy = await _access_policy(client)
        if scope and policy.is_excluded(scope):
            raise ToolError(
                f"Access denied: scope {scope!r} is tagged with an excluded tag"
            )
        if scope:
            policy.check(scope, navigable=True)
        results = await client.webdav.find_by_name(
            pattern=pattern, scope=scope, limit=limit
        )
        if policy.active:
            results = [r for r in results if policy.permits(r.get("path", ""))]
        file_infos = [FileInfo(**result) for result in results]
        return SearchFilesResponse(
            results=file_infos,
            total_found=len(file_infos),
            scope=scope,
            filters_applied={"name_pattern": pattern},
        )

    @mcp.tool(
        title="Find Files by Type",
        annotations=ToolAnnotations(
            read_only_hint=True,
            open_world_hint=True,
        ),
    )
    @require_scopes("files.read")
    @with_links
    @instrument_tool
    async def nc_webdav_find_by_type(
        mime_type: str, ctx: Context, scope: str = "", limit: int | None = None
    ) -> SearchFilesResponse:
        """Find files by MIME type in NextCloud.

        Args:
            mime_type: MIME type to search for (supports % wildcard)
            scope: Directory path to search in (empty string for user root)
            limit: Maximum number of results to return

        Returns:
            SearchFilesResponse with list of matching files
        """
        client = await get_client(ctx)
        policy = await _access_policy(client)
        if scope and policy.is_excluded(scope):
            raise ToolError(
                f"Access denied: scope {scope!r} is tagged with an excluded tag"
            )
        if scope:
            policy.check(scope, navigable=True)
        results = await client.webdav.find_by_type(
            mime_type=mime_type, scope=scope, limit=limit
        )
        if policy.active:
            results = [r for r in results if policy.permits(r.get("path", ""))]
        file_infos = [FileInfo(**result) for result in results]
        return SearchFilesResponse(
            results=file_infos,
            total_found=len(file_infos),
            scope=scope,
            filters_applied={"mime_type": mime_type},
        )

    @mcp.tool(
        title="List Favorite Files",
        annotations=ToolAnnotations(
            read_only_hint=True,
            open_world_hint=True,
        ),
    )
    @require_scopes("files.read")
    @with_links
    @instrument_tool
    async def nc_webdav_list_favorites(
        ctx: Context, scope: str = "", limit: int | None = None
    ) -> SearchFilesResponse:
        """List all favorite files in NextCloud.

        Args:
            scope: Directory path to search in (empty string for all favorites)
            limit: Maximum number of results to return

        Returns:
            SearchFilesResponse with list of favorite files
        """
        client = await get_client(ctx)
        policy = await _access_policy(client)
        if scope and policy.is_excluded(scope):
            raise ToolError(
                f"Access denied: scope {scope!r} is tagged with an excluded tag"
            )
        if scope:
            policy.check(scope, navigable=True)
        results = await client.webdav.list_favorites(scope=scope, limit=limit)
        if policy.active:
            results = [r for r in results if policy.permits(r.get("path", ""))]
        file_infos = [FileInfo(**result) for result in results]
        return SearchFilesResponse(
            results=file_infos,
            total_found=len(file_infos),
            scope=scope,
            filters_applied={"only_favorites": True},
        )

    @mcp.tool(
        title="List File Comments",
        annotations=ToolAnnotations(
            read_only_hint=True,
            open_world_hint=True,
        ),
    )
    @require_scopes("files.read")
    @instrument_tool
    async def nc_webdav_list_comments(
        path: str, ctx: Context, limit: int = 20, offset: int = 0
    ) -> ListFileCommentsResponse:
        """Read the comments people have left on a file in NextCloud.

        Comments are how a team annotates a file in place -- review requests,
        hand-offs, context that does not belong in the file itself.

        Raises ``ToolError`` when the file does not exist, or when
        ``EXCLUDED_TAGS`` is configured and the file (or an ancestor folder)
        carries an excluded system tag.

        Args:
            path: Full path to the file (e.g. "/Documents/report.pdf")
            limit: Maximum number of comments to return (default: 20)
            offset: How many of the newest comments to skip, for paging

        Returns:
            ListFileCommentsResponse with the comments, newest first.
        """
        if limit <= 0:
            raise ToolError(f"limit must be positive, got {limit}")
        if offset < 0:
            raise ToolError(f"offset must not be negative, got {offset}")

        client = await get_client(ctx)
        file_id = await _resolve_file_id(client, path)

        comments = await client.webdav.list_comments(
            file_id, limit=limit, offset=offset
        )
        return ListFileCommentsResponse(
            results=[FileComment(**comment) for comment in comments],
            count=len(comments),
            path=path,
            file_id=file_id,
            limit=limit,
            offset=offset,
        )

    @mcp.tool(
        title="Comment on File",
        annotations=ToolAnnotations(
            idempotent_hint=False,  # Each call adds another comment
            open_world_hint=True,
        ),
    )
    @require_scopes("files.write")
    @instrument_tool
    async def nc_webdav_create_comment(
        path: str, message: str, ctx: Context
    ) -> CreateFileCommentResponse:
        """Post a comment on a file in NextCloud.

        To notify someone, mention them by Nextcloud user ID: ``@username``, or
        ``@"user id with spaces"``. Nextcloud parses the mention out of the
        message when it stores the comment and sends the notification itself --
        nothing else is needed here.

        Raises ``ToolError`` when the file does not exist, or when
        ``EXCLUDED_TAGS`` is configured and the file (or an ancestor folder)
        carries an excluded system tag. Raises ``ValueError`` for a blank
        message, or one over Nextcloud's limit -- nothing is posted in either
        case.

        Args:
            path: Full path to the file to comment on
            message: The comment text (max 1000 characters, measured after
                trimming whitespace, counting Unicode code points)

        Returns:
            CreateFileCommentResponse with the new comment's ID.
        """
        if is_blank_comment(message):
            raise ToolError("Comment message must not be empty or whitespace-only")
        length = measured_length(message)
        if length > COMMENT_MAX_LENGTH:
            raise ToolError(
                f"Comment message is {length} characters; Nextcloud's limit is "
                f"{COMMENT_MAX_LENGTH} (measured after trimming whitespace, "
                f"counting Unicode code points). It is "
                f"{length - COMMENT_MAX_LENGTH} characters over. Nothing was "
                f"posted -- shorten it, or put the content in the file itself "
                f"and leave a short pointer comment."
            )

        client = await get_client(ctx)
        file_id = await _resolve_file_id(client, path)

        comment_id = await client.webdav.create_comment(file_id, message)
        return CreateFileCommentResponse(
            path=path,
            file_id=file_id,
            comment_id=comment_id,
            message=message,
        )

    @mcp.tool(
        title="List Trash",
        annotations=ToolAnnotations(read_only_hint=True, open_world_hint=True),
    )
    @require_scopes("files.read")
    @instrument_tool
    async def nc_webdav_list_trash(ctx: Context) -> ListTrashResponse:
        """List deleted files in the user's trash bin.

        Each entry carries the id needed to restore it, the location it was
        deleted from, and when it was deleted.
        """
        client = await get_client(ctx)
        items = await client.webdav.list_trash()

        # Hide entries deleted from inside a still-existing excluded folder.
        # ponytail: a *directly* tagged file drops out of the files-by-tag
        # REPORT once trashed, and no DAV route exposes tags on trash items
        # (verified on NC 32), so its name still lists here. Its tag survives
        # restore, so the read/write guards still cover its content.
        # With ALLOWED_TAGS set, only entries deleted from an allowed folder
        # are listed.
        policy = await _access_policy(client)
        if policy.active:
            items = [
                item
                for item in items
                if policy.permits(item.get("original_location") or "")
            ]

        entries = [
            TrashEntry(
                id=item["id"],
                name=item.get("trashbin_filename"),
                original_location=item.get("original_location"),
                deleted_at=_as_int(item.get("deleted_at")),
                size=_as_int(item.get("size")),
                href=item.get("href"),
            )
            for item in items
        ]
        return ListTrashResponse(items=entries, total_count=len(entries))

    @mcp.tool(
        title="Restore From Trash",
        annotations=ToolAnnotations(
            destructive_hint=False,  # Puts a file back; nothing is overwritten
            idempotent_hint=False,  # The entry is gone from the trash afterwards
            open_world_hint=True,
        ),
    )
    @require_scopes("files.write")
    @instrument_tool
    async def nc_webdav_restore_from_trash(
        entry_id: str, ctx: Context
    ) -> RestoreFromTrashResponse:
        """Restore a deleted file from the trash bin to its original location.

        Args:
            entry_id: The id from nc_webdav_list_trash (not the file name).
        """
        client = await get_client(ctx)

        # Resolve the entry first so a bad id fails as a refusal, not a DAV
        # error, and nothing is restored into an excluded folder (see the
        # directly-tagged caveat in nc_webdav_list_trash).
        entries = await client.webdav.list_trash()
        match = next((e for e in entries if e.get("id") == entry_id), None)
        no_entry = ToolError(f"No trash entry with id {entry_id!r}")
        if match is None:
            raise no_entry

        policy = await _access_policy(client)
        original = match.get("original_location") or ""
        if policy.is_excluded(original):
            raise ToolError(
                f"Access denied: {original!r} is tagged with an excluded tag"
            )
        if not policy.permits(original):
            # Same answer as an unknown id: nc_webdav_list_trash hides the
            # entry, so its original location must not leak here either.
            raise no_entry

        await client.webdav.restore_from_trash(entry_id)
        return RestoreFromTrashResponse(entry_id=entry_id)

    @mcp.tool(
        title="List File Versions",
        annotations=ToolAnnotations(read_only_hint=True, open_world_hint=True),
    )
    @require_scopes("files.read")
    @instrument_tool
    async def nc_webdav_list_versions(path: str, ctx: Context) -> ListVersionsResponse:
        """List the versions of a file, newest first.

        Nextcloud lists the current revision alongside the stored ones, and it is
        flagged ``is_current``. Read any of them with nc_webdav_read_version
        without changing the file.

        Args:
            path: Path to the file, relative to the user's files root.
        """
        client = await get_client(ctx)
        # Resolving through the shared helper applies the excluded-tag guard
        # and turns a missing file into a refusal rather than a ValueError
        # surfacing from the client layer. Its PROPFIND also carries the live
        # mtime that identifies the current revision.
        info = await _resolve_file_info(client, path)

        data = await client.webdav.list_versions(
            path, file_id=info["id"], current_modified=info.get("last_modified")
        )
        versions = [_file_version(v) for v in data.get("versions", [])]
        return ListVersionsResponse(
            path=data["path"],
            file_id=str(data["file_id"]),
            current_etag=info.get("etag"),
            versions=versions,
            total_count=len(versions),
        )

    @mcp.tool(
        title="Read File Version",
        annotations=ToolAnnotations(read_only_hint=True, open_world_hint=True),
    )
    @require_scopes("files.read")
    @instrument_tool
    async def nc_webdav_read_version(
        path: str,
        version_id: str,
        ctx: Context,
        line_start: int | None = None,
        line_end: int | None = None,
        line_numbers: bool = False,
    ) -> ReadVersionResponse:
        """Read one version of a file without restoring it.

        Use this to inspect or compare an earlier revision. The live file is
        not touched. Text is returned as text and anything else base64-encoded,
        within the same size limit as nc_webdav_read_file. Document text
        extraction (PDF, DOCX, ...) is not applied to versions.

        Asking for the current revision reads the file itself, and the
        response says so with ``is_current``.

        Args:
            path: Path to the file, relative to the user's files root.
            version_id: The version_id from nc_webdav_list_versions.
            line_start: Text files only. First line to read (1-based).
            line_end: Text files only. Last line to read (1-based, inclusive).
            line_numbers: Prefix each returned line with its number and a tab.

        Returns:
            ``ReadVersionResponse``. ``etag`` is set only when ``is_current``
            is true, so a historical revision can never be passed as
            nc_webdav_write_file's ``if_match`` by mistake.
        """
        lined = line_start is not None or line_end is not None
        for name, value in (("line_start", line_start), ("line_end", line_end)):
            if value is not None and value < 1:
                raise ToolError(
                    f"Invalid line range: {name}={value}, but lines are "
                    f"numbered from 1."
                )
        if line_start is not None and line_end is not None and line_end < line_start:
            raise ToolError(
                f"Invalid line range: line_end={line_end} precedes "
                f"line_start={line_start}."
            )

        client = await get_client(ctx)
        info = await _resolve_file_info(client, path)
        file_id = info["id"]
        data = await client.webdav.list_versions(
            path, file_id=file_id, current_modified=info.get("last_modified")
        )
        match = next(
            (v for v in data.get("versions", []) if v["version_id"] == version_id),
            None,
        )
        if match is None:
            raise ToolError(
                f"{path!r} has no version {version_id!r}. List its versions "
                f"with nc_webdav_list_versions."
            )
        is_current = match.get("is_current")
        if is_current is None:
            # Without the file's mtime there is no telling which entry is the
            # current revision, and guessing "historical" would turn a read of
            # the current one into a misleading "no stored content" 404.
            raise ToolError(
                f"Could not tell whether version {version_id!r} of {path!r} is "
                f"the current revision: Nextcloud reported no last-modified "
                f"time for the file."
            )

        # Lazy, as in nc_webdav_read_file: keeps the spool machinery off the
        # server's startup path.
        from nextcloud_mcp_server.document_source import (  # noqa: PLC0415
            SpooledDocumentSource,
            spool_target,
        )
        from nextcloud_mcp_server.vector.spool import (  # noqa: PLC0415
            download_ceiling,
        )

        settings = get_settings()
        ceiling = download_ceiling(settings)
        try:
            with spool_target(settings.document_spool_dir) as target:
                if is_current:
                    # Nextcloud lists the current revision but serves no
                    # content for it from the versions endpoint, so read the
                    # file. If it changed since the listing, these are not the
                    # bytes of the revision asked for: refuse rather than
                    # return newer content under an older version id.
                    written, content_type, etag = await client.webdav.stream_to_file(
                        path, target, max_bytes=ceiling
                    )
                    # Normalized on both sides so a quoting difference between
                    # the PROPFIND value and the GET header is not a "change".
                    expected = normalize_etag(info.get("etag"))
                    if expected and normalize_etag(etag) != expected:
                        raise ToolError(
                            f"{path!r} changed while version {version_id!r} was "
                            f"being read. List its versions again."
                        )
                else:
                    try:
                        (
                            written,
                            content_type,
                            _,
                        ) = await client.webdav.stream_version_to_file(
                            file_id, version_id, target, max_bytes=ceiling
                        )
                    except HTTPStatusError as e:
                        if e.response.status_code == 404:
                            # Never fall back to the current content: that
                            # would answer a different question than asked.
                            raise ToolError(
                                f"Version {version_id!r} of {path!r} has no "
                                f"stored content (it may have expired)."
                            ) from None
                        raise
                    etag = None
                source = SpooledDocumentSource(
                    spool_path=target,
                    content_type=content_type,
                    filename=path,
                    _size=written,
                    etag=etag,
                )
                if lined:
                    response = await _line_range_response(
                        source,
                        path,
                        line_start or 1,
                        line_end,
                        numbered=line_numbers,
                        parse_status="not_applicable",
                    )
                else:
                    response = await _raw_response(source, path, "not_applicable", [])
        except OversizeDownload as e:
            raise ToolError(
                f"Version {version_id!r} of {path!r} was not downloaded: it "
                f"exceeds the {ceiling} byte transfer ceiling for a single read "
                f"(twice DOCUMENT_MAX_PDF_SIZE_MB). {e}"
            ) from e

        return ReadVersionResponse(
            **response.model_dump(exclude={"success", "timestamp"}),
            version_id=version_id,
            is_current=is_current,
            modified=match.get("modified"),
            revision_etag=match.get("revision_etag"),
            label=match.get("label") or None,
            author=match.get("author") or None,
        )

    @mcp.tool(
        title="Compare File Versions",
        annotations=ToolAnnotations(read_only_hint=True, open_world_hint=True),
    )
    @require_scopes("files.read")
    @instrument_tool
    async def nc_webdav_diff_versions(
        path: str,
        from_version_id: str,
        to_version_id: str,
        ctx: Context,
        context_lines: int = 3,
        detail: Literal["unified", "ranges"] = "unified",
        offset: int | None = None,
        limit: int | None = None,
    ) -> DiffVersionsResponse:
        """Show what changed between two versions of a text file.

        Compares two revisions picked by their version_id from
        nc_webdav_list_versions, without restoring or changing anything.
        Either side may be the current revision, the order sets the direction
        of the diff, and the same id on both sides is reported as equal.

        result is equal or different for the complete content, byte for byte,
        even when the diff is cut off (truncated). Line endings, trailing
        whitespace, the final newline and a byte order mark all count, and
        change_kinds names such changes. A side over 1 MB, a version without
        stored content, or a file that changed during the read gives
        result=not_compared with a not_compared_reason. Binary or non-UTF-8
        content is compared but shown without a diff.

        detail="ranges" returns line ranges instead of the diff: no changed
        text, and not a patch. Each range has 1-based from_start/from_count
        and to_start/to_count. Read the lines of a side with
        nc_webdav_read_version (line_start=start, line_end=start+count-1).
        When a count is 0, start is the line before which the other side's
        lines go and can be the line count + 1 (the end of the file). Ranges
        come in pages: while has_more is true, call again with
        offset=offset+len(ranges). Each page is compared again, so check that
        both sides' revision_etag is unchanged between pages. coarse=true
        means no line alignment was done: a long changed region is reported as
        one replaced block.

        Args:
            path: Path to the file, relative to the user's files root.
            from_version_id: The version_id the diff starts from.
            to_version_id: The version_id the diff leads to.
            context_lines: Unchanged lines shown around each change, 0 to 20
                (ignored with detail="ranges").
            detail: "unified" (default) for a unified diff, "ranges" for a
                pageable list of changed line ranges without text.
            offset: detail="ranges" only: index of the first range to return
                (default 0).
            limit: detail="ranges" only: ranges per page, 1 to 500
                (default 200).
        """
        if not 0 <= context_lines <= DIFF_MAX_CONTEXT_LINES:
            raise ToolError(
                f"Invalid context_lines={context_lines}: use 0 to "
                f"{DIFF_MAX_CONTEXT_LINES}."
            )
        if detail == "unified" and (offset is not None or limit is not None):
            raise ToolError(
                'offset and limit page detail="ranges" results; a unified diff '
                'is not paged. Pass detail="ranges" or leave them out.'
            )
        page_offset = 0 if offset is None else offset
        page_limit = DIFF_RANGES_DEFAULT_LIMIT if limit is None else limit
        if page_offset < 0:
            raise ToolError(f"Invalid offset={page_offset}: use 0 or more.")
        if not 1 <= page_limit <= DIFF_RANGES_MAX_LIMIT:
            raise ToolError(
                f"Invalid limit={page_limit}: use 1 to {DIFF_RANGES_MAX_LIMIT}."
            )
        client = await get_client(ctx)
        info = await _resolve_file_info(client, path)
        file_id = info["id"]
        live_etag = info.get("etag")
        data = await client.webdav.list_versions(
            path, file_id=file_id, current_modified=info.get("last_modified")
        )
        listed = {v["version_id"]: v for v in data.get("versions", [])}
        matches = []
        for version_id in (from_version_id, to_version_id):
            match = listed.get(version_id)
            if match is None:
                raise ToolError(
                    f"{path!r} has no version {version_id!r}. List its versions "
                    f"with nc_webdav_list_versions."
                )
            if match.get("is_current") is None:
                # See nc_webdav_read_version: guessing would turn the current
                # revision into a "no stored content" answer.
                raise ToolError(
                    f"Could not tell whether version {version_id!r} of {path!r} "
                    f"is the current revision: Nextcloud reported no "
                    f"last-modified time for the file."
                )
            matches.append(match)

        # The same id is read once. A failed side stops the comparison, so the
        # other is not downloaded for nothing.
        reads: dict[str, tuple[bytes, str | None]] = {}
        failure: tuple[str, _NotComparedReason] | None = None
        for match in matches:
            version_id = match["version_id"]
            if version_id in reads:
                continue
            content, content_type, reason = await _read_revision(
                client, path, file_id, match, live_etag
            )
            if reason is not None:
                failure = (version_id, reason)
                break
            if content is None:  # pragma: no cover - _read_revision contract
                raise ToolError(
                    f"Internal error: no content and no reason for version "
                    f"{version_id!r} of {path!r}."
                )
            reads[version_id] = (content, content_type)

        def side(match: dict[str, Any]) -> VersionDiffSide:
            content, content_type = reads.get(match["version_id"], (None, None))
            return _diff_side(match, content, content_type, live_etag)

        common: dict[str, Any] = {
            "path": path,
            "file_id": str(file_id),
            "from_version": side(matches[0]),
            "to_version": side(matches[1]),
            "context_lines": context_lines,
        }
        if failure is not None:
            failed_id, reason = failure
            return DiffVersionsResponse(
                **common,
                success=False,
                result="not_compared",
                not_compared_reason=reason,
                notes=[_NOT_COMPARED_MESSAGES[reason].format(vid=repr(failed_id))],
            )

        old = reads[from_version_id][0]
        new = reads[to_version_id][0]
        outcome = await run_sync(
            functools.partial(
                compare_revisions,
                old,
                new,
                from_label=f"{path}@{from_version_id}",
                to_label=f"{path}@{to_version_id}",
                context=context_lines,
                detail=detail,
            )
        )
        notes = list(outcome.notes)
        if not live_etag and any(m["is_current"] for m in matches):
            # Without a live ETag the current read cannot be checked against
            # the listed revision, so say so rather than imply it was.
            notes.append(
                "Nextcloud reported no ETag for the file, so it could not be "
                "verified that the current revision did not change while it "
                "was read."
            )
        if outcome.undiffable is not None:
            notes.append(
                "The versions differ, but "
                + (
                    "binary content"
                    if outcome.undiffable == "binary"
                    else "content that is not UTF-8 text"
                )
                + " is not shown as a diff."
            )
        return DiffVersionsResponse(
            **common,
            result="equal" if outcome.equal else "different",
            diff=outcome.diff,
            diff_omitted_reason=outcome.undiffable,
            change_kinds=list(outcome.change_kinds),
            truncated=outcome.truncated,
            coarse=outcome.coarse,
            notes=notes,
            **_range_page(outcome.ranges, detail, page_offset, page_limit),
        )

    @mcp.tool(
        title="Restore File Version",
        annotations=ToolAnnotations(
            destructive_hint=False,  # The current content is kept as a version
            # Not idempotent: each restore stores the then-current content as
            # a further version, so repeating it keeps adding side effects.
            idempotent_hint=False,
            open_world_hint=True,
        ),
    )
    @require_scopes("files.write")
    @instrument_tool
    async def nc_webdav_restore_version(
        path: str, version_id: str, ctx: Context
    ) -> RestoreVersionResponse:
        """Roll a file back to an earlier version.

        The current content is not lost: Nextcloud stores it as a version in
        turn, so the rollback itself can be undone.

        Args:
            path: Path to the file, relative to the user's files root.
            version_id: The version_id from nc_webdav_list_versions.
        """
        client = await get_client(ctx)
        # See nc_webdav_list_versions: passing the id through spares
        # restore_version a second get_fileid round-trip.
        file_id = await _resolve_file_id(client, path)

        await client.webdav.restore_version(path, version_id, file_id=file_id)
        return RestoreVersionResponse(path=path, restored_version=version_id)

    @mcp.tool(
        title="Set File Version Label",
        annotations=ToolAnnotations(
            # Same label in, same end state out, like a PUT without a version
            # precondition.
            idempotent_hint=True,
            open_world_hint=True,
        ),
    )
    @require_scopes("files.write")
    @instrument_tool
    async def nc_webdav_set_version_label(
        path: str, version_id: str, label: str, ctx: Context
    ) -> SetVersionLabelResponse:
        """Name a file version as a checkpoint, rename it, or clear its name.

        Named versions are shown in Nextcloud's version list and are kept
        when older unnamed versions expire. The file's content is not changed.

        Args:
            path: Path to the file, relative to the user's files root.
            version_id: The version_id from nc_webdav_list_versions.
            label: The new name. An empty string removes the name.
                Surrounding whitespace is trimmed.
        """
        label = label.strip()
        # The client re-checks and raises ValueError; checking here as well is
        # deliberate, so the caller gets a ToolError before any round-trip.
        problem = xml_text_problem(label)
        if problem:
            raise ToolError(f"Invalid version label: {problem}.")
        client = await get_client(ctx)
        info = await _resolve_file_info(client, path)
        # Listing first refuses an unknown id before anything is written and
        # supplies previous_label. That label is a snapshot: a concurrent
        # rename between this call and the PROPPATCH is not reflected in it.
        data = await client.webdav.list_versions(path, file_id=info["id"])
        match = next(
            (v for v in data.get("versions", []) if v["version_id"] == version_id),
            None,
        )
        if match is None:
            raise ToolError(
                f"{path!r} has no version {version_id!r}. List its versions "
                f"with nc_webdav_list_versions."
            )

        try:
            await client.webdav.set_version_label(
                path, version_id, label, file_id=info["id"]
            )
        except VersionLabelRejected as e:
            raise ToolError(str(e)) from e
        return SetVersionLabelResponse(
            path=path,
            version_id=version_id,
            label=label or None,
            previous_label=match.get("label") or None,
        )

    @mcp.tool(
        title="List Tags",
        annotations=ToolAnnotations(read_only_hint=True, open_world_hint=True),
    )
    @require_scopes("files.read")
    @instrument_tool
    async def nc_webdav_list_tags(ctx: Context) -> ListTagsResponse:
        """List all system tags available for tagging files."""
        client = await get_client(ctx)
        tags = [SystemTag(**t) for t in await client.webdav.list_tags()]
        return ListTagsResponse(tags=tags, total_count=len(tags))

    @mcp.tool(
        title="Get File Tags",
        annotations=ToolAnnotations(read_only_hint=True, open_world_hint=True),
    )
    @require_scopes("files.read")
    @instrument_tool
    async def nc_webdav_get_file_tags(path: str, ctx: Context) -> FileTagsResponse:
        """List the tags assigned to one file.

        Args:
            path: Path to the file, relative to the user's files root.
        """
        client = await get_client(ctx)
        # Resolving through the shared helper applies the excluded-tag guard,
        # so an excluded path cannot be probed for existence via its tags.
        await _resolve_file_id(client, path)

        data = await client.webdav.get_file_tags(path)
        return FileTagsResponse(
            path=data["path"],
            file_id=str(data["file_id"]),
            tags=[SystemTag(id=t["id"], name=t["name"]) for t in data["tags"]],
        )

    @mcp.tool(
        title="Find Files By Tag",
        annotations=ToolAnnotations(read_only_hint=True, open_world_hint=True),
    )
    @require_scopes("files.read")
    @with_links
    @instrument_tool
    async def nc_webdav_find_by_tag_name(tag: str, ctx: Context) -> FilesByTagResponse:
        """Find all files carrying a given tag.

        Args:
            tag: Tag name, case-sensitive.
        """
        client = await get_client(ctx)
        found = await client.webdav.get_tag_by_name(tag)
        if found is None or found.get("id") is None:
            return FilesByTagResponse(tag=tag, files=[], total_count=0)

        files = await client.webdav.get_files_by_tag(found["id"])

        # A tag can be attached to an excluded file; the listing must not
        # surface it any more than a directory listing would.
        # The same goes for a file outside ALLOWED_TAGS.
        policy = await _access_policy(client)
        if policy.active:
            files = [f for f in files if policy.permits(f.get("path", ""))]

        return FilesByTagResponse(
            tag=tag,
            tag_id=found["id"],
            files=[FileInfo(**f) for f in files],
            total_count=len(files),
        )

    @mcp.tool(
        title="Tag File",
        annotations=ToolAnnotations(
            destructive_hint=False,
            idempotent_hint=True,  # Same tag twice = same end state
            open_world_hint=True,
        ),
    )
    @require_scopes("files.write")
    @instrument_tool
    async def nc_webdav_tag_file(path: str, tag: str, ctx: Context) -> TagFileResponse:
        """Attach a tag to a file, creating the tag if it does not exist yet.

        Args:
            path: Path to the file, relative to the user's files root.
            tag: Tag name.
        """
        _refuse_protected_tag(tag)
        client = await get_client(ctx)
        file_id = await _resolve_file_id(client, path)
        resolved = await client.webdav.get_or_create_tag(tag)
        await client.webdav.assign_tag_to_file(file_id, resolved["id"])
        return TagFileResponse(path=path, tag=tag, tag_id=resolved["id"], assigned=True)

    @mcp.tool(
        title="Untag File",
        annotations=ToolAnnotations(
            destructive_hint=False,  # The tag itself survives
            idempotent_hint=True,  # Removing an absent tag = same end state
            open_world_hint=True,
        ),
    )
    @require_scopes("files.write")
    @instrument_tool
    async def nc_webdav_untag_file(
        path: str, tag: str, ctx: Context
    ) -> TagFileResponse:
        """Remove a tag from a file. The tag itself keeps existing.

        Args:
            path: Path to the file, relative to the user's files root.
            tag: Tag name.
        """
        _refuse_protected_tag(tag)
        client = await get_client(ctx)
        file_id = await _resolve_file_id(client, path)
        found = await client.webdav.get_tag_by_name(tag)
        if found is None or found.get("id") is None:
            raise ToolError(f"No tag named {tag!r} exists")
        await client.webdav.remove_tag_from_file(file_id, found["id"])
        return TagFileResponse(path=path, tag=tag, tag_id=found["id"], assigned=False)

    configure_webdav_image_tools(mcp)
    configure_webdav_download_tools(mcp)
