"""``ui://example/home.html``: a page in the host's navigation that calls
``example_ping``.

``example_home`` is the launch tool: it opens the page. ``example_ping`` is a
view-callable tool (``opens_view=False``): the page calls it, and when the
model calls it a host shows its reply without opening the page.

``example_prepare_greeting`` and ``example_apply_greeting`` show a change a
person must confirm (``person=True``, ADR-047).
"""

import hashlib
from pathlib import Path

from mcp.server.mcpserver import Context
from mcp.server.mcpserver.exceptions import ToolError
from mcp.types import ToolAnnotations

from nextcloud_mcp_server.plugin_api import (
    BaseResponse,
    app_tool,
    get_client,
    inline_shared,
    mint_approval,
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


# --- A change a person must confirm (ADR-047) -------------------------------
#
# The page asks example_prepare_greeting for the next greeting, shows it, and
# calls example_apply_greeting with the token it got. That tool is
# person=True: it runs only after the person accepted the Astrolabe host
# dialog, which shows the summary minted here, never text from the page. Any
# other caller, an MCP client holding a valid token included, is refused.

# Invented greetings; the plugin keeps the current one per user, in memory.
_GREETINGS = ("Hello", "Good morning", "Good evening")
_current: dict[str, str] = {}


def _digest(greeting: str) -> str:
    return hashlib.sha256(greeting.encode()).hexdigest()


class GreetingPrepared(BaseResponse):
    greeting: str
    summary: str
    approval: str


class GreetingApplied(BaseResponse):
    greeting: str


@app_tool(
    URI,
    "example.write",
    effect="record",
    title="Example Prepare Greeting",
    annotations=ToolAnnotations(open_world_hint=False),
    visibility=["app"],
)
async def example_prepare_greeting(ctx: Context) -> GreetingPrepared:
    """Propose the next example greeting, with an approval token to apply it."""
    user = (await get_client(ctx)).username
    now = _current.get(user, _GREETINGS[0])
    greeting = _GREETINGS[(_GREETINGS.index(now) + 1) % len(_GREETINGS)]
    # Written here from what this tool chose, never from client arguments.
    summary = f'Change the example greeting to "{greeting}"'
    token = await mint_approval(
        user, "example_apply_greeting", _digest(greeting), summary
    )
    return GreetingPrepared(greeting=greeting, summary=summary, approval=token)


@app_tool(
    URI,
    "example.write",
    effect="in_place",
    approval=True,
    person=True,
    title="Example Apply Greeting",
    annotations=ToolAnnotations(open_world_hint=False),
    visibility=["app"],
)
async def example_apply_greeting(
    ctx: Context, greeting: str, approval: str
) -> GreetingApplied:
    """Apply the greeting a person confirmed. ``approval`` arrives as the digest
    the token approved, and must match the greeting asked for."""
    if approval != _digest(greeting):
        raise ToolError("Not changed: this is not the greeting you confirmed.")
    _current[(await get_client(ctx)).username] = greeting
    return GreetingApplied(greeting=greeting)
