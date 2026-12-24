"""``ui://example/home.html``: a page in the host's navigation that calls
``example_ping``.

``example_home`` is the launch tool: it opens the page. ``example_ping`` is a
view-callable tool (``opens_view=False``): the page calls it, and when the
model calls it a host shows its reply without opening the page.
"""

from pathlib import Path

from mcp.types import ToolAnnotations

from nextcloud_mcp_server.plugin_api import (
    BaseResponse,
    app_tool,
    inline_shared,
    register_view,
)

_VIEW_FILE = Path(__file__).with_name("home_view.html")

URI = register_view(
    "ui://example/home.html",
    lambda: inline_shared(_VIEW_FILE.read_text()),
    title="Example",
)


class HomeResponse(BaseResponse):
    message: str


class PingResponse(BaseResponse):
    reply: str


@app_tool(
    URI,
    "example.read",
    effect="read",
    title="Example",
    annotations=ToolAnnotations(open_world_hint=False),
    launch={"placement": "navigation", "label": "Example", "icon": "puzzle-outline"},
)
async def example_home() -> HomeResponse:
    """Open the example plugin's page."""
    return HomeResponse(message="The example plugin is installed and enabled.")


@app_tool(
    URI,
    "example.read",
    effect="read",
    opens_view=False,
    title="Example Ping",
    annotations=ToolAnnotations(open_world_hint=False),
)
async def example_ping() -> PingResponse:
    """Answer "pong": shows the example plugin is installed and enabled."""
    return PingResponse(reply="pong")
