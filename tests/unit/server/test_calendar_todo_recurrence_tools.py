"""Unit tests for what the todo tools forward about recurrence (GH #1658).

``nc_calendar_create_todo`` and ``nc_calendar_update_todo`` had no recurrence
parameters, so a recurring todo could not be created through MCP at all. The
client-side iCal handling is pinned in
``tests/unit/client/test_calendar_todo_recurrence_write.py``; these pin the
tool layer, which is where an omitted key would silently drop the argument.
"""

from __future__ import annotations

import pytest
from mcp.server.mcpserver import MCPServer

from nextcloud_mcp_server.server.calendar import configure_calendar_tools

pytestmark = pytest.mark.unit


@pytest.fixture
def calendar_tools():
    mcp = MCPServer("test")
    configure_calendar_tools(mcp)
    return mcp._tool_manager


@pytest.fixture
def stub_client(mocker):
    client = mocker.MagicMock()
    client.calendar.create_todo = mocker.AsyncMock(return_value={"uid": "todo-1"})
    client.calendar.update_todo = mocker.AsyncMock(
        return_value={"uid": "todo-1", "href": "/dav/todo-1.ics", "etag": '"new"'}
    )
    mocker.patch(
        "nextcloud_mcp_server.server.calendar.get_client",
        mocker.AsyncMock(return_value=client),
    )
    # Pin the deployment mode: @require_scopes denies a context without a
    # verified token only under login-flow.
    mocker.patch(
        "nextcloud_mcp_server.auth.scope_authorization.get_settings",
        return_value=mocker.MagicMock(enable_login_flow=False),
    )
    return client


async def test_create_forwards_the_recurrence_fields(
    calendar_tools, stub_client, mocker
):
    await calendar_tools.get_tool("nc_calendar_create_todo").fn(
        calendar_name="personal",
        summary="Pay rent",
        ctx=mocker.MagicMock(),
        dtstart="2026-01-01",
        recurrence_rule="FREQ=MONTHLY",
        recurrence_end_date="2026-12-31",
    )

    todo_data = stub_client.calendar.create_todo.call_args.args[1]
    assert todo_data["recurrence_rule"] == "FREQ=MONTHLY"
    assert todo_data["recurrence_end_date"] == "2026-12-31"


async def test_update_forwards_the_recurrence_fields(
    calendar_tools, stub_client, mocker
):
    await calendar_tools.get_tool("nc_calendar_update_todo").fn(
        calendar_name="personal",
        todo_uid="todo-1",
        ctx=mocker.MagicMock(),
        recurrence_rule="",
        recurrence_end_date="2026-12-31",
    )

    todo_data = stub_client.calendar.update_todo.call_args.args[2]
    assert todo_data["recurrence_rule"] == ""
    assert todo_data["recurrence_end_date"] == "2026-12-31"


async def test_update_leaves_recurrence_alone_when_not_passed(
    calendar_tools, stub_client, mocker
):
    """An absent key keeps the stored rule; ``""`` would remove the series."""
    await calendar_tools.get_tool("nc_calendar_update_todo").fn(
        calendar_name="personal",
        todo_uid="todo-1",
        ctx=mocker.MagicMock(),
        summary="Renamed",
    )

    todo_data = stub_client.calendar.update_todo.call_args.args[2]
    assert "recurrence_rule" not in todo_data
    assert "recurrence_end_date" not in todo_data
