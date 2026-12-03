"""Tool-layer tests for ``nc_webdav_get_file_lock`` and ``nc_webdav_unlock_file``.

The client-layer tests cover the wire shapes. These cover what only the tool
decides: nothing is released before the excluded-tag guard and the lock read
have run, an unlocked file is an answer rather than an error, and each refusal
(someone else's lock, no files_lock app) reads as what it is.

Fixture shape mirrors ``tests/unit/test_webdav_comment_tools.py``.
"""

from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

import httpx2
import pytest
from mcp.server.mcpserver import MCPServer
from mcp.server.mcpserver.exceptions import ToolError

from nextcloud_mcp_server.server.webdav import configure_webdav_tools

pytestmark = pytest.mark.unit

UNLOCKED = {
    "supported": True,
    "locked": False,
    "owner_type": None,
    "owner": None,
    "owner_display_name": None,
    "editor": None,
    "lock_time": None,
    "lock_timeout": None,
}
TEXT_LOCK = {
    **UNLOCKED,
    "locked": True,
    "owner_type": 1,
    "owner_display_name": "Text",
    "editor": "text",
    "lock_time": 1794755325,
    "lock_timeout": -60,
}
BOB_LOCK = {
    **UNLOCKED,
    "locked": True,
    "owner_type": 0,
    "owner": "bob",
    "owner_display_name": "Bob",
}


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
    client = SimpleNamespace(webdav=AsyncMock(), files_lock=AsyncMock())
    client.webdav.get_fileid.return_value = "42"
    client.webdav.get_lock.return_value = dict(TEXT_LOCK)
    client.files_lock.unlock.return_value = True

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
    mcp = MCPServer(name="test-webdav-lock-tools")
    configure_webdav_tools(mcp)
    return {t.name: t for t in mcp._tool_manager.list_tools()}


@pytest.fixture
def unlock(tools):
    """Resolved outside ``pytest.raises`` blocks so only the call can throw."""
    return tools["nc_webdav_unlock_file"].fn


@pytest.fixture
def get_lock(tools):
    return tools["nc_webdav_get_file_lock"].fn


def _ctx() -> SimpleNamespace:
    return SimpleNamespace(request_context=SimpleNamespace())


def _http_error(status: int, body: dict | None = None) -> httpx2.HTTPStatusError:
    request = httpx2.Request("DELETE", "https://nc.example/ocs/v2.php/apps/files_lock")
    response = httpx2.Response(status, json=body or {"ocs": {}}, request=request)
    return httpx2.HTTPStatusError(str(status), request=request, response=response)


async def test_get_file_lock_reports_an_editor_lock(get_lock, fake_client):
    result = await get_lock("Notes/todo.md", _ctx())

    assert result.file_id == 42
    assert result.lock.locked is True
    assert result.lock.owner_type == "app"
    assert (result.lock.editor, result.lock.owner) == ("text", None)
    assert (result.lock.locked_at, result.lock.timeout_seconds) == (1794755325, -60)
    fake_client.files_lock.unlock.assert_not_awaited()


async def test_unlock_releases_an_editor_lock(unlock, fake_client):
    result = await unlock("Notes/todo.md", _ctx())

    fake_client.files_lock.unlock.assert_awaited_once_with(42)
    assert (result.was_locked, result.released) == (True, True)
    assert result.previous_lock is not None
    assert result.previous_lock.editor == "text"
    assert "Text editor" in result.message


async def test_unlocked_file_is_reported_not_raised(unlock, fake_client):
    fake_client.webdav.get_lock.return_value = dict(UNLOCKED)

    result = await unlock("Notes/todo.md", _ctx())

    assert (result.was_locked, result.released) == (False, False)
    assert result.previous_lock is None
    assert "not locked" in result.message
    fake_client.files_lock.unlock.assert_not_awaited()


async def test_lock_gone_before_release_is_reported(unlock, fake_client):
    """files_lock answers 412 when the lock vanished between read and release."""
    fake_client.files_lock.unlock.return_value = False

    result = await unlock("Notes/todo.md", _ctx())

    assert (result.was_locked, result.released) == (True, False)
    assert "gone" in result.message


async def test_someone_elses_lock_is_refused_by_name(unlock, fake_client):
    fake_client.webdav.get_lock.return_value = dict(BOB_LOCK)
    fake_client.files_lock.unlock.side_effect = _http_error(423)

    with pytest.raises(ToolError, match="locked by 'Bob', and Nextcloud refused"):
        await unlock("Shared/plan.md", _ctx())


async def test_missing_files_lock_app_on_release(unlock, fake_client):
    body = {"ocs": {"meta": {"statuscode": 998, "message": "Invalid query"}}}
    fake_client.files_lock.unlock.side_effect = _http_error(404, body)

    with pytest.raises(ToolError, match="files_lock"):
        await unlock("Notes/todo.md", _ctx())


async def test_other_release_errors_propagate(unlock, fake_client):
    fake_client.files_lock.unlock.side_effect = _http_error(500)

    with pytest.raises(httpx2.HTTPStatusError):
        await unlock("Notes/todo.md", _ctx())


@pytest.mark.parametrize(
    "tool_name", ["nc_webdav_get_file_lock", "nc_webdav_unlock_file"]
)
async def test_server_without_files_lock_is_refused(tools, fake_client, tool_name):
    fake_client.webdav.get_lock.return_value = {**UNLOCKED, "supported": False}
    fn = tools[tool_name].fn

    with pytest.raises(ToolError, match="files_lock"):
        await fn("Notes/todo.md", _ctx())

    fake_client.files_lock.unlock.assert_not_awaited()


async def test_missing_file_is_refused_before_anything_else(unlock, fake_client):
    fake_client.webdav.get_fileid.return_value = None

    with pytest.raises(ToolError, match="File not found"):
        await unlock("nope.md", _ctx())

    fake_client.webdav.get_lock.assert_not_awaited()
    fake_client.files_lock.unlock.assert_not_awaited()


async def test_excluded_path_is_refused(unlock, fake_client, no_excluded_tags):
    no_excluded_tags.side_effect = None
    no_excluded_tags.return_value = {"private"}

    with pytest.raises(ToolError, match="excluded tag"):
        await unlock("private/secret.md", _ctx())

    fake_client.files_lock.unlock.assert_not_awaited()


def test_unlock_is_annotated_destructive(tools):
    annotations = tools["nc_webdav_unlock_file"].annotations
    assert annotations.destructive_hint is True
    assert annotations.idempotent_hint is True
    assert tools["nc_webdav_get_file_lock"].annotations.read_only_hint is True


def test_unlock_description_warns_about_unsaved_changes(tools):
    description = " ".join(tools["nc_webdav_unlock_file"].description.split())
    assert "unsaved changes" in description
    assert "confirmed" in description
