"""Tests for MCP tool annotations (ADR-017)."""

import pytest
from mcp import ClientSession

from nextcloud_mcp_server.server import AVAILABLE_APPS

pytestmark = pytest.mark.integration

#: ``nc_<app>_`` for every registered app, longest first so ``nc_notes_`` can
#: never shadow a longer prefix that starts with it.
_APP_PREFIXES = tuple(
    sorted((f"nc_{app}_" for app in AVAILABLE_APPS), key=len, reverse=True)
)


def _operation(tool_name: str) -> str:
    """The verb part of a tool name, with its ``nc_<app>_`` prefix removed.

    These tests classify a tool by looking for "list"/"get"/"delete"/... in its
    name, which silently classifies by the *app* name too. Shopping List is the
    first app whose own name contains one of those words: every
    ``nc_shopping_list_*`` tool contains ``_list_``, so the raw name marked
    ``nc_shopping_list_create_list`` as read-only. Matching on the verb alone
    keeps the heuristic aimed at the operation, and leaves every other app's
    classification unchanged.
    """
    for prefix in _APP_PREFIXES:
        if tool_name.startswith(prefix):
            return tool_name[len(prefix) :]
    return tool_name


async def test_all_tools_have_titles(nc_mcp_client: ClientSession):
    """Verify all tools have human-readable titles (Phase 1 of ADR-017)."""
    tools = await nc_mcp_client.list_tools()

    # Every tool should have a title (not None)
    for tool in tools.tools:
        assert tool.title is not None, f"Tool {tool.name} is missing a title"
        # Title should not be empty
        assert tool.title.strip() != "", f"Tool {tool.name} has an empty title"
        # Title should be human-readable (not snake_case function name)
        assert tool.title != tool.name, (
            f"Tool {tool.name} title is same as function name"
        )


async def test_all_tools_have_annotations(nc_mcp_client: ClientSession):
    """Verify all tools have ToolAnnotations (Phase 2 of ADR-017)."""
    tools = await nc_mcp_client.list_tools()

    for tool in tools.tools:
        # Every tool should have annotations
        assert tool.annotations is not None, f"Tool {tool.name} is missing annotations"


async def test_read_only_tools_have_correct_annotations(nc_mcp_client: ClientSession):
    """Verify read-only tools are marked correctly."""
    tools = await nc_mcp_client.list_tools()

    # Known read-only tools (list, search, get operations)
    read_only_prefixes = ["list", "search", "get"]
    read_only_patterns = ["_get_", "_list_", "_search_"]

    for tool in tools.tools:
        # Check if tool name suggests it's read-only
        operation = _operation(tool.name)
        is_likely_readonly = operation.startswith(tuple(read_only_prefixes)) or any(
            pattern in operation for pattern in read_only_patterns
        )

        if is_likely_readonly:
            assert tool.annotations is not None, f"Tool {tool.name} missing annotations"
            assert tool.annotations.read_only_hint is True, (
                f"Read-only tool {tool.name} should have read_only_hint=True"
            )
            assert tool.annotations.destructive_hint is not True, (
                f"Read-only tool {tool.name} should not have destructive_hint=True"
            )


async def test_destructive_tools_have_correct_annotations(nc_mcp_client: ClientSession):
    """Verify destructive operations are marked correctly."""
    tools = await nc_mcp_client.list_tools()

    # Known destructive operations (permanently delete data).
    # "remove" is excluded — removing associations (labels, tags) is reversible.
    destructive_keywords = ["delete", "revoke"]

    for tool in tools.tools:
        operation = _operation(tool.name).lower()
        # "undo_delete" restores what a delete removed (e.g.
        # deck_undo_delete_board), so it is not destructive. Deck tools carry
        # no ``nc_<app>_`` prefix, so match anywhere in the operation.
        if "undo_delete" in operation:
            continue
        has_destructive_keyword = any(
            keyword in operation for keyword in destructive_keywords
        )

        if has_destructive_keyword:
            assert tool.annotations is not None, f"Tool {tool.name} missing annotations"
            assert tool.annotations.destructive_hint is True, (
                f"Destructive tool {tool.name} should have destructive_hint=True"
            )


async def test_delete_operations_are_idempotent(nc_mcp_client: ClientSession):
    """Verify delete operations are marked as idempotent (ADR-017 decision)."""
    tools = await nc_mcp_client.list_tools()

    # Exceptions: delete operations that require a precondition (e.g. must be
    # trashed first), so calling twice produces an error on the second call.
    #
    # nc_mail_delete_message: trashing is implemented as an IMAP move, so the
    # first call invalidates the message id (the message is re-cached in trash
    # under a new one) and a retry is rejected with 403 rather than being a
    # no-op. Verified end-to-end in tests/integration/test_mail_greenmail.py::
    # test_delete_message_removes_it_from_the_inbox.
    non_idempotent_deletes = {"collectives_delete_collective", "nc_mail_delete_message"}

    for tool in tools.tools:
        if (
            "delete" in _operation(tool.name).lower()
            and tool.name not in non_idempotent_deletes
        ):
            assert tool.annotations is not None, f"Tool {tool.name} missing annotations"
            assert tool.annotations.idempotent_hint is True, (
                f"Delete tool {tool.name} should be idempotent (same end state)"
            )


async def test_create_operations_not_idempotent(nc_mcp_client: ClientSession):
    """Verify create operations are marked as non-idempotent."""
    tools = await nc_mcp_client.list_tools()

    # Exceptions: operations that are actually idempotent
    # - calendar_create_meeting: creates or returns existing meeting
    # - nc_webdav_create_directory: MKCOL returns 405 if exists (same end state)
    # - nc_mail_create_tag: create-or-get. The Mail app has no tag-listing
    #   route, so POST /tags is the only way to look a tag up; it returns the
    #   existing row for a name already in use rather than creating a second.
    idempotent_exceptions = {
        "calendar_create_meeting",
        "nc_webdav_create_directory",
        "nc_mail_create_tag",
    }

    for tool in tools.tools:
        if (
            "create" in _operation(tool.name).lower()
            and tool.name not in idempotent_exceptions
        ):
            assert tool.annotations is not None, f"Tool {tool.name} missing annotations"
            assert tool.annotations.idempotent_hint is not True, (
                f"Create tool {tool.name} should not be idempotent (creates new resources)"
            )


async def test_update_operations_not_idempotent(nc_mcp_client: ClientSession):
    """Verify update operations are marked as non-idempotent (due to etag requirements)."""
    tools = await nc_mcp_client.list_tools()

    # Exceptions: updates on a resource carrying no etag or version, where
    # ADR-017's "HTTP PUT without version control" case applies instead -- the
    # same fields sent twice leave the same end state, because there is no
    # version for the first call to have invalidated. The Shopping List app
    # stores neither on a list or an item, and neither do Lucarne's catalogues
    # and playlists, or Pantry on a checklist item.
    idempotent_exceptions = {
        "nc_pantry_update_item",
        "nc_shopping_list_update_list",
        "nc_shopping_list_update_item",
        "nc_lucarne_update_catalog",
        "nc_lucarne_update_playlist",
    }

    for tool in tools.tools:
        if (
            "update" in _operation(tool.name).lower()
            and tool.name not in idempotent_exceptions
        ):
            assert tool.annotations is not None, f"Tool {tool.name} missing annotations"
            # Most updates use etags which change each time, making them non-idempotent
            # Exception: calendar_update_event might be different
            assert tool.annotations.idempotent_hint is not True, (
                f"Update tool {tool.name} should not be idempotent (etag changes)"
            )


async def test_webdav_write_is_not_idempotent(nc_mcp_client: ClientSession):
    """Verify nc_webdav_write_file is marked as non-idempotent.

    The write is fail-closed (every PUT is conditional): a create (no if_match)
    succeeds once then returns 412 on repeat, and an if_match overwrite is
    invalidated by its own success (the etag changes) -- so writing the same
    content to the same path repeatedly does NOT produce the same result,
    mirroring the etag-guarded nc_notes_update_note.
    """
    tools = await nc_mcp_client.list_tools()

    write_tool = next(
        (tool for tool in tools.tools if tool.name == "nc_webdav_write_file"), None
    )
    assert write_tool is not None, "nc_webdav_write_file tool not found"
    assert write_tool.annotations is not None, "write_file missing annotations"
    assert write_tool.annotations.idempotent_hint is not True, (
        "nc_webdav_write_file should not be idempotent (fail-closed conditional PUT)"
    )


async def test_semantic_search_open_world(nc_mcp_client: ClientSession):
    """Verify semantic search has open_world_hint=True (ADR-017 decision).

    Semantic search queries external Nextcloud service, consistent with other tools.
    """
    tools = await nc_mcp_client.list_tools()

    semantic_tool = next(
        (tool for tool in tools.tools if tool.name == "nc_semantic_search"), None
    )
    if semantic_tool:  # Only if semantic search is enabled
        assert semantic_tool.annotations is not None, (
            "semantic_search missing annotations"
        )
        assert semantic_tool.annotations.open_world_hint is True, (
            "nc_semantic_search should have open_world_hint=True (queries external service)"
        )


async def test_annotation_consistency(nc_mcp_client: ClientSession):
    """Verify annotation consistency across similar tools."""
    tools = await nc_mcp_client.list_tools()

    # Group tools by category
    categories = {
        "notes": [],
        "calendar": [],
        "contacts": [],
        "webdav": [],
        "tables": [],
        "deck": [],
        "cookbook": [],
        "sharing": [],
    }

    for tool in tools.tools:
        for category in categories:
            if tool.name.startswith(f"nc_{category}_"):
                categories[category].append(tool)

    # Within each category, similar operations should have similar annotations
    for category, category_tools in categories.items():
        # All list/search/get operations should be read-only
        read_ops = [
            t
            for t in category_tools
            if any(op in _operation(t.name) for op in ["list", "search", "get"])
        ]
        for tool in read_ops:
            assert tool.annotations.read_only_hint is True, (
                f"{tool.name} is a read operation but not marked read-only"
            )

        # All delete operations should be destructive and idempotent
        delete_ops = [t for t in category_tools if "delete" in _operation(t.name)]
        for tool in delete_ops:
            assert tool.annotations.destructive_hint is True, (
                f"{tool.name} is a delete operation but not marked destructive"
            )
            assert tool.annotations.idempotent_hint is True, (
                f"{tool.name} is a delete operation but not marked idempotent"
            )
