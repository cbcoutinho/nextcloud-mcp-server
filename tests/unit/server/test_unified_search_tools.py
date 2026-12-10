"""Unit tests for the Unified Search tools: mapping, tag filtering and errors."""

from types import SimpleNamespace
from unittest.mock import AsyncMock

import httpx2
import pytest
from mcp.server.mcpserver import MCPServer
from mcp.server.mcpserver.exceptions import ToolError

from nextcloud_mcp_server.server.unified_search import (
    configure_unified_search_tools,
    entry_path,
)

pytestmark = pytest.mark.unit

MODULE = "nextcloud_mcp_server.server.unified_search"


def _entry(title: str, **attributes) -> dict:
    return {
        "thumbnailUrl": "",
        "title": title,
        "subline": "",
        "resourceUrl": f"https://nc.example.com/f/{title}",
        "icon": "icon-file",
        "rounded": False,
        # PHP serialises an empty attribute map as a list.
        "attributes": attributes or [],
    }


def _http_error(status: int, data=None) -> httpx2.HTTPStatusError:
    request = httpx2.Request("GET", "https://nc.example.com/ocs/v2.php/search")
    response = httpx2.Response(
        status,
        json={"ocs": {"meta": {"statuscode": status}, "data": data}},
        request=request,
    )
    return httpx2.HTTPStatusError("error", request=request, response=response)


@pytest.fixture
def client(mocker):
    fake = SimpleNamespace(unified_search=AsyncMock(), webdav=AsyncMock())
    mocker.patch(
        "nextcloud_mcp_server.auth.scope_authorization.get_settings",
        return_value=SimpleNamespace(enable_login_flow=False),
    )
    mocker.patch(f"{MODULE}.get_client", AsyncMock(return_value=fake))
    excluded = mocker.patch(
        f"{MODULE}.get_excluded_file_paths", AsyncMock(return_value={"Private"})
    )
    fake.excluded_lookup = excluded
    return fake


@pytest.fixture
def tools() -> SimpleNamespace:
    mcp = MCPServer(name="test-unified-search-tools")
    configure_unified_search_tools(mcp)
    return SimpleNamespace(**{t.name: t.fn for t in mcp._tool_manager.list_tools()})


async def test_list_providers_maps_fields(client, tools):
    client.unified_search.list_providers.return_value = [
        {
            "id": "files",
            "appId": "files",
            "name": "Files",
            "icon": "/apps/files/img/app.svg",
            "order": 5,
            "triggers": ["files"],
            "filters": {"term": "string", "since": "datetime"},
            "inAppSearch": True,
        },
        # Older servers send fewer keys, and an empty filter map as a list.
        {"id": "settings_apps", "name": "Apps", "filters": []},
    ]
    result = await tools.nc_unified_search_list_providers(SimpleNamespace())
    files, apps = result.providers
    assert files.id == "files"
    assert files.app_id == "files"
    assert files.filters == {"term": "string", "since": "datetime"}
    assert apps.app_id is None
    assert apps.filters == {}


async def test_search_maps_entries_and_paging(client, tools):
    client.unified_search.search.return_value = {
        "name": "Findling",
        "isPaginated": True,
        "entries": [_entry("Invoice.pdf", score="0.9")],
        "cursor": "abc",
    }
    result = await tools.nc_unified_search(
        SimpleNamespace(), term="invoice", provider="findling", limit=5, cursor=10
    )
    client.unified_search.search.assert_awaited_once_with(
        provider="findling", term="invoice", limit=5, cursor=10
    )
    assert result.provider == "findling"
    assert result.provider_name == "Findling"
    assert result.is_paginated is True
    assert result.cursor == "abc"
    (hit,) = result.results
    assert hit.title == "Invoice.pdf"
    assert hit.resource_url == "https://nc.example.com/f/Invoice.pdf"
    assert hit.attributes == {"score": "0.9"}
    # No hit names a path, so no tag lookup is needed.
    client.excluded_lookup.assert_not_awaited()


async def test_empty_attributes_list_becomes_empty_map(client, tools):
    client.unified_search.search.return_value = {
        "name": "Calendar",
        "isPaginated": False,
        "entries": [_entry("Standup")],
        "cursor": None,
    }
    result = await tools.nc_unified_search(
        SimpleNamespace(), term="stand", provider="calendar"
    )
    assert result.results[0].attributes == {}
    assert result.cursor is None


async def test_hits_with_excluded_path_are_left_out(client, tools):
    client.unified_search.search.return_value = {
        "name": "Files",
        "isPaginated": True,
        "entries": [
            _entry("a.md", fileId="1", path="/Public/a.md"),
            _entry("secret.md", fileId="2", path="/Private/secret.md"),
            _entry("no-path"),
        ],
        "cursor": 3,
    }
    result = await tools.nc_unified_search(
        SimpleNamespace(), term="md", provider="files"
    )
    assert [h.title for h in result.results] == ["a.md", "no-path"]
    assert result.excluded_count == 1
    # The cursor still advances past what was left out.
    assert result.cursor == 3


@pytest.mark.parametrize(
    ("entry", "expected"),
    [
        ({"attributes": {"path": "/a.md"}}, "/a.md"),
        ({"attributes": {"path": ""}}, None),
        ({"attributes": {"path": 5}}, None),
        ({"attributes": []}, None),
        ({}, None),
    ],
)
def test_entry_path(entry, expected):
    assert entry_path(entry) == expected


async def test_bad_request_reports_the_server_message(client, tools):
    client.unified_search.search.side_effect = _http_error(
        400, "No valid filters provided"
    )
    with pytest.raises(ToolError, match="No valid filters provided"):
        await tools.nc_unified_search(SimpleNamespace(), term="x", provider="files")


async def test_unknown_provider_lists_the_known_ones(client, tools):
    """Nextcloud answers an unknown provider with a 5xx, not a 404."""
    client.unified_search.search.side_effect = _http_error(500)
    client.unified_search.list_providers.return_value = [
        {"id": "files", "name": "Files"},
        {"id": "calendar", "name": "Calendar"},
    ]
    with pytest.raises(ToolError, match=r"Unknown search provider 'findling'.*files"):
        await tools.nc_unified_search(SimpleNamespace(), term="x", provider="findling")


async def test_server_error_for_a_known_provider(client, tools):
    client.unified_search.search.side_effect = _http_error(503)
    client.unified_search.list_providers.return_value = [{"id": "files"}]
    with pytest.raises(ToolError, match="HTTP 503"):
        await tools.nc_unified_search(SimpleNamespace(), term="x", provider="files")


async def test_server_error_when_providers_cannot_be_listed(client, tools):
    client.unified_search.search.side_effect = _http_error(500)
    client.unified_search.list_providers.side_effect = _http_error(500)
    with pytest.raises(ToolError, match="HTTP 500"):
        await tools.nc_unified_search(SimpleNamespace(), term="x", provider="files")


def test_tools_are_read_only():
    mcp = MCPServer(name="test-unified-search-annotations")
    configure_unified_search_tools(mcp)
    tools = {t.name: t for t in mcp._tool_manager.list_tools()}
    assert set(tools) == {"nc_unified_search", "nc_unified_search_list_providers"}
    for tool in tools.values():
        assert tool.annotations.read_only_hint is True
        assert tool.annotations.open_world_hint is True
