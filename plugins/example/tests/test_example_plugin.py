"""The example plugin, installed with ``--group plugin-example``."""

from importlib.metadata import entry_points

import pytest
from mcp.server.mcpserver import MCPServer

pytestmark = pytest.mark.unit


@pytest.fixture
def example():
    """The plugin as the server finds it: through its entry point."""
    (ep,) = entry_points(group="nextcloud_mcp_server.plugins", name="example") or [
        pytest.fail("install it: uv sync --group plugin-example")
    ]
    return ep.load()


def test_off_until_enabled(example, monkeypatch):
    monkeypatch.delenv("EXAMPLE_PLUGIN_ENABLED", raising=False)
    assert example.available(None) is False
    monkeypatch.setenv("EXAMPLE_PLUGIN_ENABLED", "true")
    assert example.available(None) is True


async def test_registers_its_namespaced_tool(example):
    mcp = MCPServer("t")
    example.register_tools(mcp)
    (tool,) = await mcp.list_tools()
    assert tool.name == "example_ping"
    assert example.scopes == {"example.read"}
