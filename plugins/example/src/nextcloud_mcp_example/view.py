"""The example plugin's view: a navigation entry with one app-only tool.

It is the smallest plugin view a host can open from its navigation (ADR-044
§3): ``example_open_echo`` is the launch tool and takes no argument, and
``example_echo`` takes one that is not a file id. Registered from the plugin's
``views`` hook, so the plugin's availability gates both.
"""

from pathlib import Path

from pydantic import Field

from nextcloud_mcp_server.plugin_api import (
    BaseResponse,
    app_tool,
    inline_shared,
    register_view,
)

VIEW_URI = "ui://example/echo.html"
LAUNCH = {"placement": "navigation", "label": "Example", "icon": "puzzle-outline"}
_VIEW_FILE = Path(__file__).with_name("view.html")


class OpenEchoResponse(BaseResponse):
    greeting: str


class EchoResponse(BaseResponse):
    echo: str


async def example_open_echo() -> OpenEchoResponse:
    """Open the example plugin's echo view."""
    return OpenEchoResponse(greeting="Hello from the example plugin")


async def example_echo(text: str = Field(max_length=200)) -> EchoResponse:
    """Repeat ``text``: the example view's app-only tool."""
    return EchoResponse(echo=text)


def _html() -> str:
    return inline_shared(_VIEW_FILE.read_text())


def register() -> None:
    register_view(VIEW_URI, _html, title="Example")
    app_tool(
        VIEW_URI, "example.read", effect="read", launch=LAUNCH, title="Example: open"
    )(example_open_echo)
    app_tool(
        VIEW_URI,
        "example.read",
        effect="read",
        title="Example: echo",
        visibility=["app"],
    )(example_echo)
