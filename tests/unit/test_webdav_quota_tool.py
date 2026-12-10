"""Tool-layer tests for ``nc_webdav_get_quota`` (Deck card #2278).

Registers the WebDAV tools on a fresh ``MCPServer`` and calls the tool with a
mocked client, as ``tests/unit/test_webdav_version_tools.py`` does.
"""

from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

import httpx2
import pytest
from mcp.server.mcpserver import MCPServer
from mcp.server.mcpserver.exceptions import ToolError

from nextcloud_mcp_server.errors import friendly_tool_error
from nextcloud_mcp_server.server.webdav import configure_webdav_tools
from nextcloud_mcp_server.utils.sizes import format_bytes

pytestmark = pytest.mark.unit

GIB = 1024**3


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
    client = SimpleNamespace(webdav=AsyncMock())
    mocker.patch(
        "nextcloud_mcp_server.server.webdav.get_client",
        AsyncMock(return_value=client),
    )
    return client


@pytest.fixture
def tool():
    mcp = MCPServer(name="test-webdav-quota-tool")
    configure_webdav_tools(mcp)
    return {t.name: t for t in mcp._tool_manager.list_tools()}["nc_webdav_get_quota"]


CTX = SimpleNamespace(request_context=SimpleNamespace())


def test_registered_read_only_with_files_read_scope(tool):
    assert tool.title == "Get Storage Quota"
    assert tool.annotations.read_only_hint is True
    assert tool.annotations.open_world_hint is True
    assert getattr(tool.fn, "_required_scopes", None) == ["files.read"]
    assert tool.parameters.get("required", []) == []


async def test_limited_quota(tool, fake_client):
    fake_client.webdav.get_quota.return_value = {
        "used_bytes": 3 * GIB // 2,
        "available_bytes": 512 * 1024**2,
    }

    result = await tool.fn(ctx=CTX)

    fake_client.webdav.get_quota.assert_awaited_once_with("")
    assert result.path == ""
    assert result.used_bytes == 3 * GIB // 2
    assert result.available_bytes == 512 * 1024**2
    assert result.quota_state == "limited"
    assert result.used_human == "1.5 GiB"
    assert result.available_human == "512.0 MiB"


async def test_unlimited_quota(tool, fake_client):
    fake_client.webdav.get_quota.return_value = {
        "used_bytes": 0,
        "available_bytes": -3,
    }

    result = await tool.fn(ctx=CTX, path="Projects/Reports")

    fake_client.webdav.get_quota.assert_awaited_once_with("Projects/Reports")
    assert result.quota_state == "unlimited"
    assert result.available_bytes is None
    assert result.available_human is None
    assert result.used_human == "0 B"


@pytest.mark.parametrize("sentinel", [-1, -2])
async def test_not_computed_or_unknown_quota(tool, fake_client, sentinel):
    fake_client.webdav.get_quota.return_value = {
        "used_bytes": 2048,
        "available_bytes": sentinel,
    }

    result = await tool.fn(ctx=CTX)

    assert result.quota_state == "unknown"
    assert result.available_bytes is None
    assert result.available_human is None


async def test_http_error_becomes_tool_error_naming_status(tool, fake_client):
    request = httpx2.Request("PROPFIND", "https://nc.example/remote.php/dav/files/x")
    response = httpx2.Response(404, request=request)
    fake_client.webdav.get_quota.side_effect = httpx2.HTTPStatusError(
        "not found", request=request, response=response
    )

    with pytest.raises(httpx2.HTTPStatusError) as excinfo:
        await tool.fn(ctx=CTX, path="Missing")

    rendered = friendly_tool_error(excinfo.value, "nc_webdav_get_quota")
    assert rendered is not None
    assert "HTTP 404" in rendered


@pytest.mark.parametrize(
    ("quota", "missing"),
    [
        ({"used_bytes": None, "available_bytes": -3}, "quota-used-bytes"),
        ({"used_bytes": 10, "available_bytes": None}, "quota-available-bytes"),
    ],
)
async def test_missing_property_raises_tool_error(tool, fake_client, quota, missing):
    fake_client.webdav.get_quota.return_value = quota

    with pytest.raises(ToolError, match=missing):
        await tool.fn(ctx=CTX)


@pytest.mark.parametrize(
    ("num_bytes", "expected"),
    [
        (0, "0 B"),
        (1023, "1023 B"),
        (1024, "1.0 KiB"),
        (1536, "1.5 KiB"),
        (3 * GIB // 2, "1.5 GiB"),
        (1024**2 - 1, "1.0 MiB"),
        (5 * 1024**4, "5.0 TiB"),
    ],
)
def test_format_bytes(num_bytes, expected):
    assert format_bytes(num_bytes) == expected


def test_format_bytes_rejects_negative():
    with pytest.raises(ValueError, match="non-negative"):
        format_bytes(-1)
