"""Tool-layer tests for the Deck board update / delete / restore tools.

Covers the scope, annotations and version gate of ``deck_update_board``,
``deck_delete_board`` and ``deck_undo_delete_board``, and that
``deck_delete_board`` is hidden from ``tools/list`` when Deck is older than the
fix for nextcloud/deck#8433.
"""

from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

import pytest
from mcp.server.mcpserver import MCPServer
from mcp.server.mcpserver.exceptions import ToolError

import nextcloud_mcp_server.capabilities as cap
from nextcloud_mcp_server.auth.scope_authorization import get_required_scopes
from nextcloud_mcp_server.capabilities import clear_cache, get_required_capability
from nextcloud_mcp_server.errors import NextcloudMCPServer
from nextcloud_mcp_server.models.deck import BoardOperationResponse
from nextcloud_mcp_server.server import deck as deck_server
from nextcloud_mcp_server.server.deck import configure_deck_tools

pytestmark = pytest.mark.unit

_BOARD_TOOLS = ("deck_update_board", "deck_delete_board", "deck_undo_delete_board")


@pytest.fixture(autouse=True)
def basicauth_mode():
    """Pin ``require_scopes`` to the BasicAuth pass-through path."""
    with patch(
        "nextcloud_mcp_server.auth.scope_authorization.get_settings",
        return_value=SimpleNamespace(enable_login_flow=False),
    ):
        yield


@pytest.fixture(autouse=True)
def _clean_capability_cache():
    clear_cache()
    yield
    clear_cache()


@pytest.fixture
def deck_tools() -> dict:
    mcp = MCPServer(name="test-deck-board-tools")
    configure_deck_tools(mcp)
    return {t.name: t for t in mcp._tool_manager.list_tools()}


@pytest.fixture
def fake_client(mocker):
    client = SimpleNamespace(deck=AsyncMock())

    async def fake_get_client(ctx):
        return client

    mocker.patch(
        "nextcloud_mcp_server.server.deck.get_client", side_effect=fake_get_client
    )
    return client


@pytest.fixture
def ctx() -> SimpleNamespace:
    return SimpleNamespace(request_context=SimpleNamespace())


@pytest.mark.parametrize("name", _BOARD_TOOLS)
def test_board_tools_require_deck_write(name):
    assert get_required_scopes(getattr(deck_server, name)) == ["deck.write"]


def test_board_tool_annotations(deck_tools):
    update = deck_tools["deck_update_board"].annotations
    delete = deck_tools["deck_delete_board"].annotations
    undo = deck_tools["deck_undo_delete_board"].annotations

    assert update.idempotent_hint is False
    assert update.open_world_hint is True
    assert delete.destructive_hint is True
    assert delete.idempotent_hint is True
    assert delete.open_world_hint is True
    assert undo.destructive_hint is not True
    assert undo.idempotent_hint is True
    assert undo.open_world_hint is True


def test_delete_board_is_gated_on_the_deck_8433_fix():
    assert get_required_capability(deck_server.deck_delete_board) == (
        "deck",
        "1.18.6",
        None,
    )


@pytest.mark.parametrize("name", ["deck_update_board", "deck_undo_delete_board"])
def test_update_and_restore_are_not_version_gated(name):
    # Registering the deck module stamps an unversioned app gate on every tool
    # without its own, so depending on test order the function carries either
    # no gate or that stamp. Neither may carry a version floor.
    gate = get_required_capability(getattr(deck_server, name))
    assert gate in (None, ("deck", None, None))


def _capabilities_client(deck_version: str) -> AsyncMock:
    client = AsyncMock()
    client.username = "alice"
    client.capabilities.return_value = {
        "ocs": {
            "meta": {"status": "ok"},
            "data": {"capabilities": {"deck": {"version": deck_version}}},
        }
    }
    return client


@pytest.mark.parametrize(
    ("deck_version", "visible"),
    [("1.18.5", False), ("1.17.8", False), ("1.18.6", True), ("1.19.0", True)],
)
async def test_delete_board_visibility_follows_deck_version(
    mocker, deck_version, visible
):
    mcp = NextcloudMCPServer("test")
    configure_deck_tools(mcp)
    client = _capabilities_client(deck_version)
    mocker.patch.object(
        cap, "_gate_client", AsyncMock(return_value=(client, client.username))
    )

    names = {tool.name for tool in await mcp.list_tools()}

    assert ("deck_delete_board" in names) is visible
    assert "deck_undo_delete_board" in names
    assert "deck_update_board" in names


async def test_update_board_without_fields_sends_no_request(
    deck_tools, fake_client, ctx
):
    update = deck_tools["deck_update_board"].fn
    with pytest.raises(ToolError):
        await update(ctx=ctx, board_id=7)

    fake_client.deck.update_board.assert_not_called()
    fake_client.deck.get_board.assert_not_called()


async def test_update_board_reports_resulting_state(deck_tools, fake_client, ctx):
    fake_client.deck.get_board.return_value = SimpleNamespace(
        title="Kept", color="ABCDEF", archived=True
    )

    result = await deck_tools["deck_update_board"].fn(
        ctx=ctx, board_id=7, archived=True
    )

    fake_client.deck.update_board.assert_awaited_once_with(7, None, None, True)
    assert isinstance(result, BoardOperationResponse)
    assert (result.board_id, result.title, result.color, result.archived) == (
        7,
        "Kept",
        "ABCDEF",
        True,
    )


async def test_delete_and_undo_delete_call_the_client(deck_tools, fake_client, ctx):
    deleted = await deck_tools["deck_delete_board"].fn(ctx=ctx, board_id=7)
    restored = await deck_tools["deck_undo_delete_board"].fn(ctx=ctx, board_id=7)

    fake_client.deck.delete_board.assert_awaited_once_with(7)
    fake_client.deck.undo_delete_board.assert_awaited_once_with(7)
    assert isinstance(deleted, BoardOperationResponse) and deleted.board_id == 7
    assert isinstance(restored, BoardOperationResponse) and restored.board_id == 7
