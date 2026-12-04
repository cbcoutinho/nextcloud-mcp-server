"""Integration tests for the Deck board update / delete / restore MCP tools.

Runs ``deck_update_board``, ``deck_delete_board`` and ``deck_undo_delete_board``
against the docker-compose Nextcloud. Archiving goes over the real API, which
also checks that Deck accepts ``archived`` as a JSON boolean
(nextcloud/deck#3873).
"""

import json
import logging
import uuid

import pytest
from mcp import ClientSession
from nextcloud_client import NextcloudClient

from nextcloud_mcp_server.capabilities import unmet_capability

logger = logging.getLogger(__name__)
pytestmark = pytest.mark.integration

# deck_delete_board is capability-gated on the fix for nextcloud/deck#8433.
DECK_DELETE_BOARD_MIN_VERSION = "1.18.6"


@pytest.fixture
async def board(nc_client: NextcloudClient):
    """A temporary board, soft-deleted again on teardown."""
    created = await nc_client.deck.create_board(
        f"Lifecycle Board {uuid.uuid4().hex[:8]}", "0000FF"
    )
    try:
        yield created
    finally:
        try:
            await nc_client.deck.delete_board(created.id)
        except Exception as e:  # cleanup must not mask the test result
            logger.warning("Failed to clean up board %s: %s", created.id, e)


async def _call(nc_mcp_client: ClientSession, tool: str, args: dict) -> dict:
    result = await nc_mcp_client.call_tool(tool, args)
    assert result.is_error is False, f"{tool} failed: {result.content}"
    return json.loads(result.content[0].text)


async def test_archive_rename_unarchive_keeps_other_fields(
    nc_mcp_client: ClientSession, nc_client: NextcloudClient, board
):
    title, color = board.title, board.color

    # Archive only: title and colour are carried over.
    archived = await _call(
        nc_mcp_client, "deck_update_board", {"board_id": board.id, "archived": True}
    )
    assert (archived["title"], archived["color"], archived["archived"]) == (
        title,
        color,
        True,
    )
    current = await nc_client.deck.get_board(board.id)
    assert (current.title, current.color, current.archived) == (title, color, True)

    # Rename an archived board: it stays archived.
    renamed = await _call(
        nc_mcp_client,
        "deck_update_board",
        {"board_id": board.id, "title": "Renamed board"},
    )
    assert (renamed["title"], renamed["color"], renamed["archived"]) == (
        "Renamed board",
        color,
        True,
    )
    current = await nc_client.deck.get_board(board.id)
    assert (current.title, current.color, current.archived) == (
        "Renamed board",
        color,
        True,
    )

    # Unarchive: title and colour are kept.
    unarchived = await _call(
        nc_mcp_client, "deck_update_board", {"board_id": board.id, "archived": False}
    )
    assert (unarchived["title"], unarchived["color"], unarchived["archived"]) == (
        "Renamed board",
        color,
        False,
    )
    current = await nc_client.deck.get_board(board.id)
    assert (current.title, current.color, current.archived) == (
        "Renamed board",
        color,
        False,
    )


async def test_update_board_recolour(
    nc_mcp_client: ClientSession, nc_client: NextcloudClient, board
):
    result = await _call(
        nc_mcp_client, "deck_update_board", {"board_id": board.id, "color": "FF0000"}
    )
    assert (result["title"], result["color"], result["archived"]) == (
        board.title,
        "FF0000",
        False,
    )


async def test_update_board_without_fields_is_an_error(
    nc_mcp_client: ClientSession, board
):
    result = await nc_mcp_client.call_tool("deck_update_board", {"board_id": board.id})
    assert result.is_error is True


async def test_delete_then_undo_delete_restores_board(
    nc_mcp_client: ClientSession, nc_client: NextcloudClient, board
):
    reason = await unmet_capability(
        nc_client, nc_client.username, "deck", DECK_DELETE_BOARD_MIN_VERSION
    )
    if reason:
        pytest.skip(reason)

    tools = {t.name for t in (await nc_mcp_client.list_tools()).tools}
    assert "deck_delete_board" in tools
    assert "deck_undo_delete_board" in tools

    deleted = await _call(nc_mcp_client, "deck_delete_board", {"board_id": board.id})
    assert deleted["success"] is True and deleted["board_id"] == board.id

    restored = await _call(
        nc_mcp_client, "deck_undo_delete_board", {"board_id": board.id}
    )
    assert restored["success"] is True and restored["board_id"] == board.id

    fetched = await _call(nc_mcp_client, "deck_get_board", {"board_id": board.id})
    assert fetched["id"] == board.id
    assert fetched["deletedAt"] == 0
