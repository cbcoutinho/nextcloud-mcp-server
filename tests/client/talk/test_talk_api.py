"""Unit tests for the Nextcloud Talk (spreed) HTTP client."""

import logging
from typing import Any

import httpx2
import pytest
from hypothesis import event, example, given
from hypothesis import strategies as st
from nextcloud_client.http import nextcloud_httpx_client
from nextcloud_client.models.talk import (
    TalkConversation,
    TalkDeletedMessage,
    TalkLastMessage,
    TalkMessage,
    TalkParentMessage,
    TalkParticipant,
)
from nextcloud_client.talk import TalkClient, _validate_token
from pydantic import ValidationError

from tests.client.conftest import (
    create_mock_error_response,
    create_mock_response,
    create_mock_talk_message_response,
    create_mock_talk_room_response,
)
from tests.strategies import header_text, wire_json_values

logger = logging.getLogger(__name__)
pytestmark = pytest.mark.unit


# Token validation


@pytest.mark.parametrize(
    "bad_token",
    [
        "",
        "../foo",
        "a/b",
        "a b",
        "a.b",
        "a-b",
        "token!",
    ],
)
def test_validate_token_rejects_invalid(bad_token):
    """_validate_token rejects anything outside the alphanumeric whitelist."""
    with pytest.raises(ValueError, match="Invalid Talk conversation token"):
        _validate_token(bad_token)


@pytest.mark.parametrize("good_token", ["a1b2c3d4", "ABC123", "abcdef", "1"])
def test_validate_token_accepts_valid(good_token):
    """Real spreed tokens — short alphanumeric strings — pass through."""
    _validate_token(good_token)


async def test_talk_get_conversation_rejects_path_traversal(mocker):
    """Pathological tokens never reach the HTTP layer."""
    mock_make_request = mocker.patch.object(TalkClient, "_make_request")

    client = TalkClient(mocker.AsyncMock(spec=httpx2.AsyncClient), "testuser")
    with pytest.raises(ValueError, match="Invalid Talk conversation token"):
        await client.get_conversation("../etc/passwd")

    mock_make_request.assert_not_called()


# Conversation tests


async def test_talk_list_conversations(mocker):
    """list_conversations parses the OCS-wrapped room list."""
    mock_response = create_mock_response(
        status_code=200,
        json_data={
            "ocs": {
                "meta": {"status": "ok"},
                "data": [
                    {
                        "id": 1,
                        "token": "abc",
                        "type": 2,
                        "name": "Group 1",
                        "displayName": "Group 1",
                        "lastMessage": [],
                    },
                    {
                        "id": 2,
                        "token": "def",
                        "type": 3,
                        "name": "Public Room",
                        "displayName": "Public Room",
                        "lastMessage": [],
                    },
                ],
            }
        },
    )

    mock_make_request = mocker.patch.object(
        TalkClient, "_make_request", return_value=mock_response
    )

    client = TalkClient(mocker.AsyncMock(spec=httpx2.AsyncClient), "testuser")
    rooms = await client.list_conversations()

    assert len(rooms) == 2
    assert all(isinstance(r, TalkConversation) for r in rooms)
    assert rooms[0].token == "abc"
    assert rooms[1].room_type == 3

    mock_make_request.assert_called_once()
    call_args = mock_make_request.call_args
    assert call_args[0][0] == "GET"
    assert call_args[0][1] == "/ocs/v2.php/apps/spreed/api/v4/room"
    # noStatusUpdate defaults to True
    assert call_args[1]["params"]["noStatusUpdate"] == 1


async def test_talk_list_conversations_federated_last_message(mocker):
    """A federated room's lastMessage has no id or token; listing must not fail.

    spreed proxies federated conversations and caches only part of the last
    message (Talk 25 / Nextcloud 35: actor, message, parameters, timestamp,
    type), so ``id`` and ``token`` are absent. One such room used to fail
    validation of the whole list.
    """
    mock_response = create_mock_response(
        status_code=200,
        json_data={
            "ocs": {
                "meta": {"status": "ok"},
                "data": [
                    {
                        "id": 1,
                        "token": "abc",
                        "type": 2,
                        "name": "Local",
                        "displayName": "Local",
                        "lastMessage": {
                            "id": 42,
                            "token": "abc",
                            "actorType": "users",
                            "actorId": "alice",
                            "actorDisplayName": "Alice",
                            "timestamp": 1700000000,
                            "messageType": "comment",
                            "message": "hi",
                            "messageParameters": [],
                        },
                    },
                    {
                        "id": 2,
                        "token": "fed",
                        "type": 2,
                        "name": "Federated",
                        "displayName": "Federated",
                        "remoteServer": "https://other.example.com",
                        "remoteToken": "remote1",
                        "lastMessage": {
                            "actorType": "federated_users",
                            "actorId": "bob@other.example.com",
                            "actorDisplayName": "Bob",
                            "timestamp": 1700000100,
                            "systemMessage": "",
                            "messageType": "comment",
                            "message": "hello from afar",
                            "messageParameters": [],
                            "expirationTimestamp": 0,
                        },
                    },
                ],
            }
        },
    )
    mocker.patch.object(TalkClient, "_make_request", return_value=mock_response)

    client = TalkClient(mocker.AsyncMock(spec=httpx2.AsyncClient), "testuser")
    rooms = await client.list_conversations()

    assert len(rooms) == 2
    assert rooms[0].lastMessage is not None
    assert rooms[0].lastMessage.id == 42
    federated = rooms[1].lastMessage
    assert federated is not None
    assert federated.id is None
    assert federated.token is None
    assert not isinstance(federated, TalkMessage)
    assert federated.message == "hello from afar"


def test_talk_message_still_requires_id_and_token():
    """Chat history messages keep their strict id/token contract."""
    with pytest.raises(ValidationError):
        TalkMessage.model_validate(
            {
                "actorType": "users",
                "actorId": "alice",
                "actorDisplayName": "Alice",
                "timestamp": 1,
                "messageType": "comment",
                "message": "x",
            }
        )


async def test_talk_list_conversations_with_modified_since(mocker):
    """modifiedSince and includeStatus are forwarded as query params."""
    mock_response = create_mock_response(
        status_code=200,
        json_data={"ocs": {"meta": {"status": "ok"}, "data": []}},
    )
    mock_make_request = mocker.patch.object(
        TalkClient, "_make_request", return_value=mock_response
    )

    client = TalkClient(mocker.AsyncMock(spec=httpx2.AsyncClient), "testuser")
    await client.list_conversations(modified_since=1700000000, include_status=True)

    params = mock_make_request.call_args[1]["params"]
    assert params["modifiedSince"] == 1700000000
    assert params["includeStatus"] == 1


async def test_talk_get_conversation(mocker):
    """get_conversation parses the OCS-wrapped room object."""
    mock_response = create_mock_talk_room_response(
        conversation_id=42, token="xyz", name="My Room"
    )
    mock_make_request = mocker.patch.object(
        TalkClient, "_make_request", return_value=mock_response
    )

    client = TalkClient(mocker.AsyncMock(spec=httpx2.AsyncClient), "testuser")
    room = await client.get_conversation("xyz")

    assert isinstance(room, TalkConversation)
    assert room.id == 42
    assert room.token == "xyz"
    assert room.name == "My Room"

    assert mock_make_request.call_args[0][0] == "GET"
    assert "/api/v4/room/xyz" in mock_make_request.call_args[0][1]


async def test_talk_get_conversation_not_found(mocker):
    """A 404 from spreed propagates as HTTPStatusError."""
    error_response = create_mock_error_response(404, "Conversation not found")
    mock_make_request = mocker.patch.object(TalkClient, "_make_request")
    mock_make_request.side_effect = httpx2.HTTPStatusError(
        "404 Not Found",
        request=httpx2.Request("GET", "http://test.local"),
        response=error_response,
    )

    client = TalkClient(mocker.AsyncMock(spec=httpx2.AsyncClient), "testuser")
    with pytest.raises(httpx2.HTTPStatusError) as excinfo:
        await client.get_conversation("nope")
    assert excinfo.value.response.status_code == 404


async def test_talk_create_conversation(mocker):
    """create_conversation builds the right POST body."""
    mock_response = create_mock_talk_room_response(
        conversation_id=10, token="new", name="New Room"
    )
    mock_make_request = mocker.patch.object(
        TalkClient, "_make_request", return_value=mock_response
    )

    client = TalkClient(mocker.AsyncMock(spec=httpx2.AsyncClient), "testuser")
    room = await client.create_conversation(room_name="New Room")

    assert room.token == "new"
    call_args = mock_make_request.call_args
    assert call_args[0][0] == "POST"
    assert call_args[1]["json"] == {"roomType": 2, "roomName": "New Room"}


async def test_talk_delete_conversation(mocker):
    """delete_conversation issues DELETE on the room URL."""
    mock_response = create_mock_response(
        status_code=200,
        json_data={"ocs": {"meta": {"status": "ok"}, "data": []}},
    )
    mock_make_request = mocker.patch.object(
        TalkClient, "_make_request", return_value=mock_response
    )

    client = TalkClient(mocker.AsyncMock(spec=httpx2.AsyncClient), "testuser")
    await client.delete_conversation("doomed")

    call_args = mock_make_request.call_args
    assert call_args[0][0] == "DELETE"
    assert "/api/v4/room/doomed" in call_args[0][1]


# Chat tests


async def test_talk_get_messages(mocker):
    """get_messages parses the OCS-wrapped message list."""
    mock_response = create_mock_response(
        status_code=200,
        headers={"X-Chat-Last-Given": "100"},
        json_data={
            "ocs": {
                "meta": {"status": "ok"},
                "data": [
                    {
                        "id": 101,
                        "token": "abc",
                        "actorType": "users",
                        "actorId": "alice",
                        "actorDisplayName": "Alice",
                        "timestamp": 1700000000,
                        "messageType": "comment",
                        "message": "Hi",
                    },
                    {
                        "id": 102,
                        "token": "abc",
                        "actorType": "users",
                        "actorId": "bob",
                        "actorDisplayName": "Bob",
                        "timestamp": 1700000010,
                        "messageType": "comment",
                        "message": "Hello",
                    },
                ],
            }
        },
    )
    mock_make_request = mocker.patch.object(
        TalkClient, "_make_request", return_value=mock_response
    )

    client = TalkClient(mocker.AsyncMock(spec=httpx2.AsyncClient), "testuser")
    messages, last_given = await client.get_messages("abc", limit=20)

    assert len(messages) == 2
    assert all(isinstance(m, TalkMessage) for m in messages)
    assert messages[0].id == 101
    assert messages[1].actorId == "bob"
    assert last_given == 100

    call_args = mock_make_request.call_args
    assert call_args[0][0] == "GET"
    assert "/chat/abc" in call_args[0][1]
    params = call_args[1]["params"]
    assert params["limit"] == 20
    # Defaults: not look_into_future, not set_read_marker
    assert params["lookIntoFuture"] == 0
    assert params["setReadMarker"] == 0


async def test_talk_get_messages_pagination_cursor(mocker):
    """last_known_message_id is forwarded as the spreed cursor param."""
    mock_response = create_mock_response(
        status_code=200,
        json_data={"ocs": {"meta": {"status": "ok"}, "data": []}},
    )
    mock_make_request = mocker.patch.object(
        TalkClient, "_make_request", return_value=mock_response
    )

    client = TalkClient(mocker.AsyncMock(spec=httpx2.AsyncClient), "testuser")
    messages, last_given = await client.get_messages(
        "abc", last_known_message_id=500, include_last_known=True
    )

    assert messages == []
    assert last_given is None  # No header on this response

    params = mock_make_request.call_args[1]["params"]
    assert params["lastKnownMessageId"] == 500
    assert params["includeLastKnown"] == 1


async def test_talk_get_messages_end_of_history(mocker):
    """spreed's 304 once no older history remains is an empty last page."""
    mocker.patch.object(
        TalkClient,
        "_make_request",
        side_effect=httpx2.HTTPStatusError(
            "304 Not Modified",
            request=httpx2.Request("GET", "http://test.local"),
            response=httpx2.Response(304),
        ),
    )

    client = TalkClient(mocker.AsyncMock(spec=httpx2.AsyncClient), "testuser")
    messages, last_given = await client.get_messages(
        "abc", last_known_message_id=1, thread_id=42
    )

    assert messages == []
    assert last_given is None


async def test_talk_get_messages_other_http_errors_propagate(mocker):
    """Only 304 is treated as end of history; other errors still raise."""
    mocker.patch.object(
        TalkClient,
        "_make_request",
        side_effect=httpx2.HTTPStatusError(
            "404 Not Found",
            request=httpx2.Request("GET", "http://test.local"),
            response=create_mock_error_response(404, "Thread not found"),
        ),
    )

    client = TalkClient(mocker.AsyncMock(spec=httpx2.AsyncClient), "testuser")
    with pytest.raises(httpx2.HTTPStatusError):
        await client.get_messages("abc", thread_id=42)


async def test_talk_get_messages_invalid_last_given_header(mocker, caplog):
    """A non-numeric X-Chat-Last-Given falls back to None and logs a warning."""
    mock_response = create_mock_response(
        status_code=200,
        headers={"X-Chat-Last-Given": "not-a-number"},
        json_data={"ocs": {"meta": {"status": "ok"}, "data": []}},
    )
    mocker.patch.object(TalkClient, "_make_request", return_value=mock_response)

    client = TalkClient(mocker.AsyncMock(spec=httpx2.AsyncClient), "testuser")
    with caplog.at_level(logging.WARNING, logger="nextcloud_client.talk"):
        messages, last_given = await client.get_messages("abc")

    assert messages == []
    assert last_given is None
    assert any(
        "Invalid X-Chat-Last-Given" in record.message for record in caplog.records
    ), "Expected a warning log for the malformed header"


def _chat_message(message_id: int, thread_id: int) -> dict:
    return {
        "id": message_id,
        "token": "abc",
        "actorType": "users",
        "actorId": "alice",
        "actorDisplayName": "Alice",
        "timestamp": 1700000000 + message_id,
        "messageType": "comment",
        "message": f"Message {message_id}",
        "threadId": thread_id,
    }


async def test_talk_get_messages_thread_id_param(mocker):
    """thread_id is forwarded as spreed's threadId and omitted when unset."""
    mock_response = create_mock_response(
        status_code=200,
        json_data={"ocs": {"meta": {"status": "ok"}, "data": []}},
    )
    mock_make_request = mocker.patch.object(
        TalkClient, "_make_request", return_value=mock_response
    )

    client = TalkClient(mocker.AsyncMock(spec=httpx2.AsyncClient), "testuser")
    await client.get_messages("abc", thread_id=42)
    assert mock_make_request.call_args[1]["params"]["threadId"] == 42

    await client.get_messages("abc")
    assert "threadId" not in mock_make_request.call_args[1]["params"]


async def test_talk_get_messages_thread_id_filters_ignored_param(mocker):
    """Messages outside the thread are dropped when spreed ignores threadId.

    spreed ignores threadId where threads are unsupported (e.g. federated
    rooms) and returns the whole chat; the cursor must still come from the
    unfiltered page so pagination keeps advancing.
    """
    mock_response = create_mock_response(
        status_code=200,
        headers={"X-Chat-Last-Given": "40"},
        json_data={
            "ocs": {
                "meta": {"status": "ok"},
                "data": [
                    _chat_message(40, 40),
                    _chat_message(41, 41),
                    _chat_message(42, 42),
                    _chat_message(43, 42),
                    _chat_message(44, 41),
                ],
            }
        },
    )
    mocker.patch.object(TalkClient, "_make_request", return_value=mock_response)

    client = TalkClient(mocker.AsyncMock(spec=httpx2.AsyncClient), "testuser")
    messages, last_given = await client.get_messages("abc", thread_id=42)

    assert [m.id for m in messages] == [42, 43]
    assert last_given == 40


@pytest.mark.parametrize("bad_thread_id", [0, -5, True])
async def test_talk_get_messages_invalid_thread_id(mocker, bad_thread_id):
    """Invalid thread ids are rejected before any request is made."""
    mock_make_request = mocker.patch.object(TalkClient, "_make_request")

    client = TalkClient(mocker.AsyncMock(spec=httpx2.AsyncClient), "testuser")
    with pytest.raises(ValueError):
        await client.get_messages("abc", thread_id=bad_thread_id)

    mock_make_request.assert_not_called()


async def test_talk_send_message(mocker):
    """send_message posts the message text and parses the response."""
    mock_response = create_mock_talk_message_response(
        message_id=999, token="abc", text="Posted from MCP"
    )
    mock_make_request = mocker.patch.object(
        TalkClient, "_make_request", return_value=mock_response
    )

    client = TalkClient(mocker.AsyncMock(spec=httpx2.AsyncClient), "testuser")
    posted = await client.send_message("abc", "Posted from MCP")

    assert isinstance(posted, TalkMessage)
    assert posted.id == 999
    assert posted.message == "Posted from MCP"

    call_args = mock_make_request.call_args
    assert call_args[0][0] == "POST"
    assert "/chat/abc" in call_args[0][1]
    body = call_args[1]["json"]
    assert body["message"] == "Posted from MCP"
    # Optional fields are not sent unless explicitly set
    assert "replyTo" not in body
    assert "referenceId" not in body
    assert "silent" not in body


async def test_talk_send_message_with_reference_id_and_reply(mocker):
    """send_message forwards reply_to, reference_id, silent."""
    mock_response = create_mock_talk_message_response(
        message_id=1000, token="abc", text="A reply"
    )
    mock_make_request = mocker.patch.object(
        TalkClient, "_make_request", return_value=mock_response
    )

    client = TalkClient(mocker.AsyncMock(spec=httpx2.AsyncClient), "testuser")
    await client.send_message(
        "abc",
        "A reply",
        reply_to=999,
        reference_id="dedupe-token",
        silent=True,
    )

    body = mock_make_request.call_args[1]["json"]
    assert body == {
        "message": "A reply",
        "replyTo": 999,
        "referenceId": "dedupe-token",
        "silent": True,
    }


async def test_talk_send_message_parses_parent_from_reply_response(
    mocker: Any,
) -> None:
    """send_message with reply_to parses the embedded parent from spreed's POST response."""
    parent_data = _base_message_dict(id=999, message="Original message")
    mock_response = create_mock_talk_message_response(
        message_id=1001,
        token="abc",
        text="My reply",
        parent=parent_data,
    )
    mock_make_request = mocker.patch.object(
        TalkClient, "_make_request", return_value=mock_response
    )

    client = TalkClient(mocker.AsyncMock(spec=httpx2.AsyncClient), "testuser")
    posted = await client.send_message("abc", "My reply", reply_to=999)

    assert mock_make_request.call_args[1]["json"]["replyTo"] == 999
    assert isinstance(posted.parent, TalkParentMessage)
    assert posted.parent.id == 999
    assert posted.parent.message == "Original message"


async def test_talk_send_message_with_thread_title_starts_new_thread(mocker):
    """send_message forwards thread_title, which starts a real new thread."""
    mock_response = create_mock_talk_message_response(
        message_id=2001,
        token="abc",
        text="Kickoff",
        threadId=2001,
        isThread=True,
    )
    mock_make_request = mocker.patch.object(
        TalkClient, "_make_request", return_value=mock_response
    )

    client = TalkClient(mocker.AsyncMock(spec=httpx2.AsyncClient), "testuser")
    posted = await client.send_message("abc", "Kickoff", thread_title="Budget Q3")

    body = mock_make_request.call_args[1]["json"]
    assert body == {"message": "Kickoff", "threadTitle": "Budget Q3"}
    assert posted.threadId == 2001
    assert posted.isThread is True


async def test_talk_send_message_with_thread_id_posts_into_existing_thread(mocker):
    """send_message forwards thread_id to post a follow-up inside a thread."""
    mock_response = create_mock_talk_message_response(
        message_id=2002, token="abc", text="Reply in thread", threadId=2001
    )
    mock_make_request = mocker.patch.object(
        TalkClient, "_make_request", return_value=mock_response
    )

    client = TalkClient(mocker.AsyncMock(spec=httpx2.AsyncClient), "testuser")
    posted = await client.send_message("abc", "Reply in thread", thread_id=2001)

    body = mock_make_request.call_args[1]["json"]
    assert body == {"message": "Reply in thread", "threadId": 2001}
    assert posted.threadId == 2001
    assert posted.isThread is None


async def test_talk_mark_as_read_no_message(mocker):
    """mark_as_read with no message ID sends no body (json=None)."""
    mock_response = create_mock_response(
        status_code=200,
        json_data={"ocs": {"meta": {"status": "ok"}, "data": []}},
    )
    mock_make_request = mocker.patch.object(
        TalkClient, "_make_request", return_value=mock_response
    )

    client = TalkClient(mocker.AsyncMock(spec=httpx2.AsyncClient), "testuser")
    await client.mark_as_read("abc")

    call_args = mock_make_request.call_args
    assert call_args[0][0] == "POST"
    assert "/chat/abc/read" in call_args[0][1]
    # Empty body is sent as ``json=None`` so httpx2 skips both the body and
    # the ``Content-Type: application/json`` header for this bodyless POST.
    assert call_args[1]["json"] is None


async def test_talk_mark_as_read_with_message(mocker):
    """mark_as_read sends lastReadMessage when provided."""
    mock_response = create_mock_response(
        status_code=200,
        json_data={"ocs": {"meta": {"status": "ok"}, "data": []}},
    )
    mock_make_request = mocker.patch.object(
        TalkClient, "_make_request", return_value=mock_response
    )

    client = TalkClient(mocker.AsyncMock(spec=httpx2.AsyncClient), "testuser")
    await client.mark_as_read("abc", last_read_message=500)

    assert mock_make_request.call_args[1]["json"] == {"lastReadMessage": 500}


# Participant tests


async def test_talk_list_participants(mocker):
    """list_participants parses the OCS-wrapped participant list."""
    mock_response = create_mock_response(
        status_code=200,
        json_data={
            "ocs": {
                "meta": {"status": "ok"},
                "data": [
                    {
                        "attendeeId": 1,
                        "actorType": "users",
                        "actorId": "alice",
                        "displayName": "Alice",
                        "participantType": 1,
                        "inCall": 0,
                        "lastPing": 1700000000,
                    },
                    {
                        "attendeeId": 2,
                        "actorType": "users",
                        "actorId": "bob",
                        "displayName": "Bob",
                        "participantType": 3,
                        "inCall": 0,
                        "lastPing": 1700000000,
                    },
                ],
            }
        },
    )
    mock_make_request = mocker.patch.object(
        TalkClient, "_make_request", return_value=mock_response
    )

    client = TalkClient(mocker.AsyncMock(spec=httpx2.AsyncClient), "testuser")
    participants = await client.list_participants("abc")

    assert len(participants) == 2
    assert all(isinstance(p, TalkParticipant) for p in participants)
    assert participants[0].actorId == "alice"
    assert participants[1].participantType == 3

    call_args = mock_make_request.call_args
    assert call_args[0][0] == "GET"
    assert "/api/v4/room/abc/participants" in call_args[0][1]
    # Default: include_status off → no includeStatus param
    assert "includeStatus" not in call_args[1].get("params", {})


async def test_talk_list_participants_with_include_status(mocker):
    """include_status=True forwards includeStatus=1 as a query param."""
    mock_response = create_mock_response(
        status_code=200,
        json_data={"ocs": {"meta": {"status": "ok"}, "data": []}},
    )
    mock_make_request = mocker.patch.object(
        TalkClient, "_make_request", return_value=mock_response
    )

    client = TalkClient(mocker.AsyncMock(spec=httpx2.AsyncClient), "testuser")
    await client.list_participants("abc", include_status=True)

    params = mock_make_request.call_args[1]["params"]
    assert params["includeStatus"] == 1


# Participants (write) and reactions


@pytest.mark.parametrize("bad_id", [0, -1, "3", 3.5, True, None])
async def test_reaction_rejects_invalid_message_id(mocker, bad_id):
    """A message id that cannot address a message is refused before the wire.

    ``True`` is in the list on purpose: ``bool`` is an ``int`` subclass, so
    without an explicit check it would be accepted as message id 1.
    """
    client = TalkClient(mocker.AsyncMock(), "testuser")
    mock_request = mocker.patch.object(TalkClient, "_make_request")

    with pytest.raises(ValueError, match="Message ID"):
        await client.list_reactions("abc123", bad_id)

    mock_request.assert_not_called()


@pytest.mark.parametrize("bad_reaction", ["", "   "])
async def test_reaction_rejects_blank_emoji(mocker, bad_reaction):
    """spreed rejects these too, but with a 400 that names no field."""
    client = TalkClient(mocker.AsyncMock(), "testuser")
    mock_request = mocker.patch.object(TalkClient, "_make_request")

    with pytest.raises(ValueError, match="Reaction must not be empty"):
        await client.add_reaction("abc123", 1, bad_reaction)

    mock_request.assert_not_called()


async def test_add_reaction_posts_the_emoji(mocker):
    """POST to the reaction endpoint with the emoji in the body."""
    response = mocker.Mock()
    response.json.return_value = {
        "ocs": {
            "meta": {"statuscode": 201},
            "data": {"🎉": [{"actorType": "users", "actorId": "alice"}]},
        }
    }
    mock_request = mocker.patch.object(
        TalkClient, "_make_request", return_value=response
    )
    client = TalkClient(mocker.AsyncMock(), "testuser")

    reactions = await client.add_reaction("abc123", 42, "🎉")

    assert reactions == {"🎉": [{"actorType": "users", "actorId": "alice"}]}
    args, kwargs = mock_request.call_args
    assert args[0] == "POST"
    assert args[1] == "/ocs/v2.php/apps/spreed/api/v1/reaction/abc123/42"
    assert kwargs["json"] == {"reaction": "🎉"}


async def test_remove_reaction_sends_delete_with_body(mocker):
    """spreed takes the emoji in the body of a DELETE, not the query string."""
    response = mocker.Mock()
    response.json.return_value = {"ocs": {"meta": {"statuscode": 200}, "data": {}}}
    mock_request = mocker.patch.object(
        TalkClient, "_make_request", return_value=response
    )
    client = TalkClient(mocker.AsyncMock(), "testuser")

    assert await client.remove_reaction("abc123", 42, "🎉") == {}

    args, kwargs = mock_request.call_args
    assert args[0] == "DELETE"
    assert kwargs["json"] == {"reaction": "🎉"}


_reaction_actors = st.fixed_dictionaries(
    {"actorType": st.just("users"), "actorId": st.text(), "timestamp": st.integers()}
)


@given(
    st.dictionaries(st.text(min_size=1), st.lists(_reaction_actors), min_size=1)
    | wire_json_values
)
@example({})
@example([])
@example(None)
async def test_reaction_map_keeps_a_map_and_empties_anything_else(data):
    """ "No reactions" arrives as ``{}`` (Talk 22), ``[]`` (PHP's empty map) or
    ``null`` (error paths); anything that is not a reaction map reads as empty
    rather than raising."""
    response = httpx2.Response(
        200, json={"ocs": {"meta": {"statuscode": 200}, "data": data}}
    )
    reactions = await _talk(response, "list_reactions", "abc123", 1)
    assert reactions == (data if isinstance(data, dict) else {})


async def test_list_reactions_filters_by_emoji(mocker):
    """The optional filter is passed as a query parameter, not a body field."""
    response = mocker.Mock()
    response.json.return_value = {"ocs": {"meta": {"statuscode": 200}, "data": {}}}
    mock_request = mocker.patch.object(
        TalkClient, "_make_request", return_value=response
    )
    client = TalkClient(mocker.AsyncMock(), "testuser")

    await client.list_reactions("abc123", 7, reaction="👍")

    assert mock_request.call_args.kwargs["params"] == {"reaction": "👍"}


async def test_add_participant_posts_participant_and_source(mocker):
    """The participant id and its source both reach the wire."""
    response = mocker.Mock()
    response.json.return_value = {"ocs": {"meta": {"statuscode": 200}, "data": []}}
    mock_request = mocker.patch.object(
        TalkClient, "_make_request", return_value=response
    )
    client = TalkClient(mocker.AsyncMock(), "testuser")

    await client.add_participant("abc123", "bob", source="groups")

    args, kwargs = mock_request.call_args
    assert args[0] == "POST"
    assert args[1] == "/ocs/v2.php/apps/spreed/api/v4/room/abc123/participants"
    assert kwargs["json"] == {"newParticipant": "bob", "source": "groups"}


async def test_add_participant_rejects_path_traversal_token(mocker):
    """Token validation guards the participants path too."""
    client = TalkClient(mocker.AsyncMock(), "testuser")
    mock_request = mocker.patch.object(TalkClient, "_make_request")

    with pytest.raises(ValueError, match="Invalid Talk conversation token"):
        await client.add_participant("../../admin", "bob")

    mock_request.assert_not_called()


async def test_create_one_to_one_conversation_omits_room_name(mocker):
    """A one-to-one room is created with no roomName at all.

    spreed names those after the other participant (verified against Talk
    22.0.17), so sending a blank name is a different request from sending
    none -- the key is omitted rather than emptied.
    """
    response = mocker.Mock()
    response.json.return_value = {
        "ocs": {
            "meta": {"statuscode": 200},
            "data": {
                "id": 7,
                "token": "abc123",
                "type": 1,
                "name": "bob",
                "displayName": "Bob",
            },
        }
    }
    mock_request = mocker.patch.object(
        TalkClient, "_make_request", return_value=response
    )
    client = TalkClient(mocker.AsyncMock(), "testuser")

    await client.create_conversation(room_type=1, invite="bob")

    body = mock_request.call_args.kwargs["json"]
    assert body == {"roomType": 1, "invite": "bob"}
    assert "roomName" not in body


async def test_create_group_conversation_sends_room_name(mocker):
    """The group path is unchanged: the name is still sent."""
    response = mocker.Mock()
    response.json.return_value = {
        "ocs": {
            "meta": {"statuscode": 200},
            "data": {
                "id": 8,
                "token": "def456",
                "type": 2,
                "name": "Team",
                "displayName": "Team",
            },
        }
    }
    mock_request = mocker.patch.object(
        TalkClient, "_make_request", return_value=response
    )
    client = TalkClient(mocker.AsyncMock(), "testuser")

    await client.create_conversation(room_type=2, room_name="Team")

    assert mock_request.call_args.kwargs["json"] == {
        "roomType": 2,
        "roomName": "Team",
    }


# ── Response parsing properties ─────────────────────────────────────────


async def _talk(response: httpx2.Response, method: str, *args, **kwargs):
    """Call a TalkClient method against a canned response, through the real
    ``_make_request`` (so a 304 raises and is handled as in production)."""
    async with nextcloud_httpx_client(
        base_url="https://nc.example.com",
        transport=httpx2.MockTransport(lambda request: response),
    ) as http:
        return await getattr(TalkClient(http, "testuser"), method)(*args, **kwargs)


def _ocs_list(data, headers=None) -> httpx2.Response:
    return httpx2.Response(
        200, json={"ocs": {"meta": {"statuscode": 200}, "data": data}}, headers=headers
    )


_ints = st.integers(min_value=-(2**53), max_value=2**53)


def _base_message_dict(**overrides: Any) -> dict[str, Any]:
    """Minimal valid spreed chat message payload, with optional field overrides."""
    return {
        "id": 100,
        "token": "abc",
        "actorType": "users",
        "actorId": "alice",
        "actorDisplayName": "Alice",
        "timestamp": 1700000000,
        "messageType": "comment",
        "message": "Hello",
        **overrides,
    }


def test_talk_message_reply_and_reaction_defaults() -> None:
    """Absent parent, reactions, and reactionsSelf take their empty defaults."""
    msg = TalkMessage.model_validate(_base_message_dict())
    assert msg.parent is None
    assert msg.reactions == {}
    assert msg.reactions_self == []


def test_talk_message_parses_reactions_and_reactions_self() -> None:
    """reactions and reactionsSelf parse via both wire alias and Python kwarg."""
    from_wire = TalkMessage.model_validate(
        _base_message_dict(reactions={"🎉": 2, "👍": 1}, reactionsSelf=["🎉"])
    )
    assert from_wire.reactions == {"🎉": 2, "👍": 1}
    assert from_wire.reactions_self == ["🎉"]

    from_kwarg = TalkMessage(
        **_base_message_dict(),
        reactions={"🎉": 2},
        reactions_self=["🎉"],
    )
    assert from_kwarg.reactions == {"🎉": 2}
    assert from_kwarg.reactions_self == ["🎉"]
    assert from_kwarg.model_dump(by_alias=True)["reactionsSelf"] == ["🎉"]


@pytest.mark.parametrize(
    ("overrides", "expected_reactions", "expected_self", "expected_parent"),
    [
        ({"reactions": [], "reactionsSelf": None, "parent": []}, {}, [], None),
        ({"reactions": None, "parent": None}, {}, [], None),
    ],
    ids=["php-empty-lists-and-null-self", "null-reactions-and-parent"],
)
def test_talk_message_normalizes_php_quirks(
    overrides: dict[str, Any],
    expected_reactions: dict[str, int],
    expected_self: list[str],
    expected_parent: Any,
) -> None:
    """PHP empty-list and null wire quirks normalize to empty defaults."""
    msg = TalkMessage.model_validate(_base_message_dict(**overrides))
    assert msg.reactions == expected_reactions
    assert msg.reactions_self == expected_self
    assert msg.parent == expected_parent


@pytest.mark.parametrize(
    "override",
    [
        {"reactions": ["👍"]},
        {"reactions": 0},
        {"reactions": ""},
        {"reactions": False},
        {"reactionsSelf": {}},
        {"reactionsSelf": 0},
        {"reactionsSelf": ""},
        {"reactionsSelf": False},
        {"parent": [1]},
        {"parent": {}},
        {"parent": 0},
        {"parent": ""},
        {"parent": False},
        {"parent": {"id": 10}},
        {"parent": {"id": 10, "deleted": False}},
    ],
    ids=[
        "reactions-nonempty-list",
        "reactions-zero",
        "reactions-empty-str",
        "reactions-false",
        "reactions-self-dict",
        "reactions-self-zero",
        "reactions-self-empty-str",
        "reactions-self-false",
        "parent-nonempty-list",
        "parent-empty-dict",
        "parent-zero",
        "parent-empty-str",
        "parent-false",
        "parent-deleted-missing-flag",
        "parent-deleted-false",
    ],
)
def test_talk_message_rejects_invalid_reply_and_reaction_shapes(
    override: dict[str, Any],
) -> None:
    """Invalid reaction or parent shapes fail validation instead of coercing."""
    payload = _base_message_dict(**override)
    with pytest.raises(ValidationError):
        TalkMessage.model_validate(payload)


def test_talk_message_parses_full_parent_and_drops_nested_parent() -> None:
    """A full reply parent parses as TalkParentMessage and drops any nested parent."""
    parent_payload = _base_message_dict(
        id=10,
        message="Original",
        reactions={"❤️": 3},
        reactionsSelf=["❤️"],
        parent={"id": 999, "deleted": True},
    )
    msg = TalkMessage.model_validate(_base_message_dict(id=11, parent=parent_payload))
    assert isinstance(msg.parent, TalkParentMessage)
    assert not isinstance(msg.parent, TalkMessage)
    assert msg.parent.id == 10
    assert msg.parent.message == "Original"
    assert msg.parent.reactions == {"❤️": 3}
    assert msg.parent.reactions_self == ["❤️"]
    assert not hasattr(msg.parent, "parent")
    assert "parent" not in msg.parent.model_dump(by_alias=True)


def test_talk_message_parses_deleted_parent() -> None:
    """A deleted parent placeholder parses as TalkDeletedMessage."""
    msg = TalkMessage.model_validate(
        _base_message_dict(parent={"id": 42, "deleted": True})
    )
    assert isinstance(msg.parent, TalkDeletedMessage)
    assert msg.parent.id == 42
    assert msg.parent.deleted is True


@pytest.mark.parametrize("model_cls", [TalkMessage, TalkLastMessage])
def test_talk_message_soft_deleted_full_parent_prefers_parent_message(
    model_cls: type[TalkMessage] | type[TalkLastMessage],
) -> None:
    """A soft-deleted full parent carrying deleted=True matches TalkParentMessage.

    Even when a field like ``timestamp`` requires lax coercion, the full
    message must not collapse to the minimal ``TalkDeletedMessage`` stub.
    """
    soft_deleted_parent = _base_message_dict(
        id=10,
        timestamp="1700000000",
        messageType="comment_deleted",
        message="You deleted this message",
        deleted=True,
    )
    msg = model_cls.model_validate(
        _base_message_dict(id=11, parent=soft_deleted_parent)
    )
    assert isinstance(msg.parent, TalkParentMessage)
    assert not isinstance(msg.parent, TalkDeletedMessage)
    assert msg.parent.messageType == "comment_deleted"
    assert msg.parent.timestamp == 1700000000


def test_talk_message_top_level_soft_deleted_parses_cleanly() -> None:
    """A top-level soft-deleted message carrying deleted=True parses as TalkMessage."""
    msg = TalkMessage.model_validate(
        _base_message_dict(
            messageType="comment_deleted",
            message="You deleted this message",
            deleted=True,
        )
    )
    assert isinstance(msg, TalkMessage)
    assert msg.messageType == "comment_deleted"
    assert "deleted" not in msg.model_dump()


#: The optional message fields, each with its default when spreed omits it.
_MESSAGE_DEFAULTS = {
    "systemMessage": "",
    "messageParameters": {},
    "expirationTimestamp": None,
    "referenceId": None,
    "markdown": None,
    "threadId": None,
    "isThread": None,
    "reactions": {},
    "reactions_self": [],
    "parent": None,
}
_message_optionals = {
    "systemMessage": st.text(),
    "expirationTimestamp": st.none() | _ints,
    "referenceId": st.none() | st.text(),
    "markdown": st.none() | st.booleans(),
    "threadId": st.none() | _ints,
    "isThread": st.none() | st.booleans(),
}


def _draw_reactions(draw: Any, sent: dict[str, Any], expected: dict[str, Any]) -> str:
    """Populate ``reactions`` on ``sent``/``expected`` and return the drawn shape."""
    shape: str = draw(st.sampled_from(["absent", "empty_list", "null", "map"]))
    if shape == "empty_list":
        sent["reactions"] = []
        expected["reactions"] = {}
    elif shape == "null":
        sent["reactions"] = None
        expected["reactions"] = {}
    elif shape == "map":
        counts = draw(st.dictionaries(st.text(min_size=1), _ints, max_size=3))
        sent["reactions"] = counts
        expected["reactions"] = counts
    return shape


def _draw_reactions_self(
    draw: Any, sent: dict[str, Any], expected: dict[str, Any]
) -> str:
    """Populate ``reactionsSelf`` on ``sent``/``expected`` and return the drawn shape."""
    shape: str = draw(st.sampled_from(["absent", "null", "empty_list", "list"]))
    if shape == "null":
        sent["reactionsSelf"] = None
        expected["reactions_self"] = []
    elif shape == "empty_list":
        sent["reactionsSelf"] = []
        expected["reactions_self"] = []
    elif shape == "list":
        self_emojis = draw(st.lists(st.text(min_size=1), min_size=1, max_size=3))
        sent["reactionsSelf"] = self_emojis
        expected["reactions_self"] = self_emojis
    return shape


def _draw_parent(draw: Any, sent: dict[str, Any], expected: dict[str, Any]) -> str:
    """Populate ``parent`` on ``sent``/``expected`` and return the drawn shape."""
    shape: str = draw(
        st.sampled_from(["absent", "empty_list", "null", "deleted", "message"])
    )
    if shape == "empty_list":
        sent["parent"] = []
        expected["parent"] = None
    elif shape == "null":
        sent["parent"] = None
        expected["parent"] = None
    elif shape == "deleted":
        pid = draw(_ints)
        sent["parent"] = {"id": pid, "deleted": True}
        expected["parent"] = {"id": pid, "deleted": True}
    elif shape == "message":
        p_sent, p_expected = draw(
            message_payloads(with_identity=True, allow_parent=False)
        )
        if draw(st.booleans()):
            # Verify TalkParentMessage drops any stray nested parent.
            p_sent["parent"] = {"id": draw(_ints), "deleted": True}
        sent["parent"] = p_sent
        expected["parent"] = p_expected
    return shape


@st.composite
def message_payloads(draw, *, with_identity: bool = True, allow_parent: bool = True):
    """``(message as spreed sends it, the model fields it should parse to)``."""
    sent = draw(
        st.fixed_dictionaries(
            {
                "actorType": st.sampled_from(["users", "guests", "bots"]),
                "actorId": st.text(),
                "actorDisplayName": st.text(),
                "timestamp": _ints,
                "messageType": st.sampled_from(["comment", "system"]),
                "message": st.text(),
            }
            | ({"id": _ints, "token": st.text()} if with_identity else {}),
            optional=_message_optionals,
        )
    )
    expected = _MESSAGE_DEFAULTS | sent
    params = draw(
        st.none()
        | st.just([])
        | st.dictionaries(
            st.text(), st.dictionaries(st.text(), st.text(), max_size=2), max_size=2
        )
    )
    if params is not None:
        # PHP serialises an empty parameter map as [].
        sent["messageParameters"] = params
        expected["messageParameters"] = params or {}

    reactions_shape = _draw_reactions(draw, sent, expected)
    reactions_self_shape = _draw_reactions_self(draw, sent, expected)

    if allow_parent:
        parent_shape = _draw_parent(draw, sent, expected)
        event(f"reactions={reactions_shape}")
        event(f"reactionsSelf={reactions_self_shape}")
        event(f"parent={parent_shape}")
    else:
        expected.pop("parent", None)

    # spreed sends many fields the model does not map; they are dropped.
    sent["isReplyable"] = draw(st.booleans())
    return sent, expected


@st.composite
def last_given_headers(draw):
    """``(X-Chat-Last-Given or None, the cursor get_messages should return)``."""
    kind = draw(st.sampled_from(["absent", "int", "garbage"]))
    if kind == "absent":
        return None, None
    if kind == "int":
        n = draw(_ints)
        return str(n), n
    return draw(header_text.filter(lambda t: not any(c.isdigit() for c in t))), None


_EXAMPLE_PHP_EMPTY_SENT = _base_message_dict(
    reactions=[], reactionsSelf=None, parent=[]
)
_EXAMPLE_PHP_EMPTY_WANT = _MESSAGE_DEFAULTS | _base_message_dict()
_EXAMPLE_DELETED_PARENT_SENT = _base_message_dict(parent={"id": 42, "deleted": True})
_EXAMPLE_DELETED_PARENT_WANT = (
    _MESSAGE_DEFAULTS | _base_message_dict() | {"parent": {"id": 42, "deleted": True}}
)


@given(st.lists(message_payloads(), max_size=3), last_given_headers())
@example([], ("not-a-number", None))
@example([(_EXAMPLE_PHP_EMPTY_SENT, _EXAMPLE_PHP_EMPTY_WANT)], (None, None))
@example([(_EXAMPLE_DELETED_PARENT_SENT, _EXAMPLE_DELETED_PARENT_WANT)], (None, None))
async def test_messages_parse_to_exactly_the_sent_fields(messages, header):
    sent_header, cursor = header
    response = _ocs_list(
        [sent for sent, _ in messages],
        headers={"X-Chat-Last-Given": sent_header} if sent_header is not None else None,
    )
    parsed, last_given = await _talk(response, "get_messages", "abc")
    assert [m.model_dump() for m in parsed] == [want for _, want in messages]
    assert last_given == cursor


@st.composite
def room_payloads(draw):
    """``(room as spreed sends it, fields it should parse to)``.

    ``type`` is renamed to ``room_type``; ``lastMessage`` is ``[]`` in a room
    with no messages yet, and lacks ``id``/``token`` in a federated room.
    """
    room = {
        "id": draw(_ints),
        "token": draw(st.text()),
        "type": draw(st.integers(1, 6)),
        "name": draw(st.text()),
        "displayName": draw(st.text()),
        "unreadMessages": draw(_ints),
    }
    expected = {k: v for k, v in room.items() if k != "type"} | {
        "room_type": room["type"]
    }
    shape = draw(st.sampled_from(["never", "local", "federated", "absent"]))
    if shape == "never":
        room["lastMessage"] = []
        expected["lastMessage"] = None
    elif shape == "absent":
        expected["lastMessage"] = None
    else:
        sent, want = draw(message_payloads(with_identity=shape == "local"))
        room["lastMessage"] = sent
        expected["lastMessage"] = {"id": None, "token": None} | want
    return room, expected


@given(st.lists(room_payloads(), max_size=3))
async def test_rooms_parse_to_exactly_the_sent_fields(rooms):
    parsed = await _talk(_ocs_list([sent for sent, _ in rooms]), "list_conversations")
    for room, (_, expected) in zip(parsed, rooms, strict=True):
        dumped = room.model_dump()
        assert {k: dumped[k] for k in expected} == expected
