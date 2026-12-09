"""MCP tools for Nextcloud Photos albums.

An album references files, so these tools never create, change or delete a
file. Album listings name file paths without ``files.read``, so
``EXCLUDED_TAGS`` and ``ALLOWED_TAGS`` apply as they do to the file tools. An
entry without a path (a file someone else owns) cannot be checked, so it is
left out whenever either list is active.
"""

from collections.abc import Awaitable
from typing import TYPE_CHECKING, Annotated, TypeVar

from httpx2 import HTTPStatusError
from mcp.server.mcpserver import Context, MCPServer
from mcp.server.mcpserver.exceptions import ToolError
from mcp.types import ToolAnnotations
from nextcloud_client.models.photos import AlbumFile, PhotoAlbum
from pydantic import Field

from nextcloud_mcp_server.auth import require_scopes
from nextcloud_mcp_server.context import get_client
from nextcloud_mcp_server.models.photos import (
    AlbumCreatedResponse,
    AlbumDeletedResponse,
    AlbumFileChangeResponse,
    AlbumFilesResponse,
    AlbumRenamedResponse,
    FileAlbum,
    FileAlbumsResponse,
    ListAlbumsResponse,
)
from nextcloud_mcp_server.observability.metrics import instrument_tool
from nextcloud_mcp_server.server.tag_exclusion import (
    FileAccessPolicy,
    file_access_policy,
    get_excluded_file_paths,
    resolve_tool_file_info,
)

if TYPE_CHECKING:  # pragma: no cover - import cycle guard, as in server/webdav.py
    from nextcloud_client import NextcloudClient

T = TypeVar("T")


async def _call(request: Awaitable[T], action: str, **messages: str) -> T:
    """Await a client call, turning its failures into actionable errors.

    ``messages`` maps ``status_<code>`` to the message for that status.
    """
    try:
        return await request
    except ValueError as e:
        raise ToolError(str(e)) from e
    except HTTPStatusError as e:
        status = e.response.status_code
        message = messages.get(f"status_{status}", f"Failed to {action}: HTTP {status}")
        raise ToolError(message) from e


async def _visible(
    client: "NextcloudClient", files: list[AlbumFile]
) -> list[AlbumFile]:
    """The album entries the tag lists allow."""
    excluded = await get_excluded_file_paths(client.webdav)
    policy: FileAccessPolicy = await file_access_policy(client.webdav, excluded)
    if not policy.active:
        return files
    return [f for f in files if f.path is not None and policy.permits(f.path)]


async def _album_files(
    client: "NextcloudClient", album: str, shared: bool = False
) -> list[AlbumFile]:
    return await _call(
        client.photos.list_album_files(album, shared=shared),
        f"list album {album!r}",
        status_404=f"No album named {album!r}; see nc_photos_list_albums",
    )


async def _all_albums(client: "NextcloudClient") -> list[PhotoAlbum]:
    own = await _call(
        client.photos.list_albums(),
        "list albums",
        status_404="Albums are not available: is the Photos app enabled?",
    )
    shared = await _call(client.photos.list_albums(shared=True), "list shared albums")
    return own + shared


async def _file_albums(client: "NextcloudClient", file_id: int) -> FileAlbumsResponse:
    albums = await _all_albums(client)
    matches: list[tuple[PhotoAlbum, AlbumFile]] = []
    # Any failure propagates: a partial answer would look like "not in it".
    for album in albums:
        entries = await _album_files(client, album.name, album.shared_with_you)
        matches += [(album, e) for e in entries if e.file_id == file_id]
    shown = await _visible(client, [entry for _, entry in matches])
    return FileAlbumsResponse(
        file_id=file_id,
        albums=[
            FileAlbum(**album.model_dump(), origin=entry.origin)
            for album, entry in matches
            if entry in shown
        ],
        albums_checked=len(albums),
    )


async def _add_file(
    client: "NextcloudClient", album: str, path: str
) -> AlbumFileChangeResponse:
    info = await resolve_tool_file_info(
        client.webdav, path, f"{path!r} is a folder; add its files one at a time"
    )
    file_id = int(info["id"])
    # Also proves the album exists before anything is sent to it.
    entries = await _album_files(client, album)
    present = any(e.file_id == file_id for e in entries)
    if not present:
        await _call(
            client.photos.add_file(album, path),
            f"add {path!r} to album {album!r}",
            status_403=f"Only your own files can be added to albums: {path!r}",
            status_409=f"{path!r} is already in album {album!r}",
        )
    return AlbumFileChangeResponse(album=album, file_id=file_id, changed=not present)


async def _remove_file(
    client: "NextcloudClient", album: str, file_id: int
) -> AlbumFileChangeResponse:
    matches = [e for e in await _album_files(client, album) if e.file_id == file_id]
    entry = next(iter(await _visible(client, matches)), None)
    if entry is None:
        if matches:
            raise ToolError(f"File {file_id} not found in album {album!r}")
        return AlbumFileChangeResponse(album=album, file_id=file_id, changed=False)
    if entry.origin not in (None, "user"):
        raise ToolError(
            f"File {file_id} is in album {album!r} because of an album "
            "filter, so it cannot be removed by hand"
        )
    await _call(
        client.photos.remove_file(album, file_id, entry.name),
        f"remove file {file_id} from album {album!r}",
    )
    return AlbumFileChangeResponse(album=album, file_id=file_id, changed=True)


def configure_photos_tools(mcp: MCPServer) -> None:
    """Configure Photos album MCP tools."""
    _register_read_tools(mcp)
    _register_write_tools(mcp)


def _register_read_tools(mcp: MCPServer) -> None:

    @mcp.tool(
        title="List Photo Albums",
        annotations=ToolAnnotations(read_only_hint=True, open_world_hint=True),
    )
    @require_scopes("photos.read")
    @instrument_tool
    async def nc_photos_list_albums(ctx: Context) -> ListAlbumsResponse:
        """List Photos albums: your own and those shared with you."""
        client = await get_client(ctx)
        return ListAlbumsResponse(albums=await _all_albums(client))

    @mcp.tool(
        title="List Album Files",
        annotations=ToolAnnotations(read_only_hint=True, open_world_hint=True),
    )
    @require_scopes("photos.read")
    @instrument_tool
    async def nc_photos_list_album_files(
        ctx: Context,
        album: str,
        shared_with_you: bool = False,
        limit: Annotated[int, Field(ge=1, le=1000)] = 200,
        offset: Annotated[int, Field(ge=0)] = 0,
    ) -> AlbumFilesResponse:
        """List the files in a Photos album, with their file ids and paths.

        Args:
            album: Album name, from nc_photos_list_albums
            shared_with_you: Set for an album another user shared with you
            limit: Files per page
            offset: Files to skip
        """
        client = await get_client(ctx)
        files = await _visible(
            client, await _album_files(client, album, shared_with_you)
        )
        end = offset + limit
        return AlbumFilesResponse(
            album=album,
            files=files[offset:end],
            total=len(files),
            next_offset=end if end < len(files) else None,
        )

    @mcp.tool(
        title="Find Albums Containing File",
        annotations=ToolAnnotations(read_only_hint=True, open_world_hint=True),
    )
    @require_scopes("photos.read")
    @instrument_tool
    async def nc_photos_get_file_albums(
        ctx: Context, file_id: Annotated[int, Field(ge=1)]
    ) -> FileAlbumsResponse:
        """Find which Photos albums a file is in.

        Moving or renaming a file keeps its albums. Deleting it removes it from
        every album, and restoring or re-uploading does not add it back, so
        record the result before replacing a file.

        This lists every album, so it takes longer with many albums.

        Args:
            file_id: Nextcloud file id
        """
        return await _file_albums(await get_client(ctx), file_id)


def _register_write_tools(mcp: MCPServer) -> None:
    @mcp.tool(
        title="Create Photo Album",
        annotations=ToolAnnotations(idempotent_hint=False, open_world_hint=True),
    )
    @require_scopes("photos.write")
    @instrument_tool
    async def nc_photos_create_album(ctx: Context, album: str) -> AlbumCreatedResponse:
        """Create an empty Photos album.

        Args:
            album: Name for the album. It may not contain a slash
        """
        client = await get_client(ctx)
        await _call(
            client.photos.create_album(album),
            f"create album {album!r}",
            status_405=f"An album named {album!r} already exists",
        )
        return AlbumCreatedResponse(album=album)

    @mcp.tool(
        title="Rename Photo Album",
        annotations=ToolAnnotations(idempotent_hint=False, open_world_hint=True),
    )
    @require_scopes("photos.write")
    @instrument_tool
    async def nc_photos_rename_album(
        ctx: Context, album: str, new_name: str
    ) -> AlbumRenamedResponse:
        """Rename one of your own albums. Its files and sharing are kept.

        Args:
            album: Current name, from nc_photos_list_albums
            new_name: New name. It may not contain a slash
        """
        client = await get_client(ctx)
        await _call(
            client.photos.rename_album(album, new_name),
            f"rename album {album!r}",
            status_404=f"No album named {album!r}; see nc_photos_list_albums",
            status_412=f"An album named {new_name!r} already exists",
        )
        return AlbumRenamedResponse(album=new_name, previous_name=album)

    @mcp.tool(
        title="Delete Photo Album",
        annotations=ToolAnnotations(
            destructive_hint=True, idempotent_hint=True, open_world_hint=True
        ),
    )
    @require_scopes("photos.write")
    @instrument_tool
    async def nc_photos_delete_album(ctx: Context, album: str) -> AlbumDeletedResponse:
        """Delete one of your own albums. The files in it are kept.

        This cannot be undone: the grouping and the album's sharing are lost.
        The response lists what the album held.

        Args:
            album: Album name, from nc_photos_list_albums
        """
        client = await get_client(ctx)
        files = await _album_files(client, album)
        if len(await _visible(client, files)) != len(files):
            raise ToolError(
                f"Album {album!r} holds files these tools may not access, so it "
                "cannot be deleted here"
            )
        await _call(client.photos.delete_album(album), f"delete album {album!r}")
        return AlbumDeletedResponse(album=album, files=files)

    @mcp.tool(
        title="Add File to Album",
        annotations=ToolAnnotations(idempotent_hint=True, open_world_hint=True),
    )
    @require_scopes("photos.write")
    @instrument_tool
    async def nc_photos_add_file_to_album(
        ctx: Context, album: str, path: str
    ) -> AlbumFileChangeResponse:
        """Add one of your files to one of your own albums.

        The file is referenced, not copied or moved.

        Args:
            album: Album name, from nc_photos_list_albums
            path: Path of the file in your files
        """
        return await _add_file(await get_client(ctx), album, path)

    @mcp.tool(
        title="Remove File from Album",
        annotations=ToolAnnotations(
            destructive_hint=True, idempotent_hint=True, open_world_hint=True
        ),
    )
    @require_scopes("photos.write")
    @instrument_tool
    async def nc_photos_remove_file_from_album(
        ctx: Context, album: str, file_id: Annotated[int, Field(ge=1)]
    ) -> AlbumFileChangeResponse:
        """Remove a file from one of your own albums. The file itself is kept.

        Args:
            album: Album name, from nc_photos_list_albums
            file_id: Nextcloud file id, from nc_photos_list_album_files
        """
        return await _remove_file(await get_client(ctx), album, file_id)
