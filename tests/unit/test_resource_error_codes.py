"""Resource reads fail with MCP 2026-07-28 error codes, never ``-1``.

A missing target is Invalid Params (-32602); every other anticipated failure is
Internal Error (-32603) with the message it carried before. Deck answers 403
for a board that does not exist, so its by-ID resources map 403 and 404 alike
to -32602. Read over a real in-process ``Client(server)``, as a client sees it.
"""

from contextlib import contextmanager
from unittest.mock import AsyncMock, MagicMock, patch

import httpx2
import pytest
from mcp.client import Client
from mcp.shared.exceptions import MCPError
from mcp.types import INTERNAL_ERROR, INVALID_PARAMS, TextContent
from nextcloud_client.webdav import OversizeDownload

from nextcloud_mcp_server.errors import NextcloudMCPServer
from nextcloud_mcp_server.server.cookbook import configure_cookbook_tools
from nextcloud_mcp_server.server.deck import configure_deck_tools
from nextcloud_mcp_server.server.notes import configure_notes_tools
from tests.unit.test_require_scopes_enforcement import _settings

pytestmark = pytest.mark.unit


def _http_error(status: int) -> httpx2.HTTPStatusError:
    request = httpx2.Request("GET", "http://nc/upstream")
    return httpx2.HTTPStatusError(
        str(status),
        request=request,
        response=httpx2.Response(status, request=request),
    )


def _network_error() -> httpx2.RequestError:
    return httpx2.ConnectError(
        "connection refused", request=httpx2.Request("GET", "http://nc/upstream")
    )


def _server() -> NextcloudMCPServer:
    mcp = NextcloudMCPServer("resource-error-codes")
    configure_notes_tools(mcp)
    configure_cookbook_tools(mcp)
    configure_deck_tools(mcp)
    return mcp


@contextmanager
def _upstream(client: MagicMock):
    get_client = AsyncMock(return_value=client)
    with (
        _settings(login_flow=False),
        patch("nextcloud_mcp_server.server.notes.get_client", get_client),
        patch("nextcloud_mcp_server.server.cookbook.get_client", get_client),
        patch("nextcloud_mcp_server.server.deck.get_client", get_client),
    ):
        yield


async def _read_error(uri: str, client: MagicMock) -> MCPError:
    with _upstream(client):
        async with Client(_server()) as session:
            with pytest.raises(MCPError) as exc_info:
                await session.read_resource(uri)
    return exc_info.value


def _client(attr: str, error: BaseException) -> MagicMock:
    client = MagicMock()
    owner, method = attr.split(".")
    setattr(getattr(client, owner), method, AsyncMock(side_effect=error))
    return client


NOTE = ("nc://Notes/7", "notes.get_note")
ATTACHMENT = ("nc://Notes/7/attachments/pic.png", "webdav.get_note_attachment")
RECIPE = ("nc://Cookbook/9", "cookbook.get_recipe")

# (uri, upstream method, message the read must carry)
DECK = [
    ("nc://Deck/boards/5", "deck.get_board", "Deck board 5"),
    ("nc://Deck/boards/5/stacks", "deck.get_stacks", "Deck board 5"),
    # The single-stack resources read the board-level listing (issue #2291).
    ("nc://Deck/boards/5/stacks/6", "deck.get_stacks", "Deck stack 6"),
    ("nc://Deck/boards/5/stacks/6/cards", "deck.get_stacks", "Deck stack 6"),
    ("nc://Deck/boards/5/stacks/6/cards/12", "deck.get_card", "Deck card 12"),
    ("nc://Deck/boards/5/labels", "deck.get_board", "Deck board 5"),
    ("nc://Deck/boards/5/labels/3", "deck.get_label", "Deck label 3"),
]


@pytest.mark.parametrize(
    ("uri", "attr", "message"),
    [
        (*NOTE, "Note 7 not found"),
        (*ATTACHMENT, "Attachment pic.png not found for note 7"),
        (*RECIPE, "Recipe 9 not found"),
    ],
)
async def test_missing_target_is_invalid_params(uri, attr, message):
    err = await _read_error(uri, _client(attr, _http_error(404)))
    assert err.code == INVALID_PARAMS
    assert err.message == message


@pytest.mark.parametrize("status", [403, 404])
@pytest.mark.parametrize(("uri", "attr", "obj"), DECK)
async def test_deck_refusal_is_invalid_params(uri, attr, obj, status):
    err = await _read_error(uri, _client(attr, _http_error(status)))
    assert err.code == INVALID_PARAMS
    assert err.message == f"{obj} not found or not accessible"


@pytest.mark.parametrize(
    "uri", ["nc://Deck/boards/5/stacks/99", "nc://Deck/boards/5/stacks/99/cards"]
)
async def test_deck_stack_missing_from_board_is_invalid_params(uri):
    client = MagicMock()
    client.deck.get_stacks = AsyncMock(return_value=[])
    err = await _read_error(uri, client)
    assert err.code == INVALID_PARAMS
    assert err.message == "Deck stack 99 not found or not accessible"
    client.deck.get_stacks.assert_awaited_once_with(5)


async def test_deck_server_error_is_not_mapped_to_invalid_params():
    err = await _read_error(
        "nc://Deck/boards/5", _client("deck.get_board", _http_error(500))
    )
    assert err.code == INTERNAL_ERROR


@pytest.mark.parametrize(
    ("uri", "attr", "error", "message"),
    [
        (*NOTE, _http_error(403), "Access denied to note 7"),
        (
            *NOTE,
            _network_error(),
            "Network error retrieving note 7: connection refused",
        ),
        (*NOTE, _http_error(500), "Failed to retrieve note 7: Internal Server Error"),
        (
            *ATTACHMENT,
            _http_error(403),
            "Access denied to attachment pic.png for note 7",
        ),
        (
            *ATTACHMENT,
            _network_error(),
            "Network error getting attachment pic.png for note 7: connection refused",
        ),
        (
            *ATTACHMENT,
            _http_error(500),
            "Failed to retrieve attachment: Internal Server Error",
        ),
        (
            *ATTACHMENT,
            OversizeDownload("too large"),
            "Attachment pic.png is larger than the 5 MB that can be returned "
            "inline; download it from Nextcloud directly.",
        ),
        (*RECIPE, _http_error(403), "Access denied to recipe 9"),
        (
            *RECIPE,
            _http_error(500),
            "Failed to retrieve recipe 9: Internal Server Error",
        ),
    ],
)
async def test_other_failures_are_internal_errors(uri, attr, error, message):
    err = await _read_error(uri, _client(attr, error))
    assert err.code == INTERNAL_ERROR
    assert err.message == message


async def test_attachment_tool_keeps_its_error_result():
    """The shared helper's 404 still reaches the tool as a plain error result."""
    client = _client("webdav.get_note_attachment", _http_error(404))
    with _upstream(client):
        async with Client(_server()) as session:
            result = await session.call_tool(
                "nc_notes_get_attachment",
                {"note_id": 7, "attachment_filename": "pic.png"},
            )
    assert result.is_error is True
    assert len(result.content) == 1
    content = result.content[0]
    assert isinstance(content, TextContent)
    assert content.text == "Attachment pic.png not found for note 7"
