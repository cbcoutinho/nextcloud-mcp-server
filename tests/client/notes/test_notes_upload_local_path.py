"""Integration test: upload a real-size photo by ``local_path`` and read it back.

A phone photo of a few MB is too large to pass as ``content_base64`` in one
tool call, which is what ``local_path`` is for. This writes a 6-megapixel,
photo-like JPEG of 3 to 5 MB (noise, so it does not compress away), uploads it
to a note by path, and checks two things:

* the stored attachment is byte-identical (read raw through the Notes API), and
* ``nc_notes_get_attachment`` returns it as an image block. At this size it is
  over the 3.5 MB sent as-is, so the block is the documented scaled-down copy
  (1568 px on the longer edge) and ``message`` says so.

Needs Notes 4.12.3 or later (API 1.4).
"""

import base64
import io
import random
import uuid
from datetime import date
from types import SimpleNamespace
from unittest.mock import patch

import pytest
from httpx2 import HTTPStatusError
from mcp.server.mcpserver import MCPServer
from mcp.types import ImageContent
from nextcloud_client import NextcloudClient
from PIL import Image, ImageFilter

from nextcloud_mcp_server.server.notes import configure_notes_tools

pytestmark = pytest.mark.integration

CTX = SimpleNamespace(request_context=SimpleNamespace())
MIB = 1024 * 1024


def _photo_like_jpeg() -> bytes:
    """A 3000x2000 JPEG of lightly blurred noise: about 4 MB, like a phone photo."""
    rnd = random.Random(20261115)
    noise = Image.frombytes("RGB", (3000, 2000), rnd.randbytes(3000 * 2000 * 3))
    out = io.BytesIO()
    noise.filter(ImageFilter.GaussianBlur(0.6)).save(out, format="JPEG", quality=90)
    return out.getvalue()


@pytest.fixture
def note_tools(nc_client: NextcloudClient, mocker):
    """The registered tool functions, served by the real client, with
    NOTES_ATTACHMENT_LOCAL_PATHS on (it is off by default)."""

    async def fake_get_client(_ctx):
        return nc_client

    mocker.patch(
        "nextcloud_mcp_server.server.notes.get_client", side_effect=fake_get_client
    )
    mocker.patch(
        "nextcloud_mcp_server.server.notes.get_settings",
        return_value=SimpleNamespace(
            webdav_write_max_mb=50.0, notes_attachment_local_paths=True
        ),
    )
    mcp = MCPServer(name="integration-notes-local-path")
    # BasicAuth pass-through for require_scopes, whatever the ambient mode.
    with patch(
        "nextcloud_mcp_server.auth.scope_authorization.get_settings",
        return_value=SimpleNamespace(enable_login_flow=False),
    ):
        configure_notes_tools(mcp)
        yield {t.name: t.fn for t in mcp._tool_manager.list_tools()}


async def test_upload_real_size_photo_by_local_path(
    nc_client: NextcloudClient, note_tools: dict, tmp_path
):
    photo = _photo_like_jpeg()
    assert 3 * MIB <= len(photo) <= 5 * MIB, f"photo is {len(photo)} bytes"
    photo_path = tmp_path / "IMG_20261115_101700.jpg"
    photo_path.write_bytes(photo)

    category = f"MCP test {date.today().isoformat()}"
    notes_path = (await nc_client.notes.get_settings()).get("notesPath") or "Notes"
    category_dir = f"{notes_path}/{category}"
    category_created = await nc_client.webdav.get_fileid(category_dir) is None

    note = await nc_client.notes.create_note(
        title=f"Photo upload test {uuid.uuid4().hex[:8]}",
        content="# Photo upload test",
        category=category,
    )
    note_id = note["id"]
    try:
        try:
            uploaded = await note_tools["nc_notes_upload_attachment"](
                note_id, CTX, local_path=str(photo_path)
            )
        except Exception as e:
            if "Notes API 1.4" in str(e):
                pytest.skip("Notes app predates the attachment API")
            raise
        assert uploaded.filename.endswith("IMG_20261115_101700.jpg")

        stored, _ = await nc_client.notes.get_attachment(note_id, uploaded.filename)
        assert stored == photo

        result = await note_tools["nc_notes_get_attachment"](
            note_id, uploaded.filename, CTX
        )
        (image,) = [b for b in result.content if isinstance(b, ImageContent)]
        assert image.mime_type == "image/jpeg"
        sent = Image.open(io.BytesIO(base64.b64decode(image.data)))
        assert sent.size == (1568, 1045)
        assert "1568x1045" in result.structured_content["message"]
        assert result.structured_content["size"] == len(photo)
    finally:
        await nc_client.notes.delete_note(note_id)
        if category_created:
            # Notes may leave the emptied category folder behind.
            try:
                await nc_client.webdav.delete_resource(category_dir)
            except HTTPStatusError as e:
                if e.response.status_code != 404:
                    raise
