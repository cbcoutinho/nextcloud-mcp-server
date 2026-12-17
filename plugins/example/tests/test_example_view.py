"""The example plugin's navigation view (ADR-044 §3)."""

import re
from types import SimpleNamespace
from unittest.mock import patch

import pytest
from mcp.server.mcpserver import MCPServer
from nextcloud_mcp_example import view

from nextcloud_mcp_server.apps import _VIEWS as REGISTRY
from nextcloud_mcp_server.apps import LAUNCH_META_KEY, build_apps

pytestmark = pytest.mark.unit

BOUND = {"example_open_echo", "example_echo"}


@pytest.fixture
def server():
    """Only the example view, registered for this test and removed after."""
    with patch.dict(REGISTRY, {}, clear=True):
        view.register()
        apps = build_apps(SimpleNamespace(vector_sync_enabled=False))  # ty: ignore[invalid-argument-type]
        yield MCPServer("t", extensions=[apps])


async def test_a_host_finds_a_navigation_launch_tool(server):
    assert view.VIEW_URI in {str(r.uri) for r in await server.list_resources()}
    tools = {
        t.name: t
        for t in await server.list_tools()
        if (t.meta or {}).get("ui", {}).get("resourceUri") == view.VIEW_URI
    }
    assert set(tools) == BOUND
    launch = tools["example_open_echo"].meta[LAUNCH_META_KEY]
    assert launch == {
        "placement": "navigation",
        "label": "Example",
        "icon": "puzzle-outline",
    }
    assert tools["example_echo"].meta["ui"]["visibility"] == ["app"]
    assert LAUNCH_META_KEY not in tools["example_echo"].meta


async def test_the_page_calls_only_this_views_tools(server):
    """A host relays a view's calls only to its own tools."""
    (content,) = await server.read_resource(view.VIEW_URI)
    assert set(re.findall(r'callTool\("([a-z_]+)"', content.content)) == {
        "example_echo"
    }
    assert '<script src="../_shared/' not in content.content  # the bridge is inlined


def test_the_page_reaches_the_docker_image():
    """.dockerignore is a whitelist; without the page the server fails to start."""
    from fnmatch import fnmatch
    from pathlib import Path

    root = Path(__file__).resolve().parents[3]
    keep = [
        line[1:]
        for line in (root / ".dockerignore").read_text().splitlines()
        if line.startswith("!")
    ]
    # The source tree's copy: CI installs the plugin non-editable.
    source = root / "plugins/example/src/nextcloud_mcp_example/view.html"
    assert source.is_file(), source
    page = source.relative_to(root).as_posix()
    # shortcut: fnmatch approximates Docker's pattern matching; fine for these globs.
    assert any(fnmatch(page, k) for k in keep), page
