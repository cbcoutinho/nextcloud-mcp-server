import logging
from email.utils import parsedate_to_datetime
from pathlib import PurePosixPath
from typing import Annotated

from httpx2 import HTTPStatusError, RequestError
from mcp.server.mcpserver import Context, MCPServer
from mcp.shared.exceptions import MCPError
from mcp.types import ToolAnnotations
from nextcloud_client import NextcloudClient
from pydantic import Field

from nextcloud_mcp_server.auth import require_scopes
from nextcloud_mcp_server.context import get_client
from nextcloud_mcp_server.links import with_links
from nextcloud_mcp_server.models.notes import (
    AppendContentResponse,
    CreateNoteResponse,
    DeleteNoteResponse,
    ListNotesResponse,
    Note,
    NoteSearchResult,
    NotesSettings,
    SearchNotesResponse,
    UpdateNoteResponse,
)
from nextcloud_mcp_server.observability.metrics import instrument_tool
from nextcloud_mcp_server.request_context import current_context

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


@require_scopes("notes.read")
@instrument_tool
async def nc_notes_get_attachment(
    note_id: int, attachment_filename: str, ctx: Context
) -> dict[str, str]:
    """Get a specific attachment from a note"""
    client = await get_client(ctx)
    try:
        content, mime_type = await client.webdav.get_note_attachment(
            note_id=note_id, filename=attachment_filename
        )
        return {  # type: ignore
            "uri": f"nc://Notes/{note_id}/attachments/{attachment_filename}",
            "mimeType": mime_type,
            "data": content,
        }
    except RequestError as e:
        raise MCPError(
            code=-1,
            message=f"Network error getting attachment {attachment_filename} for note {note_id}: {str(e)}",
        )
    except HTTPStatusError as e:
        if e.response.status_code == 404:
            raise MCPError(
                code=-1,
                message=f"Attachment {attachment_filename} not found for note {note_id}",
            )
        elif e.response.status_code == 403:
            raise MCPError(
                code=-1,
                message=f"Access denied to attachment {attachment_filename} for note {note_id}",
            )
        else:
            raise MCPError(
                code=-1,
                message=f"Failed to retrieve attachment: {e.response.reason_phrase}",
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

    @mcp.resource("nc://Notes/{note_id}/attachments/{attachment_filename}")
    @require_scopes("notes.read")
    async def nc_notes_get_attachment_resource(note_id: int, attachment_filename: str):
        """Get a specific attachment from a note"""
        ctx = current_context(mcp)
        client = await get_client(ctx)
        # Assuming a method get_note_attachment exists in the client
        # This method should return the raw content and determine the mime type
        content, mime_type = await client.webdav.get_note_attachment(
            note_id=note_id, filename=attachment_filename
        )
        return {
            "contents": [
                {
                    # Use uppercase 'Notes' to match the decorator
                    "uri": f"nc://Notes/{note_id}/attachments/{attachment_filename}",
                    "mimeType": mime_type,  # Client needs to determine this
                    "data": content,  # Return raw bytes/data
                }
            ]
        }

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
        title="Delete Note",
        annotations=ToolAnnotations(
            destructive_hint=True,  # Permanently deletes data
            idempotent_hint=True,  # Deleting deleted note = same end state
            open_world_hint=True,
        ),
    )(nc_notes_delete_note)
