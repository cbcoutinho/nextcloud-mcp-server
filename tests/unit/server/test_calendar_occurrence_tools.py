"""Unit tests for the ``recurrence_id`` parameter of the event update/delete tools.

Without it, both tools act on the whole stored event, which for a recurring
event is every occurrence. With it they must route to the occurrence client
methods, and never fall through to the series-wide ones.
"""

from __future__ import annotations

import pytest
from mcp.server.mcpserver import MCPServer
from mcp.server.mcpserver.exceptions import ToolError

from nextcloud_mcp_server.server.calendar import configure_calendar_tools

pytestmark = pytest.mark.unit

RID = "2026-11-24T18:00:00-08:00"


@pytest.fixture
def calendar_tools():
    mcp = MCPServer("test")
    configure_calendar_tools(mcp)
    return mcp._tool_manager


@pytest.fixture
def stub_client(mocker):
    client = mocker.MagicMock()
    client.calendar.update_event = mocker.AsyncMock(return_value={"uid": "ev-1"})
    client.calendar.delete_event = mocker.AsyncMock(
        return_value={"success": True, "status_code": 204}
    )
    client.calendar.update_event_occurrence = mocker.AsyncMock(
        return_value={"uid": "ev-1", "recurrence_id": RID, "etag": '"n"'}
    )
    client.calendar.delete_event_occurrence = mocker.AsyncMock(
        return_value={"uid": "ev-1", "recurrence_id": RID, "status_code": 200}
    )
    mocker.patch(
        "nextcloud_mcp_server.server.calendar.get_client",
        mocker.AsyncMock(return_value=client),
    )
    mocker.patch(
        "nextcloud_mcp_server.auth.scope_authorization.get_settings",
        return_value=mocker.MagicMock(enable_login_flow=False),
    )
    return client


async def test_update_with_recurrence_id_changes_only_that_occurrence(
    calendar_tools, stub_client, mocker
):
    await calendar_tools.get_tool("nc_calendar_update_event").fn(
        calendar_name="Personal",
        event_uid="ev-1",
        ctx=mocker.MagicMock(),
        title="Yoga (sub)",
        recurrence_id=RID,
        etag='"caller"',
    )

    stub_client.calendar.update_event.assert_not_called()
    args = stub_client.calendar.update_event_occurrence.call_args.args
    assert args == ("Personal", "ev-1", RID, {"title": "Yoga (sub)"}, '"caller"')


async def test_update_without_recurrence_id_updates_the_series(
    calendar_tools, stub_client, mocker
):
    await calendar_tools.get_tool("nc_calendar_update_event").fn(
        calendar_name="Personal",
        event_uid="ev-1",
        ctx=mocker.MagicMock(),
        title="Yoga",
    )

    stub_client.calendar.update_event_occurrence.assert_not_called()
    stub_client.calendar.update_event.assert_awaited_once()


async def test_delete_with_recurrence_id_cancels_only_that_occurrence(
    calendar_tools, stub_client, mocker
):
    result = await calendar_tools.get_tool("nc_calendar_delete_event").fn(
        calendar_name="Personal",
        event_uid="ev-1",
        ctx=mocker.MagicMock(),
        recurrence_id=RID,
    )

    stub_client.calendar.delete_event.assert_not_called()
    stub_client.calendar.delete_event_occurrence.assert_awaited_once_with(
        "Personal", "ev-1", RID
    )
    assert result.success is True
    assert result.recurrence_id == RID
    assert "rest of the series is unchanged" in (result.message or "")


async def test_delete_without_recurrence_id_deletes_the_event(
    calendar_tools, stub_client, mocker
):
    result = await calendar_tools.get_tool("nc_calendar_delete_event").fn(
        calendar_name="Personal", event_uid="ev-1", ctx=mocker.MagicMock()
    )

    stub_client.calendar.delete_event_occurrence.assert_not_called()
    stub_client.calendar.delete_event.assert_awaited_once_with("Personal", "ev-1")
    assert result.recurrence_id is None


@pytest.mark.parametrize(
    ("tool_name", "client_method", "extra"),
    [
        ("nc_calendar_update_event", "update_event_occurrence", {"title": "x"}),
        ("nc_calendar_delete_event", "delete_event_occurrence", {}),
    ],
)
async def test_unknown_occurrence_is_a_tool_error_not_a_series_write(
    calendar_tools, stub_client, mocker, tool_name, client_method, extra
):
    getattr(stub_client.calendar, client_method).side_effect = ValueError(
        "No occurrence of this series starts at 2026-11-25"
    )

    with pytest.raises(ToolError, match="No occurrence"):
        await calendar_tools.get_tool(tool_name).fn(
            calendar_name="Personal",
            event_uid="ev-1",
            ctx=mocker.MagicMock(),
            recurrence_id="2026-11-25",
            **extra,
        )

    stub_client.calendar.update_event.assert_not_called()
    stub_client.calendar.delete_event.assert_not_called()
