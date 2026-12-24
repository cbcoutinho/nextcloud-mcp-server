"""Unit tests for Login Flow v2 MCP auth tools.

Tests the auth tools logic with mocked storage and Login Flow client.
"""

import secrets
import tempfile
from pathlib import Path
from typing import cast
from unittest.mock import AsyncMock, MagicMock

import anyio
import pytest
from cryptography.fernet import Fernet
from mcp.server.mcpserver import MCPServer

from nextcloud_mcp_server.auth.login_flow import LoginFlowPollResult
from nextcloud_mcp_server.auth.storage import RefreshTokenStorage
from nextcloud_mcp_server.models.auth import CORE_SCOPES
from nextcloud_mcp_server.plugins import supported_scopes
from nextcloud_mcp_server.server.auth_tools import register_auth_tools
from tests.unit.test_require_scopes_enforcement import _authenticated_with

pytestmark = pytest.mark.unit


@pytest.fixture(autouse=True)
def _openid_token():
    """The auth tools require `openid`; give every call a verified token, as
    the auth middleware does, so the scope check passes in any deployment mode."""
    with _authenticated_with(["openid"]):
        yield


def _grant_completed_by(mocker, uid: str | None):
    """Say which Nextcloud account the polled Login Flow grant authenticates as.

    Patches the OCS lookup rather than the ownership check itself, so the real
    caller/granter comparison runs (GHSA-84qv-22q6-x82r).
    """
    mocker.patch(
        "nextcloud_mcp_server.server.auth_tools.current_access_token",
        return_value=None,
    )
    return mocker.patch(
        "nextcloud_mcp_server.auth.grant_ownership.ocs_whoami",
        AsyncMock(return_value=uid),
    )


def _capture_registered_tools() -> dict:
    """Register the auth tools against a stub MCP and return them by name.

    ``register_auth_tools`` only uses ``@mcp.tool(...)`` decorators, so a stub
    whose ``tool()`` returns an identity decorator captures the closures without
    a real MCPServer instance.
    """
    captured: dict = {}

    class _StubMCP:
        def tool(self, *args, **kwargs):
            def deco(fn):
                captured[fn.__name__] = fn
                return fn

            return deco

    register_auth_tools(cast(MCPServer, _StubMCP()))
    return captured


@pytest.fixture
def encryption_key():
    """Generate a test encryption key."""
    return Fernet.generate_key().decode()


@pytest.fixture
async def temp_storage(encryption_key):
    """Create temporary storage with encryption for testing."""
    with tempfile.TemporaryDirectory() as tmpdir:
        db_path = Path(tmpdir) / "test_auth_tools.db"
        storage = RefreshTokenStorage(
            db_path=str(db_path), encryption_key=encryption_key
        )
        await storage.initialize()
        yield storage


async def test_store_app_password_with_scopes(temp_storage):
    """Test storing app password with scopes."""
    await temp_storage.store_app_password_with_scopes(
        user_id="alice",
        app_password="aaaaa-bbbbb-ccccc-ddddd-eeeee",
        scopes=["notes.read", "notes.write"],
        username="alice_nc",
    )

    data = await temp_storage.get_app_password_with_scopes("alice")
    assert data is not None
    assert data["app_password"] == "aaaaa-bbbbb-ccccc-ddddd-eeeee"
    assert data["scopes"] == ["notes.read", "notes.write"]
    assert data["username"] == "alice_nc"
    assert data["created_at"] is not None
    assert data["updated_at"] is not None


async def test_store_app_password_null_scopes(temp_storage):
    """Test storing app password with NULL scopes (all allowed)."""
    await temp_storage.store_app_password_with_scopes(
        user_id="bob",
        app_password="fffff-ggggg-hhhhh-iiiii-jjjjj",
        scopes=None,
    )

    data = await temp_storage.get_app_password_with_scopes("bob")
    assert data is not None
    assert data["scopes"] is None  # NULL = all scopes allowed
    assert data["username"] is None


async def test_store_app_password_with_scopes_replaces(temp_storage):
    """Test that storing replaces existing record."""
    await temp_storage.store_app_password_with_scopes(
        user_id="alice",
        app_password="aaaaa-bbbbb-ccccc-ddddd-eeeee",
        scopes=["notes.read"],
    )
    await temp_storage.store_app_password_with_scopes(
        user_id="alice",
        app_password="xxxxx-yyyyy-zzzzz-aaaaa-bbbbb",
        scopes=["notes.read", "calendar.read"],
        username="alice_nc",
    )

    data = await temp_storage.get_app_password_with_scopes("alice")
    assert data["app_password"] == "xxxxx-yyyyy-zzzzz-aaaaa-bbbbb"
    assert data["scopes"] == ["notes.read", "calendar.read"]


async def test_get_app_password_with_scopes_nonexistent(temp_storage):
    """Test getting scoped password for non-existent user."""
    data = await temp_storage.get_app_password_with_scopes("nonexistent")
    assert data is None


# ── Login Flow Session Tests ──


async def test_store_and_get_login_flow_session(temp_storage):
    """Test storing and retrieving a login flow session."""
    await temp_storage.store_login_flow_session(
        user_id="alice",
        poll_token="secret-poll-token",
        poll_endpoint="https://cloud.example.com/login/v2/poll",
        requested_scopes=["notes.read", "notes.write"],
    )

    session = await temp_storage.get_login_flow_session("alice")
    assert session is not None
    assert session["poll_token"] == "secret-poll-token"
    assert session["poll_endpoint"] == "https://cloud.example.com/login/v2/poll"
    assert session["requested_scopes"] == ["notes.read", "notes.write"]
    assert session["created_at"] is not None
    assert session["expires_at"] is not None


async def test_get_login_flow_session_nonexistent(temp_storage):
    """Test getting session for user with no pending flow."""
    session = await temp_storage.get_login_flow_session("nonexistent")
    assert session is None


async def test_get_login_flow_session_expired(temp_storage):
    """Test that expired sessions are not returned."""
    await temp_storage.store_login_flow_session(
        user_id="alice",
        poll_token="expired-token",
        poll_endpoint="https://cloud.example.com/login/v2/poll",
        expires_at=1,  # Expired long ago
    )

    session = await temp_storage.get_login_flow_session("alice")
    assert session is None


async def test_delete_login_flow_session(temp_storage):
    """Test deleting a login flow session."""
    await temp_storage.store_login_flow_session(
        user_id="alice",
        poll_token="token",
        poll_endpoint="https://cloud.example.com/poll",
    )

    deleted = await temp_storage.delete_login_flow_session("alice")
    assert deleted is True

    # Verify it's gone
    session = await temp_storage.get_login_flow_session("alice")
    assert session is None


async def test_delete_login_flow_session_nonexistent(temp_storage):
    """Test deleting a non-existent session returns False."""
    deleted = await temp_storage.delete_login_flow_session("nonexistent")
    assert deleted is False


async def test_delete_expired_login_flow_sessions(temp_storage):
    """Test cleanup of expired sessions."""
    # Store 2 expired and 1 valid session
    await temp_storage.store_login_flow_session(
        user_id="expired1",
        poll_token="t1",
        poll_endpoint="https://cloud.example.com/poll",
        expires_at=1,
    )
    await temp_storage.store_login_flow_session(
        user_id="expired2",
        poll_token="t2",
        poll_endpoint="https://cloud.example.com/poll",
        expires_at=2,
    )
    await temp_storage.store_login_flow_session(
        user_id="valid",
        poll_token="t3",
        poll_endpoint="https://cloud.example.com/poll",
        # Default expiry = 20 minutes from now
    )

    count = await temp_storage.delete_expired_login_flow_sessions()
    assert count == 2

    # Valid session should still exist
    session = await temp_storage.get_login_flow_session("valid")
    assert session is not None


# ── Response Model Tests ──


def test_all_supported_scopes():
    """Test that CORE_SCOPES contains expected scopes.

    Read/write pairing is deliberately not asserted: it is not a property of
    this set (mail.send pairs with nothing, News is read-only in practice), and
    the assertion that used to live here matched on ':read'/':write', which
    stopped matching anything when ADR-024 moved the separator to a dot — so it
    passed vacuously for months. Coverage of the invariant that actually
    matters lives in tests/unit/test_scope_vocabulary_drift.py.
    """
    assert "notes.read" in CORE_SCOPES
    assert "notes.write" in CORE_SCOPES
    assert "calendar.read" in CORE_SCOPES
    assert "files.read" in CORE_SCOPES
    assert "deck.read" in CORE_SCOPES
    assert "semantic.read" in CORE_SCOPES


# ── Revoked app passwords ──

_GRANT = {
    "app_password": "pw",
    "encrypted_password": b"ciphertext",
    "username": "alice",
    "scopes": None,
}


_SAME = object()


def _storage_with_grant(mocker, check: str, *, reread=_SAME, scopes=None):
    """A stored grant for alice that Nextcloud judges as ``check``.

    ``reread`` is what a second read returns: by default the same grant (it is
    kept), ``None`` when the background sweep removed it meanwhile, another
    grant when one was stored while the old one was being checked. ``scopes``
    is the stored grant's scope list.
    """
    grant = {**_GRANT, "scopes": scopes}
    mocker.patch(
        "nextcloud_mcp_server.server.auth_tools.extract_user_id_from_token",
        AsyncMock(return_value="alice"),
    )
    mocker.patch(
        "nextcloud_mcp_server.server.auth_tools.get_settings",
        return_value=MagicMock(nextcloud_host="https://nc", nextcloud_browser_url=None),
    )
    mocker.patch(
        "nextcloud_mcp_server.server.auth_tools.get_nextcloud_ssl_verify",
        return_value=False,
    )
    storage = MagicMock()
    storage.get_login_flow_session = AsyncMock(return_value=None)
    storage.store_login_flow_session = AsyncMock()
    if reread is _SAME:
        storage.get_app_password_with_scopes = AsyncMock(return_value=grant)
    else:
        storage.get_app_password_with_scopes = AsyncMock(
            side_effect=[dict(grant), reread]
        )
    storage.check_app_password = AsyncMock(return_value=check)
    storage.delete_app_password = AsyncMock(return_value=True)
    storage.delete_login_flow_session = AsyncMock(return_value=True)
    mocker.patch(
        "nextcloud_mcp_server.server.auth_tools.get_shared_storage",
        AsyncMock(return_value=storage),
    )
    return storage


def _login_flow(mocker, elicitation: str = "message_only"):
    flow_client = AsyncMock()
    flow_client.initiate = AsyncMock(
        return_value=MagicMock(
            poll_token="tok",
            poll_endpoint="https://nc/login/v2/poll",
            login_url="https://nc/login/v2/flow",
        )
    )
    mocker.patch(
        "nextcloud_mcp_server.server.auth_tools.LoginFlowV2Client",
        return_value=flow_client,
    )
    # auth_tools imports the name, so it is patched where it is looked up.
    mocker.patch(
        "nextcloud_mcp_server.server.auth_tools.present_login_url",
        AsyncMock(return_value=elicitation),
    )
    return flow_client


async def test_check_status_reports_rejected_password_as_revoked(mocker):
    """A password revoked in Nextcloud must not read as provisioned."""
    check = _capture_registered_tools()["nc_auth_check_status"]
    storage = _storage_with_grant(mocker, "rejected")

    response = await check(MagicMock())

    assert response.status == "revoked"
    assert "nc_auth_provision_access" in response.message
    assert response.scopes is None
    assert "no additional restriction" in response.message
    storage.check_app_password.assert_awaited_once_with("https://nc", _GRANT)


async def test_check_status_revoked_carries_restricted_scopes(mocker):
    """The previous restriction is named, with the way to keep or drop it."""
    check = _capture_registered_tools()["nc_auth_check_status"]
    _storage_with_grant(mocker, "rejected", scopes=["notes.read"])

    response = await check(MagicMock())

    assert response.status == "revoked"
    assert response.scopes == ["notes.read"]
    assert "restricted to notes.read" in response.message
    assert "unrestricted=True" in response.message


def _spy_budgets(mocker) -> list[float]:
    """Record the budget each call of ``_check_stored_password`` gets."""
    from nextcloud_mcp_server.server import auth_tools  # noqa: PLC0415

    budgets: list[float] = []
    real = auth_tools._check_stored_password

    async def spy(storage, app_data, budget):
        budgets.append(budget)
        return await real(storage, app_data, budget)

    mocker.patch.object(auth_tools, "_check_stored_password", spy)
    return budgets


async def test_each_tool_passes_its_check_budget(mocker):
    """Provisioning waits out Nextcloud 30/31 throttling; polling stays short."""
    from nextcloud_mcp_server.server import auth_tools  # noqa: PLC0415

    tools = _capture_registered_tools()
    budgets = _spy_budgets(mocker)
    _storage_with_grant(mocker, "valid")

    await tools["nc_auth_check_status"](MagicMock())
    await tools["nc_auth_provision_access"](MagicMock())

    assert auth_tools._PROVISION_CHECK_TIMEOUT >= 30
    assert budgets == [5.0, auth_tools._PROVISION_CHECK_TIMEOUT]


async def test_check_times_out_as_unknown(mocker):
    """A Nextcloud that never answers gives "unknown" within the budget."""
    from nextcloud_mcp_server.server import auth_tools  # noqa: PLC0415

    storage = _storage_with_grant(mocker, "valid")

    async def hang(*_args):
        await anyio.sleep_forever()

    storage.check_app_password = AsyncMock(side_effect=hang)

    with anyio.fail_after(5):
        result = await auth_tools._check_stored_password(storage, _GRANT, 0.05)

    assert result == "unknown"


async def test_check_status_never_deletes(mocker):
    """nc_auth_check_status is annotated read-only (ADR-017)."""
    check = _capture_registered_tools()["nc_auth_check_status"]
    storage = _storage_with_grant(mocker, "rejected")

    await check(MagicMock())

    storage.delete_app_password.assert_not_awaited()


@pytest.mark.parametrize("outcome", ["valid", "unknown"])
async def test_check_status_keeps_password_unless_rejected(mocker, outcome):
    check = _capture_registered_tools()["nc_auth_check_status"]
    _storage_with_grant(mocker, outcome)

    response = await check(MagicMock())

    assert response.status == "provisioned"


async def test_provision_keeps_rejected_password_and_starts_flow(mocker):
    """Without a flow a revoked password leaves the user with no login URL.

    The rejected row stays until the new flow replaces it, so its scopes are
    not lost when that flow is declined, cancelled or expires.
    """
    provision = _capture_registered_tools()["nc_auth_provision_access"]
    storage = _storage_with_grant(mocker, "rejected")
    _login_flow(mocker)

    response = await provision(MagicMock())

    storage.delete_app_password.assert_not_awaited()
    assert response.status != "already_provisioned"
    assert response.login_url == "https://nc/login/v2/flow"
    storage.store_login_flow_session.assert_awaited_once()


async def test_provision_reports_password_stored_during_the_check(mocker):
    """A grant stored while the old one was checked survives and is reported."""
    provision = _capture_registered_tools()["nc_auth_provision_access"]
    fresh = {**_GRANT, "encrypted_password": b"other", "scopes": ["notes.read"]}
    storage = _storage_with_grant(mocker, "rejected", reread=fresh)

    response = await provision(MagicMock())

    assert response.status == "already_provisioned"
    assert response.requested_scopes == ["notes.read"]
    storage.store_login_flow_session.assert_not_awaited()


async def test_provision_starts_flow_when_rejected_row_vanished(mocker):
    """If the sweep removed the row meanwhile, provision as for a new user."""
    provision = _capture_registered_tools()["nc_auth_provision_access"]
    storage = _storage_with_grant(
        mocker, "rejected", reread=None, scopes=["notes.read"]
    )
    _login_flow(mocker)

    response = await provision(MagicMock())

    assert response.login_url == "https://nc/login/v2/flow"
    assert response.requested_scopes is None
    kwargs = storage.store_login_flow_session.await_args.kwargs
    assert kwargs["requested_scopes"] is None
    storage.delete_app_password.assert_not_awaited()


@pytest.mark.parametrize("outcome", ["valid", "unknown"])
async def test_provision_keeps_password_unless_rejected(mocker, outcome):
    provision = _capture_registered_tools()["nc_auth_provision_access"]
    storage = _storage_with_grant(mocker, outcome)

    response = await provision(MagicMock())

    assert response.status == "already_provisioned"
    assert response.login_url is None
    storage.delete_app_password.assert_not_awaited()
    storage.store_login_flow_session.assert_not_awaited()


async def test_provision_unverified_password_says_what_to_do(mocker):
    provision = _capture_registered_tools()["nc_auth_provision_access"]
    storage = _storage_with_grant(mocker, "unknown")

    response = await provision(MagicMock())

    assert response.status == "already_provisioned"
    assert "could not confirm" in response.message
    assert "was kept" in response.message
    assert "Try again in a while" in response.message
    assert "Devices & sessions" in response.message
    storage.delete_app_password.assert_not_awaited()


async def test_provision_valid_password_message_unchanged(mocker):
    provision = _capture_registered_tools()["nc_auth_provision_access"]
    _storage_with_grant(mocker, "valid")

    response = await provision(MagicMock(), unrestricted=True)

    assert response.status == "already_provisioned"
    assert response.message.startswith("Nextcloud access already provisioned")


# ── Scopes after a revocation ──


async def test_provision_reuses_revoked_restriction(mocker):
    provision = _capture_registered_tools()["nc_auth_provision_access"]
    storage = _storage_with_grant(
        mocker, "rejected", scopes=["notes.read", "calendar.read"]
    )
    _login_flow(mocker)

    response = await provision(MagicMock())

    kwargs = storage.store_login_flow_session.await_args.kwargs
    assert kwargs["requested_scopes"] == ["notes.read", "calendar.read"]
    assert response.requested_scopes == ["notes.read", "calendar.read"]
    assert "keeps its restriction" in response.message
    assert "nc_auth_update_scopes(add_scopes=" in response.message
    assert "unrestricted=True" in response.message


@pytest.mark.parametrize(
    ("stored", "explicit", "expected"),
    [
        (["notes.read"], ["calendar.read"], ["calendar.read"]),
        (None, None, None),
    ],
)
async def test_provision_on_revoked_row_scope_precedence(
    mocker, stored, explicit, expected
):
    """Explicit scopes win; a revoked unrestricted grant stays unrestricted."""
    provision = _capture_registered_tools()["nc_auth_provision_access"]
    storage = _storage_with_grant(mocker, "rejected", scopes=stored)
    _login_flow(mocker)

    response = await provision(MagicMock(), scopes=explicit)

    kwargs = storage.store_login_flow_session.await_args.kwargs
    assert kwargs["requested_scopes"] == expected
    assert response.requested_scopes == expected
    assert "keeps its restriction" not in response.message


async def test_provision_unrestricted_drops_revoked_restriction(mocker):
    provision = _capture_registered_tools()["nc_auth_provision_access"]
    storage = _storage_with_grant(mocker, "rejected", scopes=["notes.read"])
    _login_flow(mocker)

    response = await provision(MagicMock(), unrestricted=True)

    kwargs = storage.store_login_flow_session.await_args.kwargs
    assert kwargs["requested_scopes"] is None
    assert response.requested_scopes is None


async def test_provision_unrestricted_with_scopes_is_an_error(mocker):
    provision = _capture_registered_tools()["nc_auth_provision_access"]
    storage = _storage_with_grant(mocker, "rejected", scopes=["notes.read"])
    flow_client = _login_flow(mocker)

    response = await provision(MagicMock(), scopes=["notes.read"], unrestricted=True)

    assert response.status == "error"
    assert response.success is False
    assert "`scopes`" in response.message
    assert "`unrestricted=True`" in response.message
    flow_client.initiate.assert_not_awaited()
    storage.store_login_flow_session.assert_not_awaited()


async def test_provision_revoked_unsupported_scopes_do_not_widen(mocker):
    """A list that filters to nothing must not turn into "no restriction"."""
    provision = _capture_registered_tools()["nc_auth_provision_access"]
    storage = _storage_with_grant(
        mocker, "rejected", scopes=["retired.read", "retired.write"]
    )
    flow_client = _login_flow(mocker)

    first = await provision(MagicMock())
    second = await provision(MagicMock())

    for response in (first, second):
        assert response.status == "error"
        assert response.success is False
        assert "`scopes`" in response.message
        assert "`unrestricted=True`" in response.message
    assert first.message == second.message
    flow_client.initiate.assert_not_awaited()
    storage.store_login_flow_session.assert_not_awaited()
    storage.delete_app_password.assert_not_awaited()


async def test_provision_revoked_drops_only_unsupported_scopes(mocker):
    provision = _capture_registered_tools()["nc_auth_provision_access"]
    storage = _storage_with_grant(
        mocker, "rejected", scopes=["notes.read", "retired.read"]
    )
    _login_flow(mocker)

    response = await provision(MagicMock())

    kwargs = storage.store_login_flow_session.await_args.kwargs
    assert kwargs["requested_scopes"] == ["notes.read"]
    assert response.requested_scopes == ["notes.read"]


@pytest.mark.parametrize("outcome", ["declined", "cancelled", "expired", "failed"])
async def test_revoked_restriction_survives_an_abandoned_flow(mocker, outcome):
    """However the first flow ends, the next call reuses the same restriction."""
    tools = _capture_registered_tools()
    provision = tools["nc_auth_provision_access"]
    storage = _storage_with_grant(mocker, "rejected", scopes=["notes.read"])
    flow_client = _login_flow(
        mocker,
        elicitation=outcome if outcome in ("declined", "cancelled") else "message_only",
    )
    if outcome == "failed":
        flow_client.initiate.side_effect = RuntimeError("unreachable")

    await provision(MagicMock())
    if outcome == "expired":
        storage.get_login_flow_session = AsyncMock(
            return_value={
                "poll_endpoint": "https://nc/login/v2/poll",
                "poll_token": "tok",
                "requested_scopes": ["notes.read"],
            }
        )
        flow_client.poll = AsyncMock(return_value=LoginFlowPollResult(status="expired"))
        status = await tools["nc_auth_check_status"](MagicMock())
        assert status.status == "revoked"
        assert status.scopes == ["notes.read"]
        storage.get_login_flow_session = AsyncMock(return_value=None)
    flow_client.initiate.side_effect = None
    mocker.patch(
        "nextcloud_mcp_server.server.auth_tools.present_login_url",
        AsyncMock(return_value="message_only"),
    )
    storage.store_login_flow_session.reset_mock()

    response = await provision(MagicMock())

    kwargs = storage.store_login_flow_session.await_args.kwargs
    assert kwargs["requested_scopes"] == ["notes.read"]
    assert response.requested_scopes == ["notes.read"]
    storage.delete_app_password.assert_not_awaited()


# ── Provisioning defaults ──


async def test_provision_access_without_scopes_stores_no_restriction(mocker):
    """Omitting `scopes` must persist NULL, not a snapshot of the vocabulary.

    NULL is what the Nextcloud-side provisioning routes write, so both paths
    agree, and the OAuth token stays the single live source of truth. Storing a
    list here instead goes stale as soon as an admin edits the OIDC client —
    which is how semantic.read became permanently ungrantable (GH #1277).
    """
    provision = _capture_registered_tools()["nc_auth_provision_access"]

    mocker.patch(
        "nextcloud_mcp_server.server.auth_tools.extract_user_id_from_token",
        AsyncMock(return_value="alice"),
    )
    storage = MagicMock()
    storage.get_app_password_with_scopes = AsyncMock(return_value=None)
    storage.store_login_flow_session = AsyncMock()
    mocker.patch(
        "nextcloud_mcp_server.server.auth_tools.get_shared_storage",
        AsyncMock(return_value=storage),
    )
    mocker.patch(
        "nextcloud_mcp_server.server.auth_tools.get_settings",
        return_value=MagicMock(nextcloud_host="https://nc", nextcloud_browser_url=None),
    )
    mocker.patch(
        "nextcloud_mcp_server.server.auth_tools.get_nextcloud_ssl_verify",
        return_value=False,
    )
    flow_client = AsyncMock()
    flow_client.initiate = AsyncMock(
        return_value=MagicMock(
            poll_token="tok",
            poll_endpoint="https://nc/login/v2/poll",
            login_url="https://nc/login/v2/flow",
        )
    )
    mocker.patch(
        "nextcloud_mcp_server.server.auth_tools.LoginFlowV2Client",
        return_value=flow_client,
    )
    mocker.patch(
        "nextcloud_mcp_server.auth.elicitation.present_login_url",
        AsyncMock(return_value="message_only"),
    )

    response = await provision(MagicMock())

    assert response.requested_scopes is None
    assert (
        storage.store_login_flow_session.await_args.kwargs["requested_scopes"] is None
    )


async def test_provision_access_rejects_invalid_scopes(mocker):
    """An explicit list is still validated — and the None default must not make
    that comprehension blow up on a missing list."""
    provision = _capture_registered_tools()["nc_auth_provision_access"]

    mocker.patch(
        "nextcloud_mcp_server.server.auth_tools.extract_user_id_from_token",
        AsyncMock(return_value="alice"),
    )
    storage = MagicMock()
    storage.get_app_password_with_scopes = AsyncMock(return_value=None)
    mocker.patch(
        "nextcloud_mcp_server.server.auth_tools.get_shared_storage",
        AsyncMock(return_value=storage),
    )

    response = await provision(MagicMock(), scopes=["notes.read", "not.a.scope"])

    assert response.success is False
    assert "not.a.scope" in response.message


async def test_provision_access_rejects_empty_scope_list(mocker):
    """`scopes=[]` must not be folded into "no restriction".

    Both are falsy but they ask for opposite things — "restrict me to nothing"
    versus "do not restrict me" — so treating them alike widens access instead
    of denying it.
    """
    provision = _capture_registered_tools()["nc_auth_provision_access"]

    mocker.patch(
        "nextcloud_mcp_server.server.auth_tools.extract_user_id_from_token",
        AsyncMock(return_value="alice"),
    )
    storage = MagicMock()
    storage.get_app_password_with_scopes = AsyncMock(return_value=None)
    storage.store_login_flow_session = AsyncMock()
    mocker.patch(
        "nextcloud_mcp_server.server.auth_tools.get_shared_storage",
        AsyncMock(return_value=storage),
    )

    response = await provision(MagicMock(), scopes=[])

    assert response.success is False
    assert "empty scope list" in response.message
    storage.store_login_flow_session.assert_not_awaited()


# ── Updating scopes on an unrestricted (NULL) grant ──


def _update_scopes_storage(mocker, previous_scopes):
    """Wire nc_auth_update_scopes against a user with the given stored grant.

    A change (as opposed to a no-op) re-runs Login Flow v2, so the flow client
    is stubbed too — otherwise the tool reports a connection failure and the
    assertion under test never runs.
    """
    mocker.patch(
        "nextcloud_mcp_server.server.auth_tools.extract_user_id_from_token",
        AsyncMock(return_value="alice"),
    )
    storage = MagicMock()
    storage.get_app_password_with_scopes = AsyncMock(
        return_value={"scopes": previous_scopes, "app_password": "x"}
    )
    storage.store_login_flow_session = AsyncMock()
    mocker.patch(
        "nextcloud_mcp_server.server.auth_tools.get_shared_storage",
        AsyncMock(return_value=storage),
    )
    mocker.patch(
        "nextcloud_mcp_server.server.auth_tools.get_settings",
        return_value=MagicMock(nextcloud_host="https://nc", nextcloud_browser_url=None),
    )
    mocker.patch(
        "nextcloud_mcp_server.server.auth_tools.get_nextcloud_ssl_verify",
        return_value=False,
    )
    flow_client = AsyncMock()
    flow_client.initiate = AsyncMock(
        return_value=MagicMock(
            poll_token="tok",
            poll_endpoint="https://nc/login/v2/poll",
            login_url="https://nc/login/v2/flow",
        )
    )
    mocker.patch(
        "nextcloud_mcp_server.server.auth_tools.LoginFlowV2Client",
        return_value=flow_client,
    )
    mocker.patch(
        "nextcloud_mcp_server.auth.elicitation.present_login_url",
        AsyncMock(return_value="message_only"),
    )
    return storage


async def test_update_scopes_add_on_unrestricted_grant_is_a_no_op(mocker):
    """Adding to a NULL grant changes nothing, and must say why.

    The stored layer already places no restriction, so the only thing that can
    still be denying the call is the OAuth token — which this tool cannot
    widen. Saying just "unchanged" sends an agent into a retry loop, since the
    denial that got it here named this very tool.
    """
    update = _capture_registered_tools()["nc_auth_update_scopes"]
    _update_scopes_storage(mocker, None)

    response = await update(MagicMock(), add_scopes=["semantic.read"])

    assert response.status == "unchanged"
    assert "OAuth token" in response.message


async def test_update_scopes_remove_on_unrestricted_grant_materialises_a_list(mocker):
    """Narrowing a NULL grant necessarily snapshots the vocabulary.

    Restrictions are stored as an allow-list, so "everything except X" can only
    be written as a concrete list — which then does not include scopes added to
    the vocabulary later, even when the token grants them. That is the same
    staleness this change removes elsewhere, accepted here rather than
    introducing a second (deny-list) representation for a rare, explicitly
    user-driven request. Locked in so the trade-off is visible if it ever stops
    being acceptable.
    """
    update = _capture_registered_tools()["nc_auth_update_scopes"]
    _update_scopes_storage(mocker, None)

    response = await update(MagicMock(), remove_scopes=["mail.send"])

    assert response.status != "unchanged"
    assert response.new_scopes is not None
    assert "mail.send" not in response.new_scopes
    assert set(response.new_scopes) == supported_scopes() - {"mail.send"}


# ── Background-sync wake on provisioning ──


async def test_check_status_completion_wakes_user_manager(mocker):
    """When nc_auth_check_status polls a completed Login Flow, it stores the app
    password and rings the background-sync doorbell (the server/auth_tools.py
    wake path)."""
    check_status = _capture_registered_tools()["nc_auth_check_status"]

    mocker.patch(
        "nextcloud_mcp_server.server.auth_tools.extract_user_id_from_token",
        AsyncMock(return_value="alice"),
    )
    storage = MagicMock()
    storage.get_app_password_with_scopes = AsyncMock(return_value=None)  # not yet
    storage.get_login_flow_session = AsyncMock(
        return_value={
            "poll_endpoint": "https://nc/login/v2/poll",
            "poll_token": "tok",
            "requested_scopes": None,
        }
    )
    storage.store_app_password_with_scopes = AsyncMock()
    storage.delete_login_flow_session = AsyncMock()
    mocker.patch(
        "nextcloud_mcp_server.server.auth_tools.get_shared_storage",
        AsyncMock(return_value=storage),
    )
    mocker.patch(
        "nextcloud_mcp_server.server.auth_tools.get_settings",
        return_value=MagicMock(
            nextcloud_host="https://nc", nextcloud_public_issuer_url=None
        ),
    )
    mocker.patch(
        "nextcloud_mcp_server.server.auth_tools.get_nextcloud_ssl_verify",
        return_value=False,
    )
    mocker.patch("nextcloud_mcp_server.server.auth_tools.invalidate_scope_cache")
    _grant_completed_by(mocker, "alice")

    flow_client = AsyncMock()
    flow_client.poll = AsyncMock(
        return_value=LoginFlowPollResult(
            status="completed",
            login_name="alice",
            app_password=secrets.token_urlsafe(24),  # generated, not a literal
        )
    )
    mocker.patch(
        "nextcloud_mcp_server.server.auth_tools.LoginFlowV2Client",
        return_value=flow_client,
    )
    notify = mocker.patch("nextcloud_mcp_server.app.notify_user_provisioned")

    response = await check_status(MagicMock())

    assert response.status == "provisioned"
    storage.store_app_password_with_scopes.assert_awaited_once()
    notify.assert_called_once()


async def test_check_status_polls_pending_flow_while_still_provisioned(mocker):
    """A scope update must complete even though the old app password is still stored.

    nc_auth_update_scopes deliberately leaves the previous password in place
    while the new Login Flow runs. Reporting that stored grant before polling
    stranded the update forever: the user approved files.write, but every
    nc_auth_check_status kept answering "provisioned, scopes=[files.read]"
    and the new password was never stored (GH #1431).
    """
    check_status = _capture_registered_tools()["nc_auth_check_status"]

    mocker.patch(
        "nextcloud_mcp_server.server.auth_tools.extract_user_id_from_token",
        AsyncMock(return_value="alice"),
    )
    storage = MagicMock()
    storage.get_app_password_with_scopes = AsyncMock(
        return_value={
            "scopes": ["files.read"],
            "app_password": "old",
            "username": "alice",
        }
    )
    storage.get_login_flow_session = AsyncMock(
        return_value={
            "poll_endpoint": "https://nc/login/v2/poll",
            "poll_token": "tok",
            "requested_scopes": ["files.read", "files.write"],
        }
    )
    storage.store_app_password_with_scopes = AsyncMock()
    storage.delete_login_flow_session = AsyncMock()
    mocker.patch(
        "nextcloud_mcp_server.server.auth_tools.get_shared_storage",
        AsyncMock(return_value=storage),
    )
    mocker.patch(
        "nextcloud_mcp_server.server.auth_tools.get_settings",
        return_value=MagicMock(
            nextcloud_host="https://nc", nextcloud_public_issuer_url=None
        ),
    )
    mocker.patch(
        "nextcloud_mcp_server.server.auth_tools.get_nextcloud_ssl_verify",
        return_value=False,
    )
    mocker.patch("nextcloud_mcp_server.server.auth_tools.invalidate_scope_cache")
    _grant_completed_by(mocker, "alice")

    flow_client = AsyncMock()
    flow_client.poll = AsyncMock(
        return_value=LoginFlowPollResult(
            status="completed",
            login_name="alice",
            app_password=secrets.token_urlsafe(24),
        )
    )
    mocker.patch(
        "nextcloud_mcp_server.server.auth_tools.LoginFlowV2Client",
        return_value=flow_client,
    )
    mocker.patch("nextcloud_mcp_server.app.notify_user_provisioned")

    response = await check_status(MagicMock())

    assert response.status == "provisioned"
    assert response.scopes == ["files.read", "files.write"]
    assert storage.store_app_password_with_scopes.await_args.kwargs["scopes"] == [
        "files.read",
        "files.write",
    ]


@pytest.mark.parametrize("outcome", ["valid", "unknown", "rejected"])
async def test_check_status_expired_flow_keeps_previous_grant(mocker, outcome):
    """An expired scope-update flow must not report a provisioned user as unprovisioned.

    The previous grant is checked first: a rejected one reads as revoked (and
    is not deleted), an unverified one is not claimed to be valid.
    """
    check_status = _capture_registered_tools()["nc_auth_check_status"]

    mocker.patch(
        "nextcloud_mcp_server.server.auth_tools.extract_user_id_from_token",
        AsyncMock(return_value="alice"),
    )
    storage = MagicMock()
    storage.get_app_password_with_scopes = AsyncMock(
        return_value={
            "scopes": ["files.read"],
            "app_password": "old",
            "username": "alice",
        }
    )
    storage.get_login_flow_session = AsyncMock(
        return_value={
            "poll_endpoint": "https://nc/login/v2/poll",
            "poll_token": "tok",
            "requested_scopes": ["files.read", "files.write"],
        }
    )
    storage.delete_login_flow_session = AsyncMock()
    storage.check_app_password = AsyncMock(return_value=outcome)
    storage.delete_app_password = AsyncMock()
    mocker.patch(
        "nextcloud_mcp_server.server.auth_tools.get_shared_storage",
        AsyncMock(return_value=storage),
    )
    mocker.patch(
        "nextcloud_mcp_server.server.auth_tools.get_settings",
        return_value=MagicMock(
            nextcloud_host="https://nc", nextcloud_public_issuer_url=None
        ),
    )
    mocker.patch(
        "nextcloud_mcp_server.server.auth_tools.get_nextcloud_ssl_verify",
        return_value=False,
    )

    flow_client = AsyncMock()
    flow_client.poll = AsyncMock(return_value=LoginFlowPollResult(status="expired"))
    mocker.patch(
        "nextcloud_mcp_server.server.auth_tools.LoginFlowV2Client",
        return_value=flow_client,
    )

    response = await check_status(MagicMock())

    assert response.scopes == ["files.read"]
    storage.delete_login_flow_session.assert_awaited_once()
    storage.delete_app_password.assert_not_awaited()
    if outcome == "rejected":
        assert response.status == "revoked"
        assert "restricted to files.read" in response.message
        return
    assert response.status == "provisioned"
    if outcome == "unknown":
        assert "could not verify" in response.message
        assert "still valid" not in response.message
    else:
        assert "still valid" in response.message


# ── GHSA-84qv-22q6-x82r: cross-user credential theft ──


async def test_check_status_refuses_grant_from_another_account(mocker):
    """A Login Flow completed by a different Nextcloud account is not stored.

    ``nc_auth_provision_access`` hands out a transferable login URL, so an
    authenticated caller can send it to a victim. Before the fix the victim's
    app password was stored under the caller's user_id, giving the caller the
    victim's Nextcloud identity for every later call.
    """
    check_status = _capture_registered_tools()["nc_auth_check_status"]

    mocker.patch(
        "nextcloud_mcp_server.server.auth_tools.extract_user_id_from_token",
        AsyncMock(return_value="bob"),
    )
    storage = MagicMock()
    storage.get_app_password_with_scopes = AsyncMock(return_value=None)
    storage.get_login_flow_session = AsyncMock(
        return_value={
            "poll_endpoint": "https://nc/login/v2/poll",
            "poll_token": "tok",
            "requested_scopes": None,
        }
    )
    storage.store_app_password_with_scopes = AsyncMock()
    storage.delete_login_flow_session = AsyncMock()
    mocker.patch(
        "nextcloud_mcp_server.server.auth_tools.get_shared_storage",
        AsyncMock(return_value=storage),
    )
    mocker.patch(
        "nextcloud_mcp_server.server.auth_tools.get_settings",
        return_value=MagicMock(
            nextcloud_host="https://nc", nextcloud_public_issuer_url=None
        ),
    )
    mocker.patch(
        "nextcloud_mcp_server.server.auth_tools.get_nextcloud_ssl_verify",
        return_value=False,
    )
    # The victim granted, not bob.
    _grant_completed_by(mocker, "admin")
    revoke = mocker.patch(
        "nextcloud_mcp_server.server.auth_tools.revoke_app_password", AsyncMock()
    )

    app_password = secrets.token_urlsafe(24)
    flow_client = AsyncMock()
    flow_client.poll = AsyncMock(
        return_value=LoginFlowPollResult(
            status="completed", login_name="admin", app_password=app_password
        )
    )
    mocker.patch(
        "nextcloud_mcp_server.server.auth_tools.LoginFlowV2Client",
        return_value=flow_client,
    )

    response = await check_status(MagicMock())

    assert response.status == "error"
    assert response.success is False
    storage.store_app_password_with_scopes.assert_not_awaited()
    storage.delete_login_flow_session.assert_awaited_once()
    revoke.assert_awaited_once_with("admin", app_password)
