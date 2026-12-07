"""MCP tool definitions for Nextcloud Collectives app."""

import logging
from typing import TYPE_CHECKING, Annotated, NoReturn

from httpx2 import HTTPStatusError
from mcp.server.mcpserver import Context, MCPServer
from mcp.server.mcpserver.exceptions import ToolError
from mcp.shared.exceptions import MCPError
from mcp.types import ToolAnnotations
from nextcloud_client.collectives import OCSError
from nextcloud_client.webdav import normalize_etag
from pydantic import Field, ValidationError

from nextcloud_mcp_server.auth import require_scopes
from nextcloud_mcp_server.config import get_settings
from nextcloud_mcp_server.context import get_client
from nextcloud_mcp_server.links import with_links
from nextcloud_mcp_server.models.collectives import (
    Collective,
    CollectiveOperationResponse,
    CollectiveTag,
    CreateCollectiveResponse,
    CreatePageResponse,
    CreateTagResponse,
    GetPageResponse,
    ListCollectivesResponse,
    ListPagesResponse,
    ListTagsResponse,
    ListTrashedCollectivesResponse,
    ListTrashedPagesResponse,
    PageInfo,
    PageOperationResponse,
    SearchPagesResponse,
    UpdatePageContentResponse,
)
from nextcloud_mcp_server.models.webdav import FileEdit
from nextcloud_mcp_server.observability.metrics import instrument_tool
from nextcloud_mcp_server.server.tag_exclusion import (
    file_access_policy,
    get_excluded_file_paths,
)
from nextcloud_mcp_server.utils.text_edit import EditError, TextEdit, apply_edits

if TYPE_CHECKING:
    from nextcloud_client import NextcloudClient

logger = logging.getLogger(__name__)


def _raise_collectives_error(e: OCSError | HTTPStatusError) -> NoReturn:
    """Raise the client-facing form of a collectives failure.

    An OCS envelope carries a real server message, so it becomes an
    ``MCPError``. A transport-level ``HTTPStatusError`` is re-raised untouched:
    ``NextcloudMCPServer`` renders it into an LLM-friendly message at the tool
    boundary (GH #1208), and wrapping it in ``str(e)`` here would shadow that
    with httpx2's internal-URL text.
    """
    if isinstance(e, OCSError):
        raise MCPError(code=-32603, message=e.message) from e
    raise e


def _page_path(page: PageInfo) -> str | None:
    """WebDAV path of a page's markdown file: collectivePath/filePath/fileName.

    ``filePath`` is empty for a root-level page. ``None`` when the page record
    carries no ``collectivePath`` (the file cannot be located).
    """
    if not (page.collectivePath and page.fileName):
        return None
    parts = [page.collectivePath, page.filePath, page.fileName]
    return "/".join(p.strip("/") for p in parts if p)


async def _check_page_access(client: "NextcloudClient", path: str) -> None:
    """Apply the WebDAV tools' ``EXCLUDED_TAGS``/``ALLOWED_TAGS`` policy.

    Writing a page file here must not reach a file the WebDAV write tools
    would refuse. Call it before reading the file, so an edit error cannot
    reveal anything about an excluded file's content.
    """
    policy = await file_access_policy(
        client.webdav, await get_excluded_file_paths(client.webdav)
    )
    policy.check(path)


def _encode_page(content: str) -> bytes:
    """UTF-8 bytes of ``content``, refused above ``WEBDAV_WRITE_MAX_MB``."""
    data = content.encode("utf-8")
    max_mb = get_settings().webdav_write_max_mb
    if max_mb and len(data) > max_mb * 1024 * 1024:
        raise ToolError(
            f"The page content would exceed WEBDAV_WRITE_MAX_MB ({max_mb} MB). "
            "Nothing was saved."
        )
    return data


async def _write_page(
    client: "NextcloudClient", path: str, content: str, if_match: str
) -> tuple[str | None, int]:
    """PUT ``content`` to a page file guarded by ``if_match``; return (etag, size).

    The caller has already run :func:`_check_page_access` on ``path``.
    """
    data = _encode_page(content)
    write = await client.webdav.write_file(
        path, data, "text/markdown", if_match=if_match
    )
    status_code = write.get("status_code")
    if status_code == 412:
        if if_match == "*":
            # A force-overwrite fails only when the file is gone.
            raise ToolError(
                f"The page file {path!r} no longer exists. Nothing was saved."
            )
        raise ToolError(
            "The page was changed by someone else since it was read, so nothing "
            "was saved. Read it again with collectives_get_page and retry with "
            "its etag."
        )
    if status_code == 423:
        raise ToolError(f"{write['message']} (page file {path!r})")
    return write.get("etag"), len(data)


def configure_collectives_tools(mcp: MCPServer):
    """Configure Nextcloud Collectives tools for the MCP server."""

    # --- Read Tools ---

    @mcp.tool(
        title="List Collectives",
        annotations=ToolAnnotations(read_only_hint=True, open_world_hint=True),
    )
    @require_scopes("collectives.read")
    @with_links
    @instrument_tool
    async def collectives_get_collectives(
        ctx: Context,
    ) -> ListCollectivesResponse:
        """List all Nextcloud Collectives the user has access to"""
        client = await get_client(ctx)
        try:
            raw_collectives = await client.collectives.get_collectives()
        except (OCSError, HTTPStatusError) as e:
            _raise_collectives_error(e)
        collectives = [Collective(**c) for c in raw_collectives]
        return ListCollectivesResponse(collectives=collectives, total=len(collectives))

    @mcp.tool(
        title="List Collective Pages",
        annotations=ToolAnnotations(read_only_hint=True, open_world_hint=True),
    )
    @require_scopes("collectives.read")
    @with_links
    @instrument_tool
    async def collectives_get_pages(
        ctx: Context, collective_id: int
    ) -> ListPagesResponse:
        """List all pages in a Nextcloud Collective

        Args:
            collective_id: ID of the collective
        """
        client = await get_client(ctx)
        try:
            raw_pages = await client.collectives.get_pages(collective_id)
        except (OCSError, HTTPStatusError) as e:
            _raise_collectives_error(e)
        pages = [PageInfo(**p) for p in raw_pages]
        return ListPagesResponse(
            pages=pages, total=len(pages), collective_id=collective_id
        )

    @mcp.tool(
        title="Get Collective Page",
        annotations=ToolAnnotations(read_only_hint=True, open_world_hint=True),
    )
    @require_scopes("collectives.read")
    @with_links
    @instrument_tool
    async def collectives_get_page(
        ctx: Context, collective_id: int, page_id: int
    ) -> GetPageResponse:
        """Get a page's metadata and markdown content from a Nextcloud Collective.

        To change the content, use collectives_update_page_content and pass
        it the ``etag`` returned here.

        Args:
            collective_id: ID of the collective
            page_id: ID of the page
        """
        client = await get_client(ctx)
        try:
            raw_page = await client.collectives.get_page(collective_id, page_id)
        except (OCSError, HTTPStatusError) as e:
            _raise_collectives_error(e)
        page = PageInfo(**raw_page)

        content = None
        etag = None
        webdav_path = _page_path(page)
        if webdav_path:
            try:
                file_bytes, _, etag = await client.webdav.read_file(webdav_path)
                content = file_bytes.decode("utf-8")
            except (HTTPStatusError, OSError, UnicodeDecodeError) as e:
                logger.warning(
                    "Failed to read page content via WebDAV: %s: %s",
                    webdav_path,
                    e,
                )

        return GetPageResponse(
            page=page, content=content, etag=etag, collective_id=collective_id
        )

    @mcp.tool(
        title="Search Collective Pages",
        annotations=ToolAnnotations(read_only_hint=True, open_world_hint=True),
    )
    @require_scopes("collectives.read")
    @with_links
    @instrument_tool
    async def collectives_search_pages(
        ctx: Context, collective_id: int, query: str
    ) -> SearchPagesResponse:
        """Full-text search within a Nextcloud Collective

        Args:
            collective_id: ID of the collective
            query: Search query string
        """
        client = await get_client(ctx)
        try:
            raw_pages = await client.collectives.search_pages(collective_id, query)
        except (OCSError, HTTPStatusError) as e:
            _raise_collectives_error(e)
        pages = [PageInfo(**p) for p in raw_pages]
        return SearchPagesResponse(
            results=pages,
            total=len(pages),
            query=query,
            collective_id=collective_id,
        )

    @mcp.tool(
        title="List Collective Tags",
        annotations=ToolAnnotations(read_only_hint=True, open_world_hint=True),
    )
    @require_scopes("collectives.read")
    @instrument_tool
    async def collectives_get_tags(
        ctx: Context, collective_id: int
    ) -> ListTagsResponse:
        """List all tags in a Nextcloud Collective, with their names and colours.

        Use this to resolve the tag IDs in a page's ``tags`` field. Collectives
        tags (Collectives 3.1.0+) belong to the Collectives app and are separate
        from Nextcloud system (file) tags: they do not hide a page from
        EXCLUDED_TAGS / ALLOWED_TAGS and do not trigger indexing
        (vector_sync_tag / keyword-index).

        Args:
            collective_id: ID of the collective
        """
        client = await get_client(ctx)
        try:
            raw_tags = await client.collectives.get_tags(collective_id)
        except (OCSError, HTTPStatusError) as e:
            _raise_collectives_error(e)
        tags: list[CollectiveTag] = []
        for raw_tag in raw_tags:
            try:
                tags.append(CollectiveTag(**raw_tag))
            except ValidationError as e:
                # One malformed tag must not hide the rest of the list.
                logger.warning(
                    "Skipping invalid tag %r in collective %s: %s",
                    raw_tag.get("id") if isinstance(raw_tag, dict) else raw_tag,
                    collective_id,
                    e,
                )
        return ListTagsResponse(tags=tags, total=len(tags), collective_id=collective_id)

    @mcp.tool(
        title="List Trashed Collective Pages",
        annotations=ToolAnnotations(read_only_hint=True, open_world_hint=True),
    )
    @require_scopes("collectives.read")
    # No @with_links: a trashed item does not open (test_links_tool_coverage EXEMPT).
    @instrument_tool
    async def collectives_get_trashed_pages(
        ctx: Context, collective_id: int
    ) -> ListTrashedPagesResponse:
        """List trashed pages in a Nextcloud Collective

        Args:
            collective_id: ID of the collective
        """
        client = await get_client(ctx)
        try:
            raw_pages = await client.collectives.get_trashed_pages(collective_id)
        except (OCSError, HTTPStatusError) as e:
            _raise_collectives_error(e)
        pages = [PageInfo(**p) for p in raw_pages]
        return ListTrashedPagesResponse(
            pages=pages, total=len(pages), collective_id=collective_id
        )

    @mcp.tool(
        title="List Trashed Collectives",
        annotations=ToolAnnotations(read_only_hint=True, open_world_hint=True),
    )
    @require_scopes("collectives.read")
    # No @with_links: a trashed item does not open (test_links_tool_coverage EXEMPT).
    @instrument_tool
    async def collectives_get_trashed_collectives(
        ctx: Context,
    ) -> ListTrashedCollectivesResponse:
        """List all trashed Nextcloud Collectives.

        Returns collectives that have been soft-deleted and can be restored
        or permanently deleted.
        """
        client = await get_client(ctx)
        try:
            raw = await client.collectives.get_trashed_collectives()
        except (OCSError, HTTPStatusError) as e:
            _raise_collectives_error(e)
        collectives = [Collective(**c) for c in raw]
        return ListTrashedCollectivesResponse(
            collectives=collectives, total=len(collectives)
        )

    # --- Write Tools ---

    @mcp.tool(
        title="Create Collective",
        annotations=ToolAnnotations(idempotent_hint=False, open_world_hint=True),
    )
    @require_scopes("collectives.write")
    @with_links
    @instrument_tool
    async def collectives_create_collective(
        ctx: Context, name: str, emoji: str | None = None
    ) -> CreateCollectiveResponse:
        """Create a new Nextcloud Collective

        Args:
            name: Name of the collective
            emoji: Optional emoji for the collective
        """
        client = await get_client(ctx)
        try:
            raw = await client.collectives.create_collective(name, emoji)
        except (OCSError, HTTPStatusError) as e:
            _raise_collectives_error(e)
        collective = Collective(**raw)
        return CreateCollectiveResponse(
            id=collective.id, name=collective.name, emoji=collective.emoji
        )

    @mcp.tool(
        title="Set Collective Emoji",
        annotations=ToolAnnotations(idempotent_hint=True, open_world_hint=True),
    )
    @require_scopes("collectives.write")
    @instrument_tool
    async def collectives_set_collective_emoji(
        ctx: Context, collective_id: int, emoji: str | None = None
    ) -> CollectiveOperationResponse:
        """Set or clear the emoji on a Nextcloud Collective.

        Setting the same emoji twice produces the same result (idempotent).
        Pass emoji=None to clear the emoji.

        Args:
            collective_id: ID of the collective
            emoji: Emoji to set, or None to clear
        """
        client = await get_client(ctx)
        try:
            raw = await client.collectives.update_collective(collective_id, emoji)
        except ValueError as e:
            raise MCPError(code=-32603, message=str(e)) from e
        except (OCSError, HTTPStatusError) as e:
            _raise_collectives_error(e)
        collective = Collective(**raw)
        return CollectiveOperationResponse(
            collective_id=collective.id,
            status_code=200,
            message=f"Collective emoji set to: {collective.emoji}",
        )

    @mcp.tool(
        title="Trash Collective",
        annotations=ToolAnnotations(idempotent_hint=False, open_world_hint=True),
    )
    @require_scopes("collectives.write")
    @instrument_tool
    async def collectives_trash_collective(
        ctx: Context, collective_id: int
    ) -> CollectiveOperationResponse:
        """Move a Nextcloud Collective to trash (soft delete).

        The collective can be restored or permanently deleted afterwards.

        Args:
            collective_id: ID of the collective to trash
        """
        client = await get_client(ctx)
        try:
            await client.collectives.trash_collective(collective_id)
        except (OCSError, HTTPStatusError) as e:
            _raise_collectives_error(e)
        return CollectiveOperationResponse(
            collective_id=collective_id,
            status_code=200,
            message="Collective moved to trash",
        )

    @mcp.tool(
        title="Delete Collective",
        annotations=ToolAnnotations(
            destructive_hint=True, idempotent_hint=False, open_world_hint=True
        ),
    )
    @require_scopes("collectives.write")
    @instrument_tool
    async def collectives_delete_collective(
        ctx: Context, collective_id: int
    ) -> CollectiveOperationResponse:
        """Permanently delete a Nextcloud Collective.

        WARNING: This is irreversible. The collective must be in the trash
        first (use collectives_trash_collective). All pages and content
        will be permanently destroyed.

        Args:
            collective_id: ID of the trashed collective to permanently delete
        """
        client = await get_client(ctx)
        try:
            await client.collectives.delete_collective(collective_id)
        except (OCSError, HTTPStatusError) as e:
            _raise_collectives_error(e)
        return CollectiveOperationResponse(
            collective_id=collective_id,
            status_code=200,
            message="Collective permanently deleted",
        )

    @mcp.tool(
        title="Restore Collective",
        annotations=ToolAnnotations(idempotent_hint=True, open_world_hint=True),
    )
    @require_scopes("collectives.write")
    @instrument_tool
    async def collectives_restore_collective(
        ctx: Context, collective_id: int
    ) -> CollectiveOperationResponse:
        """Restore a Nextcloud Collective from trash.

        Args:
            collective_id: ID of the trashed collective to restore
        """
        client = await get_client(ctx)
        try:
            raw = await client.collectives.restore_collective(collective_id)
        except (OCSError, HTTPStatusError) as e:
            _raise_collectives_error(e)
        collective = Collective(**raw)
        return CollectiveOperationResponse(
            collective_id=collective.id,
            status_code=200,
            message=f"Collective '{collective.name}' restored from trash",
        )

    @mcp.tool(
        title="Create Collective Page",
        annotations=ToolAnnotations(idempotent_hint=False, open_world_hint=True),
    )
    @require_scopes("collectives.write")
    @with_links
    @instrument_tool
    async def collectives_create_page(
        ctx: Context,
        collective_id: int,
        parent_id: int,
        title: str,
        content: str | None = None,
    ) -> CreatePageResponse:
        """Create a new page in a Nextcloud Collective, optionally with content.

        Without ``content`` (or with an empty string) the page is an empty
        markdown file. To change it later, use collectives_update_page_content.

        Args:
            collective_id: ID of the collective
            parent_id: ID of the parent page (use 0 for top-level pages)
            title: Title of the new page
            content: Markdown body of the page. The title is the page name and
                need not be repeated as a heading.
        """
        if content:
            _encode_page(content)  # refuse oversize content before creating anything
        client = await get_client(ctx)
        try:
            raw = await client.collectives.create_page(collective_id, parent_id, title)
        except (OCSError, HTTPStatusError) as e:
            _raise_collectives_error(e)
        page = PageInfo(**raw)
        etag = None
        if content:
            # The page exists from here on: every failure must name it, or a
            # retry creates a duplicate.
            not_written = f"Page {page.id} was created, but its content was not written"
            path = _page_path(page)
            if path is None:
                raise ToolError(
                    f"{not_written}: Nextcloud did not report where its file "
                    "is. Call collectives_update_page_content to add it."
                )
            try:
                await _check_page_access(client, path)
                # The new file exists (empty), so overwrite it unconditionally.
                etag, _ = await _write_page(client, path, content, if_match="*")
            except (ToolError, HTTPStatusError) as e:
                raise ToolError(
                    f"{not_written}: {str(e).rstrip('.')}. Call "
                    "collectives_update_page_content "
                    "to add it."
                ) from e
        return CreatePageResponse(
            id=page.id,
            title=page.title,
            collective_id=collective_id,
            parent_id=page.parentId,
            etag=etag,
        )

    @mcp.tool(
        title="Update Collective Page Content",
        annotations=ToolAnnotations(
            # ADR-017 update: each write changes the etag, and a repeated edit
            # no longer finds its old_string.
            idempotent_hint=False,
            open_world_hint=True,
        ),
    )
    @require_scopes("collectives.write")
    @with_links
    @instrument_tool
    async def collectives_update_page_content(
        ctx: Context,
        collective_id: int,
        page_id: int,
        content: str | None = None,
        edits: Annotated[
            list[FileEdit] | None, Field(min_length=1, max_length=100)
        ] = None,
        etag: str | None = None,
    ) -> UpdatePageContentResponse:
        """Write the markdown content of a Collectives page.

        Give exactly one of:

        - ``edits``: change part of the page by exact text replacement. Each
          edit replaces ``old_string`` (which must match exactly and occur
          once, unless ``replace_all``) with ``new_string``. Edits apply in
          order and are saved together. If any cannot be applied, nothing is
          saved. Prefer this for changing an existing page.
        - ``content``: replace the whole page.

        Pass ``etag`` from collectives_get_page so the write fails, rather
        than overwriting, if the page changed since you read it. Without it,
        ``content`` overwrites the page whatever it holds now. Edits are
        always guarded against a change made while they are applied.

        Args:
            collective_id: ID of the collective
            page_id: ID of the page
            content: New full markdown content
            edits: Replacements, each with ``old_string``, ``new_string`` and
                optionally ``replace_all``
            etag: Etag from collectives_get_page
        """
        if (content is None) == (edits is None):
            raise ToolError("Give exactly one of content or edits.")
        if etag is not None and not etag.strip():
            # A blank etag must not quietly become the unguarded force-overwrite.
            raise ToolError("etag is empty. Pass the etag from collectives_get_page.")
        client = await get_client(ctx)
        try:
            raw = await client.collectives.get_page(collective_id, page_id)
        except (OCSError, HTTPStatusError) as e:
            _raise_collectives_error(e)
        path = _page_path(PageInfo(**raw))
        if path is None:
            raise ToolError(
                f"Nextcloud did not report where page {page_id}'s file is, so "
                "its content cannot be written."
            )
        await _check_page_access(client, path)

        replacements = None
        if edits is None:
            # shortcut: no etag means force-overwrite, the caller opts into the guard.
            if_match = etag or "*"
            assert content is not None  # exactly one of content/edits, checked above
            new_text = content
        else:
            try:
                file_bytes, _, current = await client.webdav.read_file(path)
            except HTTPStatusError as e:
                raise ToolError(
                    f"Could not read page {page_id}'s file to edit it: HTTP "
                    f"{e.response.status_code}. Nothing was changed."
                ) from e
            if current is None:
                raise ToolError(
                    "Nextcloud returned no etag for the page file, so the edit "
                    "cannot be protected against concurrent changes. Read the "
                    "page and replace it with content instead."
                )
            if etag is not None and normalize_etag(etag) != current:
                raise ToolError(
                    "The page has changed since you read it. Read it again and "
                    "base the edit on the current content."
                )
            try:
                result = apply_edits(
                    file_bytes.decode("utf-8"),
                    [
                        TextEdit(e.old_string, e.new_string, e.replace_all)
                        for e in edits
                    ],
                )
            except UnicodeDecodeError as e:
                raise ToolError(
                    "The page file is not UTF-8 text, so it cannot be edited by "
                    "text replacement. Replace it with content instead."
                ) from e
            except EditError as e:
                raise ToolError(f"{e} Nothing was changed.") from e
            if_match, new_text, replacements = current, result.text, result.replacements

        new_etag, size = await _write_page(client, path, new_text, if_match)
        return UpdatePageContentResponse(
            id=page_id,
            collective_id=collective_id,
            etag=new_etag,
            replacements=replacements,
            size=size,
        )

    @mcp.tool(
        title="Move Collective Page",
        annotations=ToolAnnotations(idempotent_hint=False, open_world_hint=True),
    )
    @require_scopes("collectives.write")
    @instrument_tool
    async def collectives_move_page(
        ctx: Context,
        collective_id: int,
        page_id: int,
        parent_id: int | None = None,
        title: str | None = None,
        index: int = 0,
        copy: bool = False,
    ) -> PageOperationResponse:
        """Move or copy a page within a Nextcloud Collective

        Args:
            collective_id: ID of the collective
            page_id: ID of the page to move/copy
            parent_id: Target parent page ID
            title: New title (optional)
            index: Position in subpage order (default 0)
            copy: If true, copy instead of move
        """
        client = await get_client(ctx)
        try:
            raw = await client.collectives.move_page(
                collective_id, page_id, parent_id, title, index, copy
            )
        except (OCSError, HTTPStatusError) as e:
            _raise_collectives_error(e)
        page = PageInfo(**raw)
        action = "copied" if copy else "moved"
        return PageOperationResponse(
            page_id=page.id,
            collective_id=collective_id,
            status_code=200,
            message=f"Page {action} (title: {page.title}, parent: {page.parentId})",
        )

    @mcp.tool(
        title="Trash Collective Page",
        annotations=ToolAnnotations(idempotent_hint=False, open_world_hint=True),
    )
    @require_scopes("collectives.write")
    @instrument_tool
    async def collectives_trash_page(
        ctx: Context, collective_id: int, page_id: int
    ) -> PageOperationResponse:
        """Move a page to trash in a Nextcloud Collective (soft delete).

        Trashed pages can be restored with collectives_restore_page. The
        Collectives API does not support permanent page deletion. Trashed
        pages are cleaned up by Nextcloud's retention policy.

        Args:
            collective_id: ID of the collective
            page_id: ID of the page to trash
        """
        client = await get_client(ctx)
        try:
            await client.collectives.trash_page(collective_id, page_id)
        except (OCSError, HTTPStatusError) as e:
            _raise_collectives_error(e)
        return PageOperationResponse(
            page_id=page_id,
            collective_id=collective_id,
            status_code=200,
            message="Page moved to trash",
        )

    @mcp.tool(
        title="Restore Collective Page",
        annotations=ToolAnnotations(idempotent_hint=True, open_world_hint=True),
    )
    @require_scopes("collectives.write")
    @instrument_tool
    async def collectives_restore_page(
        ctx: Context, collective_id: int, page_id: int
    ) -> PageOperationResponse:
        """Restore a page from trash in a Nextcloud Collective

        Args:
            collective_id: ID of the collective
            page_id: ID of the page to restore
        """
        client = await get_client(ctx)
        try:
            raw = await client.collectives.restore_page(collective_id, page_id)
        except (OCSError, HTTPStatusError) as e:
            _raise_collectives_error(e)
        page = PageInfo(**raw)
        return PageOperationResponse(
            page_id=page.id,
            collective_id=collective_id,
            status_code=200,
            message=f"Page restored from trash (title: {page.title})",
        )

    @mcp.tool(
        title="Set Collective Page Emoji",
        annotations=ToolAnnotations(idempotent_hint=True, open_world_hint=True),
    )
    @require_scopes("collectives.write")
    @instrument_tool
    async def collectives_set_page_emoji(
        ctx: Context,
        collective_id: int,
        page_id: int,
        emoji: str | None = None,
    ) -> PageOperationResponse:
        """Set or clear the emoji on a Nextcloud Collective page

        Args:
            collective_id: ID of the collective
            page_id: ID of the page
            emoji: Emoji to set, or null to clear
        """
        client = await get_client(ctx)
        try:
            raw = await client.collectives.set_page_emoji(collective_id, page_id, emoji)
        except (OCSError, HTTPStatusError) as e:
            _raise_collectives_error(e)
        page = PageInfo(**raw)
        return PageOperationResponse(
            page_id=page.id,
            collective_id=collective_id,
            status_code=200,
            message=f"Page emoji updated (emoji: {page.emoji})",
        )

    @mcp.tool(
        title="Create Collective Tag",
        annotations=ToolAnnotations(idempotent_hint=False, open_world_hint=True),
    )
    @require_scopes("collectives.write")
    @instrument_tool
    async def collectives_create_tag(
        ctx: Context, collective_id: int, name: str, color: str
    ) -> CreateTagResponse:
        """Create a new tag in a Nextcloud Collective

        Collectives tags belong to the Collectives app and are separate from
        Nextcloud system (file) tags: they do not hide a page from
        EXCLUDED_TAGS / ALLOWED_TAGS and do not trigger indexing
        (vector_sync_tag / keyword-index).

        Args:
            collective_id: ID of the collective
            name: Tag name
            color: 6-digit hex colour without '#' (e.g. "FF0000"), or "" for
                no colour
        """
        client = await get_client(ctx)
        try:
            raw = await client.collectives.create_tag(collective_id, name, color)
        except (OCSError, HTTPStatusError) as e:
            _raise_collectives_error(e)
        tag = CollectiveTag(**raw)
        return CreateTagResponse(id=tag.id, name=tag.name, color=tag.color)

    @mcp.tool(
        title="Assign Tag to Collective Page",
        annotations=ToolAnnotations(idempotent_hint=True, open_world_hint=True),
    )
    @require_scopes("collectives.write")
    @instrument_tool
    async def collectives_assign_tag(
        ctx: Context, collective_id: int, page_id: int, tag_id: int
    ) -> PageOperationResponse:
        """Assign a tag to a page in a Nextcloud Collective

        The tag's ID then appears in the page's ``tags`` field. Collectives
        tags are separate from Nextcloud system (file) tags: assigning one does
        not hide the page from EXCLUDED_TAGS / ALLOWED_TAGS and does not
        trigger indexing (vector_sync_tag / keyword-index).

        Args:
            collective_id: ID of the collective
            page_id: ID of the page
            tag_id: ID of the tag to assign
        """
        client = await get_client(ctx)
        try:
            await client.collectives.assign_tag(collective_id, page_id, tag_id)
        except (OCSError, HTTPStatusError) as e:
            _raise_collectives_error(e)
        return PageOperationResponse(
            page_id=page_id,
            collective_id=collective_id,
            status_code=200,
            message=f"Tag {tag_id} assigned to page",
        )

    @mcp.tool(
        title="Remove Tag from Collective Page",
        annotations=ToolAnnotations(idempotent_hint=True, open_world_hint=True),
    )
    @require_scopes("collectives.write")
    @instrument_tool
    async def collectives_remove_tag(
        ctx: Context, collective_id: int, page_id: int, tag_id: int
    ) -> PageOperationResponse:
        """Remove a tag from a page in a Nextcloud Collective.

        This is a reversible operation — the tag still exists and can be
        reassigned with collectives_assign_tag.

        Args:
            collective_id: ID of the collective
            page_id: ID of the page
            tag_id: ID of the tag to remove
        """
        client = await get_client(ctx)
        try:
            await client.collectives.remove_tag(collective_id, page_id, tag_id)
        except (OCSError, HTTPStatusError) as e:
            _raise_collectives_error(e)
        return PageOperationResponse(
            page_id=page_id,
            collective_id=collective_id,
            status_code=200,
            message=f"Tag {tag_id} removed from page",
        )
