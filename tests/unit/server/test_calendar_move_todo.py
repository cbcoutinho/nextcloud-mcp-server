"""The move tool must publish and return the shared response envelope."""

import pytest
from mcp.server.mcpserver import MCPServer

from nextcloud_mcp_server.models.base import BaseResponse
from nextcloud_mcp_server.server.calendar import configure_calendar_tools

pytestmark = pytest.mark.unit


async def test_move_todo_returns_typed_response_and_publishes_schema(mocker):
    """Identifiers survive wrapping, and clients see success and timestamp."""
    client = mocker.MagicMock()
    client.calendar.move_todo = mocker.AsyncMock(
        return_value={
            "uid": "task-1",
            "href": "/dav/target/task-1.ics",
            "calendar_name": "target",
        }
    )
    mocker.patch(
        "nextcloud_mcp_server.server.calendar.get_client",
        mocker.AsyncMock(return_value=client),
    )
    mocker.patch(
        "nextcloud_mcp_server.auth.scope_authorization.get_settings",
        return_value=mocker.MagicMock(enable_login_flow=False),
    )
    mcp = MCPServer("test")
    configure_calendar_tools(mcp)
    tool = mcp._tool_manager.get_tool("nc_calendar_move_todo")

    response = await tool.fn(
        source_calendar_name="source",
        target_calendar_name="target",
        todo_uid="task-1",
        ctx=mocker.MagicMock(),
    )

    assert isinstance(response, BaseResponse)
    assert response.success is True
    assert response.timestamp.tzinfo is not None
    assert response.uid == "task-1"
    assert response.href == "/dav/target/task-1.ics"
    assert response.calendar_name == "target"
    client.calendar.move_todo.assert_awaited_once_with("source", "target", "task-1")
    schema = tool.output_schema
    assert schema is not None
    assert {"uid", "href", "calendar_name", "success", "timestamp"} <= set(
        schema["properties"]
    )
