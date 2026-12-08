"""Note attachments read through the MCP client against a real Nextcloud.

Binary attachments used to fail in both the tool and the resource: the raw
bytes went into a dict the SDK could not serialise (Deck card #1949).
"""

import base64
import json
import logging
import uuid

import pytest
from mcp import ClientSession
from mcp.types import BlobResourceContents
from nextcloud_client import NextcloudClient

logger = logging.getLogger(__name__)

pytestmark = pytest.mark.integration

# A 1x1 PNG: starts with bytes that are not valid UTF-8.
PNG_BYTES = base64.b64decode(
    "iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAYAAAAfFcSJAAAADUlEQVR4nGP4z8DwHwAFAAH/"
    "iZk9HQAAAABJRU5ErkJggg=="
)


@pytest.fixture
async def note_with_png(nc_client: NextcloudClient):
    """An uncategorised note with a PNG attachment; removed afterwards.

    Uncategorised because the tool and the resource look attachments up in the
    Notes folder root.
    """
    note = await nc_client.notes.create_note(
        title=f"Attachment MCP test {uuid.uuid4().hex[:8]}",
        content="Has a binary attachment",
        category="",
    )
    filename = f"pixel-{uuid.uuid4().hex[:8]}.png"
    try:
        await nc_client.webdav.add_note_attachment(
            note_id=note["id"],
            filename=filename,
            content=PNG_BYTES,
            mime_type="image/png",
        )
        yield note["id"], filename
    finally:
        try:
            await nc_client.webdav.cleanup_note_attachments(note["id"], "")
        except Exception:
            logger.warning("Attachment cleanup failed", exc_info=True)
        await nc_client.notes.delete_note(note["id"])


async def test_binary_attachment_through_tool(
    nc_mcp_client: ClientSession, note_with_png
):
    note_id, filename = note_with_png

    result = await nc_mcp_client.call_tool(
        "nc_notes_get_attachment",
        {"note_id": note_id, "attachment_filename": filename},
    )

    assert result.is_error is False, result.content
    payload = json.loads(result.content[0].text)
    assert payload["encoding"] == "base64"
    assert base64.b64decode(payload["content"]) == PNG_BYTES
    assert payload["size"] == len(PNG_BYTES)
    assert payload["mime_type"].startswith("image/png")


async def test_binary_attachment_through_resource(
    nc_mcp_client: ClientSession, note_with_png
):
    note_id, filename = note_with_png

    result = await nc_mcp_client.read_resource(
        f"nc://Notes/{note_id}/attachments/{filename}"
    )

    [contents] = result.contents
    assert isinstance(contents, BlobResourceContents)
    assert base64.b64decode(contents.blob) == PNG_BYTES
    assert contents.mime_type == "application/octet-stream"
