"""The AS proxy must refuse a resource it does not serve.

RFC 8707 section 2: a request naming a ``resource`` other than
``<NEXTCLOUD_MCP_SERVER_URL>/mcp`` gets ``invalid_target``, rather than a token
for this server. Runs against the compose login-flow stack (port 8004).
"""

import base64
import hashlib
import secrets
from urllib.parse import parse_qs, urlsplit

import httpx2
import pytest

from tests.server.login_flow import conftest as lf

pytestmark = [pytest.mark.integration, pytest.mark.login_flow]

FOREIGN = "https://other-mcp.example.com/mcp"
REDIRECT = "http://localhost:6274/oauth/callback"


async def _register(http: httpx2.AsyncClient) -> str:
    registration = await http.post(
        f"{lf.LOGIN_FLOW_MCP_BASE_URL}/oauth/register",
        json={
            "client_name": "resource-indicator-client",
            "redirect_uris": [REDIRECT],
            "token_endpoint_auth_method": "none",
            "grant_types": ["authorization_code", "refresh_token"],
            "response_types": ["code"],
        },
    )
    assert registration.status_code in (200, 201), registration.text
    return registration.json()["client_id"]


async def test_authorize_with_foreign_resource_is_invalid_target():
    digest = hashlib.sha256(secrets.token_urlsafe(48).encode()).digest()
    async with httpx2.AsyncClient(timeout=30.0, follow_redirects=False) as http:
        client_id = await _register(http)
        response = await http.get(
            f"{lf.LOGIN_FLOW_MCP_BASE_URL}/oauth/authorize",
            params={
                "response_type": "code",
                "client_id": client_id,
                "redirect_uri": REDIRECT,
                "state": "resource-indicator",
                "scope": "openid profile email",
                "code_challenge": base64.urlsafe_b64encode(digest)
                .rstrip(b"=")
                .decode(),
                "code_challenge_method": "S256",
                "resource": FOREIGN,
            },
        )
    location = response.headers.get("location", "")
    assert response.status_code == 302 and location.startswith(f"{REDIRECT}?"), (
        f"{response.status_code} -> {location}"
    )
    query = parse_qs(urlsplit(location).query)
    assert query["error"] == ["invalid_target"]
    assert query["state"] == ["resource-indicator"]


async def test_refresh_with_foreign_resource_is_invalid_target():
    """Checked before the refresh token is sent to the IdP, so a dummy one will do."""
    async with httpx2.AsyncClient(timeout=30.0) as http:
        client_id = await _register(http)
        response = await http.post(
            f"{lf.LOGIN_FLOW_MCP_BASE_URL}/oauth/token",
            data={
                "grant_type": "refresh_token",
                "refresh_token": "not-a-real-refresh-token",
                "client_id": client_id,
                "resource": FOREIGN,
            },
        )
    assert response.status_code == 400, response.text
    assert response.json()["error"] == "invalid_target", response.text
