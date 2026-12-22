"""The server offers MCP, the ``/api/v1`` management API and the MCP App views.

Astrolabe is the UI, so the server-rendered ``/app`` pages and the browser
login (``/oauth/login``, ``/oauth/login-callback``, ``/oauth/logout``) are gone.
These tests build the real app with ``get_app()`` in every deployment mode,
without running the lifespan, and check that:

- no route or mount is registered for ``/app`` or the browser-login paths, and
  requests to them get neither a 2xx nor a redirect and set no cookie (they
  fall through to the catch-all, whose 401/404 is fine);
- the routes MCP clients, Astrolabe and operators use are still registered;
- single-user BasicAuth logs one warning that clients are not authenticated.
"""

from __future__ import annotations

import logging

import pytest
from cryptography.fernet import Fernet
from starlette.routing import Mount
from starlette.testclient import TestClient

import nextcloud_mcp_server.app as app_module
from nextcloud_mcp_server.config import _reload_config
from tests.unit.test_oidc_deferred_setup import Discovery, FakeStorage, FakeVerifier

pytestmark = pytest.mark.unit

HOST = "http://nextcloud.invalid"

_NO_VECTOR_SYNC = {"VECTOR_SYNC_ENABLED": "false", "ENABLE_SEMANTIC_SEARCH": "false"}
_OIDC_CLIENT = {
    "NEXTCLOUD_OIDC_CLIENT_ID": "unit-client",
    "NEXTCLOUD_OIDC_CLIENT_SECRET": "unit-secret",
}

MODES: dict[str, dict[str, str]] = {
    "single_user_basic": {
        **_NO_VECTOR_SYNC,
        "MCP_DEPLOYMENT_MODE": "single_user_basic",
        "NEXTCLOUD_USERNAME": "user",
        "NEXTCLOUD_PASSWORD": "pass",
    },
    "multi_user_basic": {**_NO_VECTOR_SYNC, "MCP_DEPLOYMENT_MODE": "multi_user_basic"},
    # Hybrid mode: background sync with OAuth offline access.
    "multi_user_basic_offline": {
        **_OIDC_CLIENT,
        "MCP_DEPLOYMENT_MODE": "multi_user_basic",
        "ENABLE_SEMANTIC_SEARCH": "true",
        "VECTOR_SYNC_ENABLED": "true",
        "ENABLE_BACKGROUND_OPERATIONS": "true",
        "ENABLE_OFFLINE_ACCESS": "true",
    },
    "login_flow": {
        **_NO_VECTOR_SYNC,
        **_OIDC_CLIENT,
        "MCP_DEPLOYMENT_MODE": "login_flow",
    },
}

_COMMON_ROUTES = {
    "/health/live",
    "/health/ready",
    "/favicon.ico",
    "/webhooks/nextcloud",
    "/api/v1/status",
    "/api/v1/vector-sync/status",
}
# The authenticated management API Astrolabe uses (OAuth and hybrid modes).
_MANAGEMENT_API_ROUTES = {
    "/api/v1/admin/payload-backfill",
    "/api/v1/apps",
    "/api/v1/chunk-context",
    "/api/v1/scopes",
    "/api/v1/search",
    "/api/v1/users/{user_id}/access",
    "/api/v1/users/{user_id}/app-password",
    "/api/v1/users/{user_id}/revoke",
    "/api/v1/users/{user_id}/scopes",
    "/api/v1/users/{user_id}/session",
    "/api/v1/vector-viz/search",
}
_FLOW2_ROUTES = {
    "/oauth/callback",
    "/oauth/authorize-nextcloud",
    "/oauth/callback-nextcloud",
    "/.well-known/oauth-protected-resource",
    "/.well-known/oauth-protected-resource/mcp",
}
_AS_PROXY_ROUTES = {
    "/oauth/authorize",
    "/oauth/token",
    "/oauth/register",
    "/.well-known/oauth-authorization-server",
}
# What each mode registered before the removal, minus the removed routes.
# /metrics is served by its own server on METRICS_PORT, not by this app.
EXPECTED_ROUTES = {
    "single_user_basic": _COMMON_ROUTES,
    "multi_user_basic": _COMMON_ROUTES,
    "multi_user_basic_offline": (
        _COMMON_ROUTES
        | _MANAGEMENT_API_ROUTES
        | _FLOW2_ROUTES
        | {"/api/v1/vector-sync/purge"}
    ),
    "login_flow": (
        _COMMON_ROUTES | _MANAGEMENT_API_ROUTES | _FLOW2_ROUTES | _AS_PROXY_ROUTES
    ),
}

REMOVED_UI_REQUESTS = [
    ("GET", "/app"),
    ("GET", "/app/"),
    ("GET", "/app/revoke"),
    ("POST", "/app/revoke"),
    ("GET", "/app/vector-sync/status"),
    ("GET", "/app/provision"),
    ("GET", "/app/provision/status"),
    ("GET", "/app/static/favicon.png"),
]
REMOVED_LOGIN_PATHS = ["/oauth/login", "/oauth/login-callback", "/oauth/logout"]
REMOVED_LOGIN_REQUESTS = [
    (method, path) for path in REMOVED_LOGIN_PATHS for method in ("GET", "POST")
]

_WARNING_TEXT = "does not authenticate"


@pytest.fixture
def build_app(monkeypatch, tmp_path):
    """Return a builder for the real app in a given deployment mode."""
    monkeypatch.setattr(app_module, "UnifiedTokenVerifier", FakeVerifier)

    async def shared_storage():
        return FakeStorage()

    monkeypatch.setattr(app_module, "get_shared_storage", shared_storage)
    monkeypatch.setattr(
        app_module.RefreshTokenStorage, "from_env", staticmethod(FakeStorage)
    )

    def build(mode: str):
        for key in (
            "MCP_DEPLOYMENT_MODE",
            "NEXTCLOUD_USERNAME",
            "NEXTCLOUD_PASSWORD",
            *_OIDC_CLIENT,
        ):
            monkeypatch.delenv(key, raising=False)
        env = {
            "NEXTCLOUD_HOST": HOST,
            "NEXTCLOUD_MCP_SERVER_URL": "http://localhost:8000",
            "NEXTCLOUD_RESOURCE_URI": HOST,
            "TOKEN_STORAGE_DB": str(tmp_path / "tokens.db"),
            "TOKEN_ENCRYPTION_KEY": Fernet.generate_key().decode(),
            "WEBHOOK_SECRET": "unit-webhook-secret",
            "METRICS_ENABLED": "false",
            **MODES[mode],
        }
        for key, value in env.items():
            monkeypatch.setenv(key, value)
        _reload_config()
        with Discovery(status=200).patch_client():
            return app_module.get_app()

    yield build
    monkeypatch.undo()
    _reload_config()


def _starlette(app):
    """Unwrap the ASGI middleware some modes put around the Starlette app."""
    while not hasattr(app, "routes"):
        app = app.app
    return app


def _paths(app) -> set[str]:
    return {route.path for route in _starlette(app).routes}


def _assert_not_served(client: TestClient, method: str, path: str) -> None:
    response = client.request(method, path, follow_redirects=False)
    assert not 200 <= response.status_code < 400, (
        f"{method} {path} answered {response.status_code}"
    )
    assert "set-cookie" not in response.headers, f"{method} {path} set a cookie"


@pytest.mark.parametrize("mode", MODES)
def test_no_app_ui_routes(build_app, mode):
    app = build_app(mode)

    leftovers = [p for p in _paths(app) if p == "/app" or p.startswith("/app/")]
    assert leftovers == []

    client = TestClient(app, raise_server_exceptions=False)  # no lifespan
    for method, path in REMOVED_UI_REQUESTS:
        _assert_not_served(client, method, path)


@pytest.mark.parametrize("mode", MODES)
def test_no_browser_login_routes(build_app, mode):
    app = build_app(mode)

    assert not _paths(app) & set(REMOVED_LOGIN_PATHS)

    client = TestClient(app, raise_server_exceptions=False)  # no lifespan
    for method, path in REMOVED_LOGIN_REQUESTS:
        _assert_not_served(client, method, path)


@pytest.mark.parametrize("mode", MODES)
def test_client_and_api_routes_still_registered(build_app, mode):
    app = build_app(mode)

    paths = _paths(app)
    missing = EXPECTED_ROUTES[mode] - paths
    assert not missing, f"{mode} lost routes: {sorted(missing)}"
    if mode != "login_flow":
        assert not _AS_PROXY_ROUTES & paths
    if mode in ("single_user_basic", "multi_user_basic"):
        assert not _FLOW2_ROUTES & paths

    # /mcp is served by the MCP app mounted at the root (the catch-all).
    root = [r for r in _starlette(app).routes if isinstance(r, Mount) and r.path == ""]
    assert len(root) == 1
    assert "/mcp" in {route.path for route in root[0].routes}


def _warnings(caplog) -> list[logging.LogRecord]:
    return [
        r
        for r in caplog.records
        if r.levelno == logging.WARNING and _WARNING_TEXT in r.getMessage()
    ]


def test_single_user_basic_warns_clients_are_not_authenticated(build_app, caplog):
    with caplog.at_level(logging.WARNING, logger="nextcloud_mcp_server.app"):
        build_app("single_user_basic")

    records = _warnings(caplog)
    assert len(records) == 1
    message = records[0].getMessage()
    assert "MCP or API clients" in message
    assert "trusted clients" in message


@pytest.mark.parametrize(
    "mode", ["multi_user_basic", "multi_user_basic_offline", "login_flow"]
)
def test_other_modes_do_not_log_the_single_user_warning(build_app, caplog, mode):
    with caplog.at_level(logging.WARNING, logger="nextcloud_mcp_server.app"):
        build_app(mode)

    assert _warnings(caplog) == []
