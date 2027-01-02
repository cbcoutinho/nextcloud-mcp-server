import base64
import logging
from email.utils import parsedate_to_datetime
from pathlib import PurePosixPath
from typing import Annotated, Literal

from httpx2 import HTTPStatusError, RequestError
from mcp.server.elicitation import ElicitationResult
from mcp.server.mcpserver import Context, MCPServer
from mcp.server.mcpserver.exceptions import ResourceError, ResourceNotFoundError
from mcp.server.mcpserver.resolve import Resolve
from mcp.shared.exceptions import MCPError
from mcp.types import INTERNAL_ERROR, INVALID_PARAMS, ToolAnnotations
from nextcloud_client import NextcloudClient
from nextcloud_client.log_safety import sanitize_url_path
from nextcloud_client.unified_search import UnifiedSearchError
from nextcloud_client.webdav import OversizeDownload
from pydantic import Field

from nextcloud_mcp_server.auth import require_scopes
from nextcloud_mcp_server.context import get_client
from nextcloud_mcp_server.errors import error_code_for_status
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
)
from nextcloud_mcp_server.observability.metrics import instrument_tool
from nextcloud_mcp_server.request_context import current_context
from nextcloud_mcp_server.server.confirm_writes import (
    WriteConfirmation,
    confirmed_write,
    cut_content,
    write_resolver,
)
from nextcloud_mcp_server.server.unified_search import note_id_from_url
from nextcloud_mcp_server.server.webdav import RAW_CONTENT_MAX_BYTES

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


def _category_text(category: str | None) -> str:
    return category if category else "(none)"


async def _ask_create_note(
    ctx: Context, title: str, content: str, category: str
) -> str:
    return (
        "Create Note: create a new note?\n"
        f"Title: {title}\n"
        f"Category: {_category_text(category)}\n"
        "\nContent:\n"
        f"{cut_content(content)}"
    )


async def _current_note(ctx: Context, note_id: int) -> dict:
    client = await get_client(ctx)
    return await client.notes.get_note(note_id)


async def _ask_update_note(
    ctx: Context,
    note_id: int,
    title: str | None,
    content: str | None,
    category: str | None,
) -> str:
    note = await _current_note(ctx, note_id)
    changes = []
    if title is not None and title != note.get("title"):
        changes.append(f"Title: {title}")
    if category is not None and category != note.get("category"):
        changes.append(f"Category: {_category_text(category)}")
    if content is not None and content != note.get("content"):
        changes.append(f"Content:\n{cut_content(content)}")
    body = "\n".join(changes) if changes else "No field changes."
    return (
        "Update Note: change this note?\n"
        f"Note: {note.get('title', '')}\n"
        f"Category: {_category_text(note.get('category'))}\n"
        f"\nChanges:\n{body}"
    )


async def _ask_append_content(ctx: Context, note_id: int, content: str) -> str:
    note = await _current_note(ctx, note_id)
    return (
        "Append to Note: add text to the end of this note?\n"
        f"Note: {note.get('title', '')}\n"
        f"Category: {_category_text(note.get('category'))}\n"
        "\nText to append:\n"
        f"{cut_content(content)}"
    )


def _confirmation(tool: str, build):
    return Resolve(write_resolver("notes.write", tool, build))


@require_scopes("notes.write")
@with_links
@instrument_tool
@confirmed_write()
async def nc_notes_create_note(
    title: str,
    content: str,
    category: str,
    ctx: Context,
    confirmation: Annotated[
        ElicitationResult[WriteConfirmation],
        _confirmation("nc_notes_create_note", _ask_create_note),
    ] = None,  # type: ignore[assignment]  # ty: ignore[invalid-parameter-default]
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
        raise MCPError(
            code=INTERNAL_ERROR, message=f"Network error creating note: {str(e)}"
        )
    except HTTPStatusError as e:
        if e.response.status_code == 403:
            raise MCPError(
                code=INTERNAL_ERROR,
                message="Access denied: insufficient permissions to create notes",
            )
        elif e.response.status_code == 413:
            raise MCPError(code=INVALID_PARAMS, message="Note content too large")
        elif e.response.status_code == 409:
            raise MCPError(
                code=INVALID_PARAMS,
                message=f"A note with title '{title}' already exists in this category",
            )
        else:
            raise MCPError(
                code=INTERNAL_ERROR,
                message=f"Failed to create note: server error ({e.response.status_code})",
            )


@require_scopes("notes.write")
@with_links
@instrument_tool
@confirmed_write()
async def nc_notes_update_note(
    note_id: int,
    etag: str,
    title: str | None,
    content: str | None,
    category: str | None,
    ctx: Context,
    confirmation: Annotated[
        ElicitationResult[WriteConfirmation],
        _confirmation("nc_notes_update_note", _ask_update_note),
    ] = None,  # type: ignore[assignment]  # ty: ignore[invalid-parameter-default]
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
            code=INTERNAL_ERROR,
            message=f"Network error updating note {note_id}: {str(e)}",
        )
    except HTTPStatusError as e:
        if e.response.status_code == 404:
            raise MCPError(code=INVALID_PARAMS, message=f"Note {note_id} not found")
        elif e.response.status_code == 412:
            raise MCPError(
                code=INVALID_PARAMS,
                message=f"Note {note_id} has been modified by someone else. Please refresh and try again.",
            )
        elif e.response.status_code == 403:
            raise MCPError(
                code=INTERNAL_ERROR,
                message=f"Access denied: insufficient permissions to update note {note_id}",
            )
        elif e.response.status_code == 413:
            raise MCPError(
                code=INVALID_PARAMS, message="Updated note content is too large"
            )
        else:
            raise MCPError(
                code=INTERNAL_ERROR,
                message=f"Failed to update note {note_id}: server error ({e.response.status_code})",
            )


@require_scopes("notes.write")
@with_links
@instrument_tool
@confirmed_write()
async def nc_notes_append_content(
    note_id: int,
    content: str,
    ctx: Context,
    confirmation: Annotated[
        ElicitationResult[WriteConfirmation],
        _confirmation("nc_notes_append_content", _ask_append_content),
    ] = None,  # type: ignore[assignment]  # ty: ignore[invalid-parameter-default]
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
            code=INTERNAL_ERROR,
            message=f"Network error appending to note {note_id}: {str(e)}",
        )
    except HTTPStatusError as e:
        if e.response.status_code == 404:
            raise MCPError(code=INVALID_PARAMS, message=f"Note {note_id} not found")
        elif e.response.status_code == 403:
            raise MCPError(
                code=INTERNAL_ERROR,
                message=f"Access denied: insufficient permissions to modify note {note_id}",
            )
        elif e.response.status_code == 413:
            raise MCPError(
                code=INVALID_PARAMS,
                message="Content to append would make the note too large",
            )
        else:
            raise MCPError(
                code=INTERNAL_ERROR,
                message=f"Failed to append content to note {note_id}: server error ({e.response.status_code})",
            )


@require_scopes("notes.read")
@with_links
@instrument_tool
async def nc_notes_search_notes(
    query: str,
    ctx: Context,
    limit: Annotated[int | None, Field(ge=0)] = None,
) -> SearchNotesResponse:
    """Search notes by title, category or content (requires notes.read scope).

    Runs the Notes app's own search provider (Nextcloud Unified Search) as the
    calling user. ``query`` is split on whitespace and a note matches only if
    every term appears in its title, category or content, as a case-insensitive
    substring. Results are ordered by last modified, newest first.

    Results carry ``id`` and ``title`` only: ``category`` is always empty and
    ``score`` always null, as the provider reports neither. ``total_found`` counts
    every match. With ``limit`` set, ``results`` holds at most ``limit`` of them,
    so it may be shorter than ``total_found``.

    An empty or whitespace-only ``query`` is rejected with an error. Use
    ``nc_notes_list_notes`` to list every note.
    """
    term = query.strip()
    if not term:
        raise MCPError(
            code=INVALID_PARAMS,
            message=(
                "The search query must contain at least one non-whitespace "
                "character. Use nc_notes_list_notes to list every note."
            ),
        )
    client = await get_client(ctx)
    try:
        payload = await client.unified_search.search("notes", term)
    except UnifiedSearchError as e:
        raise MCPError(
            code=INVALID_PARAMS, message=f"Search notes rejected: {e.message}"
        )
    except RequestError as e:
        raise MCPError(
            code=INTERNAL_ERROR, message=f"Network error searching notes: {str(e)}"
        )
    except HTTPStatusError as e:
        if e.response.status_code == 403:
            raise MCPError(
                code=INTERNAL_ERROR,
                message="Access denied: insufficient permissions to search notes",
            )
        elif e.response.status_code == 404:
            raise MCPError(
                code=INTERNAL_ERROR,
                message=(
                    "The Notes search provider is not available on this server "
                    "(the Notes app is disabled or too old)"
                ),
            )
        else:
            raise MCPError(
                code=INTERNAL_ERROR,
                message=f"Search failed: server error ({e.response.status_code})",
            )

    entries = payload.get("entries")
    found: list[NoteSearchResult] = []
    for entry in entries if isinstance(entries, list) else []:
        if not isinstance(entry, dict):
            logger.warning("Dropping a Notes search entry that is not an object")
            continue
        url = entry.get("resourceUrl")
        note_id = note_id_from_url(url)
        if note_id is None:
            logger.warning(
                "Dropping a Notes search entry without a note id in its URL: %s",
                sanitize_url_path(url),
            )
            continue
        title = entry.get("title")
        found.append(
            NoteSearchResult(id=note_id, title=title if isinstance(title, str) else "")
        )
    results = found if limit is None else found[:limit]
    return SearchNotesResponse(results=results, query=query, total_found=len(found))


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
        raise MCPError(code=INTERNAL_ERROR, message=f"Network error listing notes: {e}")
    except HTTPStatusError as e:
        if e.response.status_code == 403:
            raise MCPError(
                code=INTERNAL_ERROR,
                message="Access denied: insufficient permissions to list notes",
            )
        raise MCPError(
            code=INTERNAL_ERROR,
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
            code=INTERNAL_ERROR,
            message=f"Network error getting note {note_id}: {str(e)}",
        )
    except HTTPStatusError as e:
        if e.response.status_code == 404:
            shared = await _try_read_shared_note(client, note_id)
            if shared is not None:
                return shared
            raise MCPError(code=INVALID_PARAMS, message=f"Note {note_id} not found")
        elif e.response.status_code == 403:
            raise MCPError(
                code=INTERNAL_ERROR, message=f"Access denied to note {note_id}"
            )
        else:
            raise MCPError(
                code=INTERNAL_ERROR,
                message=f"Failed to retrieve note {note_id}: {e.response.reason_phrase}",
            )


def _attachment_uri(note_id: int, filename: str) -> str:
    return f"nc://Notes/{note_id}/attachments/{filename}"


async def _fetch_attachment(
    client: NextcloudClient, note_id: int, filename: str
) -> tuple[bytes, str]:
    """Download an attachment, capped at :data:`RAW_CONTENT_MAX_BYTES`.

    Shared by the tool and the resource. Its failures propagate as they are
    (``RequestError``, ``HTTPStatusError``, :class:`OversizeDownload`): a tool
    and a resource report them with different error types, so each caller maps
    them itself, with the text from :func:`_attachment_failure_message`.
    """
    return await client.webdav.get_note_attachment(
        note_id=note_id, filename=filename, max_bytes=RAW_CONTENT_MAX_BYTES
    )


def _attachment_failure_message(
    e: RequestError | HTTPStatusError, note_id: int, filename: str
) -> str:
    """The one wording the tool and the resource use for a failed download."""
    if isinstance(e, RequestError):
        return (
            f"Network error getting attachment {filename} for note {note_id}: {str(e)}"
        )
    if e.response.status_code == 404:
        return f"Attachment {filename} not found for note {note_id}"
    if e.response.status_code == 403:
        return f"Access denied to attachment {filename} for note {note_id}"
    return f"Failed to retrieve attachment: {e.response.reason_phrase}"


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


@require_scopes("notes.read")
@instrument_tool
async def nc_notes_get_attachment(
    note_id: int, attachment_filename: str, ctx: Context
) -> NoteAttachmentResponse:
    """Get a specific attachment from a note.

    ``content`` holds the file's exact bytes, encoded as ``encoding`` says:
    ``utf-8`` (the text itself) for a ``text/*`` file that is valid UTF-8,
    ``base64`` for anything else. A file over 5 MB is not returned inline:
    ``content`` and ``encoding`` are then None and ``message`` says why.
    """
    client = await get_client(ctx)
    uri = _attachment_uri(note_id, attachment_filename)
    try:
        content, mime_type = await _fetch_attachment(
            client, note_id, attachment_filename
        )
    except (RequestError, HTTPStatusError) as e:
        raise MCPError(
            code=error_code_for_status(e.response.status_code)
            if isinstance(e, HTTPStatusError)
            else INTERNAL_ERROR,
            message=_attachment_failure_message(e, note_id, attachment_filename),
        )
    except OversizeDownload:
        return NoteAttachmentResponse(
            uri=uri,
            note_id=note_id,
            filename=attachment_filename,
            message=_too_large_message(attachment_filename),
        )
    text, encoding = _encode_attachment(content, mime_type)
    return NoteAttachmentResponse(
        uri=uri,
        note_id=note_id,
        filename=attachment_filename,
        mime_type=mime_type,
        size=len(content),
        encoding=encoding,
        content=text,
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
            code=INTERNAL_ERROR,
            message=f"Network error deleting note {note_id}: {str(e)}",
        )
    except HTTPStatusError as e:
        if e.response.status_code == 404:
            raise MCPError(code=INVALID_PARAMS, message=f"Note {note_id} not found")
        elif e.response.status_code == 403:
            raise MCPError(
                code=INTERNAL_ERROR,
                message=f"Access denied: insufficient permissions to delete note {note_id}",
            )
        else:
            raise MCPError(
                code=INTERNAL_ERROR,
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
            raise ResourceError(_too_large_message(attachment_filename)) from None
        except (RequestError, HTTPStatusError) as e:
            message = _attachment_failure_message(e, note_id, attachment_filename)
            if isinstance(e, HTTPStatusError) and e.response.status_code == 404:
                raise ResourceNotFoundError(message) from None
            raise ResourceError(message) from None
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
            raise ResourceError(
                f"Network error retrieving note {note_id}: {str(e)}"
            ) from None
        except HTTPStatusError as e:
            if e.response.status_code == 404:
                raise ResourceNotFoundError(f"Note {note_id} not found") from None
            elif e.response.status_code == 403:
                raise ResourceError(f"Access denied to note {note_id}") from None
            else:
                raise ResourceError(
                    f"Failed to retrieve note {note_id}: {e.response.reason_phrase}"
                ) from None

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
        title="Delete Note",
        annotations=ToolAnnotations(
            destructive_hint=True,  # Permanently deletes data
            idempotent_hint=True,  # Deleting deleted note = same end state
            open_world_hint=True,
        ),
    )(nc_notes_delete_note)
