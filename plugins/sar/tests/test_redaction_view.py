"""SAR's redaction viewer: a host finds it from tools/list (ADR-044 §3, §7)."""

import re

import pytest
from mcp.server.mcpserver import MCPServer
from nextcloud_mcp_sar import redaction_view, sar_settings

from nextcloud_mcp_server import apps, plugins
from nextcloud_mcp_server.apps import LAUNCH_META_KEY, build_apps, register_core_views
from nextcloud_mcp_server.config import get_settings
from nextcloud_mcp_server.plugins import load_plugins, register_plugin_views

pytestmark = pytest.mark.unit


@pytest.fixture
def server(monkeypatch):
    settings = get_settings()
    # What SAR needs: the index, and the gateway that detects names.
    monkeypatch.setattr(settings, "vector_sync_enabled", True)
    monkeypatch.setattr(settings, "embedding_gateway_url", "http://gw")
    monkeypatch.setenv("SAR_ENABLED", "true")
    sar_settings.cache_clear()
    load_plugins.cache_clear()
    register_core_views()
    saved = dict(apps._VIEWS)
    monkeypatch.setattr(plugins, "_VIEW_TOOLS", {})
    try:
        register_plugin_views(settings)
        yield MCPServer("t", extensions=[build_apps(settings)])
    finally:
        apps._VIEWS.clear()
        apps._VIEWS.update(saved)
        sar_settings.cache_clear()
        load_plugins.cache_clear()


async def test_the_view_and_its_tools_are_listed(server):
    assert redaction_view.VIEW_URI in {
        str(r.uri) for r in await server.list_resources()
    }
    bound = {
        t.name: t.meta or {}
        for t in await server.list_tools()
        if (t.meta or {}).get("ui", {}).get("resourceUri") == redaction_view.VIEW_URI
    }
    assert set(bound) == {name for name, _ in redaction_view.TOOLS.values()}
    launch = {n for n, m in bound.items() if LAUNCH_META_KEY in m}
    assert launch == {"sar_open_redaction"}
    assert bound["sar_open_redaction"][LAUNCH_META_KEY]["applies_to"] == {
        "mime_types": ["application/pdf"]
    }
    # Same scopes as core's tools: saving a copy still needs files.write.
    assert bound["sar_apply_changes"]["nextcloud-mcp/scopes"] == [
        "files.read",
        "files.write",
    ]


async def test_the_page_calls_only_this_views_tools(server):
    (content,) = await server.read_resource(redaction_view.VIEW_URI)
    called = set(re.findall(r'callTool\("([a-z_]+)"', content.content))
    assert called == {name for name, _ in redaction_view.TOOLS.values()}
