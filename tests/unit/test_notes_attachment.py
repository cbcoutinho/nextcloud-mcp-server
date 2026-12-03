"""Note attachments read through MCP, byte for byte (Deck card #1949).

Both the tool and the resource used to put raw ``bytes`` in a dict, which the
SDK could not serialise for anything but UTF-8. These go through
``Client(server)`` so the SDK's own serialisation is what is tested, not the
handler's return value.
"""

import base64
import json
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

import httpx2
import pytest
from mcp.client import Client
from mcp.shared.exceptions import MCPError
from mcp.types import BlobResourceContents
from nextcloud_client.webdav import OversizeDownload

from nextcloud_mcp_server.errors import NextcloudMCPServer
from nextcloud_mcp_server.server.notes import configure_notes_tools
from nextcloud_mcp_server.server.webdav import RAW_CONTENT_MAX_BYTES

pytestmark = pytest.mark.unit

NOTE_ID = 42

# (filename, bytes, MIME type Nextcloud reports, encoding the tool should pick)
CASES = [
    pytest.param(
        "scan.pdf",
        b"%PDF-1.7\n\xff\xfe\x00",
        "application/pdf",
        "base64",
        id="binary",
    ),
    pytest.param(
        "readme.md",
        "café — \U0001f600\r\n".encode(),
        "text/markdown",
        "utf-8",
        id="utf8-text",
    ),
    pytest.param(
        "legacy.txt",
        "café naïve".encode("latin-1"),
        "text/plain",
        "base64",
        id="non-utf8-text",
    ),
    pytest.param("empty.txt", b"", "text/plain", "utf-8", id="empty"),
]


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
def get_attachment(mocker) -> AsyncMock:
    mock = AsyncMock()
    client = SimpleNamespace(notes=SimpleNamespace(get_attachment=mock))

    async def fake_get_client(ctx):
        return client

    mocker.patch(
        "nextcloud_mcp_server.server.notes.get_client", side_effect=fake_get_client
    )
    return mock


@pytest.fixture
def server() -> NextcloudMCPServer:
    mcp = NextcloudMCPServer("notes-attachment-test")
    configure_notes_tools(mcp)
    return mcp


async def _call_tool(server, filename: str):
    async with Client(server) as client:
        return await client.call_tool(
            "nc_notes_get_attachment",
            {"note_id": NOTE_ID, "attachment_filename": filename},
        )


def _uri(filename: str) -> str:
    return f"nc://Notes/{NOTE_ID}/attachments/{filename}"


@pytest.mark.parametrize(("filename", "data", "mime_type", "encoding"), CASES)
async def test_tool_round_trips_bytes(
    server, get_attachment, filename, data, mime_type, encoding
):
    get_attachment.return_value = (data, mime_type)

    result = await _call_tool(server, filename)

    assert not result.is_error, result.content
    payload = json.loads(result.content[0].text)
    assert payload["encoding"] == encoding
    decoded = (
        base64.b64decode(payload["content"])
        if encoding == "base64"
        else payload["content"].encode("utf-8")
    )
    assert decoded == data
    assert payload["size"] == len(data)
    assert payload["mime_type"] == mime_type
    assert payload["uri"] == _uri(filename)
    assert payload["success"] is True
    get_attachment.assert_awaited_once()
    assert get_attachment.await_args.args == (
        NOTE_ID,
        f".attachments.{NOTE_ID}/{filename}",
    )
    assert get_attachment.await_args.kwargs["max_bytes"](mime_type) == (
        RAW_CONTENT_MAX_BYTES
    )


@pytest.mark.parametrize(("filename", "data", "mime_type", "encoding"), CASES)
async def test_resource_round_trips_bytes_as_blob(
    server, get_attachment, filename, data, mime_type, encoding
):
    get_attachment.return_value = (data, mime_type)

    async with Client(server) as client:
        result = await client.read_resource(_uri(filename))

    [contents] = result.contents
    assert isinstance(contents, BlobResourceContents)
    assert base64.b64decode(contents.blob) == data
    # The SDK fixes one MIME type per template; the real type is the tool's.
    assert contents.mime_type == "application/octet-stream"
    assert str(contents.uri) == _uri(filename)


async def test_tool_omits_content_over_the_size_limit(server, get_attachment):
    get_attachment.side_effect = OversizeDownload("too big")

    result = await _call_tool(server, "huge.bin")

    assert not result.is_error, result.content
    payload = json.loads(result.content[0].text)
    assert payload["content"] is None
    assert payload["encoding"] is None
    assert payload["size"] is None
    assert "larger than the 5 MB" in payload["message"]


async def test_resource_refuses_over_the_size_limit(server, get_attachment):
    get_attachment.side_effect = OversizeDownload("too big")

    async with Client(server) as client:
        with pytest.raises(MCPError, match="larger than the 5 MB"):
            await client.read_resource(_uri("huge.bin"))


@pytest.mark.parametrize(
    ("status", "message"),
    [
        (404, f"Attachment gone.png not found for note {NOTE_ID}"),
        (403, f"Access denied to attachment gone.png for note {NOTE_ID}"),
    ],
)
async def test_tool_keeps_missing_and_denied_errors(
    server, get_attachment, status, message
):
    get_attachment.side_effect = _http_error(status)

    result = await _call_tool(server, "gone.png")

    assert result.is_error
    assert message in result.content[0].text


@pytest.mark.parametrize(
    ("status", "message"),
    [
        (404, f"Attachment gone.png not found for note {NOTE_ID}"),
        (403, f"Access denied to attachment gone.png for note {NOTE_ID}"),
    ],
)
async def test_resource_reports_missing_and_denied(
    server, get_attachment, status, message
):
    get_attachment.side_effect = _http_error(status)

    async with Client(server) as client:
        with pytest.raises(MCPError, match=message):
            await client.read_resource(_uri("gone.png"))
