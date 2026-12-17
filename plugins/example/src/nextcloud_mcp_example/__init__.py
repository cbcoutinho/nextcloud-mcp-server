"""An example plugin: one opt-in tool and one navigation view, behind its own
scope (ADR-044).

Everything it adds is named after the plugin (tool ``example_…``, scope
``example.…``), and it imports the server only through ``plugin_api``.
"""

from mcp.server.mcpserver import MCPServer
from mcp.types import ToolAnnotations
from pydantic import BaseModel

from nextcloud_mcp_server.plugin_api import (
    BaseResponse,
    Plugin,
    Settings,
    plugin_setting,
    require_scopes,
)


class ExampleSettings(BaseModel):
    """``EXAMPLE_PLUGIN_ENABLED``, from the env or the settings file."""

    example_plugin_enabled: bool = False


def available(settings: Settings) -> bool:
    raw = plugin_setting("EXAMPLE_PLUGIN_ENABLED")
    values = {} if raw is None else {"example_plugin_enabled": raw}
    return ExampleSettings.model_validate(values).example_plugin_enabled


class PingResponse(BaseResponse):
    reply: str


def register_tools(mcp: MCPServer) -> None:
    @mcp.tool(
        title="Example Ping",
        annotations=ToolAnnotations(read_only_hint=True, open_world_hint=False),
    )
    @require_scopes("example.read")
    async def example_ping() -> PingResponse:
        """Answer "pong": shows the example plugin is installed and enabled."""
        return PingResponse(reply="pong")


def _views() -> None:
    # Imported here: registering is an explicit step, so register_plugin_views
    # sees the view arrive during this call and gates it on ``available``.
    from nextcloud_mcp_example.view import register  # noqa: PLC0415

    register()


plugin = Plugin(
    name="example",
    available=available,
    register_tools=register_tools,
    views=_views,
    scopes=frozenset({"example.read"}),
)
