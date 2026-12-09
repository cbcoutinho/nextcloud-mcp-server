"""A minimal plugin exercising every ``Plugin`` member (ADR-044 §8): one view
with its launch tool, one plain tool and one scope. Imports only
``plugin_api``, as a real plugin must."""

from mcp.server.mcpserver import MCPServer
from mcp.types import CallToolResult, TextContent, ToolAnnotations

from nextcloud_mcp_server.plugin_api import Plugin, app_tool, register_view

VIEW_URI = "ui://example/hello.html"


def _views() -> None:
    register_view(VIEW_URI, lambda: "<!doctype html><p>Hello</p>", title="Example view")

    @app_tool(
        VIEW_URI,
        "example.read",
        title="Open Example",
        effect="read",
        launch={"placement": "navigation", "label": "Example", "icon": "puzzle"},
    )
    async def example_open() -> CallToolResult:
        """Open the example view."""
        return CallToolResult(content=[TextContent(type="text", text="opened")])


def _register_tools(mcp: MCPServer) -> None:
    @mcp.tool(
        title="Example Ping",
        annotations=ToolAnnotations(read_only_hint=True, open_world_hint=False),
    )
    async def example_ping() -> str:
        """Answer pong."""
        return "pong"


plugin = Plugin(
    name="example",
    available=lambda settings: True,
    views=_views,
    register_tools=_register_tools,
    scopes=frozenset({"example.read"}),
)
