"""Unit tests for ``deck_get_cards_by_due_date`` (Deck card #2749).

The tool reads every active board's stacks (bounded fan-out), keeps the open
cards with a due date in ``[due_after, due_before)`` and fits the result
under a character budget measured on the text the MCP SDK sends.
"""

import json
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

import anyio
import pytest
from mcp.server.mcpserver import MCPServer
from mcp.server.mcpserver.exceptions import ToolError
from mcp.server.mcpserver.utilities.func_metadata import _convert_to_content
from nextcloud_client.models.deck import (
    DeckBoard,
    DeckCard,
    DeckPermissions,
    DeckStack,
    DeckUser,
)

from nextcloud_mcp_server.auth.scope_authorization import get_required_scopes
from nextcloud_mcp_server.server import deck as deck_server
from nextcloud_mcp_server.server.deck import (
    configure_deck_tools,
    deck_get_cards_by_due_date,
)

pytestmark = pytest.mark.unit

BASE = "https://cloud.example.test/some/long/sub/path/for/the/nextcloud/instance"
NOW = datetime.now(timezone.utc)


@pytest.fixture(autouse=True)
def basicauth_mode():
    """Pin ``require_scopes`` to the BasicAuth pass-through path."""
    with patch(
        "nextcloud_mcp_server.auth.scope_authorization.get_settings",
        return_value=SimpleNamespace(enable_login_flow=False),
    ):
        yield


@pytest.fixture(autouse=True)
def browser_base():
    """A configured browser base URL, so card links are filled in."""
    with patch(
        "nextcloud_mcp_server.astrolabe_links.get_settings",
        return_value=SimpleNamespace(nextcloud_browser_url=BASE),
    ):
        yield


@pytest.fixture
def client(mocker):
    fake = SimpleNamespace(deck=AsyncMock(), username="alice")

    async def fake_get_client(ctx):
        return fake

    mocker.patch(
        "nextcloud_mcp_server.server.deck.get_client", side_effect=fake_get_client
    )
    return fake


def _ctx() -> SimpleNamespace:
    return SimpleNamespace(request_context=SimpleNamespace())


def _board(
    board_id: int,
    *,
    title: str | None = None,
    archived: bool = False,
    deleted_at: int = 0,
) -> DeckBoard:
    return DeckBoard(
        id=board_id,
        title=title or f"Board {board_id}",
        owner=DeckUser(primaryKey="alice", uid="alice", displayname="alice"),
        color="FF0000",
        archived=archived,
        labels=[],
        acl=[],
        permissions=DeckPermissions(
            PERMISSION_READ=True,
            PERMISSION_EDIT=True,
            PERMISSION_MANAGE=True,
            PERMISSION_SHARE=True,
        ),
        users=[],
        deletedAt=deleted_at,
    )


def _card(
    card_id: int,
    due: datetime | None,
    *,
    stack_id: int = 1,
    title: str | None = None,
    done: datetime | None = None,
    archived: bool = False,
    deleted_at: int = 0,
) -> DeckCard:
    return DeckCard(
        id=card_id,
        title=title or f"Card {card_id}",
        stackId=stack_id,
        type="plain",
        order=card_id,
        archived=archived,
        owner="alice",
        duedate=due,
        done=done,
        deletedAt=deleted_at,
    )


def _stack(stack_id: int, board_id: int, cards: list[DeckCard], title: str = "To do"):
    return DeckStack(
        id=stack_id, title=title, boardId=board_id, order=0, deletedAt=0, cards=cards
    )


def _sdk_text(result) -> str:
    """The tool's text content, built by the SDK's own conversion."""
    (content,) = _convert_to_content(result)
    return content.text


# AC-1 -----------------------------------------------------------------------


async def test_overdue_cards_from_several_boards_sorted_and_filtered(client):
    client.deck.get_boards.return_value = [
        _board(1),
        _board(2),
        _board(3, archived=True),
        _board(4, deleted_at=1700000000),
    ]
    stacks = {
        1: [
            _stack(
                11,
                1,
                [
                    _card(101, NOW - timedelta(days=1)),
                    _card(102, NOW - timedelta(days=5), done=NOW),
                    _card(103, NOW - timedelta(days=4), archived=True),
                    _card(104, NOW - timedelta(days=3), deleted_at=1700000000),
                    _card(105, None),
                    _card(106, NOW + timedelta(days=2)),
                ],
            )
        ],
        2: [_stack(21, 2, [_card(201, NOW - timedelta(days=2))], title="Done")],
        3: [_stack(31, 3, [_card(301, NOW - timedelta(days=9))])],
        4: [_stack(41, 4, [_card(401, NOW - timedelta(days=9))])],
    }
    client.deck.get_stacks.side_effect = lambda board_id: stacks[board_id]

    result = await deck_get_cards_by_due_date(ctx=_ctx())

    assert [c.id for c in result.cards] == [201, 101]
    assert result.total == result.returned == 2
    assert result.omitted == 0
    assert result.note is None
    assert all(c.overdue for c in result.cards)
    # A "Done" column without Deck's done flag is still open; the row says where.
    assert result.cards[0].stackTitle == "Done"
    assert result.cards[0].boardTitle == "Board 2"
    # Archived and deleted boards are not read at all.
    assert sorted(c.args[0] for c in client.deck.get_stacks.await_args_list) == [1, 2]
    assert "note" not in _sdk_text(result)


async def test_ties_sort_by_board_then_card(client):
    due = NOW - timedelta(hours=1)
    client.deck.get_boards.return_value = [_board(2), _board(1)]
    stacks = {
        1: [_stack(11, 1, [_card(9, due), _card(5, due)])],
        2: [_stack(21, 2, [_card(1, due)])],
    }
    client.deck.get_stacks.side_effect = lambda board_id: stacks[board_id]

    result = await deck_get_cards_by_due_date(ctx=_ctx())

    assert [(c.boardId, c.id) for c in result.cards] == [(1, 5), (1, 9), (2, 1)]


# AC-2 -----------------------------------------------------------------------


async def test_range_is_half_open(client):
    after = datetime(2027, 1, 4, tzinfo=timezone(timedelta(hours=1)))
    before = after + timedelta(days=7)
    client.deck.get_boards.return_value = [_board(1)]
    client.deck.get_stacks.return_value = [
        _stack(
            11,
            1,
            [
                _card(1, after - timedelta(seconds=1)),
                _card(2, after),
                _card(3, before - timedelta(seconds=1)),
                _card(4, before),
            ],
        )
    ]

    result = await deck_get_cards_by_due_date(
        ctx=_ctx(), due_after=after.isoformat(), due_before=before.isoformat()
    )

    assert [c.id for c in result.cards] == [2, 3]
    assert result.due_after == "2027-01-04T00:00:00+01:00"
    assert result.due_before == "2027-01-11T00:00:00+01:00"
    assert result.cards[0].duedate == after
    assert '"duedate":"2027-01-03T23:00:00Z"' in _sdk_text(result)


async def test_bounds_compare_exact_instants_across_offsets(client):
    # 10:00+02:00 is 08:00 UTC: a card due at 08:30 UTC is after the bound.
    client.deck.get_boards.return_value = [_board(1)]
    client.deck.get_stacks.return_value = [
        _stack(11, 1, [_card(1, datetime(2027, 1, 4, 8, 30, tzinfo=timezone.utc))])
    ]

    result = await deck_get_cards_by_due_date(
        ctx=_ctx(),
        due_after="2027-01-04T10:00:00+02:00",
        due_before="2027-01-05T00:00:00+02:00",
    )

    assert [c.id for c in result.cards] == [1]


@pytest.mark.parametrize("name", ["due_before", "due_after"])
async def test_naive_datetime_is_rejected_naming_the_parameter(client, name):
    with pytest.raises(ToolError, match=name):
        await deck_get_cards_by_due_date(ctx=_ctx(), **{name: "2027-01-04T00:00:00"})
    client.deck.get_boards.assert_not_awaited()


async def test_unparseable_datetime_is_rejected_naming_the_parameter(client):
    with pytest.raises(ToolError, match="due_before"):
        await deck_get_cards_by_due_date(ctx=_ctx(), due_before="next friday")


@pytest.mark.parametrize("delta", [timedelta(0), timedelta(hours=1)])
async def test_due_after_not_before_due_before_is_rejected(client, delta):
    before = datetime(2027, 1, 4, tzinfo=timezone.utc)
    with pytest.raises(ToolError, match="due_after"):
        await deck_get_cards_by_due_date(
            ctx=_ctx(),
            due_before=before.isoformat(),
            due_after=(before + delta).isoformat(),
        )
    client.deck.get_boards.assert_not_awaited()


@pytest.mark.parametrize("limit", [0, 51])
async def test_limit_out_of_range_is_rejected(client, limit):
    with pytest.raises(ToolError, match="limit"):
        await deck_get_cards_by_due_date(ctx=_ctx(), limit=limit)


async def test_assigned_to_filters_like_board_overview(client):
    client.deck.get_boards.return_value = [_board(1)]
    mine = _card(1, NOW - timedelta(days=1))
    mine.assignedUsers = [DeckUser(primaryKey="bob", uid="bob", displayname="bob")]
    client.deck.get_stacks.return_value = [
        _stack(11, 1, [mine, _card(2, NOW - timedelta(days=1))])
    ]

    result = await deck_get_cards_by_due_date(ctx=_ctx(), assigned_to="bob")

    assert [c.id for c in result.cards] == [1]


# AC-3 / AC-13 -----------------------------------------------------------------


@pytest.mark.parametrize("limit", [25, 50])
async def test_long_titles_stay_under_the_size_budget(client, limit):
    long = "x" * 300
    client.deck.get_boards.return_value = [_board(1, title="B" * 300)]
    cards = [
        _card(i, NOW - timedelta(days=300 - i), title=f"{i:03d}" + long)
        for i in range(200)
    ]
    client.deck.get_stacks.return_value = [_stack(11, 1, cards, title="S" * 300)]

    result = await deck_get_cards_by_due_date(ctx=_ctx(), limit=limit)

    text = _sdk_text(result)
    assert len(text) < 8000
    assert len(text) <= 7500
    assert len(text.encode()) <= 7500
    assert len(result.model_dump_json()) == len(text)
    assert result.total == 200
    assert result.returned >= 10
    assert result.returned == len(result.cards) <= limit
    assert result.omitted == result.total - result.returned
    assert result.note and str(result.omitted) in result.note
    # The earliest-due cards are kept, links included in the measured text.
    assert [c.id for c in result.cards] == list(range(result.returned))
    assert all(c.url and c.url.startswith(BASE) for c in result.cards)
    assert len(result.cards[0].title) == 101
    assert len(result.cards[0].boardTitle) == len(result.cards[0].stackTitle) == 41


@pytest.mark.parametrize("limit", [25, 50])
@pytest.mark.parametrize("char", ["Ж", "漢", "🗓"])
async def test_non_latin_titles_stay_under_the_byte_budget(client, limit, char):
    # Non-ASCII is sent unescaped, and Astrolabe cuts by bytes: the budget
    # must hold for the UTF-8 encoded text, not only its character count.
    client.deck.get_boards.return_value = [_board(1, title=char * 300)]
    cards = [
        _card(i, NOW - timedelta(days=300 - i), title=f"{i:03d}" + char * 300)
        for i in range(200)
    ]
    client.deck.get_stacks.return_value = [_stack(11, 1, cards, title=char * 300)]

    result = await deck_get_cards_by_due_date(ctx=_ctx(), limit=limit)

    text = _sdk_text(result)
    assert len(text.encode()) <= 7500
    assert char in text  # sent unescaped, so the byte count matters
    assert result.total == 200
    assert result.returned >= 1
    assert result.returned == len(result.cards) <= limit
    assert result.omitted == result.total - result.returned
    assert result.note and str(result.omitted) in result.note
    assert [c.id for c in result.cards] == list(range(result.returned))


async def test_ordinary_titles_all_fit_at_the_default_limit(client):
    client.deck.get_boards.return_value = [_board(1, title="Spring workshop series")]
    cards = [
        _card(
            i,
            NOW - timedelta(days=20 - i),
            title=f"Prepare the venue checklist for the spring workshop series {i:02d}",
        )
        for i in range(17)
    ]
    client.deck.get_stacks.return_value = [_stack(11, 1, cards)]

    result = await deck_get_cards_by_due_date(ctx=_ctx())

    assert result.returned == result.total == 17
    assert result.omitted == 0
    assert result.note is None
    assert '"note"' not in _sdk_text(result)


async def test_limit_caps_rows_and_sets_note(client):
    client.deck.get_boards.return_value = [_board(1)]
    cards = [_card(i, NOW - timedelta(days=10 - i)) for i in range(5)]
    client.deck.get_stacks.return_value = [_stack(11, 1, cards)]

    result = await deck_get_cards_by_due_date(ctx=_ctx(), limit=2)

    assert [c.id for c in result.cards] == [0, 1]
    assert (result.total, result.returned, result.omitted) == (5, 2, 3)
    assert result.note is not None


# AC-4 / AC-5 ------------------------------------------------------------------


async def test_a_failing_board_does_not_hide_the_others(client):
    client.deck.get_boards.return_value = [_board(1), _board(2), _board(3)]

    async def get_stacks(board_id):
        if board_id == 2:
            raise RuntimeError("boom")
        return [_stack(board_id * 10, board_id, [_card(board_id, NOW - timedelta(1))])]

    client.deck.get_stacks.side_effect = get_stacks

    result = await deck_get_cards_by_due_date(ctx=_ctx())

    assert sorted(c.id for c in result.cards) == [1, 3]
    assert result.failed_board_ids == [2]
    assert result.total == 2


async def test_at_most_four_boards_are_read_at_once(client):
    client.deck.get_boards.return_value = [_board(i) for i in range(1, 11)]
    in_flight = 0
    peak = 0

    async def get_stacks(board_id):
        nonlocal in_flight, peak
        in_flight += 1
        peak = max(peak, in_flight)
        await anyio.sleep(0.01)
        in_flight -= 1
        return []

    client.deck.get_stacks.side_effect = get_stacks

    await deck_get_cards_by_due_date(ctx=_ctx())

    assert client.deck.get_stacks.await_count == 10
    assert peak == 4


# AC-6 / AC-8 ------------------------------------------------------------------


def test_registered_read_only_with_deck_read_scope():
    mcp = MCPServer(name="test-deck-due-date")
    configure_deck_tools(mcp)
    tools = {t.name: t for t in mcp._tool_manager.list_tools()}
    tool = tools["deck_get_cards_by_due_date"]

    assert tool.annotations.read_only_hint is True
    assert tool.annotations.open_world_hint is True
    assert get_required_scopes(deck_server.deck_get_cards_by_due_date) == ["deck.read"]
    assert deck_server.deck_get_cards_by_due_date.__dict__.get("__with_links__")
    description = tool.description or ""
    for phrase in ("overdue", "due this week", "due_before", "due_after"):
        assert phrase in description
    assert "deck_get_cards_by_due_date" in (
        tools["deck_get_board_overview"].description or ""
    )


async def test_every_row_carries_a_card_deep_link(client):
    client.deck.get_boards.return_value = [_board(1)]
    client.deck.get_stacks.return_value = [
        _stack(11, 1, [_card(42, NOW - timedelta(days=1))])
    ]

    result = await deck_get_cards_by_due_date(ctx=_ctx())

    assert result.cards[0].url == f"{BASE}/index.php/apps/deck/card/42"


async def test_every_sent_row_names_its_doc_type_within_the_budget(client):
    # Deck card #895: a client links each row by its url and labels it by
    # doc_type, so both must be in the text the SDK sends, and adding the
    # field must not push a full result over the size budget.
    client.deck.get_boards.return_value = [_board(1, title="B" * 300)]
    cards = [
        _card(i, NOW - timedelta(days=300 - i), title=f"{i:03d}" + "x" * 300)
        for i in range(200)
    ]
    client.deck.get_stacks.return_value = [_stack(11, 1, cards, title="S" * 300)]

    result = await deck_get_cards_by_due_date(ctx=_ctx(), limit=50)

    text = _sdk_text(result)
    assert len(text.encode()) <= deck_server._DUE_RESULT_MAX_BYTES
    rows = json.loads(text)["cards"]
    assert rows and len(rows) == result.returned
    for row in rows:
        assert row["doc_type"] == "deck_card"
        assert row["url"] == f"{BASE}/index.php/apps/deck/card/{row['id']}"
