"""An example plugin: a page, its launch tool and one tool behind its own scope
(ADR-044), and a change a person must confirm (ADR-047).

Everything it adds is named after the plugin (view ``ui://example/…``, tools
``example_…``, scope ``example.…``), and it imports the server only through
``plugin_api``. The view and its tools live in ``home_view``, imported only once
the plugin is available.
"""

from mcp.server.mcpserver import MCPServer
from pydantic import BaseModel

from nextcloud_mcp_server.plugin_api import Plugin, Settings, plugin_setting


class ExampleSettings(BaseModel):
    """``EXAMPLE_PLUGIN_ENABLED``, from the env or the settings file."""

    example_plugin_enabled: bool = False


def available(settings: Settings) -> bool:
    raw = plugin_setting("EXAMPLE_PLUGIN_ENABLED")
    values = {} if raw is None else {"example_plugin_enabled": raw}
    return ExampleSettings.model_validate(values).example_plugin_enabled


def register_tools(_mcp: MCPServer) -> None:
    """Nothing: its tools belong to the view and register with it."""


def views() -> None:
    from nextcloud_mcp_example import home_view  # noqa: F401, PLC0415


plugin = Plugin(
    name="example",
    available=available,
    register_tools=register_tools,
    views=views,
    scopes=frozenset({"example.read", "example.write"}),
)
