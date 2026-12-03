import base64
import logging
import stat
from collections.abc import Callable
from email.utils import parsedate_to_datetime
from pathlib import PurePath, PurePosixPath
from typing import Annotated, Literal

import anyio
from httpx2 import HTTPStatusError, RequestError
from mcp.server.mcpserver import Context, MCPServer
from mcp.shared.exceptions import MCPError
from mcp.types import CallToolResult, TextContent, ToolAnnotations
from nextcloud_client import NextcloudClient
from nextcloud_client.notes import attachment_markdown
from nextcloud_client.webdav import OversizeDownload
from pydantic import Field

from nextcloud_mcp_server.auth import require_scopes
from nextcloud_mcp_server.capabilities import require_capability
from nextcloud_mcp_server.config import get_settings
from nextcloud_mcp_server.context import get_client
from nextcloud_mcp_server.links import with_links
from nextcloud_mcp_server.models.notes import (
    AppendContentResponse,
    CreateNoteResponse,
    DeleteNoteResponse,
    ListNotesResponse,
    Note,
    NoteAttachmentResponse,
    NoteSearchResult,
    NotesSettings,
    SearchNotesResponse,
    UpdateNoteResponse,
    UploadNoteAttachmentResponse,
)
from nextcloud_mcp_server.observability.metrics import instrument_tool
from nextcloud_mcp_server.request_context import current_context
from nextcloud_mcp_server.serialization import compact_json_dumps
from nextcloud_mcp_server.server.webdav import RAW_CONTENT_MAX_BYTES
from nextcloud_mcp_server.server.webdav_image import ORIGINAL_MAX_BYTES
from nextcloud_mcp_server.utils.image_view import (
    MAX_ENCODED_BYTES,
    EncodedImage,
    ImageError,
    image_tool_result,
    prepare_image_in_thread,
)

logger = logging.getLogger(__name__)

# The Notes app's own isNote() set (NotesService::isNote); an owner's custom
# suffix is not known to the recipient, so such notes stay unreachable here.
_NOTE_EXTENSIONS = frozenset({".md", ".txt", ".org", ".markdown", ".note"})


def _modified_epoch(value: str | None, note_id: int) -> int:
    """Unix seconds from a DAV ``getlastmodified`` value, 0 when unusable."""
    if not value:
        return 0
    try:
        return int(parsedate_to_datetime(value).timestamp())
    except (TypeError, ValueError):
        logger.debug("Unparseable getlastmodified %r for note %s", value, note_id)
        return 0


async def _try_read_shared_note(client: NextcloudClient, note_id: int) -> Note | None:
    """:func:`_read_shared_note`, with a failed Files lookup reported as None."""
    try:
        return await _read_shared_note(client, note_id)
    except (HTTPStatusError, RequestError) as e:
        # RequestError includes the short-read RemoteProtocolError of read_file.
        logger.warning(
            "Shared-note lookup for note %s failed: %s", note_id, e, exc_info=True
        )
        return None


async def _read_shared_note(client: NextcloudClient, note_id: int) -> Note | None:
    """Read a note shared with the user that the Notes API cannot see.

    Workaround for nextcloud/notes#1893 (Deck card #1667): the Notes API serves
    only the user's Notes folder, but a received share of a note can be mounted
    elsewhere (an older Deck attachment of the same file, a group share, a
    custom share folder). Note ids are global file ids, so resolve the id across
    the user's whole tree and read the file directly.

    Returns None unless the id is a note-type file reached through a received
    share (``mount-type`` ``shared``). That keeps ``notes.read`` from becoming a
    way to read the user's own non-note files, or arbitrary files, by id.
    """
    rows = await client.webdav.search_files(
        scope="",  # user's whole files tree, incl. mounted shares
        where_conditions=(
            "<d:eq><d:prop><oc:fileid/></d:prop>"
            f"<d:literal>{int(note_id)}</d:literal></d:eq>"
        ),
        properties=["fileid", "mount-type", "getlastmodified"],
        # One row per mount path. Headroom for a file reached through several
        # shares (Deck + group + user), so the shared row is never cut off.
        limit=5,
    )
    row = next(
        (
            r
            for r in rows
            if r.get("mount-type") == "shared"
            and PurePosixPath(r["path"]).suffix.lower() in _NOTE_EXTENSIONS
        ),
        None,
    )
    if row is None:
        return None
    content, _, etag = await client.webdav.read_file(row["path"])
    return Note(
        id=note_id,
        title=PurePosixPath(row["path"]).stem,
        # Notes are UTF-8 text; a stray invalid byte must not fail a read-only view.
        content=content.decode("utf-8", errors="replace"),
        modified=_modified_epoch(row.get("last_modified"), note_id),
        etag=etag or "",
        # Outside the Notes folder the Notes API cannot write it either.
        readonly=True,
    )


@require_scopes("notes.write")
@with_links
@instrument_tool
async def nc_notes_create_note(
    title: str, content: str, category: str, ctx: Context
) -> CreateNoteResponse:
    """Create a new note (requires notes.write scope)"""
    client = await get_client(ctx)
    try:
        note_data = await client.notes.create_note(
            title=title,
            content=content,
            category=category,
        )
        note = Note(**note_data)
        return CreateNoteResponse(
            id=note.id, title=note.title, category=note.category, etag=note.etag
        )
    except RequestError as e:
        raise MCPError(code=-1, message=f"Network error creating note: {str(e)}")
    except HTTPStatusError as e:
        if e.response.status_code == 403:
            raise MCPError(
                code=-1,
                message="Access denied: insufficient permissions to create notes",
            )
        elif e.response.status_code == 413:
            raise MCPError(code=-1, message="Note content too large")
        elif e.response.status_code == 409:
            raise MCPError(
                code=-1,
                message=f"A note with title '{title}' already exists in this category",
            )
        else:
            raise MCPError(
                code=-1,
                message=f"Failed to create note: server error ({e.response.status_code})",
            )


@require_scopes("notes.write")
@with_links
@instrument_tool
async def nc_notes_update_note(
    note_id: int,
    etag: str,
    title: str | None,
    content: str | None,
    category: str | None,
    ctx: Context,
) -> UpdateNoteResponse:
    """Update an existing note's title, content, or category (requires notes.write scope).

    REQUIRED: etag parameter must be provided to prevent overwriting concurrent changes.
    Get the current ETag by first retrieving the note using nc_notes_get_note tool.
    If the note has been modified by someone else since you retrieved it,
    the update will fail with a 412 error."""
    logger.info("Updating note %s", note_id)
    client = await get_client(ctx)
    try:
        note_data = await client.notes.update(
            note_id=note_id,
            etag=etag,
            title=title,
            content=content,
            category=category,
        )
        note = Note(**note_data)
        return UpdateNoteResponse(
            id=note.id, title=note.title, category=note.category, etag=note.etag
        )
    except RequestError as e:
        raise MCPError(
            code=-1, message=f"Network error updating note {note_id}: {str(e)}"
        )
    except HTTPStatusError as e:
        if e.response.status_code == 404:
            raise MCPError(code=-1, message=f"Note {note_id} not found")
        elif e.response.status_code == 412:
            raise MCPError(
                code=-1,
                message=f"Note {note_id} has been modified by someone else. Please refresh and try again.",
            )
        elif e.response.status_code == 403:
            raise MCPError(
                code=-1,
                message=f"Access denied: insufficient permissions to update note {note_id}",
            )
        elif e.response.status_code == 413:
            raise MCPError(code=-1, message="Updated note content is too large")
        else:
            raise MCPError(
                code=-1,
                message=f"Failed to update note {note_id}: server error ({e.response.status_code})",
            )


@require_scopes("notes.write")
@with_links
@instrument_tool
async def nc_notes_append_content(
    note_id: int, content: str, ctx: Context
) -> AppendContentResponse:
    """Append content to an existing note. The tool adds a `\n---\n`
    between the note and what will be appended."""

    logger.info("Appending content to note %s", note_id)
    client = await get_client(ctx)
    try:
        note_data = await client.notes.append_content(note_id=note_id, content=content)
        note = Note(**note_data)
        return AppendContentResponse(
            id=note.id, title=note.title, category=note.category, etag=note.etag
        )
    except RequestError as e:
        raise MCPError(
            code=-1,
            message=f"Network error appending to note {note_id}: {str(e)}",
        )
    except HTTPStatusError as e:
        if e.response.status_code == 404:
            raise MCPError(code=-1, message=f"Note {note_id} not found")
        elif e.response.status_code == 403:
            raise MCPError(
                code=-1,
                message=f"Access denied: insufficient permissions to modify note {note_id}",
            )
        elif e.response.status_code == 413:
            raise MCPError(
                code=-1,
                message="Content to append would make the note too large",
            )
        else:
            raise MCPError(
                code=-1,
                message=f"Failed to append content to note {note_id}: server error ({e.response.status_code})",
            )


@require_scopes("notes.read")
@with_links
@instrument_tool
async def nc_notes_search_notes(query: str, ctx: Context) -> SearchNotesResponse:
    """Search notes by title or content, returning only id, title, and category (requires notes.read scope)."""
    client = await get_client(ctx)
    try:
        search_results_raw = await client.notes_search_notes(query=query)

        # Convert to NoteSearchResult models, including the _score field
        results = [
            NoteSearchResult(
                id=result["id"],
                title=result["title"],
                category=result["category"],
                score=result.get("_score"),  # Include search score if available
            )
            for result in search_results_raw
        ]

        return SearchNotesResponse(
            results=results, query=query, total_found=len(results)
        )
    except RequestError as e:
        raise MCPError(code=-1, message=f"Network error searching notes: {str(e)}")
    except HTTPStatusError as e:
        if e.response.status_code == 403:
            raise MCPError(
                code=-1,
                message="Access denied: insufficient permissions to search notes",
            )
        elif e.response.status_code == 400:
            raise MCPError(code=-1, message="Invalid search query format")
        else:
            raise MCPError(
                code=-1,
                message=f"Search failed: server error ({e.response.status_code})",
            )


@require_scopes("notes.read")
@with_links
@instrument_tool
async def nc_notes_list_notes(
    ctx: Context,
    category: str | None = None,
    limit: Annotated[int, Field(ge=0)] = 100,
) -> ListNotesResponse:
    """List notes, returning id, title, and category, plus the total count.

    Without ``category``, ``total_found`` is the user's total number of notes, so
    this answers "how many notes do I have" exactly. Search tools only return the
    best matches. With ``category``, it counts that category only: the match is
    exact and case-sensitive, and does not include nested ``category/sub``
    categories. ``results`` holds at most ``limit`` notes, but ``total_found`` is
    never limited. Requires notes.read scope.
    """
    client = await get_client(ctx)
    try:
        # Count every match but keep only the first `limit`: the count needs the
        # full pass, the listing does not.
        total = 0
        results: list[NoteSearchResult] = []
        async for note in client.notes.get_all_notes():
            if category is not None and note.get("category", "") != category:
                continue
            total += 1
            if len(results) < limit:
                results.append(
                    NoteSearchResult(
                        id=note["id"],
                        title=note.get("title", ""),
                        category=note.get("category", ""),
                    )
                )
        return ListNotesResponse(total_found=total, category=category, results=results)
    except RequestError as e:
        raise MCPError(code=-1, message=f"Network error listing notes: {e}")
    except HTTPStatusError as e:
        if e.response.status_code == 403:
            raise MCPError(
                code=-1,
                message="Access denied: insufficient permissions to list notes",
            )
        raise MCPError(
            code=-1,
            message=f"Listing notes failed: server error ({e.response.status_code})",
        )


@require_scopes("notes.read")
@with_links
@instrument_tool
async def nc_notes_get_note(note_id: int, ctx: Context) -> Note:
    """Get a specific note by its ID (requires notes.read scope).

    Also reads a note another user shared with you, even when Nextcloud placed
    the share outside your Notes folder. Such a note is returned read-only, with
    an empty category.
    """
    client = await get_client(ctx)
    try:
        note_data = await client.notes.get_note(note_id)
        return Note(**note_data)
    except RequestError as e:
        raise MCPError(
            code=-1, message=f"Network error getting note {note_id}: {str(e)}"
        )
    except HTTPStatusError as e:
        if e.response.status_code == 404:
            shared = await _try_read_shared_note(client, note_id)
            if shared is not None:
                return shared
            raise MCPError(code=-1, message=f"Note {note_id} not found")
        elif e.response.status_code == 403:
            raise MCPError(code=-1, message=f"Access denied to note {note_id}")
        else:
            raise MCPError(
                code=-1,
                message=f"Failed to retrieve note {note_id}: {e.response.reason_phrase}",
            )


#: Image types sent back as an MCP image block: the formats clients and vision
#: models accept. Any other image (SVG, HEIC, TIFF) is treated like any file.
_IMAGE_BLOCK_TYPES = frozenset({"image/png", "image/jpeg", "image/gif", "image/webp"})


def _max_download_bytes(mime_type: str) -> int:
    """How much of an attachment the tool downloads.

    An image is scaled down to fit the response, so it gets the limit
    nc_webdav_view_image has for an original.
    """
    if mime_type in _IMAGE_BLOCK_TYPES:
        return ORIGINAL_MAX_BYTES
    return RAW_CONTENT_MAX_BYTES


def _attachment_uri(note_id: int, filename: str) -> str:
    # A literal slash would not match the resource template's last segment.
    return f"nc://Notes/{note_id}/attachments/{filename.replace('/', '%2F')}"


def _attachment_paths(note_id: int, filename: str) -> list[str]:
    """Where to look for ``filename``, relative to the note's category folder.

    A path with a folder in it is taken as given: it is what the note's
    Markdown links to (``.attachments.123/photo.png``). A bare name is looked
    up in the note's attachment folder first, where Notes 6.1 and this
    server's own uploads put it, then as a flat file next to the note, where
    Notes 6.0 and earlier put uploads.
    """
    if "/" in filename:
        return [filename]
    return [f".attachments.{note_id}/{filename}", filename]


async def _fetch_attachment(
    client: NextcloudClient,
    note_id: int,
    filename: str,
    max_bytes: int | Callable[[str], int] = RAW_CONTENT_MAX_BYTES,
) -> tuple[bytes, str]:
    """Download an attachment through the Notes API, capped at ``max_bytes``.

    The Notes API resolves a path against the note's own category folder, so
    this works for a note in any category.

    Shared by the tool and the resource so both report a missing attachment and
    denied access the same way. :class:`OversizeDownload` propagates: the two
    callers answer it differently.
    """
    *earlier, last = _attachment_paths(note_id, filename)
    try:
        for path in earlier:
            try:
                return await client.notes.get_attachment(
                    note_id, path, max_bytes=max_bytes
                )
            except HTTPStatusError as e:
                if e.response.status_code != 404:
                    raise
                logger.debug("No attachment at %r for note %s", path, note_id)
        return await client.notes.get_attachment(note_id, last, max_bytes=max_bytes)
    except RequestError as e:
        raise MCPError(
            code=-1,
            message=f"Network error getting attachment {filename} for note {note_id}: {str(e)}",
        )
    except HTTPStatusError as e:
        if e.response.status_code == 404:
            raise MCPError(
                code=-1,
                message=f"Attachment {filename} not found for note {note_id}",
            )
        elif e.response.status_code == 403:
            raise MCPError(
                code=-1,
                message=f"Access denied to attachment {filename} for note {note_id}",
            )
        else:
            raise MCPError(
                code=-1,
                message=f"Failed to retrieve attachment: {e.response.reason_phrase}",
            )


def _too_large_message(filename: str) -> str:
    limit_mb = RAW_CONTENT_MAX_BYTES // (1024 * 1024)
    return (
        f"Attachment {filename} is larger than the {limit_mb} MB that can be "
        f"returned inline; download it from Nextcloud directly."
    )


def _encode_attachment(
    content: bytes, mime_type: str
) -> tuple[str, Literal["utf-8", "base64"]]:
    """Text for valid UTF-8 ``text/*`` content, base64 for everything else.

    Both decode back to the exact original bytes: a strict UTF-8 decode is
    lossless, and anything it rejects (binary, or text in another charset)
    goes out as base64.
    """
    if mime_type.lower().startswith("text/"):
        try:
            return content.decode("utf-8"), "utf-8"
        except UnicodeDecodeError:
            pass
    return base64.b64encode(content).decode("ascii"), "base64"


async def _image_to_send(
    content: bytes, mime_type: str, filename: str
) -> tuple[EncodedImage, str]:
    """The image block for an attachment, and the message that goes with it.

    Over :data:`MAX_ENCODED_BYTES`, which many phone photos are, the image is
    scaled down the way nc_webdav_view_image does it.
    """
    if len(content) <= MAX_ENCODED_BYTES:
        return EncodedImage(content, mime_type), "The picture is in the image block."
    try:
        prepared = await prepare_image_in_thread(content)
    # Pillow raises a plain OSError for a truncated PNG, not ImageError.
    except (ImageError, OSError) as e:
        raise MCPError(
            code=-1,
            message=(
                f"Attachment {filename} is {len(content)} bytes, too large to "
                f"send as it is, and cannot be scaled down: {e}."
            ),
        )
    return prepared, (
        f"The image block holds a smaller copy, {prepared.width}x{prepared.height} "
        "pixels, because the stored file is too large to send as it is."
    )


def _text_result(response: NoteAttachmentResponse) -> CallToolResult:
    structured = response.model_dump(mode="json", by_alias=True)
    return CallToolResult(
        content=[TextContent(type="text", text=compact_json_dumps(structured))],
        structured_content=structured,
    )


@require_scopes("notes.read")
# The attachment API is Notes API 1.4, first shipped in Notes 4.12.3.
@require_capability("notes", min_version="4.12.3")
@instrument_tool
async def nc_notes_get_attachment(
    note_id: int, attachment_filename: str, ctx: Context
) -> Annotated[CallToolResult, NoteAttachmentResponse]:
    """Get a specific attachment from a note, such as an image embedded in it.

    A PNG, JPEG, GIF or WebP comes back as an image you can look at, scaled
    down if it is over 3.5 MB. ``content`` and ``encoding`` are then None.

    For any other file ``content`` holds the exact bytes, encoded as
    ``encoding`` says: ``utf-8`` (the text itself) for a ``text/*`` file that
    is valid UTF-8, ``base64`` for anything else. A file over 5 MB is not
    returned inline: ``content`` and ``encoding`` are then None and
    ``message`` says why.

    Args:
        note_id: The note the attachment belongs to, in any category.
        attachment_filename: The attachment as the note's Markdown links to
            it, e.g. ".attachments.123/photo.png", or just its file name,
            e.g. "photo.png". Pass it decoded: "my photo.png", not
            "my%20photo.png".
    """
    client = await get_client(ctx)
    uri = _attachment_uri(note_id, attachment_filename)
    try:
        content, mime_type = await _fetch_attachment(
            client, note_id, attachment_filename, _max_download_bytes
        )
    except OversizeDownload:
        return _text_result(
            NoteAttachmentResponse(
                uri=uri,
                note_id=note_id,
                filename=attachment_filename,
                message=_too_large_message(attachment_filename),
            )
        )
    if mime_type in _IMAGE_BLOCK_TYPES:
        image, message = await _image_to_send(content, mime_type, attachment_filename)
        return image_tool_result(
            image,
            NoteAttachmentResponse(
                uri=uri,
                note_id=note_id,
                filename=attachment_filename,
                mime_type=mime_type,
                size=len(content),
                message=message,
            ),
        )
    text, encoding = _encode_attachment(content, mime_type)
    return _text_result(
        NoteAttachmentResponse(
            uri=uri,
            note_id=note_id,
            filename=attachment_filename,
            mime_type=mime_type,
            size=len(content),
            encoding=encoding,
            content=text,
        )
    )


async def _read_local_upload(local_path: str, max_bytes: int | None) -> bytes:
    """Read an upload from the MCP server's own filesystem, checked first.

    Refused unless NOTES_ATTACHMENT_LOCAL_PATHS is on. The path must be
    absolute (a relative one would depend on the server's working directory)
    and name a regular file that is readable and within ``max_bytes``.
    """
    if not get_settings().notes_attachment_local_paths:
        raise MCPError(
            code=-1,
            message=(
                "local_path is disabled on this server. Its operator can enable "
                "it with NOTES_ATTACHMENT_LOCAL_PATHS=true where the agent may "
                "read the server's files (e.g. a stdio server). Otherwise pass "
                "the file as content_base64."
            ),
        )
    path = anyio.Path(local_path)
    if not path.is_absolute():
        raise MCPError(
            code=-1, message=f"local_path must be an absolute path, got {local_path!r}"
        )
    try:
        info = await path.stat()
    except FileNotFoundError:
        raise MCPError(code=-1, message=f"local_path {local_path!r} does not exist")
    except OSError as e:
        raise MCPError(code=-1, message=f"Cannot access local_path {local_path!r}: {e}")
    if not stat.S_ISREG(info.st_mode):
        raise MCPError(
            code=-1, message=f"local_path {local_path!r} is not a regular file"
        )
    if max_bytes is not None and info.st_size > max_bytes:
        raise MCPError(
            code=-1,
            message=(
                f"local_path {local_path!r} is {info.st_size} bytes, over "
                f"WEBDAV_WRITE_MAX_MB ({max_bytes // (1024 * 1024)} MB)."
            ),
        )
    try:
        return await path.read_bytes()
    except OSError as e:
        raise MCPError(code=-1, message=f"Cannot read local_path {local_path!r}: {e}")


@require_scopes("notes.write")
# The attachment API is Notes API 1.4, first shipped in Notes 4.12.3.
@require_capability("notes", min_version="4.12.3")
@instrument_tool
async def nc_notes_upload_attachment(
    note_id: int,
    ctx: Context,
    filename: str | None = None,
    content_base64: str | None = None,
    local_path: str | None = None,
    content_type: str | None = None,
    insert_into_note: bool = False,
) -> UploadNoteAttachmentResponse:
    """Attach a file, such as an image, to a note (requires notes.write scope).

    Uses the Notes attachment API, so the file is stored where the Notes app
    keeps the note's attachments and shows up in the note like one added in
    the Notes app. The response gives the stored ``filename`` and the
    ``markdown`` that shows it in the note.

    Give the file in exactly one of two ways. ``content_base64`` carries the
    bytes in the call, which suits small files: a phone photo of a few MB is
    too large to pass that way. ``local_path`` names a file on the host the
    MCP server runs on, which suits a server running next to the agent (stdio).
    It works only when the server's operator enabled it
    (NOTES_ATTACHMENT_LOCAL_PATHS), because the file is read with the server's
    own permissions. Either way the file may not exceed WEBDAV_WRITE_MAX_MB.

    With ``insert_into_note`` the markdown is appended to the end of the note,
    using the note's current ETag. If someone edits the note in between, the
    note is left unchanged and the error names the stored file, so you can add
    the markdown yourself. Do not upload again in that case: a second upload
    stores a second copy.

    Args:
        note_id: The note to attach the file to.
        filename: File name to store it under, e.g. "whiteboard.png". Defaults
            to the file name of ``local_path``. Required with ``content_base64``.
        content_base64: The file's bytes, base64-encoded.
        local_path: Absolute path of the file on the MCP server's host.
        content_type: MIME type. Guessed from the file name if omitted.
        insert_into_note: Also append the markdown to the note.
    """
    if (content_base64 is None) == (local_path is None):
        raise MCPError(
            code=-1, message="Give exactly one of content_base64 or local_path"
        )
    max_mb = get_settings().webdav_write_max_mb
    max_bytes = int(max_mb * 1024 * 1024) if max_mb else None

    if local_path is not None:
        content = await _read_local_upload(local_path, max_bytes)
        filename = filename or PurePath(local_path).name
    else:
        if not filename:
            raise MCPError(code=-1, message="filename is required with content_base64")
        try:
            content = base64.b64decode(content_base64 or "", validate=True)
        except ValueError:
            raise MCPError(code=-1, message="content_base64 is not valid base64")
        if max_bytes is not None and len(content) > max_bytes:
            raise MCPError(
                code=-1,
                message=(
                    f"The file is {len(content)} bytes, over WEBDAV_WRITE_MAX_MB "
                    f"({max_mb} MB)."
                ),
            )

    client = await get_client(ctx)
    try:
        stored = await client.notes.upload_attachment(
            note_id=note_id,
            filename=filename,
            content=content,
            mime_type=content_type,
        )
    except RequestError as e:
        raise MCPError(
            code=-1, message=f"Network error uploading to note {note_id}: {e}"
        )
    except HTTPStatusError as e:
        status = e.response.status_code
        if status == 404:
            raise MCPError(code=-1, message=f"Note {note_id} not found")
        if status == 400:
            raise MCPError(
                code=-1, message=f"Invalid attachment file name {filename!r}"
            )
        if status == 403:
            raise MCPError(
                code=-1,
                message=f"Access denied: insufficient permissions to modify note {note_id}",
            )
        if status == 405:
            raise MCPError(
                code=-1,
                message=(
                    "This Notes app does not support attachment uploads. It "
                    "needs Notes API 1.4 (Notes 4.12.3 or later)."
                ),
            )
        raise MCPError(
            code=-1,
            message=f"Failed to upload attachment to note {note_id}: server error ({status})",
        )

    markdown = attachment_markdown(filename, stored)
    if not insert_into_note:
        return UploadNoteAttachmentResponse(
            note_id=note_id, filename=stored, markdown=markdown, inserted=False
        )

    # From here on the file is stored: every failure must say so and name it,
    # because retrying the whole call would upload a second copy.
    stored_note = f"The file was uploaded as {stored!r}, but"
    try:
        note = await client.notes.get_note(note_id)
        existing = note.get("content", "")
        separator = "\n" if existing and not existing.endswith("\n") else ""
        updated = await client.notes.update(
            note_id=note_id,
            etag=note["etag"],
            content=f"{existing}{separator}{markdown}\n",
        )
    except RequestError as e:
        raise MCPError(
            code=-1,
            message=f"{stored_note} adding it to note {note_id} failed (network error: {e}). Add {markdown} to the note yourself.",
        )
    except HTTPStatusError as e:
        if e.response.status_code == 412:
            raise MCPError(
                code=-1,
                message=(
                    f"{stored_note} note {note_id} changed while the link was "
                    f"being added, so the note was left as it was. Add {markdown} "
                    "to the note yourself, and do not upload the file again."
                ),
            )
        raise MCPError(
            code=-1,
            message=(
                f"{stored_note} adding it to note {note_id} failed (server "
                f"error {e.response.status_code}). Add {markdown} to the note "
                "yourself."
            ),
        )
    return UploadNoteAttachmentResponse(
        note_id=note_id,
        filename=stored,
        markdown=markdown,
        inserted=True,
        etag=updated.get("etag"),
    )


@require_scopes("notes.write")
@instrument_tool
async def nc_notes_delete_note(note_id: int, ctx: Context) -> DeleteNoteResponse:
    """Delete a note permanently"""
    logger.info("Deleting note %s", note_id)
    client = await get_client(ctx)
    try:
        await client.notes.delete_note(note_id)
        return DeleteNoteResponse(
            status_code=200,
            message=f"Note {note_id} deleted successfully",
            deleted_id=note_id,
        )
    except RequestError as e:
        raise MCPError(
            code=-1, message=f"Network error deleting note {note_id}: {str(e)}"
        )
    except HTTPStatusError as e:
        if e.response.status_code == 404:
            raise MCPError(code=-1, message=f"Note {note_id} not found")
        elif e.response.status_code == 403:
            raise MCPError(
                code=-1,
                message=f"Access denied: insufficient permissions to delete note {note_id}",
            )
        else:
            raise MCPError(
                code=-1,
                message=f"Failed to delete note {note_id}: server error ({e.response.status_code})",
            )


def configure_notes_tools(mcp: MCPServer):
    @mcp.resource("notes://settings")
    @require_scopes("notes.read")
    async def notes_get_settings():
        """Get the Notes App settings"""
        # Static resources get no Context from the SDK:
        # https://github.com/modelcontextprotocol/python-sdk/issues/244
        ctx = current_context(mcp)
        client = await get_client(ctx)
        settings_data = await client.notes.get_settings()
        return NotesSettings(**settings_data)

    # The SDK gives a template one MIME type for every read, so the resource
    # declares the generic one; the file's real type is in the tool's
    # ``mime_type``. Returning bytes makes the SDK send a base64 ``blob``.
    @mcp.resource(
        "nc://Notes/{note_id}/attachments/{attachment_filename}",
        mime_type="application/octet-stream",
    )
    @require_scopes("notes.read")
    async def nc_notes_get_attachment_resource(
        note_id: int, attachment_filename: str
    ) -> bytes:
        """Get a specific attachment from a note, as its raw bytes"""
        ctx = current_context(mcp)
        client = await get_client(ctx)
        try:
            content, _ = await _fetch_attachment(client, note_id, attachment_filename)
        except OversizeDownload:
            raise MCPError(code=-1, message=_too_large_message(attachment_filename))
        return content

    @mcp.resource("nc://Notes/{note_id}")
    @require_scopes("notes.read")
    async def nc_get_note_resource(note_id: int):
        """Get user note using note id"""

        ctx = current_context(mcp)
        client = await get_client(ctx)
        try:
            note_data = await client.notes.get_note(note_id)
            return Note(**note_data)
        except RequestError as e:
            raise MCPError(
                code=-1,
                message=f"Network error retrieving note {note_id}: {str(e)}",
            )
        except HTTPStatusError as e:
            if e.response.status_code == 404:
                raise MCPError(code=-1, message=f"Note {note_id} not found")
            elif e.response.status_code == 403:
                raise MCPError(code=-1, message=f"Access denied to note {note_id}")
            else:
                raise MCPError(
                    code=-1,
                    message=f"Failed to retrieve note {note_id}: {e.response.reason_phrase}",
                )

    mcp.tool(
        title="Create Note",
        annotations=ToolAnnotations(
            idempotent_hint=False,  # Multiple calls create multiple notes
            open_world_hint=True,
        ),
    )(nc_notes_create_note)

    mcp.tool(
        title="Update Note",
        annotations=ToolAnnotations(
            idempotent_hint=False,  # Requires etag which changes = not idempotent
            open_world_hint=True,
        ),
    )(nc_notes_update_note)

    mcp.tool(
        title="Append to Note",
        annotations=ToolAnnotations(
            idempotent_hint=False,  # Each call adds content = not idempotent
            open_world_hint=True,
        ),
    )(nc_notes_append_content)

    mcp.tool(
        title="Search Notes",
        annotations=ToolAnnotations(
            read_only_hint=True,  # Search doesn't modify data
            open_world_hint=True,
        ),
    )(nc_notes_search_notes)

    mcp.tool(
        title="List Notes",
        annotations=ToolAnnotations(
            read_only_hint=True,  # Read operation only
            open_world_hint=True,
        ),
    )(nc_notes_list_notes)

    mcp.tool(
        title="Get Note",
        annotations=ToolAnnotations(
            read_only_hint=True,  # Read operation only
            open_world_hint=True,
        ),
    )(nc_notes_get_note)

    mcp.tool(
        title="Get Note Attachment",
        annotations=ToolAnnotations(
            read_only_hint=True,  # Read operation only
            open_world_hint=True,
        ),
    )(nc_notes_get_attachment)

    mcp.tool(
        title="Upload Note Attachment",
        annotations=ToolAnnotations(
            # Each call stores another file (a taken name gets " (1)").
            idempotent_hint=False,
            open_world_hint=True,
        ),
    )(nc_notes_upload_attachment)

    mcp.tool(
        title="Delete Note",
        annotations=ToolAnnotations(
            destructive_hint=True,  # Permanently deletes data
            idempotent_hint=True,  # Deleting deleted note = same end state
            open_world_hint=True,
        ),
    )(nc_notes_delete_note)
