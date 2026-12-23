"""Regression test: another client's opaque token is refused on /api/v1.

The token comes from a static client that is not in ``ALLOWED_MGMT_CLIENT``,
is registered for an unrelated resource and asks for no resource at
authorize time. Nextcloud's ``oidc`` app therefore reports it inactive to the
MCP server's introspection call, while its userinfo endpoint still accepts it.
A server that fell back to userinfo after an inactive introspection answer
would accept the token; the management API must answer 401.
"""

import os
import secrets

import httpx2
import pytest

from tests.conftest import DEFAULT_FULL_SCOPES
from tests.server.login_flow.conftest import (
    LOGIN_FLOW_MCP_BASE_URL,
    _auth_code_access_token,
    _occ_create_client,
    _occ_remove_client,
)

pytestmark = [pytest.mark.integration, pytest.mark.login_flow]

# Invented, never resolvable: anything but the MCP server's own resource.
UNRELATED_RESOURCE_URL = "http://unrelated-resource.invalid/"


@pytest.fixture
async def foreign_opaque_client(anyio_backend, oauth_callback_server):
    """A confidential, opaque-token static client outside the allowlist.

    Yields: (client_id, client_secret, callback_url, discovery document)
    """
    nextcloud_host = os.getenv("NEXTCLOUD_HOST")
    if not nextcloud_host:
        pytest.skip("Foreign-client tests require NEXTCLOUD_HOST")
    assert nextcloud_host is not None

    _, callback_url = oauth_callback_server
    client_id = f"pytestForeignOpaqueClient{secrets.token_hex(8)}"
    client_secret = _occ_create_client(
        "Pytest - Foreign Opaque Client",
        client_id,
        callback_url,
        resource_url=UNRELATED_RESOURCE_URL,
        token_type="opaque",
        allowed_scopes=DEFAULT_FULL_SCOPES,
    )
    try:
        async with httpx2.AsyncClient(timeout=30.0) as http_client:
            discovery = await http_client.get(
                f"{nextcloud_host}/.well-known/openid-configuration"
            )
            discovery.raise_for_status()
        yield client_id, client_secret, callback_url, discovery.json()
    finally:
        _occ_remove_client(client_id)


async def test_inactive_foreign_opaque_token_is_refused(
    browser, oauth_callback_server, foreign_opaque_client
):
    username = os.getenv("NEXTCLOUD_USERNAME")
    password = os.getenv("NEXTCLOUD_PASSWORD")
    if not (username and password):
        pytest.skip("Requires NEXTCLOUD_USERNAME and NEXTCLOUD_PASSWORD")
    assert username is not None and password is not None

    auth_states, _ = oauth_callback_server
    client_id, client_secret, callback_url, oidc_config = foreign_opaque_client

    token = await _auth_code_access_token(
        browser,
        auth_states,
        client_id=client_id,
        client_secret=client_secret,
        callback_url=callback_url,
        token_endpoint=oidc_config["token_endpoint"],
        authorization_endpoint=oidc_config["authorization_endpoint"],
        username=username,
        password=password,
    )

    assert token.count(".") != 2, "expected an opaque token, got a JWT"

    headers = {"Authorization": f"Bearer {token}"}
    async with httpx2.AsyncClient(timeout=30.0) as client:
        # The token is live: userinfo (what the removed fallback relied on)
        # accepts it.
        userinfo = await client.get(oidc_config["userinfo_endpoint"], headers=headers)
        assert userinfo.status_code == 200, (
            f"userinfo returned {userinfo.status_code}: {userinfo.text}"
        )
        assert userinfo.json().get("sub")

        # ...and still the management API refuses it.
        response = await client.get(
            f"{LOGIN_FLOW_MCP_BASE_URL}/api/v1/apps", headers=headers
        )

    assert response.status_code == 401, (
        f"/api/v1/apps returned {response.status_code}: {response.text}"
    )
