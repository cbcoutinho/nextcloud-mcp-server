"""Unit tests for posting over-length Deck comments as threaded parts."""

import json
from datetime import datetime, timezone

import httpx2
import pytest
from nextcloud_client.comments import COMMENT_MAX_LENGTH
from nextcloud_client.deck import (
    MAX_SPLIT_COMMENT_PARTS,
    CommentTooLongToSplitError,
    DeckClient,
    PartialSplitCommentError,
    split_comment,
)
from nextcloud_client.models.deck import DeckComment

pytestmark = pytest.mark.unit

SENTENCE = "The migration landed and every tenant now resolves its collection. "


def long_message(parts_wanted: int) -> str:
    return (SENTENCE * 13 * parts_wanted).strip()


def comment(comment_id: int) -> DeckComment:
    return DeckComment.model_validate(
        {
            "id": comment_id,
            "objectId": 42,
            "message": "m",
            "actorId": "alice",
            "actorType": "users",
            "actorDisplayName": "Alice",
            "creationDateTime": "2026-01-01T00:00:00+00:00",
            "mentions": [],
        }
    )


def http_error(status: int) -> httpx2.HTTPStatusError:
    request = httpx2.Request("POST", "https://nc.example/comments")
    response = httpx2.Response(status, request=request)
    return httpx2.HTTPStatusError("boom", request=request, response=response)


@pytest.fixture
def deck(mocker) -> DeckClient:
    client = DeckClient(mocker.AsyncMock(spec=httpx2.AsyncClient), "alice")
    client.create_comment = mocker.AsyncMock()  # type: ignore[method-assign]
    return client


# split_comment --------------------------------------------------------------


def test_short_message_is_one_unprefixed_part():
    assert split_comment("hello") == ["hello"]


def test_long_message_parts_fit_and_are_numbered():
    parts = split_comment(long_message(3))

    assert 1 < len(parts) <= MAX_SPLIT_COMMENT_PARTS
    assert all(len(p) <= COMMENT_MAX_LENGTH for p in parts)
    assert all(p.startswith(f"({i}/{len(parts)}) ") for i, p in enumerate(parts, 1))


def test_blank_message_is_rejected():
    with pytest.raises(ValueError, match="empty or whitespace-only"):
        split_comment(" \n　")


def test_enormous_message_is_rejected_by_size_alone(mocker):
    spy = mocker.patch("nextcloud_client.deck.split_message")
    message = "word " * 400_000

    with pytest.raises(CommentTooLongToSplitError) as excinfo:
        split_comment(message)

    assert excinfo.value.exact is False
    assert excinfo.value.parts_needed == -(-excinfo.value.length // COMMENT_MAX_LENGTH)
    spy.assert_not_called()


def test_message_needing_too_many_parts_reports_the_exact_count():
    # Fits 10 parts by size but not once boundaries and prefixes cost budget.
    message = ("word " * 2000).strip()

    with pytest.raises(CommentTooLongToSplitError) as excinfo:
        split_comment(message)

    assert excinfo.value.exact is True
    assert excinfo.value.parts_needed > MAX_SPLIT_COMMENT_PARTS


# DeckClient.create_split_comment --------------------------------------------


async def test_parts_2_onwards_reply_to_part_1(deck):
    deck.create_comment.side_effect = [comment(301), comment(302), comment(303)]
    parts = split_comment(long_message(3))
    assert len(parts) == 3

    posted = await deck.create_split_comment(42, long_message(3), parent_id=7)

    assert [c.id for c in posted] == [301, 302, 303]
    calls = deck.create_comment.await_args_list
    assert [c.args for c in calls] == [(42, part) for part in parts]
    assert [c.kwargs["parent_id"] for c in calls] == [7, 301, 301]


async def test_short_message_posts_once(deck):
    deck.create_comment.return_value = comment(301)

    posted = await deck.create_split_comment(42, "hello")

    assert [c.id for c in posted] == [301]
    deck.create_comment.assert_awaited_once_with(42, "hello", parent_id=None)


async def test_too_long_posts_nothing(deck):
    with pytest.raises(CommentTooLongToSplitError):
        await deck.create_split_comment(42, long_message(MAX_SPLIT_COMMENT_PARTS + 4))

    deck.create_comment.assert_not_awaited()


async def test_partial_failure_reports_what_was_posted(deck):
    cause = http_error(403)
    deck.create_comment.side_effect = [comment(301), comment(302), cause]

    with pytest.raises(PartialSplitCommentError) as excinfo:
        await deck.create_split_comment(42, long_message(3))

    error = excinfo.value
    assert [c.id for c in error.posted] == [301, 302]
    assert (error.card_id, error.failed_part, error.total_parts) == (42, 3, 3)
    assert error.__cause__ is cause
    assert "[301, 302]" in str(error)


async def test_failure_on_part_1_reports_nothing_posted(deck):
    deck.create_comment.side_effect = httpx2.ConnectError("down")

    with pytest.raises(PartialSplitCommentError) as excinfo:
        await deck.create_split_comment(42, long_message(3))

    assert excinfo.value.posted == []
    assert excinfo.value.failed_part == 1


async def test_resume_posts_only_the_remaining_parts(deck):
    parts = split_comment(long_message(3))
    assert len(parts) == 3
    part1 = comment(301)
    deck.create_comment.side_effect = [comment(302), comment(303)]

    posted = await deck.create_split_comment(42, long_message(3), resume_from=[part1])

    assert [c.id for c in posted] == [301, 302, 303]
    calls = deck.create_comment.await_args_list
    assert [c.args for c in calls] == [(42, part) for part in parts[1:]]
    assert [c.kwargs["parent_id"] for c in calls] == [301, 301]


@pytest.mark.parametrize("posted_count", [0, 3, 4])
async def test_resume_with_empty_or_too_long_list_posts_nothing(deck, posted_count):
    resume_from = [comment(300 + i) for i in range(posted_count)]

    with pytest.raises(ValueError, match="resume_from"):
        await deck.create_split_comment(42, long_message(3), resume_from=resume_from)

    deck.create_comment.assert_not_awaited()


async def test_failed_resume_reports_every_posted_part(deck):
    cause = http_error(403)
    deck.create_comment.side_effect = [comment(302), cause]

    with pytest.raises(PartialSplitCommentError) as excinfo:
        await deck.create_split_comment(42, long_message(3), resume_from=[comment(301)])

    assert [c.id for c in excinfo.value.posted] == [301, 302]
    assert (excinfo.value.failed_part, excinfo.value.total_parts) == (3, 3)


# DeckClient.create_comment retries (through a mock transport) ----------------


class _CommentServer:
    """A Deck comments endpoint that stores POSTs and can fail on cue.

    ``post_failures`` maps a 1-based POST number to the status to answer it
    with; ``store_on_failure`` decides whether a failed POST is stored anyway
    (the "landed but the reply was lost" case).
    """

    def __init__(self, post_failures=None, *, store_on_failure=False):
        self.post_failures = dict(post_failures or {})
        self.store_on_failure = store_on_failure
        self.posts: list[dict] = []
        self.stored: list[dict] = []
        self.gets = 0

    def __call__(self, request: httpx2.Request) -> httpx2.Response:
        if request.method == "GET":
            self.gets += 1
            return httpx2.Response(
                200, json={"ocs": {"data": list(reversed(self.stored))}}
            )
        body = json.loads(request.content)
        self.posts.append(body)
        failure = self.post_failures.get(len(self.posts))
        if failure is None or self.store_on_failure:
            self.stored.append(self._comment(body))
        if failure is not None:
            return httpx2.Response(failure)
        return httpx2.Response(200, json={"ocs": {"data": self.stored[-1]}})

    def _comment(self, body: dict) -> dict:
        parent = body.get("parentId")
        return {
            "id": 300 + len(self.stored) + 1,
            "objectId": 42,
            "message": body["message"].strip(),
            "actorId": "alice",
            "actorType": "users",
            "actorDisplayName": "Alice",
            "creationDateTime": datetime.now(timezone.utc).isoformat(),
            "mentions": [],
            "replyTo": {"id": parent} if parent is not None else None,
        }


@pytest.fixture
def no_sleep(mocker):
    return mocker.patch("nextcloud_client.base.anyio.sleep")


async def _with_server(server: _CommentServer, action):
    transport = httpx2.MockTransport(server)
    async with httpx2.AsyncClient(
        transport=transport, base_url="https://nc.example"
    ) as http:
        return await action(DeckClient(http, "alice"))


async def test_comment_stored_despite_504_is_not_posted_twice(no_sleep):
    server = _CommentServer({1: 504}, store_on_failure=True)

    result = await _with_server(
        server, lambda deck: deck.create_comment(42, "Status update ", parent_id=7)
    )

    assert len(server.posts) == 1
    assert server.gets == 1
    assert result.id == server.stored[0]["id"]
    assert len(server.stored) == 1


async def test_comment_not_stored_after_504_is_posted_again(no_sleep):
    server = _CommentServer({1: 504})

    result = await _with_server(
        server, lambda deck: deck.create_comment(42, "Status update")
    )

    assert len(server.posts) == 2
    assert server.gets == 1
    assert result.id == server.stored[-1]["id"]
    assert len(server.stored) == 1


async def test_comment_from_another_parent_does_not_count_as_landed(no_sleep):
    server = _CommentServer({2: 504})

    async def action(deck):
        await deck.create_comment(42, "Same text", parent_id=1)
        return await deck.create_comment(42, "Same text", parent_id=2)

    result = await _with_server(server, action)

    assert len(server.posts) == 3
    assert result.replyTo == {"id": 2}


async def test_failed_landed_check_raises_the_original_error(no_sleep, mocker):
    server = _CommentServer({1: 504})

    async def action(deck):
        mocker.patch.object(deck, "get_comments", side_effect=http_error(403))
        return await deck.create_comment(42, "Status update")

    with pytest.raises(httpx2.HTTPStatusError) as excinfo:
        await _with_server(server, action)

    assert excinfo.value.response.status_code == 504
    assert len(server.posts) == 1


async def test_split_part_failing_once_with_503_is_retried_in_place(no_sleep):
    server = _CommentServer({2: 503})

    posted = await _with_server(
        server, lambda deck: deck.create_split_comment(42, long_message(3))
    )

    assert len(posted) == 3
    part1_id = posted[0].id
    parts = split_comment(long_message(3))
    sent = [p["message"] for p in server.posts]
    assert sent.count(parts[0]) == 1
    assert sent == [parts[0], parts[1], parts[1], parts[2]]
    assert [p.get("parentId") for p in server.posts[1:]] == [part1_id] * 3
    assert len(server.stored) == 3
