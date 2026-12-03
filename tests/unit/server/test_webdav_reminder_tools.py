"""Tool-layer tests for the file reminder tools.

What only the tool decides: ``due`` is parsed and checked before any request
(a naive or past time costs no round-trip), the excluded-tag guard and the
file lookup run before the reminder call, and a disabled files_reminders app
reads as that rather than as "file not found".
"""

from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

import httpx2
import pytest
from mcp.server.mcpserver import MCPServer
from mcp.server.mcpserver.exceptions import ToolError
from nextcloud_client.files_reminders import ReminderNotMovedError

from nextcloud_mcp_server.server.webdav import configure_webdav_tools

pytestmark = pytest.mark.unit


@pytest.fixture(autouse=True)
def basicauth_mode():
    """Pin ``require_scopes`` to the BasicAuth pass-through path (see
    ``test_webdav_tools_exclusion.py`` for why this must be explicit)."""
    with patch(
        "nextcloud_mcp_server.auth.scope_authorization.get_settings",
        return_value=SimpleNamespace(enable_login_flow=False),
    ):
        yield


@pytest.fixture
def fake_client(mocker):
    client = SimpleNamespace(webdav=AsyncMock(), files_reminders=AsyncMock())
    client.webdav.get_fileid.return_value = "42"
    client.files_reminders.get_reminder.return_value = "2030-01-02T09:00:00+00:00"
    client.files_reminders.set_reminder.return_value = True
    client.files_reminders.remove_reminder.return_value = True

    async def fake_get_client(_ctx):
        return client

    mocker.patch(
        "nextcloud_mcp_server.server.webdav.get_client", side_effect=fake_get_client
    )
    return client


@pytest.fixture(autouse=True)
def no_excluded_tags(mocker):
    async def fake(*_, **__):
        return set()

    return mocker.patch(
        "nextcloud_mcp_server.server.webdav.get_excluded_file_paths", side_effect=fake
    )


@pytest.fixture
def tools() -> dict:
    mcp = MCPServer(name="test-webdav-reminder-tools")
    configure_webdav_tools(mcp)
    return {t.name: t for t in mcp._tool_manager.list_tools()}


@pytest.fixture
def set_reminder(tools):
    """Resolved outside ``pytest.raises`` blocks so only the call can throw."""
    return tools["nc_webdav_set_reminder"].fn


@pytest.fixture
def get_reminder(tools):
    return tools["nc_webdav_get_reminder"].fn


@pytest.fixture
def remove_reminder(tools):
    return tools["nc_webdav_remove_reminder"].fn


def _ctx() -> SimpleNamespace:
    return SimpleNamespace(request_context=SimpleNamespace())


def _ocs_error(status: int, code: int) -> httpx2.HTTPStatusError:
    request = httpx2.Request(
        "PUT", "https://nc.example/ocs/v2.php/apps/files_reminders"
    )
    body = {"ocs": {"meta": {"statuscode": code, "message": ""}, "data": []}}
    response = httpx2.Response(status, json=body, request=request)
    return httpx2.HTTPStatusError(str(status), request=request, response=response)


def _future(hours: int = 24) -> datetime:
    return datetime.now(timezone.utc) + timedelta(hours=hours)


async def test_get_reminder(get_reminder, fake_client):
    result = await get_reminder("Reports/q3.pdf", _ctx())

    assert (result.file_id, result.due_date) == (42, "2030-01-02T09:00:00+00:00")
    fake_client.files_reminders.get_reminder.assert_awaited_once_with(42)


async def test_get_reminder_none_set(get_reminder, fake_client):
    fake_client.files_reminders.get_reminder.return_value = None

    result = await get_reminder("Reports/q3.pdf", _ctx())

    assert result.due_date is None


async def test_set_reminder_passes_an_aware_time_and_reports_utc(
    set_reminder, fake_client
):
    due = _future().astimezone(timezone(timedelta(hours=1))).replace(microsecond=0)

    result = await set_reminder("Reports/q3.pdf", due.isoformat(), _ctx())

    (file_id, sent), _ = fake_client.files_reminders.set_reminder.await_args
    assert (file_id, sent) == (42, due)
    assert result.created is True
    assert result.due_date == due.astimezone(timezone.utc).isoformat()


async def test_set_reminder_accepts_z(set_reminder, fake_client):
    due = _future().replace(microsecond=0)
    zulu = due.isoformat().replace("+00:00", "Z")

    await set_reminder("Reports/q3.pdf", zulu, _ctx())

    fake_client.files_reminders.set_reminder.assert_awaited_once_with(42, due)


@pytest.mark.parametrize(
    "due, reason",
    [
        ("tomorrow", "Invalid due"),
        ("2030-01-02T09:00:00", "no timezone"),
        ("2030-01-02", "no timezone"),
        ("2000-01-02T09:00:00+00:00", "not in the future"),
    ],
    ids=["not-iso", "naive", "date-only", "past"],
)
async def test_set_reminder_refuses_bad_times_before_any_request(
    set_reminder, fake_client, due, reason
):
    with pytest.raises(ToolError, match=reason):
        await set_reminder("Reports/q3.pdf", due, _ctx())

    fake_client.webdav.get_fileid.assert_not_awaited()
    fake_client.files_reminders.set_reminder.assert_not_awaited()


async def test_set_reminder_not_moved_names_the_remedy(set_reminder, fake_client):
    due = _future().replace(microsecond=0)
    fake_client.files_reminders.set_reminder.side_effect = ReminderNotMovedError(
        42, due, "2030-01-02T09:00:00+00:00"
    )

    with pytest.raises(ToolError, match="kept it at 2030-01-02T09:00:00") as exc:
        await set_reminder("Reports/q3.pdf", due.isoformat(), _ctx())

    assert "nc_webdav_remove_reminder" in str(exc.value)


async def test_set_reminder_server_400(set_reminder, fake_client):
    fake_client.files_reminders.set_reminder.side_effect = _ocs_error(400, 400)

    with pytest.raises(ToolError, match="refused the reminder time"):
        await set_reminder("Reports/q3.pdf", _future().isoformat(), _ctx())


@pytest.mark.parametrize(
    "tool_name, method",
    [
        ("nc_webdav_get_reminder", "get_reminder"),
        ("nc_webdav_set_reminder", "set_reminder"),
        ("nc_webdav_remove_reminder", "remove_reminder"),
    ],
)
async def test_disabled_app_is_named(tools, fake_client, tool_name, method):
    getattr(fake_client.files_reminders, method).side_effect = _ocs_error(404, 998)
    fn = tools[tool_name].fn
    args = (
        ("Reports/q3.pdf", _future().isoformat())
        if method == "set_reminder"
        else ("Reports/q3.pdf",)
    )

    with pytest.raises(ToolError, match="files_reminders app is disabled"):
        await fn(*args, _ctx())


async def test_set_reminder_other_404_propagates(set_reminder, fake_client):
    """A 404 that is not the disabled-app 998 is not relabelled."""
    fake_client.files_reminders.set_reminder.side_effect = _ocs_error(404, 404)

    with pytest.raises(httpx2.HTTPStatusError):
        await set_reminder("Reports/q3.pdf", _future().isoformat(), _ctx())


async def test_remove_reminder(remove_reminder, fake_client):
    result = await remove_reminder("Reports/q3.pdf", _ctx())

    assert result.removed is True
    fake_client.files_reminders.remove_reminder.assert_awaited_once_with(42)


async def test_remove_reminder_none_set(remove_reminder, fake_client):
    fake_client.files_reminders.remove_reminder.return_value = False

    result = await remove_reminder("Reports/q3.pdf", _ctx())

    assert result.removed is False


async def test_missing_file_is_refused(set_reminder, fake_client):
    fake_client.webdav.get_fileid.return_value = None

    with pytest.raises(ToolError, match="File not found"):
        await set_reminder("nope.pdf", _future().isoformat(), _ctx())

    fake_client.files_reminders.set_reminder.assert_not_awaited()


async def test_excluded_path_is_refused(set_reminder, fake_client, no_excluded_tags):
    no_excluded_tags.side_effect = None
    no_excluded_tags.return_value = {"private"}

    with pytest.raises(ToolError, match="excluded tag"):
        await set_reminder("private/x.pdf", _future().isoformat(), _ctx())

    fake_client.files_reminders.set_reminder.assert_not_awaited()
