"""Integration test: read a note's image attachment back as an image block.

The tool used to look only in the uncategorised notes folder. This uploads a
PNG to a note in a category and to an uncategorised note, then reads each back
through ``nc_notes_get_attachment`` by its stored path and by its bare name, and
checks the bytes are identical. Needs Notes 4.12.3 or later (API 1.4).
"""

import base64
import uuid
from datetime import date
from types import SimpleNamespace
from unittest.mock import patch

import pytest
from httpx2 import HTTPStatusError
from mcp.server.mcpserver import MCPServer
from mcp.types import ImageContent
from nextcloud_client import NextcloudClient

from nextcloud_mcp_server.server.notes import configure_notes_tools

pytestmark = pytest.mark.integration

CTX = SimpleNamespace(request_context=SimpleNamespace())

#: A 1x1 transparent PNG.
PNG = base64.b64decode(
    "iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAYAAAAfFcSJAAAADUlEQVR42mNkYPhfDwAChwGA"
    "60e6kgAAAABJRU5ErkJggg=="
)


@pytest.fixture
def get_tool(nc_client: NextcloudClient, mocker):
    """The registered tool function, served by the real client."""

    async def fake_get_client(_ctx):
        return nc_client

    mocker.patch(
        "nextcloud_mcp_server.server.notes.get_client", side_effect=fake_get_client
    )
    mcp = MCPServer(name="integration-notes-get-attachment")
    # BasicAuth pass-through for require_scopes, whatever the ambient mode.
    with patch(
        "nextcloud_mcp_server.auth.scope_authorization.get_settings",
        return_value=SimpleNamespace(enable_login_flow=False),
    ):
        configure_notes_tools(mcp)
        tools = {t.name: t.fn for t in mcp._tool_manager.list_tools()}
        yield tools["nc_notes_get_attachment"]


@pytest.mark.parametrize(
    "category",
    [f"MCP test {date.today().isoformat()}", ""],
    ids=["in-category", "uncategorised"],
)
async def test_png_reads_back_as_identical_image(
    nc_client: NextcloudClient, get_tool, category: str
):
    notes_path = (await nc_client.notes.get_settings()).get("notesPath") or "Notes"
    category_dir = f"{notes_path}/{category}" if category else None
    category_created = (
        category_dir is not None
        and await nc_client.webdav.get_fileid(category_dir) is None
    )

    note = await nc_client.notes.create_note(
        title=f"Attachment read test {uuid.uuid4().hex[:8]}",
        content="# Attachment read test",
        category=category,
    )
    note_id = note["id"]
    try:
        try:
            stored = await nc_client.notes.upload_attachment(note_id, "pixel.png", PNG)
        except HTTPStatusError as e:
            if e.response.status_code == 405:
                pytest.skip("Notes app predates the attachment API")
            raise

        bare_name = stored.rsplit("/", 1)[-1]
        for asked in (stored, bare_name):
            result = await get_tool(note_id, asked, CTX)
            images = [b for b in result.content if isinstance(b, ImageContent)]
            assert len(images) == 1, f"no image block for {asked!r}"
            assert images[0].mime_type == "image/png"
            assert base64.b64decode(images[0].data) == PNG
            assert result.structured_content["size"] == len(PNG)
    finally:
        await nc_client.notes.delete_note(note_id)
        if category_created:
            # Notes may leave the emptied category folder behind.
            try:
                await nc_client.webdav.delete_resource(category_dir)
            except HTTPStatusError as e:
                if e.response.status_code != 404:
                    raise
