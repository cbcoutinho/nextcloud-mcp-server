"""Collectives tags: colourless tags and the tag ids on each page.

Upstream Collectives stores "no colour" as an empty string, and every page
record carries a ``tags`` list of tag ids (Collectives 3.1.0+). These tests
use invented payloads and a mocked client.
"""

from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

import pytest
from mcp.server.mcpserver import MCPServer
from pydantic import ValidationError

from nextcloud_mcp_server.models.collectives import (
    CollectiveTag,
    CreateTagResponse,
    PageInfo,
)
from nextcloud_mcp_server.server.collectives import configure_collectives_tools

pytestmark = pytest.mark.unit


def _page(**extra) -> dict:
    page = {
        "id": 12,
        "title": "Release checklist",
        "emoji": None,
        "fileName": "Release checklist.md",
        "filePath": "",
        "collectivePath": "Collectives/Example",
        "parentId": 1,
        "timestamp": 1700000000,
        "size": 42,
    }
    page.update(extra)
    return page


# --- Models ---


def test_tag_with_empty_colour_keeps_empty_string():
    tag = CollectiveTag(id=1, collectiveId=4, name="Draft ideas", color="")
    assert tag.color == ""


def test_tag_with_null_or_missing_colour_returns_empty_string():
    assert CollectiveTag(id=1, collectiveId=4, name="Draft", color=None).color == ""
    assert CollectiveTag(id=1, collectiveId=4, name="Draft").color == ""


def test_tag_with_hex_colour_still_validates():
    tag = CollectiveTag(id=2, collectiveId=4, name="Reviewed", color="1A2B3C")
    assert tag.color == "1A2B3C"


def test_tag_with_bad_colour_still_fails():
    with pytest.raises(ValidationError):
        CollectiveTag(id=3, collectiveId=4, name="Broken", color="zz")


def test_create_tag_response_accepts_no_colour():
    assert CreateTagResponse(id=1, name="Draft ideas", color="").color == ""
    assert CreateTagResponse(id=1, name="Draft ideas").color == ""


def test_page_info_keeps_tag_ids():
    assert PageInfo(**_page(tags=[3, 7])).tags == [3, 7]


def test_page_info_without_tags_key_has_empty_tags():
    """Servers older than Collectives 3.1.0 send no ``tags`` key."""
    assert PageInfo(**_page()).tags == []


def test_tag_descriptions_say_they_are_not_system_tags():
    for description in (
        PageInfo.model_fields["tags"].description,
        _tools()["collectives_get_tags"].description,
        _tools()["collectives_create_tag"].description,
        _tools()["collectives_assign_tag"].description,
    ):
        assert description
        assert "system" in description
        assert "EXCLUDED_TAGS" in description
        assert "ALLOWED_TAGS" in description
        assert "keyword-index" in description


# --- Tools ---


@pytest.fixture(autouse=True)
def basicauth_mode():
    """Pin ``require_scopes`` to the BasicAuth pass-through path."""
    with patch(
        "nextcloud_mcp_server.auth.scope_authorization.get_settings",
        return_value=SimpleNamespace(enable_login_flow=False),
    ):
        yield


@pytest.fixture(autouse=True)
def no_pretty_urls(mocker):
    mocker.patch(
        "nextcloud_mcp_server.links._pretty_urls_for", AsyncMock(return_value=None)
    )


def _tools() -> dict:
    mcp = MCPServer(name="test-collectives-tags")
    configure_collectives_tools(mcp)
    return {t.name: t for t in mcp._tool_manager.list_tools()}


@pytest.fixture
def fake_client(mocker):
    client = SimpleNamespace(collectives=AsyncMock(), webdav=AsyncMock())
    client.webdav.read_file.return_value = (b"# Release checklist", None, None)

    async def fake_get_client(ctx):
        return client

    mocker.patch(
        "nextcloud_mcp_server.server.collectives.get_client",
        side_effect=fake_get_client,
    )
    return client


@pytest.fixture
def ctx() -> SimpleNamespace:
    return SimpleNamespace(request_context=SimpleNamespace())


async def test_get_tags_lists_tags_with_and_without_colour(fake_client, ctx):
    fake_client.collectives.get_tags.return_value = [
        {"id": 1, "collectiveId": 4, "name": "Reviewed", "color": "1A2B3C"},
        {"id": 2, "collectiveId": 4, "name": "Draft ideas", "color": ""},
    ]

    result = await _tools()["collectives_get_tags"].fn(ctx=ctx, collective_id=4)

    assert result.total == 2
    assert [t.color for t in result.tags] == ["1A2B3C", ""]


async def test_get_tags_skips_a_malformed_tag(fake_client, ctx):
    fake_client.collectives.get_tags.return_value = [
        {"id": 1, "collectiveId": 4, "name": "Reviewed", "color": "1A2B3C"},
        {"id": 2, "collectiveId": 4, "name": "Broken", "color": "zz"},
    ]

    result = await _tools()["collectives_get_tags"].fn(ctx=ctx, collective_id=4)

    assert [t.id for t in result.tags] == [1]
    assert result.total == 1


async def test_create_tag_without_colour_succeeds(fake_client, ctx):
    fake_client.collectives.create_tag.return_value = {
        "id": 9,
        "collectiveId": 4,
        "name": "Draft ideas",
        "color": "",
    }

    result = await _tools()["collectives_create_tag"].fn(
        ctx=ctx, collective_id=4, name="Draft ideas", color=""
    )

    fake_client.collectives.create_tag.assert_awaited_once_with(4, "Draft ideas", "")
    assert result.id == 9
    assert result.color == ""


async def test_page_tools_return_page_tags(fake_client, ctx):
    tools = _tools()
    fake_client.collectives.get_page.return_value = _page(tags=[3, 7])
    fake_client.collectives.get_pages.return_value = [_page(tags=[3, 7])]
    fake_client.collectives.search_pages.return_value = [_page(tags=[3])]
    fake_client.collectives.get_trashed_pages.return_value = [
        _page(tags=[7], trashTimestamp=1700000001)
    ]

    page = await tools["collectives_get_page"].fn(ctx=ctx, collective_id=4, page_id=12)
    pages = await tools["collectives_get_pages"].fn(ctx=ctx, collective_id=4)
    found = await tools["collectives_search_pages"].fn(
        ctx=ctx, collective_id=4, query="release"
    )
    trashed = await tools["collectives_get_trashed_pages"].fn(ctx=ctx, collective_id=4)

    assert page.page.tags == [3, 7]
    assert pages.pages[0].tags == [3, 7]
    assert found.results[0].tags == [3]
    assert trashed.pages[0].tags == [7]


async def test_page_tools_without_tags_key_return_empty_tags(fake_client, ctx):
    """A server older than Collectives 3.1.0 omits ``tags``."""
    tools = _tools()
    fake_client.collectives.get_page.return_value = _page()
    fake_client.collectives.get_pages.return_value = [_page()]

    page = await tools["collectives_get_page"].fn(ctx=ctx, collective_id=4, page_id=12)
    pages = await tools["collectives_get_pages"].fn(ctx=ctx, collective_id=4)

    assert page.page.tags == []
    assert pages.pages[0].tags == []
