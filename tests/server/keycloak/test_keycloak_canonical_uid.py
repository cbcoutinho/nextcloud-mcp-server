"""External IdP: the management API sees the caller's Nextcloud UID (#1326).

This lane configures ``user_oidc`` with ``--unique-uid=1``, so a Keycloak
user's Nextcloud UID is a hash of their ``sub``. Before #1326 the server took
``sub`` as the UID, so every ``/api/v1/*`` lookup (search filters, app
passwords, sessions) ran under an account Nextcloud does not have and
returned nothing, without an error.

``GET /api/v1/users/{uid}/session`` answers 403 unless the token's resolved
user is ``uid``, which makes it a direct probe of what the server resolved.
"""

import httpx2
import pytest

from tests.server.keycloak.conftest import (
    KEYCLOAK_BASE_URL,
    KEYCLOAK_CLIENT_ID,
    KEYCLOAK_CLIENT_SECRET,
    KEYCLOAK_MCP_BASE_URL,
    KEYCLOAK_REALM,
    _nextcloud_uid_for_bearer,
)

pytestmark = [pytest.mark.integration, pytest.mark.keycloak]

# A Keycloak-only user (keycloak/realm-export.json) with no local Nextcloud
# account, so user_oidc provisions it under the hashed UID. Not `admin`: that
# name collides with Nextcloud's local admin and would hide the bug.
KEYCLOAK_USER = "test_read_only"
KEYCLOAK_PASSWORD = "test123"  # NOSONAR(S2068) - dev-only realm credential


@pytest.fixture(scope="module")
async def keycloak_only_user(anyio_backend) -> dict[str, str]:
    async with httpx2.AsyncClient(timeout=30.0) as http:
        response = await http.post(
            f"{KEYCLOAK_BASE_URL}/realms/{KEYCLOAK_REALM}/protocol/openid-connect/token",
            data={
                "grant_type": "password",
                "client_id": KEYCLOAK_CLIENT_ID,
                "client_secret": KEYCLOAK_CLIENT_SECRET,
                "username": KEYCLOAK_USER,
                "password": KEYCLOAK_PASSWORD,
                "scope": "openid profile email",
            },
        )
    if response.status_code >= 500 or response.status_code == 404:
        pytest.skip(f"Keycloak realm not available: HTTP {response.status_code}")
    response.raise_for_status()
    token = response.json()["access_token"]

    uid = await _nextcloud_uid_for_bearer(token)
    assert uid and uid != KEYCLOAK_USER, (
        f"Expected user_oidc --unique-uid=1 to give {KEYCLOAK_USER!r} a hashed "
        f"UID, got {uid!r}. Without UID != sub this test proves nothing; check "
        "app-hooks/post-installation/15-setup-keycloak-provider.sh."
    )
    return {"token": token, "uid": uid, "sub": KEYCLOAK_USER}


async def _session_status(token: str, user_id: str) -> int:
    async with httpx2.AsyncClient(timeout=30.0) as http:
        response = await http.get(
            f"{KEYCLOAK_MCP_BASE_URL}/api/v1/users/{user_id}/session",
            headers={"Authorization": f"Bearer {token}"},
        )
    return response.status_code


async def test_management_api_resolves_token_to_nextcloud_uid(keycloak_only_user):
    assert (
        await _session_status(keycloak_only_user["token"], keycloak_only_user["uid"])
        == 200
    )


async def test_management_api_does_not_treat_sub_as_the_uid(keycloak_only_user):
    assert (
        await _session_status(keycloak_only_user["token"], keycloak_only_user["sub"])
        == 403
    )
