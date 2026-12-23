"""Integration test: Login Flow v2 provisioning wakes the background sync
user manager immediately.

Wires the real Login Flow tool path end to end at the component level
(no browser / container):

    nc_auth_check_status (server/auth_tools.py)
      -> RefreshTokenStorage.store_app_password_with_scopes  (real, temp DB)
      -> notify_user_provisioned  ->  ProvisionSignal.ring
      -> user_manager_task wakes, re-polls the same storage, spawns the scanner

Only the Nextcloud-facing Login Flow v2 poll is mocked (returning "completed");
everything in between is the real code. With a deliberately long poll interval,
the new user's scanner must still be spawned promptly — proving the wake came
from the provisioning signal, not the periodic poll.

This is the Login Flow v2 deployment-mode counterpart to the multi-user
BasicAuth coverage in ``test_app_password_provisioning.py``.
"""

import secrets
import tempfile
import time
from pathlib import Path
from typing import cast
from unittest.mock import AsyncMock, MagicMock, patch

import anyio
import pytest
from cryptography.fernet import Fernet
from mcp.server.mcpserver import MCPServer

from nextcloud_mcp_server.auth.login_flow import LoginFlowPollResult
from nextcloud_mcp_server.auth.storage import RefreshTokenStorage
from nextcloud_mcp_server.server.auth_tools import register_auth_tools
from nextcloud_mcp_server.vector.oauth_sync import ProvisionSignal, user_manager_task
from tests.unit.test_require_scopes_enforcement import _authenticated_with

pytestmark = pytest.mark.integration


def _check_status_tool():
    """Return the registered ``nc_auth_check_status`` closure."""
    captured: dict = {}

    class _StubMCP:
        def tool(self, *args, **kwargs):
            def deco(fn):
                captured[fn.__name__] = fn
                return fn

            return deco

    register_auth_tools(cast(MCPServer, _StubMCP()))
    return captured["nc_auth_check_status"]


@pytest.fixture
def encryption_key():
    return Fernet.generate_key().decode()


@pytest.fixture
async def temp_storage(encryption_key):
    """Real RefreshTokenStorage backed by a temporary SQLite DB."""
    with tempfile.TemporaryDirectory() as tmpdir:
        db_path = Path(tmpdir) / "test_login_flow_wake.db"
        storage = RefreshTokenStorage(
            db_path=str(db_path), encryption_key=encryption_key
        )
        await storage.initialize()
        yield storage


async def test_login_flow_provision_wakes_user_manager(temp_storage, mocker):
    """A completed Login Flow v2 provision (nc_auth_check_status) spawns the user's scanner at
    once via the provision signal, well inside a long poll interval."""
    # ── user_manager: long poll interval + stubbed per-user scanner ──────────
    manager_settings = MagicMock()
    manager_settings.vector_sync_user_poll_interval = 1000  # never fires here
    mocker.patch(
        "nextcloud_mcp_server.vector.oauth_sync.get_settings",
        return_value=manager_settings,
    )

    spawned: set[str] = set()
    alice_spawned = anyio.Event()

    async def fake_scanner(
        user_id,
        cancel_scope,
        send_stream,
        shutdown_event,
        wake_event,
        nextcloud_host,
        user_states,
    ):
        spawned.add(user_id)
        if user_id == "alice":
            alice_spawned.set()
        with cancel_scope:
            await shutdown_event.wait()
        user_states.pop(user_id, None)

    mocker.patch(
        "nextcloud_mcp_server.vector.oauth_sync._run_user_scanner_with_scope",
        fake_scanner,
    )

    # ── wire the doorbell exactly as the lifespan does ───────────────────────
    import nextcloud_mcp_server.app as app_module

    provision_signal = ProvisionSignal()
    mocker.patch.object(
        app_module._vector_sync_state, "provision_signal", provision_signal
    )

    # ── mock only the Nextcloud Login Flow v2 poll ───────────────────────────
    # Generated, not a hardcoded literal — keeps this a fake token, not a
    # credential pattern (SonarQube python:S2068).
    fake_app_password = secrets.token_urlsafe(24)
    completed = LoginFlowPollResult(
        status="completed",
        server="https://cloud.example.com",
        login_name="alice",
        app_password=fake_app_password,
    )
    flow_client = AsyncMock()
    flow_client.poll.return_value = completed

    tool_settings = MagicMock()
    tool_settings.nextcloud_host = "https://cloud.example.com"
    tool_settings.nextcloud_browser_url = None

    # The pending flow nc_auth_provision_access would have stored.
    await temp_storage.store_login_flow_session(
        user_id="alice",
        poll_token="secret-token",
        poll_endpoint="https://cloud.example.com/login/v2/poll",
        requested_scopes=["files.read"],
        expires_at=int(time.time()) + 1200,
    )
    check_status = _check_status_tool()

    # alice completed her own flow — the grant-ownership check resolves the
    # loginName to her UID via OCS (GHSA-84qv-22q6-x82r).
    mocker.patch(
        "nextcloud_mcp_server.auth.grant_ownership.ocs_whoami",
        AsyncMock(return_value="alice"),
    )
    mocker.patch(
        "nextcloud_mcp_server.server.auth_tools.current_access_token",
        return_value=None,
    )
    mocker.patch(
        "nextcloud_mcp_server.server.auth_tools.extract_user_id_from_token",
        AsyncMock(return_value="alice"),
    )

    shutdown_event = anyio.Event()
    user_states: dict = {}

    async with anyio.create_task_group() as tg:
        await tg.start(
            user_manager_task,
            None,  # send_stream — unused by the stubbed scanner
            shutdown_event,
            anyio.Event(),  # scanner wake_event
            temp_storage,
            "https://cloud.example.com",
            user_states,
            tg,
            provision_signal,
        )

        # First poll: no users provisioned yet → no scanner.
        await anyio.sleep(0.1)
        assert not spawned

        # Run the real nc_auth_check_status tool. It stores the app
        # password into temp_storage and rings the doorbell.
        base = "nextcloud_mcp_server.server.auth_tools"
        with (
            patch(f"{base}.get_settings", return_value=tool_settings),
            patch(f"{base}.get_nextcloud_ssl_verify", return_value=False),
            patch(f"{base}.LoginFlowV2Client", return_value=flow_client),
            patch(
                f"{base}.get_shared_storage",
                new_callable=AsyncMock,
                return_value=temp_storage,
            ),
        ):
            # The tool requires `openid`; give it a verified token, as the
            # auth middleware does.
            with _authenticated_with(["openid"]):
                response = await check_status(MagicMock())

        assert response.status == "provisioned"
        # The app password was really stored …
        assert "alice" in await temp_storage.get_all_app_password_user_ids()
        # … and the manager woke and spawned alice's scanner far inside the
        # 1000s poll interval (i.e. because of the signal, not the poll).
        with anyio.fail_after(3):
            await alice_spawned.wait()
        assert spawned == {"alice"}

        shutdown_event.set()
