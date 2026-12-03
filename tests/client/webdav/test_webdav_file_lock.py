"""Integration test: release a lock the Text editor holds on one of our files.

This is the case the unlock tool exists for. Text takes an app lock (files_lock
type 1, owner "text") when an editing session opens and keeps it until the
session closes, so a session whose browser tab went away leaves the file
answering 423 to every other writer. Here a real Text session is opened over
Text's own session API, then the MCP tools read and release its lock.

Needs files_lock (shipped since Nextcloud 34, and what makes Text lock at all)
and Text (shipped with Nextcloud); the test skips when either is missing.
"""

import logging
import uuid
from datetime import date
from types import SimpleNamespace
from unittest.mock import patch

import pytest
from mcp.server.mcpserver import MCPServer
from nextcloud_client import NextcloudClient

from nextcloud_mcp_server.server.webdav import configure_webdav_tools

logger = logging.getLogger(__name__)

pytestmark = pytest.mark.integration

CTX = SimpleNamespace(request_context=SimpleNamespace())


@pytest.fixture
async def test_folder(nc_client: NextcloudClient):
    """``MCP test <date>``, created for this test's files if it is not there.

    Removed afterwards only when this fixture created it, so a folder that
    already existed is never deleted.
    """
    folder = f"MCP test {date.today().isoformat()}"
    created = await nc_client.webdav.get_fileid(folder) is None
    if created:
        await nc_client.webdav.create_directory(folder)
    try:
        yield folder
    finally:
        if created:
            await nc_client.webdav.delete_resource(folder)


@pytest.fixture
def webdav_tools(nc_client: NextcloudClient, mocker) -> dict:
    """The registered WebDAV tool functions, served by the real client."""

    async def fake_get_client(_ctx):
        return nc_client

    mocker.patch(
        "nextcloud_mcp_server.server.webdav.get_client", side_effect=fake_get_client
    )
    mcp = MCPServer(name="integration-webdav-lock")
    # BasicAuth pass-through for require_scopes, whatever the ambient mode.
    with patch(
        "nextcloud_mcp_server.auth.scope_authorization.get_settings",
        return_value=SimpleNamespace(enable_login_flow=False),
    ):
        configure_webdav_tools(mcp)
        yield {t.name: t.fn for t in mcp._tool_manager.list_tools()}


async def _open_text_session(nc_client: NextcloudClient, file_id: int) -> dict:
    """Open an editing session the way the Text web editor does."""
    # Text 9 (Nextcloud 35) put the document type in the route; older releases
    # answer 404 there and take the file id alone.
    for route in (f"file/{file_id}", str(file_id)):
        response = await nc_client._client.put(
            f"/index.php/apps/text/session/{route}/create",
            json={"fileId": file_id},
            headers={"Accept": "application/json"},
        )
        if response.status_code != 404:
            break
    if response.is_error:
        pytest.skip(f"Text session API unavailable: HTTP {response.status_code}")
    return response.json()["session"]


async def _close_text_session(nc_client: NextcloudClient, session: dict) -> None:
    response = await nc_client._client.post(
        f"/index.php/apps/text/session/{session['documentId']}/close",
        json={"sessionId": session["id"], "sessionToken": session["token"]},
    )
    if response.is_error:
        logger.warning("Closing Text session failed: HTTP %s", response.status_code)


async def test_unlock_releases_a_text_editor_lock(
    nc_client: NextcloudClient, test_folder: str, webdav_tools: dict
):
    capabilities = await nc_client.capabilities()
    files_caps = capabilities["ocs"]["data"]["capabilities"].get("files", {})
    if "locking" not in files_caps:
        pytest.skip("files_lock is not installed")

    path = f"{test_folder}/unlock-{uuid.uuid4().hex[:8]}.md"
    await nc_client.webdav.write_file(path, b"# lock test\n", "text/markdown")
    file_id = int(await nc_client.webdav.get_fileid(path))

    session = None
    try:
        session = await _open_text_session(nc_client, file_id)
        held = await webdav_tools["nc_webdav_get_file_lock"](path, CTX)
        assert held.lock.locked, "Text opened a session but did not lock the file"
        assert (held.lock.owner_type, held.lock.editor) == ("app", "text")

        # The lock is real: a plain write is refused while Text holds it.
        blocked = await nc_client.webdav.write_file(
            path, b"# while locked\n", "text/markdown", if_match="*"
        )
        assert blocked["status_code"] == 423

        result = await webdav_tools["nc_webdav_unlock_file"](path, CTX)
        assert (result.was_locked, result.released) == (True, True)
        assert result.previous_lock is not None
        assert result.previous_lock.editor == "text"

        after = await webdav_tools["nc_webdav_get_file_lock"](path, CTX)
        assert after.lock.locked is False

        again = await webdav_tools["nc_webdav_unlock_file"](path, CTX)
        assert (again.was_locked, again.released) == (False, False)

        written = await nc_client.webdav.write_file(
            path, b"# after unlock\n", "text/markdown", if_match="*"
        )
        assert written["status_code"] == 204
    finally:
        if session is not None:
            await _close_text_session(nc_client, session)
        await nc_client.webdav.delete_resource(path)
