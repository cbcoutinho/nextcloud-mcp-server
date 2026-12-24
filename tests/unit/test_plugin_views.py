"""Plugins contribute MCP App views, namespaced by the plugin's name, and launch
tools publish ``nextcloud-mcp/launch`` (ADR-044 §2, §3)."""

from dataclasses import replace

import pytest
from mcp.server.mcpserver import MCPServer
from mcp.types import CallToolResult
from pydantic import ValidationError

from nextcloud_mcp_server import apps, plugins
from nextcloud_mcp_server.apps import (
    LAUNCH_META_KEY,
    app_tool,
    build_apps,
    register_core_views,
    register_view,
)
from nextcloud_mcp_server.config import get_settings
from nextcloud_mcp_server.plugins import (
    Plugin,
    load_plugins,
    register_plugin_tools,
    register_plugin_views,
)
from tests.support import example_plugin

pytestmark = pytest.mark.unit


@pytest.fixture(autouse=True)
def _isolated_registries(monkeypatch):
    """Views register process-wide: restore core's after each test."""
    register_core_views()
    saved = {uri: (v, list(v.tools), v.enabled) for uri, v in apps._VIEWS.items()}
    monkeypatch.setattr(plugins, "_VIEW_TOOLS", {})
    load_plugins.cache_clear()
    yield
    apps._VIEWS.clear()
    for uri, (view, tools, enabled) in saved.items():
        view.tools[:] = tools
        view.enabled = enabled
        apps._VIEWS[uri] = view
    load_plugins.cache_clear()


def _installed(monkeypatch, *installed: Plugin) -> None:
    monkeypatch.setattr(plugins, "load_plugins", lambda: installed)


def _server(settings) -> MCPServer:
    mcp = MCPServer("test", extensions=[build_apps(settings)])
    register_plugin_tools(mcp, settings)
    return mcp


def _plugin(name: str, views=lambda: None, register_tools=lambda mcp: None) -> Plugin:
    return Plugin(
        name=name,
        available=lambda s: True,
        views=views,
        register_tools=register_tools,
    )


async def _noop() -> CallToolResult:
    return CallToolResult(content=[])


async def test_plugin_views_and_tools_are_listed(monkeypatch):
    _installed(monkeypatch, example_plugin.plugin)
    settings = get_settings()
    register_plugin_views(settings)
    mcp = _server(settings)

    resources = {str(r.uri) for r in await mcp.list_resources()}
    assert example_plugin.VIEW_URI in resources
    tools = {t.name: t for t in await mcp.list_tools()}
    assert {"example_open", "example_ping"} <= tools.keys()
    meta = tools["example_open"].meta or {}
    assert meta[LAUNCH_META_KEY] == {
        "placement": "navigation",
        "label": "Example",
        "icon": "puzzle",
    }
    assert meta["nextcloud-mcp/scopes"] == ["example.read"]


def test_plugin_views_are_registered_before_the_extension_is_built(monkeypatch):
    """_app_extensions runs each plugin's views hook before build_apps."""
    from nextcloud_mcp_server.app import _app_extensions

    _installed(monkeypatch, example_plugin.plugin)
    (extension,) = _app_extensions(get_settings())
    assert example_plugin.VIEW_URI in {
        str(r.resource.uri) for r in extension.resources()
    }


def test_a_plugin_views_hook_runs_once_per_process(monkeypatch):
    _installed(monkeypatch, example_plugin.plugin)
    register_plugin_views(get_settings())
    register_plugin_views(get_settings())  # a second server: no re-registration


def test_core_launch_tools_publish_their_placement():
    settings = get_settings()
    tools = {
        binding.kwargs.get("name") or binding.fn.__name__: binding.meta
        for binding in build_apps(settings).tools()
    }
    assert tools["open_document"][LAUNCH_META_KEY]["placement"] == "file_action"
    record = tools["open_record"][LAUNCH_META_KEY]
    assert record["placement"] == "record_action"
    assert "note" in record["applies_to"]["doc_types"]
    # Tools a host must not offer as entry points carry no launch key.
    assert LAUNCH_META_KEY not in tools["read_document_chunks"]


def test_an_unavailable_plugin_view_is_not_served_later(monkeypatch):
    """Views register once per process: a later server built with settings
    under which the plugin is unavailable must not serve them."""
    available = {"on": True}
    gated = replace(example_plugin.plugin, available=lambda s: available["on"])
    _installed(monkeypatch, gated)
    register_plugin_views(get_settings())
    available["on"] = False
    uris = {str(r.resource.uri) for r in build_apps(get_settings()).resources()}
    assert example_plugin.VIEW_URI not in uris


# --- Namespace rules: each violation fails startup, naming the plugin ---------


def test_a_view_outside_the_plugin_namespace_fails(monkeypatch):
    def views():
        register_view("ui://nextcloud-mcp/sneaky.html", lambda: "", title="x")

    _installed(monkeypatch, _plugin("bad", views))
    with pytest.raises(ValueError, match=r"'bad'.*not under 'ui://bad/'"):
        register_plugin_views(get_settings())


def test_a_view_tool_outside_the_plugin_namespace_fails(monkeypatch):
    def views():
        uri = register_view("ui://bad/v.html", lambda: "", title="x")
        app_tool(uri, "bad.read", effect="read", name="open_thing")(_noop)

    _installed(monkeypatch, _plugin("bad", views))
    with pytest.raises(ValueError, match=r"'open_thing' does not start with 'bad_'"):
        register_plugin_views(get_settings())


def test_adding_a_tool_to_a_core_view_fails(monkeypatch):
    def views():
        app_tool(
            "ui://nextcloud-mcp/document-viewer.html",
            "files.read",
            effect="read",
            name="bad_peek",
        )(_noop)

    _installed(monkeypatch, _plugin("bad", views))
    with pytest.raises(ValueError, match="which it doesn't own"):
        register_plugin_views(get_settings())


def test_marking_a_tool_for_a_core_view_fails(monkeypatch):
    """opens_view=False names views too: a plugin marks a tool only for its own."""

    def views():
        uri = register_view("ui://bad/v.html", lambda: "", title="x")
        app_tool(
            (uri, "ui://nextcloud-mcp/document-viewer.html"),
            "bad.read",
            effect="read",
            opens_view=False,
            name="bad_peek",
        )(_noop)

    _installed(monkeypatch, _plugin("bad", views))
    with pytest.raises(ValueError, match="document-viewer.html'.*which it doesn't own"):
        register_plugin_views(get_settings())


def test_marking_a_tool_for_another_plugins_view_fails(monkeypatch):
    def views():
        app_tool(
            example_plugin.VIEW_URI,
            "bad.read",
            effect="read",
            opens_view=False,
            name="bad_peek",
        )(_noop)

    _installed(monkeypatch, example_plugin.plugin, _plugin("bad", views))
    with pytest.raises(ValueError, match="'bad'.*which it doesn't own"):
        register_plugin_views(get_settings())


def test_a_plain_tool_outside_the_plugin_namespace_fails(monkeypatch):
    def register_tools(mcp):
        mcp.tool(name="ping")(_noop)

    _installed(monkeypatch, _plugin("bad", register_tools=register_tools))
    with pytest.raises(ValueError, match=r"'bad'.*\['ping'\].*'bad_'"):
        register_plugin_tools(MCPServer("t"), get_settings())


def test_a_plugin_name_prefixing_a_core_tool_fails(monkeypatch):
    mcp = MCPServer("t")
    mcp.tool(name="nc_notes_get_note")(_noop)
    _installed(monkeypatch, _plugin("nc"))
    with pytest.raises(ValueError, match=r"'nc_' prefixes core tools"):
        register_plugin_tools(mcp, get_settings())


def test_overlapping_plugin_names_fail(monkeypatch):
    from importlib.metadata import EntryPoint

    monkeypatch.setattr(plugins, "_A", _plugin("ex"), raising=False)
    monkeypatch.setattr(plugins, "_B", _plugin("ex_tra"), raising=False)
    eps = [
        EntryPoint(name=n, value=f"nextcloud_mcp_server.plugins:{v}", group="g")
        for n, v in (("a", "_A"), ("b", "_B"))
    ]
    monkeypatch.setattr(plugins, "entry_points", lambda group: eps)
    with pytest.raises(ValueError, match="overlaps plugin 'ex'"):
        load_plugins()


# --- nextcloud-mcp/launch validation --------------------------------------------


@pytest.mark.parametrize(
    "launch",
    [
        {"placement": "navigation", "label": "x" * 41, "icon": "puzzle"},
        {"placement": "navigation", "label": "<b>Hi</b>", "icon": "puzzle"},
        {"placement": "navigation", "label": "Hi", "icon": "https://e.x/i.svg"},
        {"placement": "sidebar", "label": "Hi", "icon": "puzzle"},
        {
            "placement": "file_action",
            "label": "Hi",
            "icon": "puzzle",
            "applies_to": {"doc_types": ["note"]},
        },
    ],
    ids=["long-label", "markup-label", "url-icon", "unknown-placement", "wrong-filter"],
)
def test_invalid_launch_is_refused(launch):
    uri = register_view("ui://t/v.html", lambda: "", title="t")
    with pytest.raises(ValidationError):
        app_tool(uri, "files.read", effect="read", launch=launch)


@pytest.mark.parametrize(
    ("placement", "ok"),
    [("navigation", False), ("file_action", True), ("record_action", False)],
)
def test_a_launch_tool_requires_only_what_a_host_passes(placement, ok):
    uri = register_view("ui://t/v.html", lambda: "", title="t")
    launch = {"placement": placement, "label": "Open", "icon": "puzzle"}

    async def needs_file_id(file_id: int, page: int = 1) -> CallToolResult:
        return CallToolResult(content=[])

    decorate = app_tool(uri, "files.read", effect="read", launch=launch)
    if ok:
        decorate(needs_file_id)
    else:
        with pytest.raises(ValueError, match="may require only"):
            decorate(needs_file_id)
