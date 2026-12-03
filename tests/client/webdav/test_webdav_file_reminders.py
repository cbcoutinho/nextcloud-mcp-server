"""Integration test: set, read, move and remove a reminder on a file.

Drives the MCP tool functions against a real Nextcloud. files_reminders ships
with the server (since 27) and is enabled by default; the test skips when its
routes are not there.
"""

import logging
import uuid
from datetime import date, datetime, timedelta, timezone
from types import SimpleNamespace
from unittest.mock import patch

import pytest
from mcp.server.mcpserver import MCPServer
from mcp.server.mcpserver.exceptions import ToolError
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
def webdav_tools(nc_client: NextcloudClient, mocker):
    """The registered WebDAV tool functions, served by the real client."""

    async def fake_get_client(_ctx):
        return nc_client

    mocker.patch(
        "nextcloud_mcp_server.server.webdav.get_client", side_effect=fake_get_client
    )
    mcp = MCPServer(name="integration-webdav-reminders")
    # BasicAuth pass-through for require_scopes, whatever the ambient mode.
    with patch(
        "nextcloud_mcp_server.auth.scope_authorization.get_settings",
        return_value=SimpleNamespace(enable_login_flow=False),
    ):
        configure_webdav_tools(mcp)
        yield {t.name: t.fn for t in mcp._tool_manager.list_tools()}


async def test_reminder_lifecycle(
    nc_client: NextcloudClient, test_folder: str, webdav_tools: dict
):
    path = f"{test_folder}/reminder-{uuid.uuid4().hex[:8]}.txt"
    await nc_client.webdav.write_file(path, b"remind me\n", "text/plain")
    file_id = int(await nc_client.webdav.get_fileid(path))
    reminder_set = False
    try:
        try:
            before = await webdav_tools["nc_webdav_get_reminder"](path, CTX)
        except ToolError as e:
            if "files_reminders app is disabled" in str(e):
                pytest.skip("files_reminders is disabled")
            raise
        assert before.due_date is None

        # An offset other than UTC, to show it is converted rather than dropped.
        plus_two = timezone(timedelta(hours=2))
        first = (datetime.now(plus_two) + timedelta(days=2)).replace(microsecond=0)
        reminder_set = True
        created = await webdav_tools["nc_webdav_set_reminder"](
            path, first.isoformat(), CTX
        )
        assert created.created is True

        read = await webdav_tools["nc_webdav_get_reminder"](path, CTX)
        assert read.due_date is not None
        assert datetime.fromisoformat(read.due_date) == first

        # Moving it: either Nextcloud moves it and the read back agrees, or it
        # answers "moved" while keeping the old time (seen on 34.0.5), which the
        # tool must report as an error rather than as a move.
        second = first + timedelta(days=1)
        try:
            moved = await webdav_tools["nc_webdav_set_reminder"](
                path, second.isoformat(), CTX
            )
        except ToolError as e:
            assert "nc_webdav_remove_reminder" in str(e)
            expected = first
            logger.warning("This Nextcloud does not move reminders: %s", e)
        else:
            assert moved.created is False
            expected = second
        read = await webdav_tools["nc_webdav_get_reminder"](path, CTX)
        assert read.due_date is not None
        assert datetime.fromisoformat(read.due_date) == expected

        with pytest.raises(ToolError, match="not in the future"):
            await webdav_tools["nc_webdav_set_reminder"](
                path, "2000-01-01T00:00:00+00:00", CTX
            )

        removed = await webdav_tools["nc_webdav_remove_reminder"](path, CTX)
        assert removed.removed is True
        again = await webdav_tools["nc_webdav_remove_reminder"](path, CTX)
        assert again.removed is False
        after = await webdav_tools["nc_webdav_get_reminder"](path, CTX)
        assert after.due_date is None
    finally:
        # files_reminders also drops a file's reminders when the file is
        # deleted, but do not lean on that from a test.
        if reminder_set:
            await nc_client.files_reminders.remove_reminder(file_id)
        await nc_client.webdav.delete_resource(path)
