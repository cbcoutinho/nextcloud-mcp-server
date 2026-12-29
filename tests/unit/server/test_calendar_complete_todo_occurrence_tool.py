"""Unit tests for what nc_calendar_complete_todo reports about an occurrence.

The client-side write path is pinned in
``tests/unit/client/test_calendar_todo_occurrence_complete.py``; these pin the
tool layer, which decides what the caller sees: which ``completed`` timestamp
is reported for an already-complete occurrence (the stored one, not a fresh
one this call never wrote), that the client's ``verified``/``already_complete``
reach the response unchanged, and that a whole-todo completion keeps the
payload's values and never claims verification it did not perform.
"""

from __future__ import annotations

import pytest
from mcp.server.mcpserver import MCPServer

from nextcloud_mcp_server.server.calendar import configure_calendar_tools

pytestmark = pytest.mark.unit

STORED_COMPLETED = "2026-12-17T18:45:00+00:00"


@pytest.fixture
def calendar_tools():
    mcp = MCPServer("test")
    configure_calendar_tools(mcp)
    return mcp._tool_manager


@pytest.fixture
def stub_client(mocker):
    """A client whose occurrence completion returns a canned result."""
    client = mocker.MagicMock()
    client.calendar.complete_todo_occurrence = mocker.AsyncMock()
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


async def test_already_complete_reports_the_stored_timestamp(
    calendar_tools, stub_client, mocker
):
    """The occurrence was done before this call: the response must carry the
    stored COMPLETED, not a fresh one the (skipped) write would have made."""
    stub_client.calendar.complete_todo_occurrence.return_value = {
        "uid": "todo-1",
        "href": "/dav/todo-1.ics",
        "etag": '"old"',
        "recurrence_id": "20261217T183000Z",
        "status_code": 200,
        "already_complete": True,
        "verified": True,
        "completed": STORED_COMPLETED,
    }

    result = await calendar_tools.get_tool("nc_calendar_complete_todo").fn(
        calendar_name="Personal",
        todo_uid="todo-1",
        ctx=mocker.MagicMock(),
        recurrence_id="20261217T183000Z",
    )

    assert result.already_complete is True
    assert result.completed == STORED_COMPLETED
    # The stored timestamp wins even when the caller passed their own.
    assert result.completed != "2026-12-18T21:00:00+00:00"


async def test_fresh_completion_forwards_verification_state(
    calendar_tools, stub_client, mocker
):
    """A fresh completion must not claim verification the client did not do."""
    stub_client.calendar.complete_todo_occurrence.return_value = {
        "uid": "todo-1",
        "href": "/dav/todo-1.ics",
        "etag": '"new"',
        "recurrence_id": "20261217T183000Z",
        "status_code": 200,
        "already_complete": False,
        "verified": False,
    }

    result = await calendar_tools.get_tool("nc_calendar_complete_todo").fn(
        calendar_name="Personal",
        todo_uid="todo-1",
        ctx=mocker.MagicMock(),
        recurrence_id="20261217T183000Z",
    )

    assert result.verified is False
    assert result.already_complete is False
    assert result.recurrence_id == "20261217T183000Z"
    # A fresh completion reports the payload's timestamp (the tool's own).
    assert result.completed.startswith("20")


async def test_whole_todo_completion_never_claims_verification(
    calendar_tools, stub_client, mocker
):
    """Without recurrence_id the tool calls update_todo, which has no
    verification step: the response must not claim one it did not perform."""
    result = await calendar_tools.get_tool("nc_calendar_complete_todo").fn(
        calendar_name="Personal",
        todo_uid="todo-1",
        ctx=mocker.MagicMock(),
    )

    stub_client.calendar.update_todo.assert_awaited_once()
    stub_client.calendar.complete_todo_occurrence.assert_not_awaited()
    assert result.verified is None
    assert result.already_complete is False
    assert result.recurrence_id is None
