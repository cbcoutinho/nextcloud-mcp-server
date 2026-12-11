"""RFC 8707 resource indicators on the OAuth AS proxy.

The proxy issues tokens for exactly one protected resource,
``<NEXTCLOUD_MCP_SERVER_URL>/mcp``. A request naming any other ``resource``
must get ``invalid_target`` (RFC 8707 section 2) at ``/oauth/authorize`` and at
both token grants, before a proxy code is consumed or the IdP is contacted.
Omitting ``resource`` keeps working.

The rejection tests fail on code that ignores ``resource``.
"""

import json
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch
from urllib.parse import parse_qs, urlsplit

import pytest
from starlette.datastructures import FormData, QueryParams

import nextcloud_mcp_server.auth.client_registry as registry_mod
from nextcloud_mcp_server.auth import oauth_routes
from nextcloud_mcp_server.auth.oauth_routes import (
    ProxyCodeEntry,
    _as_proxy_sessions,
    _proxy_codes,
    _token_authorization_code,
    _token_refresh,
    oauth_authorize,
)
from nextcloud_mcp_server.config import _reload_config

pytestmark = pytest.mark.unit

MCP = "https://mcp.example.com"
RESOURCE = f"{MCP}/mcp"
FOREIGN = "https://other-mcp.example.com/mcp"
REDIRECT = "http://localhost:4567/callback"
CONFIG = {
    "discovery_url": "https://idp.example.com/.well-known/openid-configuration",
    "mcp_server_url": MCP,
    "client_id": "mcp-server",
    "client_secret": "mcp-secret",
    "nextcloud_host": "https://idp.example.com",
}
DISCOVERY = {
    "authorization_endpoint": "https://idp.example.com/authorize",
    "token_endpoint": "https://idp.example.com/token",
}


@pytest.fixture(autouse=True)
def _env(monkeypatch):
    monkeypatch.setenv("NEXTCLOUD_MCP_SERVER_URL", MCP)
    monkeypatch.setenv("ALLOWED_MCP_CLIENTS", f"static-client|{REDIRECT}")
    _reload_config()
    registry_mod._registry = None
    _as_proxy_sessions.clear()
    _proxy_codes.clear()
    yield
    monkeypatch.undo()
    _reload_config()
    registry_mod._registry = None
    _as_proxy_sessions.clear()
    _proxy_codes.clear()


def _error(response) -> str | None:
    if response.status_code < 400:
        return None
    return json.loads(bytes(response.body)).get("error")


def _authorize_request(resources: list[str]) -> MagicMock:
    request = MagicMock()
    request.query_params = QueryParams(
        [
            ("response_type", "code"),
            ("client_id", "static-client"),
            ("redirect_uri", REDIRECT),
            ("state", "client-state"),
            ("code_challenge", "challenge"),
            ("code_challenge_method", "S256"),
            *(("resource", r) for r in resources),
        ]
    )
    request.app.state.oauth_context = {"config": CONFIG}
    return request


@pytest.mark.parametrize(
    "resources",
    [
        [FOREIGN],
        [RESOURCE, FOREIGN],
        [f"{MCP}/other"],
        [f"{RESOURCE}#frag"],
        ["https://mcp.example.com:8443/mcp"],
        ["https://mcp.example.com:bad/mcp"],
        ["not a url"],
    ],
)
async def test_authorize_returns_invalid_target_to_client_before_contacting_idp(
    resources,
):
    discovery = AsyncMock(return_value=DISCOVERY)
    with patch.object(oauth_routes, "get_oidc_discovery", new=discovery):
        response = await oauth_authorize(_authorize_request(resources))
    location = response.headers.get("location", "")
    assert response.status_code == 302 and location.startswith(f"{REDIRECT}?")
    query = parse_qs(urlsplit(location).query)
    assert query["error"] == ["invalid_target"]
    assert query["state"] == ["client-state"]
    assert query["iss"] == [MCP]
    discovery.assert_not_called()


@pytest.mark.parametrize(
    "resources",
    [
        [],
        [RESOURCE],
        [RESOURCE + "/"],
        [MCP],  # the server's origin is also its canonical URI
        ["HTTPS://MCP.Example.COM/mcp"],
        ["https://mcp.example.com:443/mcp"],
    ],
)
async def test_authorize_accepts_own_or_omitted_resource(resources):
    with patch.object(
        oauth_routes, "get_oidc_discovery", new=AsyncMock(return_value=DISCOVERY)
    ):
        response = await oauth_authorize(_authorize_request(resources))
    assert response.status_code == 302
    location = parse_qs(urlsplit(response.headers["location"]).query)
    assert location["resource"] == [RESOURCE]


def _form_request(pairs: list[tuple[str, str]]):
    class _Req:
        app = SimpleNamespace(state=SimpleNamespace(oauth_context={"config": CONFIG}))
        headers: dict = {}

        async def form(self):
            return FormData(pairs)

    return _Req()


def _issue_code() -> None:
    _proxy_codes["code-1"] = ProxyCodeEntry(
        client_id="static-client",
        client_redirect_uri=REDIRECT,
        client_state="s",
        code_challenge="x",
        code_challenge_method="S256",
        nc_token_response={"access_token": "t", "token_type": "Bearer"},
    )


async def test_code_grant_rejects_foreign_resource_without_consuming_code():
    _issue_code()
    request = _form_request(
        [
            ("grant_type", "authorization_code"),
            ("code", "code-1"),
            ("client_id", "static-client"),
            ("redirect_uri", REDIRECT),
            ("code_verifier", "v" * 43),
            ("resource", FOREIGN),
        ]
    )
    with patch.object(oauth_routes, "_verify_pkce_s256", return_value=True):
        response = await _token_authorization_code(request, await request.form())
    assert _error(response) == "invalid_target", response.status_code
    assert "code-1" in _proxy_codes


async def test_code_grant_without_resource_still_works():
    _issue_code()
    request = _form_request(
        [
            ("grant_type", "authorization_code"),
            ("code", "code-1"),
            ("client_id", "static-client"),
            ("redirect_uri", REDIRECT),
            ("code_verifier", "v" * 43),
        ]
    )
    with patch.object(oauth_routes, "_verify_pkce_s256", return_value=True):
        response = await _token_authorization_code(request, await request.form())
    assert response.status_code == 200


def _idp_refreshing():
    response = MagicMock(status_code=200)
    response.json.return_value = {"access_token": "new", "token_type": "Bearer"}
    http = AsyncMock()
    http.post = AsyncMock(return_value=response)
    http.__aenter__.return_value = http
    return http


async def test_refresh_rejects_foreign_resource_without_contacting_idp():
    request = _form_request(
        [
            ("grant_type", "refresh_token"),
            ("refresh_token", "rt"),
            ("resource", FOREIGN),
        ]
    )
    http = _idp_refreshing()
    with (
        patch.object(
            oauth_routes, "get_oidc_discovery", new=AsyncMock(return_value=DISCOVERY)
        ),
        patch.object(oauth_routes, "nextcloud_httpx_client", return_value=http),
    ):
        response = await _token_refresh(request, await request.form())
    assert _error(response) == "invalid_target", response.status_code
    http.post.assert_not_called()
