"""``nc_notes_get_attachment``: images as image blocks, notes in any category.

How other files are encoded, the 5 MB limit and the errors are covered in
``tests/unit/test_notes_attachment.py``. These pin which attachments travel as
an MCP image block, how a large one is scaled, and where an attachment is
looked up.
"""

import base64
import io
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

import httpx2
import pytest
from mcp.client import Client
from mcp.shared.exceptions import MCPError
from mcp.types import ImageContent, TextContent
from PIL import Image

from nextcloud_mcp_server.capabilities import get_required_capability
from nextcloud_mcp_server.errors import NextcloudMCPServer
from nextcloud_mcp_server.server.notes import configure_notes_tools
from nextcloud_mcp_server.server.webdav import RAW_CONTENT_MAX_BYTES
from nextcloud_mcp_server.server.webdav_image import ORIGINAL_MAX_BYTES

pytestmark = pytest.mark.unit

PNG = b"\x89PNG\r\n\x1a\n\x00\x00\x00\rIHDR\xff\xfe"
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
    notes.get_attachment.return_value = (PNG, "image/png")
    client = SimpleNamespace(notes=notes)

    async def fake_get_client(_ctx):
        return client

    mocker.patch(
        "nextcloud_mcp_server.server.notes.get_client", side_effect=fake_get_client
    )
    return notes


@pytest.fixture
def server() -> NextcloudMCPServer:
    mcp = NextcloudMCPServer("test-notes-get-attachment")
    configure_notes_tools(mcp)
    return mcp


@pytest.fixture
def tool(server):
    return {t.name: t for t in server._tool_manager.list_tools()}[
        "nc_notes_get_attachment"
    ]


@pytest.fixture
def get_attachment(tool):
    """Resolved outside ``pytest.raises`` blocks so only the call can throw."""
    return tool.fn


def _http_error(status: int) -> httpx2.HTTPStatusError:
    request = httpx2.Request("GET", "https://nc.example/index.php/apps/notes")
    response = httpx2.Response(status, request=request)
    return httpx2.HTTPStatusError(str(status), request=request, response=response)


def _paths(notes) -> list[str]:
    return [call.args[1] for call in notes.get_attachment.await_args_list]


def _real_png(width: int, height: int) -> bytes:
    out = io.BytesIO()
    Image.new("RGB", (width, height), (200, 30, 30)).save(out, format="PNG")
    return out.getvalue()


# --- images -----------------------------------------------------------------


async def test_image_comes_back_as_an_image_block_byte_for_byte(get_attachment, notes):
    result = await get_attachment(7, "board.png", CTX)

    image, text = result.content
    assert isinstance(image, ImageContent)
    assert image.mime_type == "image/png"
    assert base64.b64decode(image.data) == PNG
    assert isinstance(text, TextContent)
    details = result.structured_content
    assert details["filename"] == "board.png"
    assert details["mime_type"] == "image/png"
    assert details["size"] == len(PNG)
    assert details["content"] is None
    assert details["encoding"] is None
    assert "image block" in details["message"]


async def test_svg_is_returned_like_any_other_file(get_attachment, notes):
    notes.get_attachment.return_value = (b"<svg/>", "image/svg+xml")

    result = await get_attachment(7, "logo.svg", CTX)

    assert not any(isinstance(b, ImageContent) for b in result.content)
    assert base64.b64decode(result.structured_content["content"]) == b"<svg/>"


async def test_oversized_image_is_scaled_down(get_attachment, notes, mocker):
    big = _real_png(3000, 2000)
    notes.get_attachment.return_value = (big, "image/png")
    mocker.patch("nextcloud_mcp_server.server.notes.MAX_ENCODED_BYTES", 10)

    result = await get_attachment(7, "photo.png", CTX)

    image = result.content[0]
    assert isinstance(image, ImageContent)
    sent = Image.open(io.BytesIO(base64.b64decode(image.data)))
    assert sent.size == (1568, 1045)
    assert "1568x1045" in result.structured_content["message"]
    # The details are those of the stored file, not of the copy.
    assert result.structured_content["size"] == len(big)
    assert result.structured_content["mime_type"] == "image/png"


@pytest.mark.parametrize(
    "data", [PNG, _real_png(64, 64)[:-30]], ids=["not-an-image", "truncated"]
)
async def test_oversized_undecodable_image_is_refused(
    get_attachment, notes, mocker, data
):
    notes.get_attachment.return_value = (data, "image/png")
    mocker.patch("nextcloud_mcp_server.server.notes.MAX_ENCODED_BYTES", 4)

    with pytest.raises(MCPError, match="cannot be scaled down"):
        await get_attachment(7, "board.png", CTX)


async def test_only_images_may_exceed_the_inline_limit(get_attachment, notes):
    """An image is scaled before it is sent, other files are not."""
    await get_attachment(7, "board.png", CTX)

    max_bytes = notes.get_attachment.await_args.kwargs["max_bytes"]
    assert max_bytes("image/jpeg") == ORIGINAL_MAX_BYTES
    assert max_bytes("image/svg+xml") == RAW_CONTENT_MAX_BYTES
    assert max_bytes("application/pdf") == RAW_CONTENT_MAX_BYTES


async def test_resource_keeps_the_inline_limit_for_images(server, notes):
    """The resource returns the stored bytes, so it cannot scale."""
    async with Client(server) as client:
        result = await client.read_resource("nc://Notes/7/attachments/board.png")

    assert base64.b64decode(result.contents[0].blob) == PNG
    assert notes.get_attachment.await_args.kwargs["max_bytes"] == RAW_CONTENT_MAX_BYTES


# --- where an attachment is looked up ---------------------------------------


async def test_bare_name_tries_attachment_folder_then_flat(get_attachment, notes):
    """Notes 6.1 stores uploads in .attachments.<id>, Notes 6.0 flat."""
    notes.get_attachment.side_effect = [_http_error(404), (PNG, "image/png")]

    await get_attachment(7, "legacy.png", CTX)

    assert _paths(notes) == [".attachments.7/legacy.png", "legacy.png"]


async def test_bare_name_not_found_anywhere(get_attachment, notes):
    notes.get_attachment.side_effect = _http_error(404)

    with pytest.raises(MCPError, match="gone.png not found for note 7"):
        await get_attachment(7, "gone.png", CTX)

    assert _paths(notes) == [".attachments.7/gone.png", "gone.png"]


async def test_path_with_folder_is_tried_once(get_attachment, notes):
    notes.get_attachment.side_effect = _http_error(404)

    with pytest.raises(MCPError, match="not found for note 7"):
        await get_attachment(7, ".attachments.7/gone.png", CTX)

    assert _paths(notes) == [".attachments.7/gone.png"]


async def test_non_404_stops_the_search(get_attachment, notes):
    notes.get_attachment.side_effect = _http_error(403)

    with pytest.raises(MCPError, match="Access denied"):
        await get_attachment(7, "board.png", CTX)

    assert notes.get_attachment.await_count == 1


async def test_uri_of_a_path_reads_the_same_attachment(server, notes):
    """The slash is encoded, or the resource template would not match it."""
    async with Client(server) as client:
        result = await client.call_tool(
            "nc_notes_get_attachment",
            {"note_id": 7, "attachment_filename": ".attachments.7/board.png"},
        )
        await client.read_resource(result.structured_content["uri"])

    assert _paths(notes) == [".attachments.7/board.png"] * 2


def test_gated_on_notes_4_12_3(tool):
    assert get_required_capability(tool.fn) == ("notes", "4.12.3", None)
