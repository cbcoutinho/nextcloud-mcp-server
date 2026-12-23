"""The AS proxy's refresh grant checks the client before it asks the IdP.

RFC 6749 section 6: a refresh names its client, and a client that was issued a
secret authenticates with it. Runs against the compose login-flow stack (port
8004), with clients registered through the proxy at a real Nextcloud.
"""

import os
from typing import Any

import httpx2
import pytest

from nextcloud_mcp_server.auth.client_registration import delete_client
from tests.server.login_flow import conftest as lf

pytestmark = [pytest.mark.integration, pytest.mark.login_flow]


async def _refresh(http: httpx2.AsyncClient, **params: str) -> httpx2.Response:
    return await http.post(
        f"{lf.LOGIN_FLOW_MCP_BASE_URL}/oauth/token",
        data={
            "grant_type": "refresh_token",
            "refresh_token": "not-a-real-refresh-token",
            **params,
        },
    )


async def test_refresh_without_client_id_is_refused():
    async with httpx2.AsyncClient(timeout=30.0) as http:
        response = await _refresh(http)
    assert response.status_code == 400, response.text
    assert response.json()["error"] == "invalid_request", response.text


async def test_confidential_client_must_present_its_secret():
    async with httpx2.AsyncClient(timeout=30.0) as http:
        registration = await http.post(
            f"{lf.LOGIN_FLOW_MCP_BASE_URL}/oauth/register",
            json={
                "client_name": "confidential-refresh-client",
                "redirect_uris": ["https://client.example.com/callback"],
                "token_endpoint_auth_method": "client_secret_post",
                "grant_types": ["authorization_code", "refresh_token"],
                "response_types": ["code"],
            },
        )
        assert registration.status_code in (200, 201), registration.text
        client: dict[str, Any] = registration.json()
        client_id, secret = client["client_id"], client["client_secret"]
        try:
            missing = await _refresh(http, client_id=client_id)
            wrong = await _refresh(http, client_id=client_id, client_secret="wrong")
            right = await _refresh(http, client_id=client_id, client_secret=secret)
        finally:
            await delete_client(
                nextcloud_url=os.environ["NEXTCLOUD_HOST"],
                client_id=client_id,
                registration_access_token=client.get("registration_access_token"),
                client_secret=secret,
            )

    for response in (missing, wrong):
        assert response.status_code == 401, response.text
        assert response.json()["error"] == "invalid_client", response.text
    # Authenticated, so the made-up token is what gets refused now.
    assert right.status_code == 400, right.text
    assert right.json()["error"] == "invalid_grant", right.text
