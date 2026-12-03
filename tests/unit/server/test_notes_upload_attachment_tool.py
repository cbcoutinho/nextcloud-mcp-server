"""Tool-layer tests for ``nc_notes_upload_attachment``.

What only the tool decides: bad base64 costs no request, each upload failure
reads as its cause (405 is an old Notes app, not a server error), and once the
file is stored, a failure to add the link names the stored file instead of
inviting a retry that would upload a second copy.
"""

import base64
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

import httpx2
import pytest
from mcp.server.mcpserver import MCPServer
from mcp.shared.exceptions import MCPError

from nextcloud_mcp_server.capabilities import get_required_capability
from nextcloud_mcp_server.server.notes import configure_notes_tools

pytestmark = pytest.mark.unit

PNG = base64.b64encode(b"\x89PNG fake").decode()
CTX = SimpleNamespace(request_context=SimpleNamespace())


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
def notes(mocker):
    notes = AsyncMock()
    notes.upload_attachment.return_value = ".attachments.7/board.png"
    notes.get_note.return_value = {"id": 7, "content": "# Plan", "etag": "e1"}
    notes.update.return_value = {"id": 7, "content": "...", "etag": "e2"}
    client = SimpleNamespace(notes=notes)

    async def fake_get_client(_ctx):
        return client

    mocker.patch(
        "nextcloud_mcp_server.server.notes.get_client", side_effect=fake_get_client
    )
    return notes


@pytest.fixture
def tool():
    mcp = MCPServer(name="test-notes-upload")
    configure_notes_tools(mcp)
    return {t.name: t for t in mcp._tool_manager.list_tools()}[
        "nc_notes_upload_attachment"
    ]


@pytest.fixture
def upload(tool):
    """Resolved outside ``pytest.raises`` blocks so only the call can throw."""
    return tool.fn


def _http_error(status: int) -> httpx2.HTTPStatusError:
    request = httpx2.Request("POST", "https://nc.example/index.php/apps/notes")
    response = httpx2.Response(status, request=request)
    return httpx2.HTTPStatusError(str(status), request=request, response=response)


async def test_upload_returns_stored_name_and_markdown(upload, notes):
    result = await upload(7, "board.png", PNG, CTX)

    notes.upload_attachment.assert_awaited_once_with(
        note_id=7, filename="board.png", content=b"\x89PNG fake", mime_type=None
    )
    assert result.filename == ".attachments.7/board.png"
    assert result.markdown == "![board.png](.attachments.7/board.png)"
    assert (result.inserted, result.etag) == (False, None)
    notes.update.assert_not_awaited()


async def test_insert_appends_on_its_own_line_with_the_etag(upload, notes):
    result = await upload(7, "board.png", PNG, CTX, insert_into_note=True)

    notes.update.assert_awaited_once_with(
        note_id=7,
        etag="e1",
        content="# Plan\n![board.png](.attachments.7/board.png)\n",
    )
    assert (result.inserted, result.etag) == (True, "e2")


async def test_insert_into_empty_note(upload, notes):
    notes.get_note.return_value = {"id": 7, "content": "", "etag": "e1"}

    await upload(7, "board.png", PNG, CTX, insert_into_note=True)

    assert notes.update.await_args.kwargs["content"] == (
        "![board.png](.attachments.7/board.png)\n"
    )


async def test_concurrent_edit_names_the_stored_file(upload, notes):
    notes.update.side_effect = _http_error(412)

    with pytest.raises(MCPError) as exc:
        await upload(7, "board.png", PNG, CTX, insert_into_note=True)

    message = str(exc.value)
    assert ".attachments.7/board.png" in message
    assert "do not upload the file again" in message
    notes.upload_attachment.assert_awaited_once()


async def test_other_insert_failure_names_the_stored_file(upload, notes):
    notes.update.side_effect = _http_error(500)

    with pytest.raises(MCPError, match=r"uploaded as '\.attachments\.7/board\.png'"):
        await upload(7, "board.png", PNG, CTX, insert_into_note=True)


async def test_invalid_base64_sends_nothing(upload, notes):
    with pytest.raises(MCPError, match="not valid base64"):
        await upload(7, "board.png", "not base64!", CTX)

    notes.upload_attachment.assert_not_awaited()


@pytest.mark.parametrize(
    "status, message",
    [
        (404, "Note 7 not found"),
        (400, "Invalid attachment file name"),
        (403, "Access denied"),
        (405, "Notes API 1.4"),
        (500, "server error"),
    ],
)
async def test_upload_errors(upload, notes, status, message):
    notes.upload_attachment.side_effect = _http_error(status)

    with pytest.raises(MCPError, match=message):
        await upload(7, "board.png", PNG, CTX)


def test_gated_on_notes_4_12_3(tool):
    assert get_required_capability(tool.fn) == ("notes", "4.12.3", None)


def test_annotated_not_idempotent(tool):
    assert tool.annotations.idempotent_hint is False
    assert tool.annotations.open_world_hint is True
