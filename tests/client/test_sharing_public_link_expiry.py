"""Integration test: a public link expires on the date passed, as stored.

Drives ``nc_share_create_public_link`` against a real Nextcloud with an
explicit ``expire_date`` and checks the expiration Nextcloud stored is the end
of that same day, then deletes the link.
"""

import uuid
from datetime import date, datetime, timedelta, timezone
from types import SimpleNamespace
from unittest.mock import patch

import pytest
from mcp.server.mcpserver import MCPServer
from mcp.server.mcpserver.exceptions import ToolError
from nextcloud_client import NextcloudClient

from nextcloud_mcp_server.server.sharing import configure_sharing_tools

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
def create_link(nc_client: NextcloudClient, mocker):
    """The registered tool function, served by the real client."""

    async def fake_get_client(_ctx):
        return nc_client

    mocker.patch(
        "nextcloud_mcp_server.server.sharing.get_client", side_effect=fake_get_client
    )
    mcp = MCPServer(name="integration-sharing-expiry")
    # BasicAuth pass-through for require_scopes, whatever the ambient mode.
    with patch(
        "nextcloud_mcp_server.auth.scope_authorization.get_settings",
        return_value=SimpleNamespace(enable_login_flow=False),
    ):
        configure_sharing_tools(mcp)
        tools = {t.name: t.fn for t in mcp._tool_manager.list_tools()}
        yield tools["nc_share_create_public_link"]


async def test_link_expires_at_the_end_of_the_date_passed(
    nc_client: NextcloudClient, test_folder: str, create_link
):
    path = f"{test_folder}/link-{uuid.uuid4().hex[:8]}.txt"
    await nc_client.webdav.write_file(path, b"shared\n", "text/plain")
    try:
        # Three days out by the UTC date: in the future in every time zone.
        last_day = (datetime.now(timezone.utc).date() + timedelta(days=3)).isoformat()

        result = await create_link(path, CTX, expire_date=last_day)

        assert result.expiration == f"{last_day} 23:59:59"
        stored = await nc_client.sharing.get_share(result.share_id)
        assert stored["expiration"] == result.expiration
        # Read-only: 1, or 17 while federation on public shares is allowed.
        assert result.permissions in (1, 17)

        with pytest.raises(ToolError, match="refused"):
            await create_link(path, CTX, expire_date="2000-01-01")
    finally:
        # Every share on the test file, so a link the refusal check did not
        # expect is removed too.
        for share in await nc_client.sharing.list_shares(path=path):
            await nc_client.sharing.delete_share(int(share["id"]))
        await nc_client.webdav.delete_resource(path)
