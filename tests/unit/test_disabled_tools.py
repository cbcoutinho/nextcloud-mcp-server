"""MCP_DISABLED_TOOLS: operator-removed tools are gone for every caller.

Covers the removal helper through an in-process MCP client, and the wiring in
both transports (``get_app()``, ``get_stdio_mcp()``) driven from the
environment, including MCP App tools and the OAuth per-token scope filter.
"""

import logging

import anyio
import pytest
from mcp.client import Client
from mcp.server.auth.middleware.auth_context import auth_context_var
from mcp.server.auth.middleware.bearer_auth import AuthenticatedUser
from mcp.server.auth.provider import AccessToken
from mcp.server.auth.settings import AuthSettings
from mcp.server.mcpserver.exceptions import ToolError

import nextcloud_mcp_server.app as app_module
from nextcloud_mcp_server.auth.scope_authorization import (
    discover_all_scopes,
    require_scopes,
)
from nextcloud_mcp_server.config import _reload_config, get_settings
from nextcloud_mcp_server.errors import NextcloudMCPServer
from nextcloud_mcp_server.server.disabled_tools import (
    parse_tool_names,
    remove_disabled_tools,
)
from nextcloud_mcp_server.stdio import get_stdio_mcp

pytestmark = pytest.mark.unit

LOGGER = "nextcloud_mcp_server.server.disabled_tools"


async def widget_read() -> str:
    """Read a widget."""
    return "read"


async def widget_write() -> str:
    """Write a widget."""
    return "written"


async def widget_delete() -> str:
    """Delete a widget."""
    return "deleted"


def _server(*, scoped: bool = True) -> NextcloudMCPServer:
    """Three sibling tools; ``scoped`` adds the per-tool @require_scopes."""
    mcp = NextcloudMCPServer("disabled-tools-test")
    for fn, scope in (
        (widget_read, "widgets.read"),
        (widget_write, "widgets.write"),
        (widget_delete, "widgets.delete"),
    ):
        mcp.tool()(require_scopes(scope)(fn) if scoped else fn)
    return mcp


@pytest.fixture
def env(monkeypatch):
    """Set env vars, then restore both os.environ and the dynaconf cache."""

    def _set(**values: str) -> None:
        monkeypatch.delenv("MCP_DEPLOYMENT_MODE", raising=False)
        for key, value in values.items():
            monkeypatch.setenv(key, value)
        _reload_config()

    yield _set
    # Undo first: monkeypatch's own teardown runs after this one, so reloading
    # without it would cache the test's values for the next test.
    monkeypatch.undo()
    _reload_config()


def _capture_mcp(monkeypatch, module) -> dict:
    """Spy on the transport's call to remove_disabled_tools to reach its server."""
    seen: dict = {}

    def spy(mcp, raw):
        seen["mcp"] = mcp
        return remove_disabled_tools(mcp, raw)

    monkeypatch.setattr(module, "remove_disabled_tools", spy)
    return seen


def _names(mcp) -> set[str]:
    return {tool.name for tool in mcp._tool_manager.list_tools()}


@pytest.mark.parametrize(
    "raw",
    [
        "a, b",
        "a,b",
        " a , , b ,a, ",
        '["a", "b"]',
        "['a','b','a']",
        ["a", "b"],
        ["a", " ", "b", "a"],
    ],
)
def test_parse_accepts_both_spellings(raw):
    assert parse_tool_names(raw) == ["a", "b"]


@pytest.mark.parametrize("raw", [None, "", "  ", "[]", [], ","])
def test_parse_empty_means_nothing_disabled(raw):
    assert parse_tool_names(raw) == []


async def test_disabled_tool_not_listed_nor_callable_sibling_still_is():
    # Unscoped: with no token on the in-process session, scoped tools refuse.
    mcp = _server(scoped=False)
    remove_disabled_tools(mcp, "widget_delete")

    async with Client(mcp) as client:
        listed = {tool.name for tool in (await client.list_tools()).tools}
        assert "widget_delete" not in listed
        assert {"widget_read", "widget_write"} <= listed

        sibling = await client.call_tool("widget_write", {})
        assert sibling.is_error is False, sibling.content

        removed = await client.call_tool("widget_delete", {})
    assert removed.is_error is True
    assert "Unknown tool" in str(removed.content)


def test_unknown_name_warns_and_others_still_removed(caplog):
    mcp = _server()
    with caplog.at_level(logging.INFO, logger=LOGGER):
        removed = remove_disabled_tools(
            mcp, "widget_delete, no_such_tool, widget_write"
        )

    assert removed == ["widget_delete", "widget_write"]
    assert _names(mcp) == {"widget_read"}
    warnings = [r for r in caplog.records if r.levelno == logging.WARNING]
    assert len(warnings) == 1
    assert "no_such_tool" in warnings[0].getMessage()
    infos = [r.getMessage() for r in caplog.records if r.levelno == logging.INFO]
    assert any("widget_delete" in m and "widget_write" in m for m in infos)


def test_empty_setting_changes_nothing():
    mcp = _server()
    assert remove_disabled_tools(mcp, "") == []
    assert _names(mcp) == {"widget_read", "widget_write", "widget_delete"}


def test_scope_used_only_by_disabled_tools_not_advertised():
    mcp = _server()
    assert "widgets.delete" in discover_all_scopes(mcp)

    remove_disabled_tools(mcp, ["widget_delete"])

    scopes = discover_all_scopes(mcp)
    assert "widgets.delete" not in scopes
    assert {"widgets.read", "widgets.write"} <= set(scopes)


def test_setting_read_from_environment_in_both_spellings(env):
    env(MCP_DISABLED_TOOLS='["a", "b"]')
    assert parse_tool_names(get_settings().mcp_disabled_tools) == ["a", "b"]
    env(MCP_DISABLED_TOOLS="a, b")
    assert parse_tool_names(get_settings().mcp_disabled_tools) == ["a", "b"]


def test_get_app_applies_setting_incl_mcp_app_tool(env, monkeypatch, caplog):
    env(
        NEXTCLOUD_HOST="http://nextcloud.invalid",
        NEXTCLOUD_USERNAME="user",
        NEXTCLOUD_PASSWORD="pass",
        MCP_DISABLED_TOOLS='["open_document", "nc_webdav_delete_resource", "not_a_tool"]',
    )
    seen = _capture_mcp(monkeypatch, app_module)

    with caplog.at_level(logging.WARNING, logger=LOGGER):
        app_module.get_app()

    names = _names(seen["mcp"])
    assert "open_document" not in names
    assert "nc_webdav_delete_resource" not in names
    # Siblings, including another MCP App tool, are untouched.
    assert {"read_document_bytes", "nc_webdav_write_file"} <= names
    assert any("not_a_tool" in r.getMessage() for r in caplog.records)


def test_get_stdio_mcp_applies_setting(env):
    env(
        NEXTCLOUD_HOST="https://cloud.example.com",
        NEXTCLOUD_USERNAME="admin",
        NEXTCLOUD_PASSWORD="secret",
        MCP_DISABLED_TOOLS="nc_webdav_delete_resource, nc_notes_delete_note",
    )

    names = _names(get_stdio_mcp())

    assert "nc_webdav_delete_resource" not in names
    assert "nc_notes_delete_note" not in names
    assert {"nc_webdav_write_file", "nc_notes_create_note"} <= names


async def _as_files_user(mcp) -> set[str]:
    """List tools and call the disabled one under a files.read/write token."""
    token = AccessToken(
        token="opaque-token",
        client_id="test-client",
        scopes=["openid", "files.read", "files.write"],
        expires_at=None,
        resource="alice",
    )
    reset = auth_context_var.set(AuthenticatedUser(token))
    try:
        listed = {tool.name for tool in mcp._tool_manager.list_tools()}
        with pytest.raises(ToolError, match="Unknown tool"):
            await mcp.call_tool("nc_webdav_delete_resource", {"path": "x.txt"})
    finally:
        auth_context_var.reset(reset)
    return listed


class _NoTokens:
    async def verify_token(self, token):
        return None


async def _offline_discovery(discovery_url, timeout=None):
    """Stand-in for the OIDC discovery request, which would dial Nextcloud."""
    return {}


async def _offline_oauth_config(discovery, discovery_url):
    """Stand-in for OIDC discovery/registration, which would dial Nextcloud."""
    return (
        "http://nextcloud.invalid",
        _NoTokens(),
        AuthSettings(
            issuer_url="http://nextcloud.invalid",
            resource_server_url="http://localhost:8000/mcp",
            validate_token_resource=False,
        ),
        None,
        None,
        "nextcloud",
        "client-id",
        "client-secret",
    )


def test_oauth_scope_filter_keeps_disabled_tool_hidden(env, monkeypatch):
    env(
        NEXTCLOUD_HOST="http://nextcloud.invalid",
        MCP_DISABLED_TOOLS="nc_webdav_delete_resource",
    )
    monkeypatch.setattr(app_module, "setup_oauth_config", _offline_oauth_config)
    monkeypatch.setattr(app_module, "_fetch_oidc_discovery", _offline_discovery)
    seen = _capture_mcp(monkeypatch, app_module)

    app_module.get_app()
    mcp = seen["mcp"]
    assert mcp._tool_manager.list_tools.__name__ == "list_tools_filtered"

    # get_app() runs its own event loop (anyio.run), so this test is sync and
    # drives the calls on a fresh loop afterwards.
    listed = anyio.run(_as_files_user, mcp)

    assert "nc_webdav_delete_resource" not in listed
    assert "nc_webdav_write_file" in listed
