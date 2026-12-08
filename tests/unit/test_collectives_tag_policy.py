"""EXCLUDED_TAGS / ALLOWED_TAGS on Collectives pages, through the MCP tools.

The tag lookups run for real (``FileAccessPolicy`` over a WebDAV stand-in that
reports which paths carry which system tag); only the Nextcloud client is
mocked. Every name and path here is invented.
"""

from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

import pytest
from mcp.server.mcpserver import MCPServer
from mcp.server.mcpserver.exceptions import ToolError

from nextcloud_mcp_server.server.collectives import configure_collectives_tools

pytestmark = pytest.mark.unit

TE = "nextcloud_mcp_server.server.tag_exclusion"
EXCLUDED, ALLOWED = "no-ai", "ai-ok"
COLLECTIVE = "Collectives/Handbook"
PAGE_PATH = f"{COLLECTIVE}/Ops/Runbook.md"
OTHER_PATH = f"{COLLECTIVE}/Onboarding.md"
PAGE_ID, PARENT_ID, OTHER_ID = 12, 30, 40


def _page(page_id: int, path: str | None, **extra) -> dict:
    folder, _, name = (path or "x/x.md").rpartition("/")
    page = {
        "id": page_id,
        "title": f"Secret title {page_id}",
        "fileName": name,
        "filePath": folder.removeprefix(COLLECTIVE).strip("/"),
        "collectivePath": COLLECTIVE if path else None,
        "parentId": 0,
        "timestamp": 1700000000,
        "size": 42,
    }
    page.update(extra)
    return page


PAGES = {
    PAGE_ID: _page(PAGE_ID, PAGE_PATH),
    PARENT_ID: _page(PARENT_ID, f"{COLLECTIVE}/Archive/Readme.md"),
    OTHER_ID: _page(OTHER_ID, OTHER_PATH),
}


@pytest.fixture(autouse=True)
def basicauth_mode():
    with patch(
        "nextcloud_mcp_server.auth.scope_authorization.get_settings",
        return_value=SimpleNamespace(enable_login_flow=False),
    ):
        yield


@pytest.fixture(autouse=True)
def no_pretty_urls(mocker):
    mocker.patch(
        "nextcloud_mcp_server.links._pretty_urls_for", AsyncMock(return_value=None)
    )


@pytest.fixture
def tools() -> dict:
    mcp = MCPServer(name="test-collectives-tag-policy")
    configure_collectives_tools(mcp)
    return {t.name: t.fn for t in mcp._tool_manager.list_tools()}


class _Tags:
    """System tags the WebDAV stand-in reports: tag name -> tagged paths."""

    def __init__(self) -> None:
        self.tagged: dict[str, list[str]] = {}
        self.fails = False

    async def get_tag_by_name(self, name: str) -> dict | None:
        if self.fails:
            raise RuntimeError("systemtags unavailable")
        names = sorted(self.tagged)
        return {"id": names.index(name)} if name in names else None

    async def get_files_by_tag(self, tag_id: int) -> list[dict]:
        name = sorted(self.tagged)[tag_id]
        return [
            {"path": p, "is_directory": not p.endswith(".md")}
            for p in self.tagged[name]
        ]


@pytest.fixture
def tags() -> _Tags:
    return _Tags()


@pytest.fixture
def client(mocker, tags):
    client = SimpleNamespace(collectives=AsyncMock(), webdav=AsyncMock())
    client.collectives.get_page.side_effect = lambda _c, page_id: PAGES[page_id]
    client.collectives.move_page.return_value = PAGES[PAGE_ID]
    client.collectives.restore_page.return_value = PAGES[PAGE_ID]
    client.collectives.get_pages.return_value = [PAGES[PAGE_ID], PAGES[OTHER_ID]]
    client.collectives.get_trashed_pages.return_value = []
    client.webdav.read_file.return_value = (b"# Runbook\n", None, "e1")
    client.webdav.get_tag_by_name.side_effect = tags.get_tag_by_name
    client.webdav.get_files_by_tag.side_effect = tags.get_files_by_tag
    mocker.patch(
        "nextcloud_mcp_server.server.collectives.get_client",
        AsyncMock(return_value=client),
    )
    return client


@pytest.fixture
def settings(mocker):
    """Set the two tag settings (both empty unless a test sets them)."""

    def _set(*, excluded: str = "", allowed: str = "") -> None:
        mocker.patch(
            f"{TE}.get_settings",
            return_value=SimpleNamespace(excluded_tags=excluded, allowed_tags=allowed),
        )

    _set()
    return _set


@pytest.fixture
def excluded(settings, tags):
    """EXCLUDED_TAGS set; tests say which paths carry the tag."""
    settings(excluded=EXCLUDED)
    tags.tagged[EXCLUDED] = []
    return tags.tagged[EXCLUDED]


CTX = SimpleNamespace(request_context=SimpleNamespace())


# --- collectives_get_page ---


async def test_get_page_refuses_an_excluded_page_file(tools, client, excluded):
    excluded.append(PAGE_PATH)

    with pytest.raises(ToolError, match="Access denied.*excluded tag") as info:
        await tools["collectives_get_page"](ctx=CTX, collective_id=4, page_id=PAGE_ID)

    assert "Secret title" not in str(info.value)
    client.webdav.read_file.assert_not_awaited()


async def test_get_page_refuses_a_page_in_an_excluded_folder(tools, client, excluded):
    excluded.append(f"{COLLECTIVE}/Ops")

    with pytest.raises(ToolError, match="Access denied.*excluded tag"):
        await tools["collectives_get_page"](ctx=CTX, collective_id=4, page_id=PAGE_ID)

    client.webdav.read_file.assert_not_awaited()


async def test_get_page_hides_a_page_outside_the_allowlist(
    tools, client, settings, tags
):
    settings(allowed=ALLOWED)
    tags.tagged[ALLOWED] = [f"{COLLECTIVE}/Public"]

    with pytest.raises(ToolError, match="File not found"):
        await tools["collectives_get_page"](ctx=CTX, collective_id=4, page_id=PAGE_ID)

    client.webdav.read_file.assert_not_awaited()


async def test_get_page_refuses_every_page_when_the_allowlist_lookup_fails(
    tools, client, settings, tags
):
    settings(allowed=ALLOWED)
    tags.tagged[ALLOWED] = [COLLECTIVE]
    tags.fails = True

    with pytest.raises(ToolError, match="File not found"):
        await tools["collectives_get_page"](ctx=CTX, collective_id=4, page_id=PAGE_ID)

    client.webdav.read_file.assert_not_awaited()


async def test_get_page_refuses_when_the_policy_cannot_be_built(
    tools, client, excluded, mocker
):
    mocker.patch(
        f"{TE}.get_excluded_file_paths", AsyncMock(side_effect=RuntimeError("boom"))
    )

    with pytest.raises(ToolError, match="could not be checked"):
        await tools["collectives_get_page"](ctx=CTX, collective_id=4, page_id=PAGE_ID)

    client.webdav.read_file.assert_not_awaited()


async def test_get_page_refuses_a_page_without_a_file_path(tools, client, excluded):
    client.collectives.get_page.side_effect = None
    client.collectives.get_page.return_value = _page(PAGE_ID, None)

    with pytest.raises(ToolError, match="did not report where"):
        await tools["collectives_get_page"](ctx=CTX, collective_id=4, page_id=PAGE_ID)


async def test_get_page_without_tag_settings_reads_and_looks_up_no_tag(
    tools, client, settings
):
    result = await tools["collectives_get_page"](
        ctx=CTX, collective_id=4, page_id=PAGE_ID
    )

    assert result.content == "# Runbook\n"
    client.webdav.get_tag_by_name.assert_not_awaited()
    client.webdav.get_files_by_tag.assert_not_awaited()


async def test_get_page_reads_a_permitted_page(tools, client, excluded):
    excluded.append(f"{COLLECTIVE}/Archive")

    result = await tools["collectives_get_page"](
        ctx=CTX, collective_id=4, page_id=PAGE_ID
    )

    assert result.content == "# Runbook\n"


# --- page mutations ---


async def test_trash_page_refuses_a_denied_page(tools, client, excluded):
    excluded.append(f"{COLLECTIVE}/Ops")

    with pytest.raises(ToolError, match="excluded tag"):
        await tools["collectives_trash_page"](ctx=CTX, collective_id=4, page_id=PAGE_ID)

    client.collectives.trash_page.assert_not_awaited()


async def test_move_page_refuses_a_denied_source_page(tools, client, excluded):
    excluded.append(f"{COLLECTIVE}/Ops")

    with pytest.raises(ToolError, match="excluded tag"):
        await tools["collectives_move_page"](
            ctx=CTX, collective_id=4, page_id=PAGE_ID, title="Renamed"
        )

    client.collectives.move_page.assert_not_awaited()


@pytest.mark.parametrize("copy", [False, True])
async def test_move_page_refuses_a_denied_target_parent(tools, client, excluded, copy):
    excluded.append(f"{COLLECTIVE}/Archive")

    with pytest.raises(ToolError, match="excluded tag"):
        await tools["collectives_move_page"](
            ctx=CTX, collective_id=4, page_id=PAGE_ID, parent_id=PARENT_ID, copy=copy
        )

    client.collectives.move_page.assert_not_awaited()


async def test_move_page_to_a_permitted_parent_moves(tools, client, excluded):
    excluded.append(f"{COLLECTIVE}/Elsewhere")

    await tools["collectives_move_page"](
        ctx=CTX, collective_id=4, page_id=PAGE_ID, parent_id=PARENT_ID
    )

    client.collectives.move_page.assert_awaited_once()


async def test_restore_page_refuses_a_denied_original_path(tools, client, excluded):
    excluded.append(f"{COLLECTIVE}/Ops")
    client.collectives.get_trashed_pages.return_value = [
        _page(PAGE_ID, PAGE_PATH, trashTimestamp=1700000100)
    ]

    with pytest.raises(ToolError, match="excluded tag"):
        await tools["collectives_restore_page"](
            ctx=CTX, collective_id=4, page_id=PAGE_ID
        )

    client.collectives.restore_page.assert_not_awaited()


async def test_restore_page_refuses_a_page_missing_from_the_trash(
    tools, client, excluded
):
    client.collectives.get_trashed_pages.return_value = [
        _page(OTHER_ID, OTHER_PATH, trashTimestamp=1700000100)
    ]

    with pytest.raises(ToolError, match="not in the trash"):
        await tools["collectives_restore_page"](
            ctx=CTX, collective_id=4, page_id=PAGE_ID
        )

    client.collectives.restore_page.assert_not_awaited()


async def test_restore_page_restores_a_permitted_page_without_retrashing(
    tools, client, excluded
):
    excluded.append(f"{COLLECTIVE}/Archive")
    client.collectives.get_trashed_pages.return_value = [
        _page(PAGE_ID, PAGE_PATH, trashTimestamp=1700000100)
    ]

    await tools["collectives_restore_page"](ctx=CTX, collective_id=4, page_id=PAGE_ID)

    client.collectives.restore_page.assert_awaited_once_with(4, PAGE_ID)
    client.collectives.trash_page.assert_not_awaited()


# --- collectives ---


async def test_delete_collective_refuses_when_a_page_is_denied(tools, client, excluded):
    excluded.append(OTHER_PATH)

    with pytest.raises(ToolError, match="Nothing was deleted"):
        await tools["collectives_delete_collective"](ctx=CTX, collective_id=4)

    client.collectives.delete_collective.assert_not_awaited()


async def test_delete_collective_refuses_when_pages_cannot_be_listed(
    tools, client, excluded
):
    client.collectives.get_pages.side_effect = RuntimeError("collective in trash")

    with pytest.raises(ToolError, match="could not be listed"):
        await tools["collectives_delete_collective"](ctx=CTX, collective_id=4)

    client.collectives.delete_collective.assert_not_awaited()


async def test_delete_collective_deletes_when_every_page_is_permitted(
    tools, client, excluded
):
    excluded.append(f"{COLLECTIVE}/Archive")

    await tools["collectives_delete_collective"](ctx=CTX, collective_id=4)

    client.collectives.delete_collective.assert_awaited_once_with(4)


async def test_restore_collective_makes_no_policy_request(tools, client, excluded):
    client.collectives.restore_collective.return_value = {
        "id": 4,
        "circleId": "c1",
        "name": "Handbook",
        "level": 9,
        "canEdit": True,
        "canShare": True,
        "pageMode": 0,
    }

    await tools["collectives_restore_collective"](ctx=CTX, collective_id=4)

    client.webdav.get_tag_by_name.assert_not_awaited()
    client.collectives.restore_collective.assert_awaited_once_with(4)


# --- search ---


async def test_search_leaves_out_denied_pages_and_counts_the_rest(
    tools, client, excluded
):
    excluded.append(f"{COLLECTIVE}/Ops")
    client.collectives.search_pages.return_value = [PAGES[PAGE_ID], PAGES[OTHER_ID]]

    result = await tools["collectives_search_pages"](
        ctx=CTX, collective_id=4, query="runbook"
    )

    assert [p.id for p in result.results] == [OTHER_ID]
    assert result.total == 1


async def test_search_returns_nothing_when_the_allowlist_lookup_fails(
    tools, client, settings, tags
):
    settings(allowed=ALLOWED)
    tags.tagged[ALLOWED] = [COLLECTIVE]
    tags.fails = True
    client.collectives.search_pages.return_value = [PAGES[PAGE_ID], PAGES[OTHER_ID]]

    result = await tools["collectives_search_pages"](
        ctx=CTX, collective_id=4, query="runbook"
    )

    assert result.results == []
    assert result.total == 0


# --- Collectives page tags: the second source of a page's tags ---

EXCLUDED_TAG_ID, ALLOWED_TAG_ID, OTHER_TAG_ID, DELETED_TAG_ID = 7, 8, 9, 99
COLLECTIVE_TAGS = [
    {"id": EXCLUDED_TAG_ID, "collectiveId": 4, "name": EXCLUDED, "color": ""},
    {"id": ALLOWED_TAG_ID, "collectiveId": 4, "name": ALLOWED, "color": "FF0000"},
    {"id": OTHER_TAG_ID, "collectiveId": 4, "name": "misc", "color": ""},
]


@pytest.fixture
def page_tags(client):
    """Give page ``PAGE_ID`` the Collectives tag IDs a test passes."""
    client.collectives.get_tags.return_value = COLLECTIVE_TAGS

    def _set(*tag_ids: int, page_id: int = PAGE_ID) -> dict:
        page = {**PAGES[page_id], "tags": list(tag_ids)}
        pages = {**PAGES, page_id: page}
        client.collectives.get_page.side_effect = lambda _c, pid: pages[pid]
        return page

    return _set


async def test_get_page_refuses_a_page_with_an_excluded_collectives_tag(
    tools, client, excluded, page_tags
):
    page_tags(OTHER_TAG_ID, EXCLUDED_TAG_ID)

    with pytest.raises(ToolError, match="Access denied.*excluded tag") as info:
        await tools["collectives_get_page"](ctx=CTX, collective_id=4, page_id=PAGE_ID)

    assert "Secret title" not in str(info.value)
    client.webdav.read_file.assert_not_awaited()


async def test_get_page_reads_a_page_with_an_allowed_collectives_tag_only(
    tools, client, settings, tags, page_tags
):
    settings(allowed=ALLOWED)
    tags.tagged[ALLOWED] = [f"{COLLECTIVE}/Public"]
    page_tags(ALLOWED_TAG_ID)

    result = await tools["collectives_get_page"](
        ctx=CTX, collective_id=4, page_id=PAGE_ID
    )

    assert result.content == "# Runbook\n"


async def test_get_page_reads_a_page_with_an_allowed_system_tag_only(
    tools, client, settings, tags, page_tags
):
    settings(allowed=ALLOWED)
    tags.tagged[ALLOWED] = [f"{COLLECTIVE}/Ops"]
    page_tags(OTHER_TAG_ID)

    result = await tools["collectives_get_page"](
        ctx=CTX, collective_id=4, page_id=PAGE_ID
    )

    assert result.content == "# Runbook\n"


async def test_an_excluded_system_tag_wins_over_an_allowed_collectives_tag(
    tools, client, settings, tags, page_tags
):
    settings(excluded=EXCLUDED, allowed=ALLOWED)
    tags.tagged[EXCLUDED] = [PAGE_PATH]
    page_tags(ALLOWED_TAG_ID)

    with pytest.raises(ToolError, match="Access denied.*excluded tag"):
        await tools["collectives_get_page"](ctx=CTX, collective_id=4, page_id=PAGE_ID)


async def test_an_excluded_collectives_tag_wins_over_an_allowed_system_tag(
    tools, client, settings, tags, page_tags
):
    settings(excluded=EXCLUDED, allowed=ALLOWED)
    tags.tagged[ALLOWED] = [COLLECTIVE]
    page_tags(EXCLUDED_TAG_ID)

    with pytest.raises(ToolError, match="Access denied.*excluded tag"):
        await tools["collectives_get_page"](ctx=CTX, collective_id=4, page_id=PAGE_ID)

    client.webdav.read_file.assert_not_awaited()


async def test_a_deleted_collectives_tag_id_is_ignored(
    tools, client, settings, tags, page_tags
):
    settings(allowed=ALLOWED)
    tags.tagged[ALLOWED] = [f"{COLLECTIVE}/Public"]
    page_tags(DELETED_TAG_ID)

    with pytest.raises(ToolError, match="File not found"):
        await tools["collectives_get_page"](ctx=CTX, collective_id=4, page_id=PAGE_ID)


async def test_an_allowed_collectives_tag_does_not_survive_a_failed_allowlist_lookup(
    tools, client, settings, tags, page_tags
):
    settings(allowed=ALLOWED)
    tags.tagged[ALLOWED] = [COLLECTIVE]
    tags.fails = True
    page_tags(ALLOWED_TAG_ID)

    with pytest.raises(ToolError, match="File not found"):
        await tools["collectives_get_page"](ctx=CTX, collective_id=4, page_id=PAGE_ID)


async def test_get_page_refuses_when_the_collectives_tag_list_cannot_be_fetched(
    tools, client, excluded, page_tags
):
    page_tags(OTHER_TAG_ID)
    client.collectives.get_tags.side_effect = RuntimeError("tags unavailable")

    with pytest.raises(ToolError, match="tags of collective 4 could not be listed"):
        await tools["collectives_get_page"](ctx=CTX, collective_id=4, page_id=PAGE_ID)

    client.webdav.read_file.assert_not_awaited()


async def test_without_tag_settings_no_collectives_tag_list_is_fetched(
    tools, client, settings, page_tags
):
    page_tags(EXCLUDED_TAG_ID)

    result = await tools["collectives_get_page"](
        ctx=CTX, collective_id=4, page_id=PAGE_ID
    )

    assert result.content == "# Runbook\n"
    client.collectives.get_tags.assert_not_awaited()
    client.webdav.get_tag_by_name.assert_not_awaited()


async def test_an_untagged_page_needs_no_collectives_tag_list(
    tools, client, excluded, page_tags
):
    page_tags()

    await tools["collectives_get_page"](ctx=CTX, collective_id=4, page_id=PAGE_ID)

    client.collectives.get_tags.assert_not_awaited()


async def test_search_fetches_the_tag_list_once_and_drops_a_collectives_tagged_page(
    tools, client, excluded, page_tags
):
    client.collectives.search_pages.return_value = [
        {**PAGES[PAGE_ID], "tags": [EXCLUDED_TAG_ID]},
        {**PAGES[OTHER_ID], "tags": [OTHER_TAG_ID]},
        {**PAGES[PARENT_ID], "tags": [DELETED_TAG_ID]},
    ]
    page_tags()

    result = await tools["collectives_search_pages"](
        ctx=CTX, collective_id=4, query="runbook"
    )

    assert [p.id for p in result.results] == [OTHER_ID, PARENT_ID]
    assert result.total == 2
    client.collectives.get_tags.assert_awaited_once_with(4)


async def test_search_refuses_when_the_collectives_tag_list_cannot_be_fetched(
    tools, client, excluded, page_tags
):
    client.collectives.search_pages.return_value = [
        {**PAGES[OTHER_ID], "tags": [OTHER_TAG_ID]}
    ]
    client.collectives.get_tags.side_effect = RuntimeError("tags unavailable")

    with pytest.raises(ToolError, match="could not be listed"):
        await tools["collectives_search_pages"](
            ctx=CTX, collective_id=4, query="runbook"
        )


@pytest.mark.parametrize(
    ("tool", "api", "extra"),
    [
        ("collectives_trash_page", "trash_page", {}),
        ("collectives_set_page_emoji", "set_page_emoji", {"emoji": "x"}),
        ("collectives_assign_tag", "assign_tag", {"tag_id": OTHER_TAG_ID}),
        # A client must not un-hide a page by removing the tag that hides it.
        ("collectives_remove_tag", "remove_tag", {"tag_id": EXCLUDED_TAG_ID}),
        ("collectives_move_page", "move_page", {}),
    ],
)
async def test_mutations_refuse_a_page_with_an_excluded_collectives_tag(
    tools, client, excluded, page_tags, tool, api, extra
):
    page_tags(EXCLUDED_TAG_ID)

    with pytest.raises(ToolError, match="excluded tag"):
        await tools[tool](ctx=CTX, collective_id=4, page_id=PAGE_ID, **extra)

    getattr(client.collectives, api).assert_not_awaited()


@pytest.mark.parametrize("tool", ["collectives_assign_tag", "collectives_remove_tag"])
async def test_tag_changes_refuse_a_page_outside_the_allowlist(
    tools, client, settings, tags, page_tags, tool
):
    settings(allowed=ALLOWED)
    tags.tagged[ALLOWED] = [f"{COLLECTIVE}/Public"]
    page_tags()

    with pytest.raises(ToolError, match="File not found"):
        await tools[tool](
            ctx=CTX, collective_id=4, page_id=PAGE_ID, tag_id=ALLOWED_TAG_ID
        )

    client.collectives.assign_tag.assert_not_awaited()
    client.collectives.remove_tag.assert_not_awaited()


async def test_remove_tag_on_a_permitted_page_removes(
    tools, client, excluded, page_tags
):
    page_tags(OTHER_TAG_ID)

    await tools["collectives_remove_tag"](
        ctx=CTX, collective_id=4, page_id=PAGE_ID, tag_id=OTHER_TAG_ID
    )

    client.collectives.remove_tag.assert_awaited_once_with(4, PAGE_ID, OTHER_TAG_ID)


async def test_move_page_refuses_a_target_parent_with_an_excluded_collectives_tag(
    tools, client, excluded, page_tags
):
    page_tags(EXCLUDED_TAG_ID, page_id=PARENT_ID)

    with pytest.raises(ToolError, match="excluded tag"):
        await tools["collectives_move_page"](
            ctx=CTX, collective_id=4, page_id=PAGE_ID, parent_id=PARENT_ID
        )

    client.collectives.move_page.assert_not_awaited()


async def test_restore_page_refuses_a_trashed_page_with_an_excluded_collectives_tag(
    tools, client, excluded, page_tags
):
    page_tags()
    client.collectives.get_trashed_pages.return_value = [
        {**PAGES[PAGE_ID], "trashTimestamp": 1700000500, "tags": [EXCLUDED_TAG_ID]}
    ]

    with pytest.raises(ToolError, match="excluded tag"):
        await tools["collectives_restore_page"](
            ctx=CTX, collective_id=4, page_id=PAGE_ID
        )

    client.collectives.restore_page.assert_not_awaited()


async def test_delete_collective_refuses_a_page_with_an_excluded_collectives_tag(
    tools, client, excluded, page_tags
):
    page_tags()
    client.collectives.get_pages.return_value = [
        PAGES[OTHER_ID],
        {**PAGES[PAGE_ID], "tags": [EXCLUDED_TAG_ID]},
    ]

    with pytest.raises(ToolError, match="Nothing was deleted"):
        await tools["collectives_delete_collective"](ctx=CTX, collective_id=4)

    client.collectives.delete_collective.assert_not_awaited()
    client.collectives.get_tags.assert_awaited_once_with(4)


async def test_update_page_content_refuses_a_page_with_an_excluded_collectives_tag(
    tools, client, excluded, page_tags
):
    page_tags(EXCLUDED_TAG_ID)

    with pytest.raises(ToolError, match="excluded tag"):
        await tools["collectives_update_page_content"](
            ctx=CTX, collective_id=4, page_id=PAGE_ID, content="new"
        )

    client.webdav.write_file.assert_not_awaited()
