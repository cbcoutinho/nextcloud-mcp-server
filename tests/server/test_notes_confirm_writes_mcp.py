"""nc_notes_create_note asks a client that opts in to confirm writes (Deck card #2925).

Runs against the live BasicAuth MCP server (``mcp`` container, port 8000) and
its Nextcloud. The client declares the ``nextcloud-mcp/confirm-writes``
extension and form elicitation, so the call asks one question first.
"""

import os
import uuid

import pytest
from mcp import types
from mcp.client import Client, advertise

from nextcloud_mcp_server.server.confirm_writes import (
    CONFIRM_WRITES_EXTENSION,
    CONFIRMATION_META_KEY,
)

pytestmark = [
    pytest.mark.integration,
    pytest.mark.skipif(
        not os.getenv("NEXTCLOUD_HOST"), reason="needs a live Nextcloud stack"
    ),
]

MCP_URL = "http://localhost:8000/mcp"
CATEGORY = "ConfirmWritesTest"


def _client(answer: str, asked: list) -> Client:
    async def elicit(context, params):
        asked.append(params.message)
        if answer == "accept":
            return types.ElicitResult(action="accept", content={"confirm": True})
        return types.ElicitResult(action=answer)

    return Client(
        MCP_URL,
        extensions=[advertise(CONFIRM_WRITES_EXTENSION, {})],
        elicitation_callback=elicit,
        elicitation_capabilities=types.ElicitationCapability(),
    )


async def _notes_titled(nc_client, title: str) -> list[dict]:
    return [n async for n in nc_client.notes.get_all_notes() if n.get("title") == title]


async def test_accepting_client_creates_the_note(nc_client):
    title = f"Packing list {uuid.uuid4().hex[:8]}"
    asked: list[str] = []
    async with _client("accept", asked) as client:
        tools = {t.name: t for t in (await client.list_tools()).tools}
        meta = tools["nc_notes_create_note"].meta or {}
        assert meta.get(CONFIRMATION_META_KEY) == "elicitation"
        result = await client.call_tool(
            "nc_notes_create_note",
            {"title": title, "content": "Tent and stove", "category": CATEGORY},
        )
    try:
        assert result.is_error is False, result.content
        assert len(asked) == 1 and title in asked[0]
        assert len(await _notes_titled(nc_client, title)) == 1
    finally:
        for note in await _notes_titled(nc_client, title):
            await nc_client.notes.delete_note(note["id"])


async def test_declining_client_leaves_no_note(nc_client):
    title = f"Packing list {uuid.uuid4().hex[:8]}"
    asked: list[str] = []
    async with _client("decline", asked) as client:
        result = await client.call_tool(
            "nc_notes_create_note",
            {"title": title, "content": "Tent and stove", "category": CATEGORY},
        )
    assert result.is_error is True
    assert result.content[0].text.startswith("Not changed:")
    assert len(asked) == 1
    assert await _notes_titled(nc_client, title) == []
