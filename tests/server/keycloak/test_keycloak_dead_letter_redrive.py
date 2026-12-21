"""``POST /api/v1/admin/dead-letters/redrive`` on a running OAuth stack (#523).

The admin gate end to end: the route is registered on the ``mcp-keycloak``
service, refuses a request without a bearer token, and refuses a valid Keycloak
token that carries every scope the realm offers except ``admin``. The realm
grants no ``admin`` scope, so the re-drive itself is covered against a real
Qdrant server in ``tests/integration/test_dead_letter_redrive_qdrant_server.py``
and through the handler in ``tests/unit/test_dead_letter_redrive.py``.
"""

import httpx2
import pytest

from tests.server.keycloak.conftest import (
    KEYCLOAK_BASE_URL,
    KEYCLOAK_CLIENT_ID,
    KEYCLOAK_CLIENT_SECRET,
    KEYCLOAK_MCP_BASE_URL,
    KEYCLOAK_REALM,
    KEYCLOAK_SUPPORTED_SCOPES,
)

pytestmark = [pytest.mark.integration, pytest.mark.keycloak]

REDRIVE_URL = f"{KEYCLOAK_MCP_BASE_URL}/api/v1/admin/dead-letters/redrive"
# A Keycloak-only realm user (keycloak/realm-export.json); dev-only credential.
KEYCLOAK_USER = "test_read_only"
KEYCLOAK_PASSWORD = "test123"  # NOSONAR(S2068) - dev-only realm credential
# A real run if the gate ever let it through: the window is in 1970, so it
# matches nothing even then.
BODY = {"dry_run": False, "failed_after": 0, "failed_before": 1}


@pytest.fixture(scope="module")
async def non_admin_token(anyio_backend) -> str:
    async with httpx2.AsyncClient(timeout=30.0) as http:
        response = await http.post(
            f"{KEYCLOAK_BASE_URL}/realms/{KEYCLOAK_REALM}/protocol/openid-connect/token",
            data={
                "grant_type": "password",
                "client_id": KEYCLOAK_CLIENT_ID,
                "client_secret": KEYCLOAK_CLIENT_SECRET,
                "username": KEYCLOAK_USER,
                "password": KEYCLOAK_PASSWORD,
                "scope": KEYCLOAK_SUPPORTED_SCOPES,
            },
        )
    if response.status_code >= 500 or response.status_code == 404:
        pytest.skip(f"Keycloak realm not available: HTTP {response.status_code}")
    response.raise_for_status()
    return response.json()["access_token"]


async def test_redrive_without_a_token_is_unauthorized(anyio_backend):
    async with httpx2.AsyncClient(timeout=30.0) as http:
        response = await http.post(REDRIVE_URL, json=BODY)
    assert response.status_code == 401, response.text


async def test_redrive_without_the_admin_scope_is_forbidden(non_admin_token):
    async with httpx2.AsyncClient(timeout=30.0) as http:
        response = await http.post(
            REDRIVE_URL,
            json=BODY,
            headers={"Authorization": f"Bearer {non_admin_token}"},
        )
    assert response.status_code == 403, response.text
    assert response.json() == {"error": "admin scope required"}
