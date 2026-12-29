"""MCP tools for the Lucarne app (catalogues, channel filing and playlists).

Lucarne is an AppAPI external application, reached through the AppAPI proxy.
Its API answers a missing resource with 404 and a clash with 409, so the
translation to ``MCPError`` lives in one context manager rather than a
try/except per tool.
"""

import logging
from collections.abc import Generator
from contextlib import contextmanager
from typing import Annotated

from httpx2 import HTTPStatusError, RequestError, Response
from mcp.server.mcpserver import Context, MCPServer
from mcp.shared.exceptions import MCPError
from mcp.types import INTERNAL_ERROR, ToolAnnotations
from pydantic import Field

from nextcloud_mcp_server.auth import require_scopes
from nextcloud_mcp_server.context import get_client
from nextcloud_mcp_server.errors import error_code_for_status
from nextcloud_mcp_server.models.lucarne import (
    AddLucarnePlaylistVideoResponse,
    DeleteLucarneCatalogResponse,
    DeleteLucarnePlaylistResponse,
    ListLucarneCatalogsResponse,
    ListLucarneChannelsResponse,
    ListLucarnePlaylistsResponse,
    LucarneCatalog,
    LucarneCatalogResponse,
    LucarneChannel,
    LucarneChannelResponse,
    LucarnePlaylist,
    LucarnePlaylistResponse,
)
from nextcloud_mcp_server.observability.metrics import instrument_tool

logger = logging.getLogger(__name__)

# Lucarne's own limits, applied here so an over-long value is refused before the
# request instead of coming back as a 422.
CatalogName = Annotated[str, Field(min_length=1, max_length=100)]
PlaylistTitle = Annotated[str, Field(min_length=1, max_length=255)]
YouTubeUrl = Annotated[str, Field(min_length=1, max_length=2048)]


def _reason(response: Response) -> str | None:
    """The readable message Lucarne puts in ``{"error": ...}``, if there is one."""
    try:
        body = response.json()
    except ValueError:
        return None
    reason = body.get("error") if isinstance(body, dict) else None
    return reason if isinstance(reason, str) and reason else None


@contextmanager
def _lucarne_errors(action: str) -> Generator[None]:
    """Re-raise a Lucarne failure as the message the model should act on.

    Lucarne explains its own 400, 404 and 409 answers, so that text is passed
    through and stays accurate as the API grows. A bare 404 carries none: it is
    what the AppAPI proxy returns when Lucarne is missing, and what a route that
    an older Lucarne lacks returns.
    """
    try:
        yield
    except RequestError as e:
        raise MCPError(code=INTERNAL_ERROR, message=f"Network error {action}: {e}")
    except HTTPStatusError as e:
        status = e.response.status_code
        reason = _reason(e.response)
        if status == 404 and not reason:
            reason = (
                "not found (or the Lucarne app is not installed or enabled, "
                "or is too old for this tool)"
            )
        raise MCPError(
            code=error_code_for_status(status),
            message=f"Failed {action}: {reason or f'HTTP {status}'}",
        )


def configure_lucarne_tools(mcp: MCPServer):
    """Configure Lucarne app MCP tools."""

    # --- Channels ---

    @mcp.tool(
        title="List Lucarne Channels",
        annotations=ToolAnnotations(read_only_hint=True, open_world_hint=True),
    )
    @require_scopes("lucarne.read")
    @instrument_tool
    async def nc_lucarne_list_channels(
        ctx: Context,
        catalog_id: int | None = None,
        uncategorized: bool = False,
    ) -> ListLucarneChannelsResponse:
        """List the Lucarne channel subscriptions (requires lucarne.read scope).

        Args:
            catalog_id: Only the channels filed in this catalogue
            uncategorized: Only the channels that are in no catalogue
        """
        client = await get_client(ctx)
        with _lucarne_errors("listing channels"):
            data = await client.lucarne.get_channels(catalog_id, uncategorized)
        channels = [LucarneChannel(**c) for c in data]
        return ListLucarneChannelsResponse(results=channels, total_count=len(channels))

    @mcp.tool(
        title="Subscribe to Lucarne Channel",
        # Create-or-get: subscribing again to the same channel returns the
        # existing subscription instead of making a second one.
        annotations=ToolAnnotations(idempotent_hint=True, open_world_hint=True),
    )
    @require_scopes("lucarne.write")
    @instrument_tool
    async def nc_lucarne_subscribe_channel(
        url: YouTubeUrl, ctx: Context
    ) -> LucarneChannelResponse:
        """Subscribe to a YouTube channel in Lucarne (requires lucarne.write scope).

        Lucarne finishes setting the channel up in the background, so its title
        and videos may take a moment to appear.

        Args:
            url: YouTube channel URL, for example https://www.youtube.com/@Fireship
        """
        client = await get_client(ctx)
        with _lucarne_errors(f"subscribing to channel {url}"):
            data = await client.lucarne.add_channel(url)
        return LucarneChannelResponse(channel=LucarneChannel(**data))

    # --- Catalogues ---

    @mcp.tool(
        title="List Lucarne Catalogues",
        annotations=ToolAnnotations(read_only_hint=True, open_world_hint=True),
    )
    @require_scopes("lucarne.read")
    @instrument_tool
    async def nc_lucarne_list_catalogs(ctx: Context) -> ListLucarneCatalogsResponse:
        """List the Lucarne catalogues with their channel count (requires lucarne.read scope)."""
        client = await get_client(ctx)
        with _lucarne_errors("listing catalogues"):
            data = await client.lucarne.get_catalogs()
        catalogs = [LucarneCatalog(**c) for c in data]
        return ListLucarneCatalogsResponse(results=catalogs, total_count=len(catalogs))

    @mcp.tool(
        title="Get Lucarne Catalogue",
        annotations=ToolAnnotations(read_only_hint=True, open_world_hint=True),
    )
    @require_scopes("lucarne.read")
    @instrument_tool
    async def nc_lucarne_get_catalog(
        catalog_id: int, ctx: Context
    ) -> LucarneCatalogResponse:
        """Get a Lucarne catalogue with the IDs of its channels (requires lucarne.read scope)."""
        client = await get_client(ctx)
        with _lucarne_errors(f"getting catalogue {catalog_id}"):
            data = await client.lucarne.get_catalog(catalog_id)
        return LucarneCatalogResponse(catalog=LucarneCatalog(**data))

    @mcp.tool(
        title="Create Lucarne Catalogue",
        annotations=ToolAnnotations(idempotent_hint=False, open_world_hint=True),
    )
    @require_scopes("lucarne.write")
    @instrument_tool
    async def nc_lucarne_create_catalog(
        name: CatalogName, ctx: Context
    ) -> LucarneCatalogResponse:
        """Create an empty Lucarne catalogue (requires lucarne.write scope).

        Names are unique per user, ignoring case, so a duplicate is refused.
        """
        client = await get_client(ctx)
        with _lucarne_errors(f"creating catalogue '{name}'"):
            data = await client.lucarne.create_catalog(name)
        return LucarneCatalogResponse(catalog=LucarneCatalog(**data))

    @mcp.tool(
        title="Rename Lucarne Catalogue",
        annotations=ToolAnnotations(idempotent_hint=True, open_world_hint=True),
    )
    @require_scopes("lucarne.write")
    @instrument_tool
    async def nc_lucarne_update_catalog(
        catalog_id: int, name: CatalogName, ctx: Context
    ) -> LucarneCatalogResponse:
        """Rename a Lucarne catalogue (requires lucarne.write scope)."""
        client = await get_client(ctx)
        with _lucarne_errors(f"renaming catalogue {catalog_id}"):
            data = await client.lucarne.update_catalog(catalog_id, name)
        return LucarneCatalogResponse(catalog=LucarneCatalog(**data))

    @mcp.tool(
        title="Delete Lucarne Catalogue",
        annotations=ToolAnnotations(
            destructive_hint=True, idempotent_hint=True, open_world_hint=True
        ),
    )
    @require_scopes("lucarne.write")
    @instrument_tool
    async def nc_lucarne_delete_catalog(
        catalog_id: int, ctx: Context
    ) -> DeleteLucarneCatalogResponse:
        """Delete a Lucarne catalogue (requires lucarne.write scope).

        The channels it contained stay subscribed and become uncatalogued.
        """
        client = await get_client(ctx)
        with _lucarne_errors(f"deleting catalogue {catalog_id}"):
            await client.lucarne.delete_catalog(catalog_id)
        return DeleteLucarneCatalogResponse(deleted_id=catalog_id)

    @mcp.tool(
        title="Add Channels to Lucarne Catalogue",
        annotations=ToolAnnotations(idempotent_hint=True, open_world_hint=True),
    )
    @require_scopes("lucarne.write")
    @instrument_tool
    async def nc_lucarne_add_channels_to_catalog(
        catalog_id: int, channel_ids: list[int], ctx: Context
    ) -> LucarneCatalogResponse:
        """File channels into a Lucarne catalogue (requires lucarne.write scope).

        The channels already in the catalogue are kept, and filing a channel
        that is already there changes nothing. Get channel IDs from
        nc_lucarne_list_channels. Needs Lucarne 1.3.0 or later.

        Args:
            catalog_id: Catalogue to file the channels into
            channel_ids: IDs of the channels to add
        """
        client = await get_client(ctx)
        # Read first: a missing catalogue fails before anything is filed, and
        # an empty list still has a catalogue to answer with.
        with _lucarne_errors(f"getting catalogue {catalog_id}"):
            data = await client.lucarne.get_catalog(catalog_id)
        for done, channel_id in enumerate(channel_ids):
            with _lucarne_errors(
                f"filing channel {channel_id} into catalogue {catalog_id} "
                f"({done} of {len(channel_ids)} filed before it)"
            ):
                data = await client.lucarne.add_channel_to_catalog(
                    catalog_id, channel_id
                )
        return LucarneCatalogResponse(catalog=LucarneCatalog(**data))

    @mcp.tool(
        title="Remove Channels from Lucarne Catalogue",
        annotations=ToolAnnotations(idempotent_hint=True, open_world_hint=True),
    )
    @require_scopes("lucarne.write")
    @instrument_tool
    async def nc_lucarne_remove_channels_from_catalog(
        catalog_id: int, channel_ids: list[int], ctx: Context
    ) -> LucarneCatalogResponse:
        """Take channels out of a Lucarne catalogue (requires lucarne.write scope).

        The channels stay subscribed, they simply stop being in this catalogue.
        Needs Lucarne 1.3.0 or later.

        Args:
            catalog_id: Catalogue to take the channels out of
            channel_ids: IDs of the channels to remove
        """
        client = await get_client(ctx)
        with _lucarne_errors(f"getting catalogue {catalog_id}"):
            data = await client.lucarne.get_catalog(catalog_id)
        for done, channel_id in enumerate(channel_ids):
            with _lucarne_errors(
                f"removing channel {channel_id} from catalogue {catalog_id} "
                f"({done} of {len(channel_ids)} removed before it)"
            ):
                data = await client.lucarne.remove_channel_from_catalog(
                    catalog_id, channel_id
                )
        return LucarneCatalogResponse(catalog=LucarneCatalog(**data))

    # --- Playlists ---

    @mcp.tool(
        title="List Lucarne Playlists",
        annotations=ToolAnnotations(read_only_hint=True, open_world_hint=True),
    )
    @require_scopes("lucarne.read")
    @instrument_tool
    async def nc_lucarne_list_playlists(ctx: Context) -> ListLucarnePlaylistsResponse:
        """List the Lucarne playlists with their video count (requires lucarne.read scope)."""
        client = await get_client(ctx)
        with _lucarne_errors("listing playlists"):
            data = await client.lucarne.get_playlists()
        playlists = [LucarnePlaylist(**p) for p in data]
        return ListLucarnePlaylistsResponse(
            results=playlists, total_count=len(playlists)
        )

    @mcp.tool(
        title="Create Lucarne Playlist",
        annotations=ToolAnnotations(idempotent_hint=False, open_world_hint=True),
    )
    @require_scopes("lucarne.write")
    @instrument_tool
    async def nc_lucarne_create_playlist(
        title: PlaylistTitle, ctx: Context
    ) -> LucarnePlaylistResponse:
        """Create an empty personal Lucarne playlist (requires lucarne.write scope)."""
        client = await get_client(ctx)
        with _lucarne_errors(f"creating playlist '{title}'"):
            data = await client.lucarne.create_playlist(title)
        return LucarnePlaylistResponse(playlist=LucarnePlaylist(**data))

    @mcp.tool(
        title="Rename Lucarne Playlist",
        annotations=ToolAnnotations(idempotent_hint=True, open_world_hint=True),
    )
    @require_scopes("lucarne.write")
    @instrument_tool
    async def nc_lucarne_update_playlist(
        playlist_id: int, title: PlaylistTitle, ctx: Context
    ) -> LucarnePlaylistResponse:
        """Rename a Lucarne playlist (requires lucarne.write scope).

        A playlist imported from YouTube keeps its title: the response shows the
        title actually stored, which is how to tell the rename was ignored.
        """
        client = await get_client(ctx)
        with _lucarne_errors(f"renaming playlist {playlist_id}"):
            data = await client.lucarne.update_playlist(playlist_id, title)
        return LucarnePlaylistResponse(playlist=LucarnePlaylist(**data))

    @mcp.tool(
        title="Delete Lucarne Playlist",
        annotations=ToolAnnotations(
            destructive_hint=True, idempotent_hint=True, open_world_hint=True
        ),
    )
    @require_scopes("lucarne.write")
    @instrument_tool
    async def nc_lucarne_delete_playlist(
        playlist_id: int, ctx: Context, delete_videos: bool = False
    ) -> DeleteLucarnePlaylistResponse:
        """Delete a Lucarne playlist (requires lucarne.write scope).

        Lucarne deletes asynchronously, so the playlist may linger briefly.

        Args:
            playlist_id: Playlist to delete
            delete_videos: Also delete the videos that belong to no other
                playlist. Off by default: the videos are kept.
        """
        client = await get_client(ctx)
        with _lucarne_errors(f"deleting playlist {playlist_id}"):
            data = await client.lucarne.delete_playlist(playlist_id, delete_videos)
        # Lucarne answers 202 with {"queued": true}. The fallback only covers a
        # body without the key, since the 202 itself means the work was queued.
        return DeleteLucarnePlaylistResponse(
            playlist_id=playlist_id, queued=bool(data.get("queued", True))
        )

    @mcp.tool(
        title="Add Video to Lucarne Playlist",
        annotations=ToolAnnotations(idempotent_hint=True, open_world_hint=True),
    )
    @require_scopes("lucarne.write")
    @instrument_tool
    async def nc_lucarne_add_video_to_playlist(
        playlist_id: int, url: YouTubeUrl, ctx: Context
    ) -> AddLucarnePlaylistVideoResponse:
        """Add a YouTube video to a personal Lucarne playlist (requires lucarne.write scope).

        Lucarne inspects the video in the background, so it joins the playlist a
        moment later. A playlist imported from YouTube cannot be changed this way.

        Args:
            playlist_id: Personal playlist to add the video to
            url: YouTube video URL, for example https://www.youtube.com/watch?v=...
        """
        client = await get_client(ctx)
        with _lucarne_errors(f"adding a video to playlist {playlist_id}"):
            data = await client.lucarne.add_playlist_video(playlist_id, url)
        # {"queued": false} means the video was already known and attached at
        # once. The fallback only covers a body without the key.
        return AddLucarnePlaylistVideoResponse(
            playlist_id=playlist_id, queued=bool(data.get("queued", True))
        )
