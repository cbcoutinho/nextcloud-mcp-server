"""``nc_calendar_list_calendars`` reports a failed listing (Deck card #2664).

A live Nextcloud cannot be made to answer 502/503 on demand, so the listing is
made to fail another way: the client's calendar home is pointed at a collection
(under the user's real home) that does not exist, which the real server answers with 404. Every non-207
status takes the same path, and the unit tests cover 502/503 directly.

The tool runs in-process (the Docker MCP server's client cannot be redirected),
against the real Docker Nextcloud through the ``nc_client`` fixture.
"""

import uuid

import pytest
from mcp.client import Client
from nextcloud_client import NextcloudClient

from nextcloud_mcp_server.errors import NextcloudMCPServer
from nextcloud_mcp_server.server.calendar import configure_calendar_tools

pytestmark = pytest.mark.integration


async def test_list_calendars_on_missing_home_is_tool_error(
    nc_client: NextcloudClient, mocker
) -> None:
    calendar = nc_client.calendar
    await calendar._ensure_calendar_home()
    saved = (calendar._calendar_home_url, calendar._principal_resolved)
    # A collection under the user's real home that does not exist: 404.
    calendar._calendar_home_url = f"{saved[0]}missing-{uuid.uuid4().hex[:10]}/"
    calendar._principal_resolved = True
    mocker.patch(
        "nextcloud_mcp_server.server.calendar.get_client",
        mocker.AsyncMock(return_value=nc_client),
    )
    mocker.patch(
        "nextcloud_mcp_server.auth.scope_authorization.get_settings",
        return_value=mocker.MagicMock(enable_login_flow=False),
    )
    mcp = NextcloudMCPServer("test")
    configure_calendar_tools(mcp)

    try:
        async with Client(mcp) as session:
            result = await session.call_tool("nc_calendar_list_calendars", {})
    finally:
        # The session-scoped client is shared with other tests.
        calendar._calendar_home_url, calendar._principal_resolved = saved

    assert result.is_error is True, result.content
    text = result.content[0].text
    assert "Calendar listing failed" in text
    assert "404" in text
