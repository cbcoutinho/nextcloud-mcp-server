"""Unit tests for ``nc_notes_get_note``'s shared-note fallback (Deck card #1667).

The Notes API serves only the caller's Notes folder. A note shared with the
caller can be mounted elsewhere (nextcloud/notes#1893), so on a 404 the tool
resolves the note id as a file id across the caller's whole tree.
"""

import logging
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

import httpx2
import pytest
from mcp.server.mcpserver import MCPServer
from mcp.shared.exceptions import MCPError

from nextcloud_mcp_server.models.notes import Note
from nextcloud_mcp_server.server.notes import configure_notes_tools

pytestmark = pytest.mark.unit

CTX = SimpleNamespace(request_context=SimpleNamespace())
NOTE_ID = 465899


def _http_error(status: int) -> httpx2.HTTPStatusError:
    request = httpx2.Request("GET", "http://nc/x")
    return httpx2.HTTPStatusError(
        str(status), request=request, response=httpx2.Response(status, request=request)
    )


@pytest.fixture(autouse=True)
def basicauth_mode():
    """Pin ``require_scopes`` to the BasicAuth pass-through path."""
    with patch(
        "nextcloud_mcp_server.auth.scope_authorization.get_settings",
        return_value=SimpleNamespace(enable_login_flow=False),
    ):
        yield


@pytest.fixture
def client():
    return SimpleNamespace(
        notes=SimpleNamespace(get_note=AsyncMock(side_effect=_http_error(404))),
        webdav=SimpleNamespace(
            search_files=AsyncMock(return_value=[]),
            read_file=AsyncMock(return_value=(b"# ADR\nbody", "text/markdown", "e1")),
        ),
    )


def _row(path: str, mount_type: str = "shared") -> dict:
    return {
        "path": path,
        "file_id": NOTE_ID,
        "mount-type": mount_type,
        "last_modified": "Sat, 28 Nov 2026 20:19:33 GMT",
    }


@pytest.fixture
def get_note(mocker, client):
    mcp = MCPServer(name="test-notes-tools")
    configure_notes_tools(mcp)
    tools = {t.name: t for t in mcp._tool_manager.list_tools()}

    async def fake_get_client(ctx):
        return client

    mocker.patch(
        "nextcloud_mcp_server.server.notes.get_client", side_effect=fake_get_client
    )
    return tools["nc_notes_get_note"].fn


async def test_shared_note_outside_notes_folder_is_read_via_files(get_note, client):
    """A note mounted at /Deck through a received share is read via Files."""
    client.webdav.search_files.return_value = [_row("/Deck/ADR.md")]

    note = await get_note(note_id=NOTE_ID, ctx=CTX)

    assert isinstance(note, Note)
    assert (note.id, note.title, note.content) == (NOTE_ID, "ADR", "# ADR\nbody")
    assert note.etag == "e1"
    assert note.readonly is True
    assert note.modified == 1795897173
    client.webdav.read_file.assert_awaited_once_with("/Deck/ADR.md")


@pytest.mark.parametrize("last_modified", ["not a date", "", None])
async def test_unusable_last_modified_still_returns_the_note(
    get_note, client, last_modified
):
    """A malformed DAV date costs the timestamp, never the read."""
    row = _row("/Deck/ADR.md") | {"last_modified": last_modified}
    client.webdav.search_files.return_value = [row]

    note = await get_note(note_id=NOTE_ID, ctx=CTX)

    assert (note.content, note.modified) == ("# ADR\nbody", 0)


async def test_short_read_is_logged_and_reported_not_found(get_note, client, caplog):
    """read_file's short-read RemoteProtocolError is a RequestError: not found."""
    client.webdav.search_files.return_value = [_row("/Deck/ADR.md")]
    client.webdav.read_file.side_effect = httpx2.RemoteProtocolError("short read")

    with (
        caplog.at_level(logging.WARNING, logger="nextcloud_mcp_server.server.notes"),
        pytest.raises(MCPError, match=f"Note {NOTE_ID} not found"),
    ):
        await get_note(note_id=NOTE_ID, ctx=CTX)
    assert "Shared-note lookup" in caplog.text


async def test_non_note_file_with_that_id_stays_not_found(get_note, client):
    """``notes.read`` must not become a way to read arbitrary files by id."""
    client.webdav.search_files.return_value = [_row("/Deck/report.pdf")]

    with pytest.raises(MCPError, match=f"Note {NOTE_ID} not found"):
        await get_note(note_id=NOTE_ID, ctx=CTX)
    client.webdav.read_file.assert_not_awaited()


async def test_own_file_outside_notes_folder_stays_not_found(get_note, client):
    """Only received shares qualify: the user's own ``Documents/plan.md`` is not
    a note, and ``notes.read`` must not read it by guessing its id."""
    client.webdav.search_files.return_value = [_row("/Documents/plan.md", "")]

    with pytest.raises(MCPError, match=f"Note {NOTE_ID} not found"):
        await get_note(note_id=NOTE_ID, ctx=CTX)
    client.webdav.read_file.assert_not_awaited()


async def test_id_absent_from_files_tree_stays_not_found(get_note):
    """An id the user cannot reach at all is still plainly not found."""
    with pytest.raises(MCPError, match=f"Note {NOTE_ID} not found"):
        await get_note(note_id=NOTE_ID, ctx=CTX)


async def test_files_lookup_error_is_logged_and_reported_not_found(
    get_note, client, caplog
):
    """A Files failure degrades to not found, but leaves a log line."""
    client.webdav.search_files.side_effect = _http_error(503)

    with (
        caplog.at_level(logging.WARNING, logger="nextcloud_mcp_server.server.notes"),
        pytest.raises(MCPError, match=f"Note {NOTE_ID} not found"),
    ):
        await get_note(note_id=NOTE_ID, ctx=CTX)
    assert "Shared-note lookup" in caplog.text


async def test_note_in_own_notes_folder_skips_files(get_note, client):
    """The common path costs no extra request."""
    client.notes.get_note.side_effect = None
    client.notes.get_note.return_value = {
        "id": 1,
        "title": "Mine",
        "content": "x",
        "modified": 1,
        "etag": "e",
    }

    note = await get_note(note_id=1, ctx=CTX)

    assert note.title == "Mine"
    client.webdav.search_files.assert_not_awaited()
