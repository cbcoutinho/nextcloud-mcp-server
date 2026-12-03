"""Integration test: upload an image to a note and link it from the note.

Drives ``nc_notes_upload_attachment`` against a real Nextcloud and checks the
result where the Notes app would look for it: the stored file next to the
note, and the Markdown link at the end of the note. Needs Notes 4.12.3 or
later (API 1.4).
"""

import base64
import uuid
from datetime import date
from types import SimpleNamespace
from unittest.mock import patch

import pytest
from httpx2 import HTTPStatusError
from mcp.server.mcpserver import MCPServer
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
def upload_tool(nc_client: NextcloudClient, mocker):
    """The registered tool function, served by the real client."""

    async def fake_get_client(_ctx):
        return nc_client

    mocker.patch(
        "nextcloud_mcp_server.server.notes.get_client", side_effect=fake_get_client
    )
    mcp = MCPServer(name="integration-notes-upload")
    # BasicAuth pass-through for require_scopes, whatever the ambient mode.
    with patch(
        "nextcloud_mcp_server.auth.scope_authorization.get_settings",
        return_value=SimpleNamespace(enable_login_flow=False),
    ):
        configure_notes_tools(mcp)
        tools = {t.name: t.fn for t in mcp._tool_manager.list_tools()}
        yield tools["nc_notes_upload_attachment"]


async def test_upload_attachment_and_link_it(nc_client: NextcloudClient, upload_tool):
    category = f"MCP test {date.today().isoformat()}"
    notes_path = (await nc_client.notes.get_settings()).get("notesPath") or "Notes"
    category_dir = f"{notes_path}/{category}"
    category_created = await nc_client.webdav.get_fileid(category_dir) is None

    note = await nc_client.notes.create_note(
        title=f"Attachment test {uuid.uuid4().hex[:8]}",
        content="# Attachment test",
        category=category,
    )
    note_id = note["id"]
    try:
        try:
            result = await upload_tool(
                note_id,
                CTX,
                filename="pixel.png",
                content_base64=base64.b64encode(PNG).decode(),
                insert_into_note=True,
            )
        except Exception as e:
            if "Notes API 1.4" in str(e):
                pytest.skip("Notes app predates the attachment API")
            raise

        # Notes 6.1 stores uploads in the note's own folder. Older versions
        # store a flat, random name in the category folder.
        assert result.filename.endswith(".png")
        stored, _, _ = await nc_client.webdav.read_file(
            f"{category_dir}/{result.filename}"
        )
        assert stored == PNG

        assert result.inserted is True
        after = await nc_client.notes.get_note(note_id)
        assert after["etag"] == result.etag
        assert after["content"] == f"# Attachment test\n{result.markdown}\n"
        assert result.markdown.startswith("![pixel.png](")
    finally:
        await nc_client.notes.delete_note(note_id)
        if category_created:
            # Notes may leave the emptied category folder behind.
            try:
                await nc_client.webdav.delete_resource(category_dir)
            except HTTPStatusError as e:
                if e.response.status_code != 404:
                    raise
