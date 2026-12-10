"""MCP tools for Nextcloud Unified Search (GH #620).

Unified Search is the search in the Nextcloud header. Each app registers a
provider, so these tools reach whatever the instance has installed: core
providers (files, calendar, contacts, Talk, Mail, ...) and full-text or OCR
search apps that plug into it (``fulltextsearch``, Paperless, ...), with no
index of the MCP server's own. The API mechanics are in
``nextcloud_client.unified_search``.

Results are only what Nextcloud already lets the user see. On top of that,
``EXCLUDED_TAGS`` and ``ALLOWED_TAGS`` apply to every hit that names its file
with a ``path`` attribute, as the files provider does. A provider that reports
files without a ``path`` cannot be checked against the tag lists.
"""

import logging
from typing import Annotated, Any

from httpx2 import HTTPStatusError
from mcp.server.mcpserver import Context, MCPServer
from mcp.server.mcpserver.exceptions import ToolError
from mcp.types import ToolAnnotations
from nextcloud_client import NextcloudClient
from pydantic import Field

from nextcloud_mcp_server.auth import require_scopes
from nextcloud_mcp_server.context import get_client
from nextcloud_mcp_server.models.unified_search import (
    ListUnifiedSearchProvidersResponse,
    UnifiedSearchEntry,
    UnifiedSearchProvider,
    UnifiedSearchResponse,
)
from nextcloud_mcp_server.observability.metrics import instrument_tool
from nextcloud_mcp_server.server.tag_exclusion import (
    file_access_policy,
    get_excluded_file_paths,
)

logger = logging.getLogger(__name__)

#: Mirrors ``nextcloud_client.unified_search.PROVIDER_ID``, for the tool schema.
PROVIDER_ID_PATTERN = r"^[A-Za-z0-9_-][A-Za-z0-9_.-]*$"


def entry_path(entry: dict[str, Any]) -> str | None:
    """The file path a hit names in its ``path`` attribute, if any."""
    attributes = entry.get("attributes")
    if not isinstance(attributes, dict):
        return None
    path = attributes.get("path")
    return path if isinstance(path, str) and path else None


def _ocs_message(error: HTTPStatusError) -> str:
    """The message Nextcloud put in the OCS ``data`` of an error, or ``""``."""
    try:
        data = error.response.json()["ocs"]["data"]
    except (ValueError, KeyError, TypeError):
        return ""
    return data if isinstance(data, str) else ""


async def _search_error(
    client: NextcloudClient, provider: str, error: HTTPStatusError
) -> ToolError:
    """Turn a failed search into a ToolError that says what to change."""
    status = error.response.status_code
    if status == 400:
        message = _ocs_message(error) or "the term may be too short"
        return ToolError(f"Nextcloud rejected the search: {message}")
    # Nextcloud answers an unknown provider id with a 5xx, so check the id
    # before blaming the server.
    try:
        known = [p.get("id") for p in await client.unified_search.list_providers()]
    except Exception:
        logger.warning("Could not list unified search providers", exc_info=True)
        known = None
    if known is not None and provider not in known:
        return ToolError(
            f"Unknown search provider {provider!r}. Available: "
            f"{', '.join(str(k) for k in known)}"
        )
    return ToolError(f"Search with provider {provider!r} failed: HTTP {status}")


def configure_unified_search_tools(mcp: MCPServer) -> None:
    """Configure Unified Search MCP tools."""

    @mcp.tool(
        title="List Unified Search Providers",
        annotations=ToolAnnotations(read_only_hint=True, open_world_hint=True),
    )
    @require_scopes("unified_search.read")
    @instrument_tool
    async def nc_unified_search_list_providers(
        ctx: Context,
    ) -> ListUnifiedSearchProvidersResponse:
        """List the Unified Search providers this Nextcloud offers to you.

        Each installed app adds its own, for example ``files``, ``calendar``,
        ``contacts``, ``mail``, ``talk-message``, ``settings_apps``, or a
        full-text/OCR search app. Use an ``id`` as ``provider`` in
        nc_unified_search.
        """
        client = await get_client(ctx)
        providers = await client.unified_search.list_providers()
        return ListUnifiedSearchProvidersResponse(
            providers=[UnifiedSearchProvider.model_validate(p) for p in providers]
        )

    @mcp.tool(
        title="Unified Search",
        annotations=ToolAnnotations(read_only_hint=True, open_world_hint=True),
    )
    @require_scopes("unified_search.read")
    @instrument_tool
    async def nc_unified_search(
        ctx: Context,
        term: Annotated[str, Field(min_length=1)],
        provider: Annotated[str, Field(pattern=PROVIDER_ID_PATTERN)],
        limit: Annotated[int, Field(ge=1, le=100)] = 20,
        cursor: int | str | None = None,
    ) -> UnifiedSearchResponse:
        """Search Nextcloud with one Unified Search provider, as the search bar does.

        Searches what the chosen app indexes: ``files`` matches file names,
        ``calendar`` events, ``mail`` messages, and a full-text search app
        matches file content, including text from OCR. Get the provider ids
        from nc_unified_search_list_providers.

        Hits from the files provider carry ``attributes.path`` and
        ``attributes.fileId``. Use the path with the nc_webdav_* tools. Other
        providers describe hits with ``title``, ``subline`` and
        ``resource_url`` (a link to the Nextcloud web UI).

        Args:
            term: What to search for. Nextcloud rejects terms shorter than its
                configured minimum length
            provider: Provider id, from nc_unified_search_list_providers
            limit: Hits per page, at most 100. Nextcloud may cap it lower
            cursor: ``cursor`` from the previous page, to read on
        """
        client = await get_client(ctx)
        try:
            data = await client.unified_search.search(
                provider=provider, term=term, limit=limit, cursor=cursor
            )
        except HTTPStatusError as e:
            raise await _search_error(client, provider, e) from e

        entries = [e for e in data.get("entries") or [] if isinstance(e, dict)]
        visible = entries
        if any(entry_path(e) for e in entries):
            policy = await file_access_policy(
                client.webdav, await get_excluded_file_paths(client.webdav)
            )
            visible = [
                e
                for e in entries
                if (path := entry_path(e)) is None or policy.permits(path)
            ]
        return UnifiedSearchResponse(
            provider=provider,
            provider_name=data.get("name") or "",
            results=[UnifiedSearchEntry.model_validate(e) for e in visible],
            is_paginated=bool(data.get("isPaginated")),
            cursor=data.get("cursor"),
            excluded_count=len(entries) - len(visible),
        )
