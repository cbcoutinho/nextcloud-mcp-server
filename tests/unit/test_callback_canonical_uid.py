"""Login callbacks store refresh tokens under Nextcloud's UID (#1326).

Behind ``user_oidc`` the IdP ``sub`` is not the Nextcloud UID, and
``UnifiedTokenVerifier`` keys every later request on the UID. A callback
that stored under ``sub`` would write rows no later request reads.
"""

import tempfile
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from cryptography.fernet import Fernet

from nextcloud_mcp_server.auth.browser_oauth_routes import oauth_login_callback
from nextcloud_mcp_server.auth.oauth_routes import oauth_callback_nextcloud
from nextcloud_mcp_server.auth.storage import RefreshTokenStorage

pytestmark = pytest.mark.unit

RAW_SUB = "f47ac10b-58cc-4372-a567-0e02b2c3d479"
NC_UID = "9b2d9c7f2c12390ddabe33578c453daaa6a0e3618d606b84e995dcfa6c59145e"

# (what OCS /cloud/user answers, the key the refresh token must land under)
CASES = [(NC_UID, NC_UID), (None, RAW_SUB)]
CASE_IDS = ["resolved", "nextcloud-unreachable-falls-back-to-sub"]


@pytest.fixture
async def storage():
    with tempfile.TemporaryDirectory() as tmpdir:
        s = RefreshTokenStorage(
            db_path=str(Path(tmpdir) / "t.db"),
            encryption_key=Fernet.generate_key().decode(),
        )
        await s.initialize()
        yield s


def _fake_token_client():
    response = MagicMock()
    response.json.return_value = {
        "access_token": "nc-audience-token",
        "refresh_token": "rf-tok",
        "id_token": "id-tok",
        "expires_in": 3600,
    }
    response.raise_for_status = MagicMock()
    client = MagicMock()
    client.post = AsyncMock(return_value=response)
    client.__aenter__ = AsyncMock(return_value=client)
    client.__aexit__ = AsyncMock(return_value=None)
    return client


def _request(storage, state):
    request = MagicMock()
    request.query_params = {"code": "idp-code", "state": state}
    request.cookies = {}
    request.app.state.oauth_context = {
        "storage": storage,
        "oauth_client": None,
        "config": {
            "discovery_url": "https://idp.example.com/.well-known/openid-configuration",
            "mcp_server_url": "https://mcp.example.com",
            "client_id": "mcp-server",
            "client_secret": "mcp-secret",
        },
    }
    return request


@pytest.mark.parametrize(("whoami", "expected_key"), CASES, ids=CASE_IDS)
@pytest.mark.parametrize(
    ("module", "callback", "flow_type"),
    [
        ("oauth_routes", oauth_callback_nextcloud, "flow2"),
        ("browser_oauth_routes", oauth_login_callback, "browser"),
    ],
    ids=["flow2", "browser"],
)
async def test_callback_stores_refresh_token_under_nextcloud_uid(
    storage, module, callback, flow_type, whoami, expected_key
):
    state = f"state-{flow_type}"
    await storage.store_oauth_session(
        session_id=state,
        client_id="browser-ui",
        client_redirect_uri="/app",
        state=state,
        mcp_authorization_code="pkce-verifier",
        flow_type=flow_type,
    )
    whoami_mock = AsyncMock(return_value=whoami)
    base = f"nextcloud_mcp_server.auth.{module}"

    with (
        patch(
            f"{base}.get_oidc_discovery",
            new=AsyncMock(
                return_value={"token_endpoint": "https://idp.example.com/token"}
            ),
        ),
        patch(f"{base}.nextcloud_httpx_client", return_value=_fake_token_client()),
        patch(
            f"{base}.verify_id_token",
            new=AsyncMock(return_value={"sub": RAW_SUB, "preferred_username": "alice"}),
        ),
        patch(f"{base}.ocs_whoami", new=whoami_mock),
        patch(
            "nextcloud_mcp_server.auth.browser_oauth_routes._get_userinfo_endpoint",
            new=AsyncMock(return_value=None),
        ),
    ):
        await callback(_request(storage, state))

    # Asked with the token the IdP issued for Nextcloud, never a claim.
    whoami_mock.assert_awaited_once_with(bearer="nc-audience-token")
    assert await storage.get_refresh_token(expected_key) is not None
    if expected_key != RAW_SUB:
        assert await storage.get_refresh_token(RAW_SUB) is None
