"""Writing Collectives page content through the Collectives tools.

Uses invented payloads and a mocked client; the WebDAV round trip against a
real Collectives install is covered in tests/server/test_collectives_mcp.py.
"""

from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

import httpx2
import pytest
from mcp.server.mcpserver import MCPServer
from mcp.server.mcpserver.exceptions import ToolError

from nextcloud_mcp_server.models.collectives import PageInfo, page_file_path
from nextcloud_mcp_server.models.webdav import FileEdit
from nextcloud_mcp_server.server.collectives import configure_collectives_tools

pytestmark = pytest.mark.unit


def _page(**extra) -> dict:
    page = {
        "id": 12,
        "title": "Release checklist",
        "fileName": "Release checklist.md",
        "filePath": "",
        "collectivePath": "Collectives/Example",
        "parentId": 1,
        "timestamp": 1700000000,
        "size": 42,
    }
    page.update(extra)
    return page


@pytest.fixture(autouse=True)
def basicauth_mode():
    """Pin ``require_scopes`` to the BasicAuth pass-through path."""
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


@pytest.fixture(autouse=True)
def no_tag_policy(mocker):
    mocker.patch(
        "nextcloud_mcp_server.server.collectives.get_excluded_file_paths",
        AsyncMock(return_value=set()),
    )


@pytest.fixture
def tools() -> dict:
    mcp = MCPServer(name="test-collectives-content")
    configure_collectives_tools(mcp)
    return {t.name: t.fn for t in mcp._tool_manager.list_tools()}


@pytest.fixture
def client(mocker):
    client = SimpleNamespace(collectives=AsyncMock(), webdav=AsyncMock())
    client.collectives.get_page.return_value = _page()
    client.webdav.read_file.return_value = (b"# Steps\n\n- one\n", None, "e1")
    client.webdav.write_file.return_value = {"status_code": 204, "etag": "e2"}
    mocker.patch(
        "nextcloud_mcp_server.server.collectives.get_client",
        AsyncMock(return_value=client),
    )
    return client


@pytest.fixture
def ctx() -> SimpleNamespace:
    return SimpleNamespace(request_context=SimpleNamespace())


@pytest.mark.parametrize(
    ("file_path", "file_name", "expected"),
    [
        ("", "Release checklist.md", "Collectives/Example/Release checklist.md"),
        ("Parent", "Readme.md", "Collectives/Example/Parent/Readme.md"),
        ("/Parent/Child/", "Readme.md", "Collectives/Example/Parent/Child/Readme.md"),
    ],
)
def test_page_file_path(file_path, file_name, expected):
    page = PageInfo(**_page(filePath=file_path, fileName=file_name))
    assert page_file_path(page) == expected


def test_page_path_without_collective_path_is_none():
    assert page_file_path(PageInfo(**_page(collectivePath=None))) is None


async def test_get_page_returns_etag(tools, client, ctx):
    result = await tools["collectives_get_page"](ctx=ctx, collective_id=4, page_id=12)
    assert result.etag == "e1"
    assert result.content == "# Steps\n\n- one\n"


async def test_create_page_with_content_writes_it(tools, client, ctx):
    client.collectives.create_page.return_value = _page()

    result = await tools["collectives_create_page"](
        ctx=ctx, collective_id=4, parent_id=1, title="Release checklist", content="Hi"
    )

    client.webdav.write_file.assert_awaited_once_with(
        "Collectives/Example/Release checklist.md",
        b"Hi",
        "text/markdown",
        if_match="*",
    )
    assert result.etag == "e2"


async def test_create_page_without_content_writes_nothing(tools, client, ctx):
    client.collectives.create_page.return_value = _page()

    result = await tools["collectives_create_page"](
        ctx=ctx, collective_id=4, parent_id=1, title="Release checklist"
    )

    client.webdav.write_file.assert_not_awaited()
    assert result.etag is None


async def test_create_page_names_the_page_when_content_write_fails(tools, client, ctx):
    """The page already exists, so the error must say so to prevent a duplicate."""
    client.collectives.create_page.return_value = _page()
    client.webdav.write_file.return_value = {"status_code": 423, "message": "Locked"}

    with pytest.raises(ToolError, match="Page 12 was created") as exc:
        await tools["collectives_create_page"](
            ctx=ctx,
            collective_id=4,
            parent_id=1,
            title="Release checklist",
            content="x",
        )
    assert "collectives_update_page_content" in str(exc.value)
    assert ".." not in str(exc.value)


async def test_create_page_412_on_force_write_says_file_is_gone(tools, client, ctx):
    """With if_match='*' a 412 means the file vanished, not a concurrent edit."""
    client.collectives.create_page.return_value = _page()
    client.webdav.write_file.return_value = {"status_code": 412, "message": "x"}

    with pytest.raises(ToolError, match="no longer exists") as exc:
        await tools["collectives_create_page"](
            ctx=ctx,
            collective_id=4,
            parent_id=1,
            title="Release checklist",
            content="x",
        )
    assert "changed by someone else" not in str(exc.value)


async def test_create_page_refuses_oversize_content_before_creating(
    tools, client, ctx, mocker
):
    mocker.patch(
        "nextcloud_mcp_server.server.collectives.get_settings",
        return_value=SimpleNamespace(webdav_write_max_mb=1),
    )

    with pytest.raises(ToolError, match="WEBDAV_WRITE_MAX_MB"):
        await tools["collectives_create_page"](
            ctx=ctx,
            collective_id=4,
            parent_id=1,
            title="Release checklist",
            content="x" * (1024 * 1024 + 1),
        )
    client.collectives.create_page.assert_not_awaited()


async def test_update_edits_reports_unreadable_page_file(tools, client, ctx):
    """A page whose file vanished gives a ToolError, not a raw HTTP error."""
    response = httpx2.Response(404, request=httpx2.Request("GET", "http://nc/x"))
    client.webdav.read_file.side_effect = httpx2.HTTPStatusError(
        "not found", request=response.request, response=response
    )

    with pytest.raises(ToolError, match="HTTP 404"):
        await tools["collectives_update_page_content"](
            ctx=ctx,
            collective_id=4,
            page_id=12,
            edits=[FileEdit(old_string="- one", new_string="- two")],
        )
    client.webdav.write_file.assert_not_awaited()


async def test_update_replaces_content_guarded_by_etag(tools, client, ctx):
    result = await tools["collectives_update_page_content"](
        ctx=ctx, collective_id=4, page_id=12, content="New", etag="e1"
    )

    client.webdav.write_file.assert_awaited_once_with(
        "Collectives/Example/Release checklist.md",
        b"New",
        "text/markdown",
        if_match="e1",
    )
    assert (result.etag, result.size, result.replacements) == ("e2", 3, None)


async def test_update_applies_edits_against_current_etag(tools, client, ctx):
    result = await tools["collectives_update_page_content"](
        ctx=ctx,
        collective_id=4,
        page_id=12,
        edits=[FileEdit(old_string="- one", new_string="- one\n- two")],
    )

    client.webdav.write_file.assert_awaited_once_with(
        "Collectives/Example/Release checklist.md",
        b"# Steps\n\n- one\n- two\n",
        "text/markdown",
        if_match="e1",
    )
    assert result.replacements == 1


async def test_update_refuses_stale_etag_before_writing(tools, client, ctx):
    with pytest.raises(ToolError, match="changed since you read it"):
        await tools["collectives_update_page_content"](
            ctx=ctx,
            collective_id=4,
            page_id=12,
            edits=[FileEdit(old_string="- one", new_string="- two")],
            etag="old",
        )
    client.webdav.write_file.assert_not_awaited()


async def test_update_reports_unmatched_edit(tools, client, ctx):
    with pytest.raises(ToolError, match="Nothing was changed"):
        await tools["collectives_update_page_content"](
            ctx=ctx,
            collective_id=4,
            page_id=12,
            edits=[FileEdit(old_string="absent", new_string="x")],
        )
    client.webdav.write_file.assert_not_awaited()


async def test_update_reports_concurrent_change(tools, client, ctx):
    client.webdav.write_file.return_value = {"status_code": 412, "message": "x"}

    with pytest.raises(ToolError, match="changed by someone else"):
        await tools["collectives_update_page_content"](
            ctx=ctx, collective_id=4, page_id=12, content="New", etag="e1"
        )


@pytest.mark.parametrize(
    "args",
    [{}, {"content": "x", "edits": [FileEdit(old_string="a", new_string="b")]}],
)
async def test_update_needs_exactly_one_of_content_or_edits(tools, client, ctx, args):
    with pytest.raises(ToolError, match="exactly one"):
        await tools["collectives_update_page_content"](
            ctx=ctx, collective_id=4, page_id=12, **args
        )
    client.collectives.get_page.assert_not_awaited()


@pytest.mark.parametrize("etag", ["", "  "])
async def test_update_refuses_blank_etag(tools, client, ctx, etag):
    """A blank etag must not fall through to the unguarded overwrite."""
    with pytest.raises(ToolError, match="etag is empty"):
        await tools["collectives_update_page_content"](
            ctx=ctx, collective_id=4, page_id=12, content="New", etag=etag
        )
    client.webdav.write_file.assert_not_awaited()


async def test_update_respects_excluded_tags(tools, client, ctx, mocker):
    mocker.patch(
        "nextcloud_mcp_server.server.collectives.get_excluded_file_paths",
        AsyncMock(return_value={"Collectives/Example"}),
    )

    with pytest.raises(ToolError, match="excluded tag"):
        await tools["collectives_update_page_content"](
            ctx=ctx, collective_id=4, page_id=12, content="New"
        )
    client.webdav.write_file.assert_not_awaited()


async def test_update_edits_check_excluded_tags_before_reading(
    tools, client, ctx, mocker
):
    mocker.patch(
        "nextcloud_mcp_server.server.collectives.get_excluded_file_paths",
        AsyncMock(return_value={"Collectives/Example"}),
    )

    with pytest.raises(ToolError, match="excluded tag"):
        await tools["collectives_update_page_content"](
            ctx=ctx,
            collective_id=4,
            page_id=12,
            edits=[FileEdit(old_string="- one", new_string="- two")],
        )
    client.webdav.read_file.assert_not_awaited()


async def test_update_refuses_content_over_write_limit(tools, client, ctx, mocker):
    mocker.patch(
        "nextcloud_mcp_server.server.collectives.get_settings",
        return_value=SimpleNamespace(webdav_write_max_mb=1),
    )

    with pytest.raises(ToolError, match="WEBDAV_WRITE_MAX_MB"):
        await tools["collectives_update_page_content"](
            ctx=ctx, collective_id=4, page_id=12, content="x" * (1024 * 1024 + 1)
        )
    client.webdav.write_file.assert_not_awaited()
