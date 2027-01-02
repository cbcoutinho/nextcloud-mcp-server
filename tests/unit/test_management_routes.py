"""``management_routes`` is the route table ``get_app()`` mounts between the
health routes and the OAuth/PRM routes; the ``/api/v1`` pact verifier serves
the same list in-process (ADR-029)."""

from unittest.mock import patch

import pytest
from starlette.routing import Route

from nextcloud_mcp_server.app import management_routes
from nextcloud_mcp_server.config_validators import AuthMode
from tests.support.provider_app import provider_settings

pytestmark = pytest.mark.unit

_EXPECTED_LOGIN_FLOW = [
    ("/webhooks/nextcloud", "POST"),
    ("/internal/vector-store/status", "GET"),
    ("/internal/vector-store/failed-documents/clear", "POST"),
    ("/api/v1/status", "GET"),
    ("/api/v1/vector-sync/status", "GET"),
    ("/api/v1/admin/payload-backfill", "POST"),
    ("/api/v1/admin/dead-letters/redrive", "POST"),
    ("/api/v1/users/{user_id}/session", "GET"),
    ("/api/v1/users/{user_id}/revoke", "POST"),
    ("/api/v1/users/{user_id}/app-password", "POST"),
    ("/api/v1/users/{user_id}/app-password", "GET"),
    ("/api/v1/users/{user_id}/app-password", "DELETE"),
    ("/api/v1/vector-viz/search", "POST"),
    ("/api/v1/chunk-context", "GET"),
    ("/api/v1/search", "POST"),
    ("/api/v1/apps", "GET"),
    ("/api/v1/vector-sync/purge", "POST"),
    ("/api/v1/users/{user_id}/access", "GET"),
    ("/api/v1/users/{user_id}/scopes", "PATCH"),
    ("/api/v1/scopes", "GET"),
]


def _pairs(routes):
    out = []
    for route in routes:
        assert isinstance(route, Route)
        out.extend((route.path, m) for m in sorted(route.methods - {"HEAD"}))
    return out


def test_login_flow_routes_with_vector_sync_and_webhook():
    # No plugin routes: which plugins are installed is not this table's concern.
    with patch("nextcloud_mcp_server.app.plugin_routes", return_value=[]):
        routes = management_routes(provider_settings(), AuthMode.LOGIN_FLOW)
    assert _pairs(routes) == _EXPECTED_LOGIN_FLOW


def test_single_user_mounts_only_the_public_routes():
    settings = provider_settings(
        webhook_secret=None,
        vector_sync_enabled=False,
    )
    routes = management_routes(settings, AuthMode.SINGLE_USER_BASIC)
    assert _pairs(routes) == [
        ("/api/v1/status", "GET"),
        ("/api/v1/vector-sync/status", "GET"),
    ]
