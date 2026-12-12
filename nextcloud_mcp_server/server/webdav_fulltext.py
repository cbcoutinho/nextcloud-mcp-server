"""MCP tool: full-text *content* search through Nextcloud's fulltextsearch app.

Complements ``nc_webdav_search_files`` (names/metadata via WebDAV SEARCH) and
``nc_semantic_search`` (the server's own vector index). The search platform
behind ``fulltextsearch`` (Elasticsearch, SQL, ...) is never contacted directly:
the request goes to Nextcloud as the calling user, so its sharing/ACL rules
decide what is visible.

Gated on the ``fulltextsearch`` OCS capability, which the app publishes while it
is enabled for the user. Where capabilities cannot be read the gate fails open
and a disabled app answers 404, which the client turns into an empty result.
"""

import logging
import posixpath
from typing import TYPE_CHECKING, Annotated, Any

from httpx2 import HTTPStatusError, RequestError
from mcp.server.mcpserver import Context, MCPServer
from mcp.server.mcpserver.exceptions import ToolError
from mcp.types import ToolAnnotations
from nextcloud_client.fulltext import server_error_detail
from pydantic import Field

from nextcloud_mcp_server.auth import require_scopes
from nextcloud_mcp_server.capabilities import require_capability
from nextcloud_mcp_server.context import get_client
from nextcloud_mcp_server.models.webdav import FullTextHit, FullTextSearchResponse
from nextcloud_mcp_server.observability.metrics import instrument_tool
from nextcloud_mcp_server.server.tag_exclusion import (
    FileAccessPolicy,
    get_file_access_policy,
)

if TYPE_CHECKING:  # pragma: no cover - import cycle guard, as in server/webdav.py
    from nextcloud_client import NextcloudClient

logger = logging.getLogger(__name__)

#: Shortest query accepted, after trimming. Matches Nextcloud's default
#: ``unified_search.min_search_length``. /v1/remote enforces no minimum itself.
MIN_QUERY_LENGTH = 2


def _under(path: str, prefix: str) -> bool:
    """True if ``path`` is ``prefix`` or inside it (both user-relative)."""
    prefix = prefix.strip("/")
    path = path.strip("/")
    return not prefix or path == prefix or path.startswith(prefix + "/")


def _paths_by_id(rows: list[dict[str, Any]]) -> dict[int, list[str]]:
    """Every path each file id is reachable at (a file shared twice has two)."""
    paths: dict[int, list[str]] = {}
    for row in rows:
        file_id, path = row.get("file_id"), row.get("path")
        if file_id is not None and path:
            paths.setdefault(file_id, []).append(path)
    return paths


def _pick_path(paths: list[str], policy: FileAccessPolicy, prefix: str) -> str | None:
    """The path to report for a hit, or None to drop it.

    Dropped when the policy refuses the file at its paths (``permits_any``: one
    excluded mount is enough, since the excerpt is the same file's content), or
    when no permitted path lies under ``prefix``. With ``ALLOWED_TAGS`` set,
    only a path inside the allowlist is ever reported.
    """
    if not paths or not policy.permits_any(paths):
        return None
    candidates = [p for p in sorted(paths) if _under(p, prefix)]
    if policy.allowlist_active:
        candidates = [p for p in candidates if policy.permits(p)]
    return candidates[0] if candidates else None


async def _search(
    client: "NextcloudClient", query: str, page: int, limit: int
) -> dict[str, Any]:
    """Run the search, turning HTTP and transport errors into ``ToolError``."""
    try:
        return await client.fulltext.search_files(query, page=page, size=limit)
    except HTTPStatusError as e:
        status = e.response.status_code
        if status in (401, 403):
            raise ToolError(
                f"Authentication failed for full-text search (HTTP {status})"
            ) from e
        detail = server_error_detail(e.response)
        logger.warning("Full-text search failed (HTTP %s): %s", status, detail)
        raise ToolError(
            f"Full-text search failed (HTTP {status})"
            + (f": {detail}" if detail else "")
        ) from e
    except RequestError as e:
        logger.warning("Full-text search request failed: %s", e)
        raise ToolError(f"Full-text search request failed: {e}") from e


async def _resolve_paths(
    client: "NextcloudClient", hits: list[dict[str, Any]]
) -> dict[int, list[str]]:
    """Every path in the caller's tree for each hit's file id.

    Fails closed: without paths, neither the tag policy nor the path filter
    can be applied, so returning the hits would be unsafe.
    """
    try:
        rows = await client.webdav.find_files_by_ids([h["file_id"] for h in hits])
    except (HTTPStatusError, RequestError, RuntimeError) as e:
        logger.warning("Could not resolve full-text hits to paths: %s", e)
        raise ToolError("Could not resolve full-text results to paths") from e
    return _paths_by_id(rows)


def _to_results(
    hits: list[dict[str, Any]],
    paths: dict[int, list[str]],
    policy: FileAccessPolicy,
    prefix: str,
) -> list[FullTextHit]:
    results: list[FullTextHit] = []
    for hit in hits:
        # No paths: deleted, unshared, or otherwise outside the user's tree.
        file_path = _pick_path(paths.get(hit["file_id"], []), policy, prefix)
        if file_path is None:
            continue
        results.append(
            FullTextHit(
                path=file_path,
                file_id=hit["file_id"],
                name=posixpath.basename(file_path.rstrip("/")) or hit["title"],
                score=hit["score"],
                excerpt=hit["excerpt"],
            )
        )
    return results


def configure_webdav_fulltext_tools(mcp: MCPServer) -> None:
    @mcp.tool(
        title="Search File Contents",
        annotations=ToolAnnotations(
            read_only_hint=True,
            open_world_hint=True,
        ),
    )
    @require_scopes("files.read")
    @require_capability("fulltextsearch")
    @instrument_tool
    async def nc_webdav_fulltext_search(
        ctx: Context,
        query: Annotated[str, Field(min_length=MIN_QUERY_LENGTH)],
        path: str = "",
        limit: Annotated[int, Field(ge=1, le=100)] = 20,
        page: Annotated[int, Field(ge=1)] = 1,
    ) -> FullTextSearchResponse:
        """Find files by their *contents* using Nextcloud full-text search.

        Use ``nc_webdav_search_files`` for name/metadata searches. Only files
        the calling user can open are returned, and ``EXCLUDED_TAGS`` and
        ``ALLOWED_TAGS`` are honoured. Besides the search itself, each call makes
        one WebDAV SEARCH to turn file ids into paths (plus the tag lookups,
        when either list is set).

        Args:
            query: Words to look for inside files (at least 2 characters)
            path: Optional folder prefix. Only results inside it are returned.
                Applied after the search, so a page may hold fewer than ``limit``
                items even when ``has_more`` is true.
            limit: Results per page (1-100, default 20)
            page: Page number, starting at 1

        Returns:
            FullTextSearchResponse with path, file_id, name, score and excerpt
            per file, plus ``page`` and ``has_more``.
        """
        query = query.strip()
        if len(query) < MIN_QUERY_LENGTH:
            raise ToolError(
                f"query must be at least {MIN_QUERY_LENGTH} non-blank characters"
            )

        client = await get_client(ctx)

        # Same guard as nc_webdav_search_files puts on its scope.
        policy = await get_file_access_policy(client.webdav)
        if path:
            policy.check(path, navigable=True)

        found = await _search(client, query, page, limit)
        hits = found["hits"]
        if not hits:
            return FullTextSearchResponse(
                results=[],
                page=page,
                has_more=found["has_more"],
                message=found.get("message") or "No matching files.",
            )

        paths = await _resolve_paths(client, hits)
        results = _to_results(hits, paths, policy, path)

        return FullTextSearchResponse(
            results=results,
            page=page,
            has_more=found["has_more"],
            message=None if results else "No accessible files matched.",
        )
