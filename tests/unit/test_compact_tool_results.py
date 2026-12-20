"""Unit tests for compact tool-result serialisation (GH #1395)."""

import json

import pytest

from nextcloud_mcp_server.errors import NextcloudMCPServer
from nextcloud_mcp_server.models.base import BaseResponse
from nextcloud_mcp_server.serialization import compact_json_dumps

pytestmark = pytest.mark.unit


def test_compact_dumps_spends_nothing_on_presentation():
    """The half-applied version of this cost a review round: separators without
    ensure_ascii=False still pays the \\uXXXX tax on any non-ASCII field."""
    text = compact_json_dumps({"owner": "Björn", "path": "/a b", "n": 1})

    assert text == '{"owner":"Björn","path":"/a b","n":1}'
    assert "\\u" not in text
    assert ", " not in text


async def test_call_tool_returns_compact_json():
    """The SDK serialises tool results (compactly since mcp 2.4), so this pins
    its behaviour: indentation or escapes coming back would cost every client."""

    class Item(BaseResponse):
        name: str
        tags: list[str]

    mcp = NextcloudMCPServer("test")

    @mcp.tool()
    async def get_item() -> Item:
        return Item(name="Björn", tags=["a", "b"])

    text = (await mcp.call_tool("get_item", {})).content[0].text

    assert text == compact_json_dumps(json.loads(text))
    assert json.loads(text)["name"] == "Björn"
