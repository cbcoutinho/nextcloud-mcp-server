"""The example plugin, installed with ``--group plugin-example``."""

from importlib.metadata import entry_points
from types import SimpleNamespace

import pytest
from mcp.server.mcpserver import MCPServer

from nextcloud_mcp_server.apps import build_apps

pytestmark = pytest.mark.unit

VIEW = "ui://example/home.html"


@pytest.fixture
def example():
    """The plugin as the server finds it: through its entry point."""
    (ep,) = entry_points(group="nextcloud_mcp_server.plugins", name="example") or [
        pytest.fail("install it: uv sync --group plugin-example")
    ]
    return ep.load()


@pytest.fixture
def listed(example):
    """The plugin's view and tools as ``tools/list`` and ``resources/list`` show them."""
    example.views()  # registers once per process, as the server does
    apps = build_apps(SimpleNamespace())  # ty: ignore[invalid-argument-type]
    tools = {b.kwargs.get("name") or b.fn.__name__: b for b in apps.tools()}
    views = {str(r.resource.uri): r.resource for r in apps.resources()}
    return tools, views


def test_off_until_enabled(example, monkeypatch):
    monkeypatch.delenv("EXAMPLE_PLUGIN_ENABLED", raising=False)
    assert example.available(None) is False
    monkeypatch.setenv("EXAMPLE_PLUGIN_ENABLED", "true")
    assert example.available(None) is True


def test_its_tools_belong_to_its_view(example, listed):
    tools, views = listed
    assert {"example_home", "example_ping"} <= tools.keys()
    assert VIEW in views
    assert views[VIEW].meta["nextcloud-mcp/scopes"] == [
        "example.read",
        "example.write",
    ]
    assert example.scopes == {"example.read", "example.write"}


async def test_it_registers_no_plain_tool(example):
    mcp = MCPServer("t")
    example.register_tools(mcp)
    assert await mcp.list_tools() == []


def test_the_launch_tool_opens_the_view(listed):
    tools, _ = listed
    meta = tools["example_home"].meta
    assert meta["ui"] == {"resourceUri": VIEW}
    assert meta["nextcloud-mcp/launch"] == {
        "placement": "navigation",
        "label": "Example",
        "icon": "puzzle-outline",
    }
    assert meta["nextcloud-mcp/scopes"] == ["example.read"]
    assert meta["nextcloud-mcp/effect"] == "read"
    assert "nextcloud-mcp/views" not in meta


def test_ping_is_called_by_the_view_without_opening_it(listed):
    tools, _ = listed
    ping = tools["example_ping"]
    assert ping.meta == {
        "nextcloud-mcp/scopes": ["example.read"],
        "nextcloud-mcp/effect": "read",
        "nextcloud-mcp/views": [VIEW],
    }
    assert ping.kwargs["annotations"].read_only_hint is True
    assert "visibility" not in ping.kwargs  # model-visible: the default


def test_the_page_calls_ping(listed):
    _, views = listed
    html = views[VIEW].text
    assert 'callTool("example_ping"' in html
    assert 'src="../_shared/' not in html  # inlined as served


def test_the_greeting_tools_are_for_the_page_and_apply_needs_a_person(listed):
    tools, _ = listed
    prepare = tools["example_prepare_greeting"]
    apply = tools["example_apply_greeting"]
    assert prepare.meta["nextcloud-mcp/effect"] == "record"
    assert "nextcloud-mcp/person" not in prepare.meta
    assert apply.meta["nextcloud-mcp/effect"] == "in_place"
    assert apply.meta["nextcloud-mcp/person"] is True
    assert apply.kwargs["annotations"].destructive_hint is True


@pytest.fixture
async def page(tmp_path, monkeypatch, example):
    """The greeting tools as the Astrolabe host page calls them, with a fake
    Astrolabe that confirms what ``confirm`` names."""
    from nextcloud_mcp_server.apps import approvals
    from nextcloud_mcp_server.auth import storage
    from nextcloud_mcp_server.auth.storage import RefreshTokenStorage

    example.views()
    from nextcloud_mcp_example import home_view

    shared = RefreshTokenStorage(db_path=str(tmp_path / "server.db"))
    await shared.initialize()
    monkeypatch.setattr(storage, "_shared_instance", shared)
    # Scopes are not under test: run require_scopes in BasicAuth mode.
    monkeypatch.setattr(
        "nextcloud_mcp_server.auth.scope_authorization.get_settings",
        lambda: SimpleNamespace(enable_login_flow=False),
    )
    user = SimpleNamespace(username="alice")

    async def get_client(ctx):
        return user

    monkeypatch.setattr(approvals, "get_client", get_client)
    monkeypatch.setattr(home_view, "get_client", get_client)
    monkeypatch.setattr(approvals, "client_supports_apps", lambda ctx: True)
    monkeypatch.setattr(
        approvals,
        "get_settings",
        lambda: SimpleNamespace(
            nextcloud_host="http://nc.test", oidc_client_id="c", oidc_client_secret="s"
        ),
    )
    confirmed: set[str] = set()

    async def consume(user_id, tool, token_hash):
        return 1 if token_hash in confirmed else None

    monkeypatch.setattr(
        approvals,
        "_astrolabe",
        lambda *a: SimpleNamespace(consume_approval_confirmation=consume),
    )
    return home_view, confirmed


async def test_a_confirmed_greeting_is_applied(page):
    import hashlib

    view, confirmed = page
    prepared = await view.example_prepare_greeting("ctx")
    assert prepared.summary == f'Change the example greeting to "{prepared.greeting}"'
    confirmed.add(hashlib.sha256(prepared.approval.encode()).hexdigest())
    applied = await view.example_apply_greeting(
        "ctx", prepared.greeting, prepared.approval
    )
    assert applied.greeting == prepared.greeting


async def test_an_unconfirmed_greeting_is_refused(page):
    from mcp.server.mcpserver.exceptions import ToolError

    view, _ = page
    prepared = await view.example_prepare_greeting("ctx")
    with pytest.raises(ToolError, match="a person must confirm"):
        await view.example_apply_greeting("ctx", prepared.greeting, prepared.approval)
