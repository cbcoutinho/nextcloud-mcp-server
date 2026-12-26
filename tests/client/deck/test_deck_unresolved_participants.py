"""Deck boards whose share participants or owner do not resolve.

Deck serializes an ACL ``participant`` (and a board ``owner``) as the plain id
string when the user, group or team behind it cannot be resolved, for example a
stale share. These tests pin that both forms parse, and that the resolved form
keeps its current output.
"""

import httpx2
import pytest
from nextcloud_client.deck import DeckClient
from nextcloud_client.models.deck import DeckACL, DeckBoard, DeckUser

from tests.client.conftest import create_mock_deck_board_response, create_mock_response

pytestmark = pytest.mark.unit

_RESOLVED_PARTICIPANTS = {
    0: {
        "primaryKey": "alice",
        "uid": "alice",
        "displayname": "Alice Example",
        "type": 0,
    },
    1: {
        "primaryKey": "team-editors",
        "uid": "team-editors",
        "displayname": "Editors",
        "type": 1,
    },
    7: {
        "primaryKey": "team-0002",
        "uid": "team-0002",
        "displayname": "Project Team",
        "type": 7,
        "typeString": "circle",
        "circleOwner": {"uid": "alice"},
    },
}

_UNRESOLVED_PARTICIPANTS = {0: "ghost-user", 1: "former-group", 7: "team-0001"}


def _acl_json(acl_id: int, share_type: int, participant, **overrides) -> dict:
    return {
        "id": acl_id,
        "participant": participant,
        "type": share_type,
        "boardId": 1,
        "permissionEdit": True,
        "permissionShare": False,
        "permissionManage": False,
        "owner": False,
        **overrides,
    }


def _board_json(**overrides) -> dict:
    board = {
        "id": 1,
        "title": "Shared Board",
        "color": "0000FF",
        "owner": {
            "primaryKey": "testuser",
            "uid": "testuser",
            "displayname": "Test User",
        },
        "archived": False,
        "labels": [],
        "acl": [],
        "permissions": {
            "PERMISSION_READ": True,
            "PERMISSION_EDIT": True,
            "PERMISSION_MANAGE": True,
            "PERMISSION_SHARE": True,
        },
        "users": [],
        "deletedAt": 0,
    }
    board.update(overrides)
    return board


def _mixed_acl() -> list[dict]:
    return [
        _acl_json(10, 0, _RESOLVED_PARTICIPANTS[0], permissionManage=True),
        _acl_json(11, 1, "former-group"),
    ]


# Models --------------------------------------------------------------------


@pytest.mark.parametrize("share_type", [0, 1, 7])
def test_acl_participant_object_form(share_type):
    payload = _RESOLVED_PARTICIPANTS[share_type]

    acl = DeckACL(**_acl_json(5, share_type, payload))

    assert isinstance(acl.participant, DeckUser)
    assert acl.participant.uid == payload["uid"]
    assert acl.participant.displayname == payload["displayname"]
    assert acl.type == share_type


@pytest.mark.parametrize("share_type", [0, 1, 7])
def test_acl_participant_plain_string_keeps_id(share_type):
    participant_id = _UNRESOLVED_PARTICIPANTS[share_type]

    acl = DeckACL(**_acl_json(5, share_type, participant_id))

    assert acl.participant == participant_id
    assert acl.model_dump()["participant"] == participant_id
    assert acl.type == share_type


def test_board_with_resolved_and_unresolved_share_parses():
    board = DeckBoard(**_board_json(acl=_mixed_acl()))

    assert [a.id for a in board.acl] == [10, 11]
    resolved, unresolved = board.acl
    assert isinstance(resolved.participant, DeckUser)
    assert resolved.participant.uid == "alice"
    assert resolved.participant.displayname == "Alice Example"
    assert resolved.type == 0
    assert (
        resolved.permissionEdit,
        resolved.permissionShare,
        resolved.permissionManage,
    ) == (True, False, True)
    assert unresolved.participant == "former-group"
    assert unresolved.type == 1


def test_board_owner_plain_string():
    board = DeckBoard(**_board_json(owner="ghost-owner"))

    assert board.owner == "ghost-owner"
    assert board.model_dump()["owner"] == "ghost-owner"


def test_board_owner_object_keeps_output():
    board = DeckBoard(**_board_json())

    assert isinstance(board.owner, DeckUser)
    assert board.model_dump()["owner"] == {
        "primaryKey": "testuser",
        "uid": "testuser",
        "displayname": "Test User",
    }


def test_board_users_entry_with_null_displayname():
    board = DeckBoard(
        **_board_json(
            users=[{"primaryKey": "nameless", "uid": "nameless", "displayname": None}]
        )
    )

    assert len(board.users) == 1
    assert board.users[0].uid == "nameless"
    assert board.users[0].displayname is None


# Client --------------------------------------------------------------------


async def test_get_boards_with_unresolved_share(mocker):
    mocker.patch.object(
        DeckClient,
        "_make_request",
        return_value=create_mock_response(
            status_code=200, json_data=[_board_json(acl=_mixed_acl())]
        ),
    )
    client = DeckClient(mocker.AsyncMock(spec=httpx2.AsyncClient), "testuser")

    boards = await client.get_boards()

    assert len(boards) == 1
    assert boards[0].acl[1].participant == "former-group"
    assert isinstance(boards[0].acl[0].participant, DeckUser)


async def test_get_board_with_unresolved_share(mocker):
    mocker.patch.object(
        DeckClient,
        "_make_request",
        return_value=create_mock_deck_board_response(board_id=1, acl=_mixed_acl()),
    )
    client = DeckClient(mocker.AsyncMock(spec=httpx2.AsyncClient), "testuser")

    board = await client.get_board(board_id=1)

    assert board.acl[1].participant == "former-group"
    assert isinstance(board.acl[0].participant, DeckUser)
    assert board.acl[0].participant.uid == "alice"


async def test_add_acl_rule_parses_string_participant(mocker):
    mocker.patch.object(
        DeckClient,
        "_make_request",
        return_value=create_mock_response(
            status_code=200, json_data=_acl_json(12, 1, "former-group")
        ),
    )
    client = DeckClient(mocker.AsyncMock(spec=httpx2.AsyncClient), "testuser")

    acl = await client.add_acl_rule(
        board_id=1,
        type=1,
        participant="former-group",
        permission_edit=False,
        permission_share=False,
        permission_manage=False,
    )

    assert isinstance(acl, DeckACL)
    assert acl.id == 12
    assert acl.participant == "former-group"
