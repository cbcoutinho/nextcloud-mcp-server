"""Tool-layer tests for ``nc_webdav_get_quota``.

Registers the WebDAV tools on a fresh server and calls the tool with a mocked
client: the mapping of Nextcloud's ``quota-available-bytes`` sentinels, the
human-readable sizes, and the errors an agent sees.
"""

from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

import httpx2
import pytest
from mcp.server.mcpserver import MCPServer
from mcp.server.mcpserver.exceptions import ToolError

from nextcloud_mcp_server.errors import NextcloudMCPServer
from nextcloud_mcp_server.server.webdav import configure_webdav_tools

pytestmark = pytest.mark.unit

CTX = SimpleNamespace(request_context=SimpleNamespace())


@pytest.fixture(autouse=True)
def basicauth_mode():
    """Pin ``require_scopes`` to the BasicAuth pass-through path."""
    with patch(
        "nextcloud_mcp_server.auth.scope_authorization.get_settings",
        return_value=SimpleNamespace(enable_login_flow=False),
    ):
        yield


@pytest.fixture(autouse=True)
def no_excluded_tags(mocker):
    mocker.patch(
        "nextcloud_mcp_server.server.webdav.get_excluded_file_paths",
        AsyncMock(return_value=set()),
    )


@pytest.fixture
def fake_client(mocker):
    client = SimpleNamespace(webdav=AsyncMock(), username="alice")
    mocker.patch(
        "nextcloud_mcp_server.server.webdav.get_client",
        AsyncMock(return_value=client),
    )
    return client


@pytest.fixture
def get_quota():
    mcp = MCPServer(name="test-quota")
    configure_webdav_tools(mcp)
    return {t.name: t.fn for t in mcp._tool_manager.list_tools()}["nc_webdav_get_quota"]


def test_registered_read_only_with_files_read_scope():
    mcp = MCPServer(name="test-quota")
    configure_webdav_tools(mcp)
    tool = {t.name: t for t in mcp._tool_manager.list_tools()}["nc_webdav_get_quota"]
    assert tool.title == "Get Storage Quota"
    assert tool.annotations.read_only_hint is True
    assert tool.annotations.open_world_hint is True
    assert getattr(tool.fn, "_required_scopes", None) == ["files.read"]
    # No required arguments.
    assert tool.parameters.get("required", []) == []


async def test_limited_quota_reports_bytes_and_human_sizes(fake_client, get_quota):
    fake_client.webdav.get_quota.return_value = {
        "used_bytes": 1536 * 1024 * 1024,
        "available_bytes": 512 * 1024,
    }
    result = await get_quota(ctx=CTX)
    fake_client.webdav.get_quota.assert_awaited_once_with("")
    assert result.path == ""
    assert result.used_bytes == 1610612736
    assert result.available_bytes == 524288
    assert result.quota_state == "limited"
    assert result.used_human == "1.5 GiB"
    assert result.available_human == "512.0 KiB"


async def test_zero_available_is_still_limited(fake_client, get_quota):
    fake_client.webdav.get_quota.return_value = {"used_bytes": 0, "available_bytes": 0}
    result = await get_quota(ctx=CTX, path="Projects/Reports")
    fake_client.webdav.get_quota.assert_awaited_once_with("Projects/Reports")
    assert result.quota_state == "limited"
    assert result.available_bytes == 0
    assert (result.used_human, result.available_human) == ("0 B", "0 B")


async def test_unlimited_quota(fake_client, get_quota):
    fake_client.webdav.get_quota.return_value = {
        "used_bytes": 2048,
        "available_bytes": -3,
    }
    result = await get_quota(ctx=CTX)
    assert result.quota_state == "unlimited"
    assert result.available_bytes is None
    assert result.available_human is None
    assert result.used_human == "2.0 KiB"


@pytest.mark.parametrize("sentinel", [-1, -2])
async def test_not_computed_or_unknown_quota(fake_client, get_quota, sentinel):
    fake_client.webdav.get_quota.return_value = {
        "used_bytes": 10,
        "available_bytes": sentinel,
    }
    result = await get_quota(ctx=CTX)
    assert result.quota_state == "unknown"
    assert result.available_bytes is None
    assert result.available_human is None


@pytest.mark.parametrize(
    ("raw", "missing"),
    [
        ({"used_bytes": None, "available_bytes": -3}, "quota-used-bytes"),
        ({"used_bytes": 10, "available_bytes": None}, "quota-available-bytes"),
    ],
)
async def test_missing_property_raises_tool_error(fake_client, get_quota, raw, missing):
    fake_client.webdav.get_quota.return_value = raw
    with pytest.raises(ToolError, match=missing):
        await get_quota(ctx=CTX)


async def test_http_404_becomes_a_tool_error_naming_the_status(fake_client):
    request = httpx2.Request(
        "PROPFIND", "http://app/remote.php/dav/files/alice/Gone/Folder"
    )
    fake_client.webdav.get_quota.side_effect = httpx2.HTTPStatusError(
        "404", request=request, response=httpx2.Response(404, request=request)
    )
    mcp = NextcloudMCPServer("test-quota")
    configure_webdav_tools(mcp)
    with pytest.raises(ToolError) as err:
        await mcp.call_tool("nc_webdav_get_quota", {"path": "Gone/Folder"})
    message = str(err.value)
    assert "nc_webdav_get_quota failed" in message
    assert "HTTP 404" in message
