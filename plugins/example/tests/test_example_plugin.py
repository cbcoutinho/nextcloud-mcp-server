"""The example plugin, installed with ``--group plugin-example``."""

from importlib.metadata import entry_points
from types import SimpleNamespace

import pytest
from mcp.server.mcpserver import MCPServer

from nextcloud_mcp_server.apps import build_apps

pytestmark = pytest.mark.unit

VIEW = "ui://example/home.html"


@pytest.fixture
def example():
    """The plugin as the server finds it: through its entry point."""
    (ep,) = entry_points(group="nextcloud_mcp_server.plugins", name="example") or [
        pytest.fail("install it: uv sync --group plugin-example")
    ]
    return ep.load()


@pytest.fixture
def listed(example):
    """The plugin's view and tools as ``tools/list`` and ``resources/list`` show them."""
    example.views()  # registers once per process, as the server does
    apps = build_apps(SimpleNamespace())  # ty: ignore[invalid-argument-type]
    tools = {b.kwargs.get("name") or b.fn.__name__: b for b in apps.tools()}
    views = {str(r.resource.uri): r.resource for r in apps.resources()}
    return tools, views


def test_off_until_enabled(example, monkeypatch):
    monkeypatch.delenv("EXAMPLE_PLUGIN_ENABLED", raising=False)
    assert example.available(None) is False
    monkeypatch.setenv("EXAMPLE_PLUGIN_ENABLED", "true")
    assert example.available(None) is True


def test_its_tools_belong_to_its_view(example, listed):
    tools, views = listed
    assert {"example_home", "example_ping"} <= tools.keys()
    assert VIEW in views
    assert views[VIEW].meta["nextcloud-mcp/scopes"] == ["example.read"]
    assert example.scopes == {"example.read"}


async def test_it_registers_no_plain_tool(example):
    mcp = MCPServer("t")
    example.register_tools(mcp)
    assert await mcp.list_tools() == []


def test_the_launch_tool_opens_the_view(listed):
    tools, _ = listed
    meta = tools["example_home"].meta
    assert meta["ui"] == {"resourceUri": VIEW}
    assert meta["nextcloud-mcp/launch"] == {
        "placement": "navigation",
        "label": "Example",
        "icon": "puzzle-outline",
    }
    assert meta["nextcloud-mcp/scopes"] == ["example.read"]
    assert meta["nextcloud-mcp/effect"] == "read"
    assert "nextcloud-mcp/views" not in meta


def test_ping_is_called_by_the_view_without_opening_it(listed):
    tools, _ = listed
    ping = tools["example_ping"]
    assert ping.meta == {
        "nextcloud-mcp/scopes": ["example.read"],
        "nextcloud-mcp/effect": "read",
        "nextcloud-mcp/views": [VIEW],
    }
    assert ping.kwargs["annotations"].read_only_hint is True
    assert "visibility" not in ping.kwargs  # model-visible: the default


def test_the_page_calls_ping(listed):
    _, views = listed
    html = views[VIEW].text
    assert 'callTool("example_ping"' in html
    assert 'src="../_shared/' not in html  # inlined as served
