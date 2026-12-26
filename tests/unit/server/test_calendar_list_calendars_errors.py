"""A failed calendar listing is a tool error, not an empty list (Deck card #2664)."""

from __future__ import annotations

import pytest
from mcp.client import Client
from nextcloud_client.dav_errors import dav_error_from_response

from nextcloud_mcp_server.errors import NextcloudMCPServer
from nextcloud_mcp_server.server.calendar import configure_calendar_tools

pytestmark = pytest.mark.unit


@pytest.mark.parametrize("status", [502, 503])
async def test_failed_listing_is_reported_as_tool_error(mocker, status):
    client = mocker.MagicMock()
    client.calendar.list_calendars = mocker.AsyncMock(
        side_effect=dav_error_from_response(
            status,
            method="PROPFIND",
            url="https://cloud.example.org/remote.php/dav/calendars/sam/",
            body=b"<html><body>Maintenance</body></html>",
        )
    )
    mocker.patch(
        "nextcloud_mcp_server.server.calendar.get_client",
        mocker.AsyncMock(return_value=client),
    )
    mocker.patch(
        "nextcloud_mcp_server.auth.scope_authorization.get_settings",
        return_value=mocker.MagicMock(enable_login_flow=False),
    )
    mcp = NextcloudMCPServer("test")
    configure_calendar_tools(mcp)

    async with Client(mcp) as session:
        result = await session.call_tool("nc_calendar_list_calendars", {})

    assert result.is_error is True
    text = result.content[0].text
    assert "Calendar listing failed" in text
    assert str(status) in text
    assert "total_count" not in text
