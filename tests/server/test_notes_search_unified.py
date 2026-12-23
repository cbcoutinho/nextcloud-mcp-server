"""``nc_notes_search_notes`` against a real Nextcloud (Deck card #2305).

The tool runs the Notes app's Unified Search provider, where every term must
occur in the note: a note holding only one of two terms is not returned.
"""

import json
import uuid

import pytest
from mcp import ClientSession
from nextcloud_client import NextcloudClient

pytestmark = pytest.mark.integration


async def test_search_requires_every_term(
    nc_mcp_client: ClientSession, nc_client: NextcloudClient
):
    suffix = uuid.uuid4().hex[:8]
    both = await nc_client.notes.create_note(
        title=f"Search both {suffix}",
        content="A zephyrquill rested beside the marblefen.",
        category="",
    )
    one = await nc_client.notes.create_note(
        title=f"Search one {suffix}",
        content="Only a zephyrquill here.",
        category="",
    )
    try:
        result = await nc_mcp_client.call_tool(
            "nc_notes_search_notes", {"query": "zephyrquill marblefen"}
        )
        assert result.is_error is False, result.content
        data = json.loads(result.content[0].text)
        ids = [note["id"] for note in data["results"]]
        assert both["id"] in ids
        assert one["id"] not in ids
        hit = next(n for n in data["results"] if n["id"] == both["id"])
        assert hit["score"] is None
        assert hit["category"] == ""

        opened = await nc_mcp_client.call_tool(
            "nc_notes_get_note", {"note_id": hit["id"]}
        )
        assert opened.is_error is False, opened.content
        assert "marblefen" in opened.content[0].text
    finally:
        await nc_client.notes.delete_note(both["id"])
        await nc_client.notes.delete_note(one["id"])
