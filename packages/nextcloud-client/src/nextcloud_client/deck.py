import logging
import re
from datetime import datetime, timedelta, timezone
from typing import Any, Dict, Final, List, Optional

from httpx2 import HTTPStatusError, RequestError

from .base import (
    BaseNextcloudClient,
    ServerErrorRetryBudget,
    is_ambiguous_failure,
)
from .comments import (
    COMMENT_MAX_LENGTH,
    is_blank_comment,
    measured_length,
    split_message,
)
from .models.deck import (
    DeckACL,
    DeckAttachment,
    DeckBoard,
    DeckCard,
    DeckComment,
    DeckConfig,
    DeckLabel,
    DeckSession,
    DeckStack,
)
from .ocs import OCS_REQUEST_HEADERS

logger = logging.getLogger(__name__)


# Ceiling on split comments. Ten comments is already a wall of text on a card;
# past that the content wants to be a note or a file attachment, not an
# activity-log entry.
MAX_SPLIT_COMMENT_PARTS: Final[int] = 10

# How many of the newest comments ``create_comment`` reads to check whether a
# POST that failed ambiguously (500/502/504, read timeout, ...) was stored.
COMMENT_LANDED_CHECK_LIMIT: Final[int] = 10

# Allowance for clock skew between this process and Nextcloud when deciding
# whether a matching comment is new enough to be the one just posted.
COMMENT_LANDED_CLOCK_SKEW: Final[timedelta] = timedelta(seconds=60)


class CommentTooLongToSplitError(ValueError):
    """A comment would need more than ``MAX_SPLIT_COMMENT_PARTS`` parts.

    Raised before anything is posted. ``parts_needed`` is the exact part count
    when ``exact`` is true, otherwise a lower bound: a message whose size alone
    rules a split out is never run through the splitter.
    """

    def __init__(self, length: int, parts_needed: int, *, exact: bool):
        self.length = length
        self.parts_needed = parts_needed
        self.exact = exact
        needed = str(parts_needed) if exact else f"at least {parts_needed}"
        super().__init__(
            f"Comment is {length} characters; splitting it into "
            f"{COMMENT_MAX_LENGTH}-character comments would need {needed} parts, "
            f"more than the {MAX_SPLIT_COMMENT_PARTS}-part limit"
        )


class PartialSplitCommentError(Exception):
    """A split comment failed partway through; the earlier parts stay posted.

    Each part's ``create_comment`` already retries transient failures in place
    (503, connect errors, and -- after checking the comment did not land --
    500/502/504 and timeouts), so this is raised only once that budget is
    spent or the failure is not retryable.

    No rollback is attempted: deleting the posted parts is itself a write that
    can fail, and would destroy content someone may already have read. Resume
    with ``DeckClient.create_split_comment(card_id, message,
    resume_from=error.posted)``: it splits the same message again, skips the
    posted parts and posts the rest as replies to ``posted[0]``, never
    re-sending the whole message. On a resumed run ``posted`` lists every
    posted part, the earlier ones included, and ``failed_part`` is the 1-based
    number within the whole message. The HTTP error is chained as
    ``__cause__``.
    """

    def __init__(
        self,
        *,
        card_id: int,
        posted: list[DeckComment],
        failed_part: int,
        total_parts: int,
    ):
        self.card_id = card_id
        self.posted = posted
        self.failed_part = failed_part
        self.total_parts = total_parts
        super().__init__(
            f"Split comment on card {card_id} failed at part "
            f"{failed_part}/{total_parts}; already posted comment ids: "
            f"{[comment.id for comment in posted]}"
        )


def _reply_to_id(reply_to: Any) -> Optional[int]:
    """The parent comment id from a ``DeckComment.replyTo`` value, if any."""
    if reply_to is None:
        return None
    if isinstance(reply_to, dict):
        reply_to = reply_to.get("id")
    try:
        return int(reply_to) if reply_to is not None else None
    except (TypeError, ValueError):
        return None


def split_comment(message: str) -> list[str]:
    """Split a comment into the parts ``DeckClient.create_split_comment`` posts.

    A message within ``COMMENT_MAX_LENGTH`` comes back unchanged (untrimmed;
    Nextcloud trims it) as one part.
    A longer one is cut on markdown heading, paragraph, line, sentence and word
    boundaries (never inside an @-mention), and each part is prefixed
    ``"(i/N) "``. Every part fits ``COMMENT_MAX_LENGTH`` as Nextcloud measures
    it (see ``comments.measured_length``).

    Raises:
        ValueError: The message is blank.
        CommentTooLongToSplitError: It needs more than
            ``MAX_SPLIT_COMMENT_PARTS`` parts.
    """
    if is_blank_comment(message):
        raise ValueError("Comment message must not be empty or whitespace-only")
    length = measured_length(message)
    # Ignoring boundaries and prefixes gives a lower bound on the part count,
    # so an enormous paste is rejected without running the splitter over it.
    min_parts = -(-length // COMMENT_MAX_LENGTH)
    if min_parts > MAX_SPLIT_COMMENT_PARTS:
        raise CommentTooLongToSplitError(length, min_parts, exact=False)
    parts = split_message(message, max_length=COMMENT_MAX_LENGTH)
    if len(parts) > MAX_SPLIT_COMMENT_PARTS:
        raise CommentTooLongToSplitError(length, len(parts), exact=True)
    return parts


def _normalize_duedate(duedate: Optional[str]) -> Optional[str]:
    """Convert an offset-aware due date to the UTC ``Z`` form Deck parses reliably.

    Deck's PHP date handling is unreliable with non-UTC offsets, so an
    offset-aware value is converted to the same instant in UTC. Naive and
    unparseable strings are passed through untouched — this normalises, it does
    not validate, and rejecting a format Deck might accept would be worse than
    forwarding it.

    Also used for ``startdate`` and ``done``, which Deck parses the same way.

    An empty string maps to ``None`` so "clear the due date" is expressible;
    previously it went on the wire as ``""``, where Deck's behaviour is undefined.

    ``strftime`` rather than ``isoformat()``: the latter yields ``+00:00`` and
    keeps microseconds, neither of which is what Deck stores.
    """
    if duedate is None:
        return None
    if not duedate.strip():
        return None
    try:
        parsed = datetime.fromisoformat(duedate.replace("Z", "+00:00"))
    except ValueError:
        logger.debug("Passing through unparseable duedate %r unchanged", duedate)
        return duedate
    if parsed.tzinfo is None:
        return duedate
    return parsed.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _isoformat(value: Optional[datetime]) -> Optional[str]:
    return value.isoformat() if value else None


def _normalize_color(color: Optional[str]) -> Optional[str]:
    """Strip a leading ``#``: Deck stores card colors as bare hex (``FF0000``)
    and its frontend prepends the ``#`` itself.

    An empty string maps to ``None`` so "clear the color" stores NULL; Deck
    1.18.x would otherwise store ``""`` verbatim. Anything else must be 6-digit
    hex: Deck does not validate card colors and would store ``"red"`` as-is.
    """
    if not color:
        return None
    bare = color.removeprefix("#")
    if not re.fullmatch(r"[0-9A-Fa-f]{6}", bare):
        raise ValueError(f"color must be 6-digit hex like 'FF0000', got {color!r}")
    return bare


class DeckClient(BaseNextcloudClient):
    """Client for Nextcloud Deck app operations."""

    app_name = "deck"

    # Own copy -- see the note in GroupsClient. Used by the /ocs/v2.php
    # endpoints below (config, comments, sessions), NOT by the Deck REST API;
    # see _get_deck_headers for why that one differs.
    _OCS_HEADERS: dict[str, str] = dict(OCS_REQUEST_HEADERS)

    def _get_deck_headers(
        self, additional_headers: Optional[Dict[str, str]] = None
    ) -> Dict[str, str]:
        """Get standard headers required for Deck's own REST API.

        Deliberately NOT ``_OCS_HEADERS``. These calls go to
        ``/index.php/apps/deck/api/v1.0/...`` -- Deck's app REST API, not an
        ``/ocs/v2.php`` route -- and they send ``Content-Type`` where the OCS
        constant sends ``Accept``. That difference is left alone on purpose:
        the endpoints work as-is, and swapping the header would be a
        behaviour change riding along in a de-duplication pass. If it is ever
        revisited, it is a change to Deck's REST calls only. ``OCS-APIRequest``
        comes from the shared httpx2 client, as for every other call.
        """
        headers = {"Content-Type": "application/json"}
        if additional_headers:
            headers.update(additional_headers)
        return headers

    # Boards
    async def get_boards(
        self, details: bool = False, if_modified_since: Optional[str] = None
    ) -> List[DeckBoard]:
        additional_headers = {}
        if if_modified_since:
            additional_headers["If-Modified-Since"] = if_modified_since
        headers = self._get_deck_headers(additional_headers)
        params = {"details": "true"} if details else {}
        response = await self._make_request(
            "GET", "/apps/deck/api/v1.0/boards", headers=headers, params=params
        )
        return [DeckBoard(**board) for board in response.json()]

    async def create_board(self, title: str, color: str) -> DeckBoard:
        json_data = {"title": title, "color": color}
        headers = self._get_deck_headers()
        response = await self._make_request(
            "POST", "/apps/deck/api/v1.0/boards", json=json_data, headers=headers
        )
        return DeckBoard(**response.json())

    async def get_board(self, board_id: int) -> DeckBoard:
        headers = self._get_deck_headers()
        response = await self._make_request(
            "GET", f"/apps/deck/api/v1.0/boards/{board_id}", headers=headers
        )
        return DeckBoard(**response.json())

    async def update_board(
        self,
        board_id: int,
        title: Optional[str] = None,
        color: Optional[str] = None,
        archived: Optional[bool] = None,
    ) -> None:
        """Update a board's title, colour and/or archived state.

        Deck's board update replaces the whole board: ``title`` and ``color``
        are required and ``archived`` defaults to ``false``. Fields left as
        ``None`` are therefore read from the current board (one extra GET) so
        that archiving keeps the title and colour, and renaming an archived
        board keeps it archived. ``archived`` is always sent as a JSON boolean.

        Raises:
            ValueError: If ``title``, ``color`` and ``archived`` are all
                ``None``. No request is sent in that case.
        """
        if title is None and color is None and archived is None:
            raise ValueError(
                "update_board needs at least one of title, color or archived"
            )
        if title is None or color is None or archived is None:
            current = await self.get_board(board_id)
            title = current.title if title is None else title
            color = current.color if color is None else color
            archived = current.archived if archived is None else archived
        json_data = {"title": title, "color": color, "archived": bool(archived)}
        headers = self._get_deck_headers()
        await self._make_request(
            "PUT",
            f"/apps/deck/api/v1.0/boards/{board_id}",
            json=json_data,
            headers=headers,
        )

    async def delete_board(self, board_id: int) -> None:
        headers = self._get_deck_headers()
        await self._make_request(
            "DELETE", f"/apps/deck/api/v1.0/boards/{board_id}", headers=headers
        )

    async def undo_delete_board(self, board_id: int) -> None:
        headers = self._get_deck_headers()
        await self._make_request(
            "POST",
            f"/apps/deck/api/v1.0/boards/{board_id}/undo_delete",
            headers=headers,
        )

    async def add_acl_rule(
        self,
        board_id: int,
        type: int,
        participant: str,
        permission_edit: bool,
        permission_share: bool,
        permission_manage: bool,
    ) -> DeckACL:
        json_data = {
            "type": type,
            "participant": participant,
            "permissionEdit": permission_edit,
            "permissionShare": permission_share,
            "permissionManage": permission_manage,
        }
        headers = self._get_deck_headers()
        response = await self._make_request(
            "POST",
            f"/apps/deck/api/v1.0/boards/{board_id}/acl",
            json=json_data,
            headers=headers,
        )
        return DeckACL(**response.json())

    async def update_acl_rule(
        self,
        board_id: int,
        acl_id: int,
        permission_edit: Optional[bool] = None,
        permission_share: Optional[bool] = None,
        permission_manage: Optional[bool] = None,
    ) -> None:
        json_data = {}
        if permission_edit is not None:
            json_data["permissionEdit"] = permission_edit
        if permission_share is not None:
            json_data["permissionShare"] = permission_share
        if permission_manage is not None:
            json_data["permissionManage"] = permission_manage
        headers = self._get_deck_headers()
        await self._make_request(
            "PUT",
            f"/apps/deck/api/v1.0/boards/{board_id}/acl/{acl_id}",
            json=json_data,
            headers=headers,
        )

    async def delete_acl_rule(self, board_id: int, acl_id: int) -> None:
        headers = self._get_deck_headers()
        await self._make_request(
            "DELETE",
            f"/apps/deck/api/v1.0/boards/{board_id}/acl/{acl_id}",
            headers=headers,
        )

    async def clone_board(
        self,
        board_id: int,
        with_cards: bool = False,
        with_assignments: bool = False,
        with_labels: bool = False,
        with_due_date: bool = False,
        move_cards_to_left_stack: bool = False,
        restore_archived_cards: bool = False,
    ) -> DeckBoard:
        json_data = {
            "withCards": with_cards,
            "withAssignments": with_assignments,
            "withLabels": with_labels,
            "withDueDate": with_due_date,
            "moveCardsToLeftStack": move_cards_to_left_stack,
            "restoreArchivedCards": restore_archived_cards,
        }
        response = await self._make_request(
            "POST", f"/apps/deck/api/v1.0/boards/{board_id}/clone", json=json_data
        )
        return DeckBoard(**response.json())

    # Stacks
    async def get_stacks(
        self, board_id: int, if_modified_since: Optional[str] = None
    ) -> List[DeckStack]:
        additional_headers = {}
        if if_modified_since:
            additional_headers["If-Modified-Since"] = if_modified_since
        headers = self._get_deck_headers(additional_headers)
        response = await self._make_request(
            "GET", f"/apps/deck/api/v1.0/boards/{board_id}/stacks", headers=headers
        )
        return [DeckStack(**stack) for stack in response.json()]

    async def get_archived_stacks(self, board_id: int) -> List[DeckStack]:
        response = await self._make_request(
            "GET", f"/apps/deck/api/v1.0/boards/{board_id}/stacks/archived"
        )
        return [DeckStack(**stack) for stack in response.json()]

    async def get_stack(self, board_id: int, stack_id: int) -> DeckStack:
        response = await self._make_request(
            "GET", f"/apps/deck/api/v1.0/boards/{board_id}/stacks/{stack_id}"
        )
        return DeckStack(**response.json())

    async def create_stack(self, board_id: int, title: str, order: int) -> DeckStack:
        json_data = {"title": title, "order": order}
        headers = self._get_deck_headers()
        response = await self._make_request(
            "POST",
            f"/apps/deck/api/v1.0/boards/{board_id}/stacks",
            json=json_data,
            headers=headers,
        )
        return DeckStack(**response.json())

    async def update_stack(
        self,
        board_id: int,
        stack_id: int,
        title: Optional[str] = None,
        order: Optional[int] = None,
    ) -> None:
        json_data = {}
        if title is not None:
            json_data["title"] = title
        if order is not None:
            json_data["order"] = order
        headers = self._get_deck_headers()
        await self._make_request(
            "PUT",
            f"/apps/deck/api/v1.0/boards/{board_id}/stacks/{stack_id}",
            json=json_data,
            headers=headers,
        )

    async def delete_stack(self, board_id: int, stack_id: int) -> None:
        await self._make_request(
            "DELETE", f"/apps/deck/api/v1.0/boards/{board_id}/stacks/{stack_id}"
        )

    # Cards
    async def get_card(self, board_id: int, stack_id: int, card_id: int) -> DeckCard:
        headers = self._get_deck_headers()
        # v1.1 (Deck >= 1.3.0), not v1.0, for the sake of ``attachments``: on
        # v1.0 CardService::find strips every attachment that is not a legacy
        # ``deck_file``, so a card whose files were attached from the Files app
        # comes back with attachmentCount > 0 and an empty attachments array.
        response = await self._make_request(
            "GET",
            f"/apps/deck/api/v1.1/boards/{board_id}/stacks/{stack_id}/cards/{card_id}",
            headers=headers,
        )
        return DeckCard(**response.json())

    async def get_card_by_id(self, card_id: int) -> DeckCard:
        """Get a card from its id alone, archived cards included.

        Uses Deck's internal ``/apps/deck/cards/{cardId}`` route (the one its
        web UI reads, and the target of its ``/card/{cardId}`` links). Like the
        v1.1 API route, ``CardController::read`` checks read permission on the
        card and returns ``CardService::find``, so every attachment type is
        included; unlike it, no board or stack id is needed.
        """
        response = await self._make_request(
            "GET",
            f"/apps/deck/cards/{card_id}",
            headers=self._get_deck_headers(),
        )
        return DeckCard(**response.json())

    async def create_card(
        self,
        board_id: int,
        stack_id: int,
        title: str,
        type: str = "plain",
        order: int = 999,
        description: Optional[str] = None,
        duedate: Optional[str] = None,
        startdate: Optional[str] = None,
        color: Optional[str] = None,
    ) -> DeckCard:
        json_data = {
            "title": title,
            "type": type,
            "order": order,
        }
        if description is not None:
            json_data["description"] = description
        if duedate is not None:
            json_data["duedate"] = _normalize_duedate(duedate)
        if startdate is not None:
            json_data["startdate"] = _normalize_duedate(startdate)
        if color:
            json_data["color"] = _normalize_color(color)
        headers = self._get_deck_headers()
        response = await self._make_request(
            "POST",
            f"/apps/deck/api/v1.0/boards/{board_id}/stacks/{stack_id}/cards",
            json=json_data,
            headers=headers,
        )
        return DeckCard(**response.json())

    @staticmethod
    def _card_update_payload(
        current: DeckCard,
        *,
        title: Optional[str] = None,
        description: Optional[str] = None,
        type: Optional[str] = None,
        owner: Optional[str] = None,
        order: Optional[int] = None,
        duedate: Optional[str] = None,
        archived: Optional[bool] = None,
        done: Optional[str] = None,
        startdate: Optional[str] = None,
        color: Optional[str] = None,
    ) -> dict[str, Any]:
        """Build the full-replacement body for a card update.

        Deck's card PUT replaces the whole card, so every field the caller did
        *not* supply has to be carried over from ``current``. ``order``,
        ``duedate`` and ``archived`` were previously only sent when explicitly
        passed, so a title-only update reset the card's order to 0 and cleared its
        due date. ``move_card_to_board`` already sent order and duedate
        unconditionally — the two payload builders simply disagreed.

        Every fallback tests ``is not None``, never truthiness: ``order=0`` is a
        legitimate first position and ``archived=False`` is meaningful, so
        ``order or current.order`` would silently discard both.

        ``done`` is carried over too: Deck's ``CardService::update`` sets ``done``
        to null when the key is missing from the request (nextcloud/deck#5491),
        so omitting it silently marked a done card as not done on every edit.
        The current value is sent back in the UTC ``Z`` form, or ``null`` for a
        card that is not done. An explicit date is normalised like ``duedate``.
        An empty or whitespace-only ``done`` means "mark as not done" and goes
        on the wire as ``null``: Deck turns ``""`` into ``new \\DateTime("")``,
        which is the current time, so ``""`` would stamp "now" instead.

        ``startdate`` and ``color`` (Deck >= 1.18) are carried over like
        ``duedate``: the 1.18.x ``CardService::update`` nulls both when the key
        is omitted. Older Deck ignores both keys.
        """
        return {
            # Title is required by the API
            "title": title if title is not None else current.title,
            # Type is required by the API
            "type": type if type is not None else current.type,
            # Owner is required by the API (model validator ensures it's a string)
            "owner": owner if owner is not None else current.owner,
            # Description must be sent to preserve it (PUT clears omitted fields)
            "description": description
            if description is not None
            else (current.description or ""),
            "order": order if order is not None else current.order,
            "duedate": _normalize_duedate(
                duedate if duedate is not None else _isoformat(current.duedate)
            ),
            "startdate": _normalize_duedate(
                startdate if startdate is not None else _isoformat(current.startdate)
            ),
            "archived": archived if archived is not None else current.archived,
            "done": _normalize_duedate(
                done if done is not None else _isoformat(current.done)
            ),
            # current.color is sent back as Deck stored it, unvalidated.
            "color": _normalize_color(color) if color is not None else current.color,
        }

    async def update_card(
        self,
        board_id: int,
        stack_id: int,
        card_id: int,
        title: Optional[str] = None,
        description: Optional[str] = None,
        type: Optional[str] = None,
        owner: Optional[str] = None,
        order: Optional[int] = None,
        duedate: Optional[str] = None,
        archived: Optional[bool] = None,
        done: Optional[str] = None,
        startdate: Optional[str] = None,
        color: Optional[str] = None,
    ) -> None:
        # Deck PUT API is a full replacement - all required fields must be sent.
        # Fetch current card to preserve values for fields not being updated.
        current_card = await self.get_card(board_id, stack_id, card_id)

        json_data = self._card_update_payload(
            current_card,
            title=title,
            description=description,
            type=type,
            owner=owner,
            order=order,
            duedate=duedate,
            archived=archived,
            done=done,
            startdate=startdate,
            color=color,
        )
        headers = self._get_deck_headers()
        await self._make_request(
            "PUT",
            f"/apps/deck/api/v1.0/boards/{board_id}/stacks/{stack_id}/cards/{card_id}",
            json=json_data,
            headers=headers,
        )

    async def delete_card(self, board_id: int, stack_id: int, card_id: int) -> None:
        headers = self._get_deck_headers()
        await self._make_request(
            "DELETE",
            f"/apps/deck/api/v1.0/boards/{board_id}/stacks/{stack_id}/cards/{card_id}",
            headers=headers,
        )

    async def archive_card(self, board_id: int, stack_id: int, card_id: int) -> None:
        await self._make_request(
            "PUT",
            f"/apps/deck/api/v1.0/boards/{board_id}/stacks/{stack_id}/cards/{card_id}/archive",
        )

    async def unarchive_card(self, board_id: int, stack_id: int, card_id: int) -> None:
        await self._make_request(
            "PUT",
            f"/apps/deck/api/v1.0/boards/{board_id}/stacks/{stack_id}/cards/{card_id}/unarchive",
        )

    async def assign_label_to_card(
        self, board_id: int, stack_id: int, card_id: int, label_id: int
    ) -> None:
        json_data = {"labelId": label_id}
        await self._make_request(
            "PUT",
            f"/apps/deck/api/v1.0/boards/{board_id}/stacks/{stack_id}/cards/{card_id}/assignLabel",
            json=json_data,
        )

    async def remove_label_from_card(
        self, board_id: int, stack_id: int, card_id: int, label_id: int
    ) -> None:
        json_data = {"labelId": label_id}
        await self._make_request(
            "PUT",
            f"/apps/deck/api/v1.0/boards/{board_id}/stacks/{stack_id}/cards/{card_id}/removeLabel",
            json=json_data,
        )

    async def assign_user_to_card(
        self, board_id: int, stack_id: int, card_id: int, user_id: str
    ) -> None:
        json_data = {"userId": user_id}
        await self._make_request(
            "PUT",
            f"/apps/deck/api/v1.0/boards/{board_id}/stacks/{stack_id}/cards/{card_id}/assignUser",
            json=json_data,
        )

    async def unassign_user_from_card(
        self, board_id: int, stack_id: int, card_id: int, user_id: str
    ) -> None:
        json_data = {"userId": user_id}
        await self._make_request(
            "PUT",
            f"/apps/deck/api/v1.0/boards/{board_id}/stacks/{stack_id}/cards/{card_id}/unassignUser",
            json=json_data,
        )

    async def assign_dependent_card(
        self, board_id: int, stack_id: int, card_id: int, dependent_card_id: int
    ) -> DeckCard:
        """Record that ``card_id`` depends on ``dependent_card_id``.

        Mirrors Deck's "Add dependent card" card action. The dependency is
        directional: it is stored on ``card_id`` and surfaces in that card's
        ``dependentCards`` list. The caller needs read access to the dependent
        card. Returns the updated (depending) card.
        """
        headers = self._get_deck_headers()
        response = await self._make_request(
            "POST",
            f"/apps/deck/api/v1.0/boards/{board_id}/stacks/{stack_id}/cards/{card_id}/dependentCards/{dependent_card_id}",
            headers=headers,
        )
        return DeckCard(**response.json())

    async def remove_dependent_card(
        self, board_id: int, stack_id: int, card_id: int, dependent_card_id: int
    ) -> DeckCard:
        """Remove the dependency of ``card_id`` on ``dependent_card_id``.

        Returns the updated (depending) card.
        """
        headers = self._get_deck_headers()
        response = await self._make_request(
            "DELETE",
            f"/apps/deck/api/v1.0/boards/{board_id}/stacks/{stack_id}/cards/{card_id}/dependentCards/{dependent_card_id}",
            headers=headers,
        )
        return DeckCard(**response.json())

    async def reorder_card(
        self,
        board_id: int,
        stack_id: int,
        card_id: int,
        order: int,
        target_stack_id: int,
    ) -> None:
        # Reorder is intentionally restricted to moves *within* a single board.
        # Deck's reorder route (CardService::reorder) only reassigns stackId and
        # does NOT remap board-scoped labels, so handing it a stack on another
        # board silently orphans the card's labels (they keep the old boardId).
        # Cross-board moves must go through move_card_to_board(), which uses the
        # card-update route (CardService::update) and remaps labels by title.
        # A same-stack reorder can't cross a board boundary, so skip the lookup.
        if target_stack_id != stack_id:
            board_stack_ids = {stack.id for stack in await self.get_stacks(board_id)}
            if target_stack_id not in board_stack_ids:
                raise ValueError(
                    f"target_stack_id {target_stack_id} is not a stack on board "
                    f"{board_id}; reorder_card only moves cards within a board. "
                    "Use move_card_to_board() to move a card to another board."
                )

        # Use the non-API route /cards/{cardId}/reorder which correctly reads
        # stackId from the body. The API route /api/.../stacks/{stackId}/cards/...
        # has a parameter conflict where URL stackId overrides body stackId.
        # See: https://github.com/cbcoutinho/nextcloud-mcp-server/issues/469
        json_data = {"order": order, "stackId": target_stack_id}
        headers = self._get_deck_headers()
        await self._make_request(
            "PUT",
            f"/apps/deck/cards/{card_id}/reorder",
            json=json_data,
            headers=headers,
        )

    async def move_card_to_board(
        self,
        source_board_id: int,
        source_stack_id: int,
        card_id: int,
        target_board_id: int,
        target_stack_id: int,
        order: int = 0,
    ) -> DeckCard:
        """Move a card to a stack on a different (or the same) board.

        Unlike :meth:`reorder_card`, this goes through the card-update route
        (``CardService::update``). When the destination stack is on a different
        board, Deck remaps the card's board-scoped labels by title — assigning
        the same-titled label on the destination board, or cloning it there
        when the user has board-manage permission — instead of leaving orphaned
        labels behind. This mirrors Deck's native "Move/copy card" action. Card
        identity (id, comments, attachments), ``archived`` state, the start and due
        dates and ``assignedUsers`` are preserved — the move does not re-validate
        assignees against the destination board, so an assigned user without
        access to the target board stays assigned but may not be able to act on
        the card.

        The internal ``/apps/deck/cards/{cardId}`` route is used: it reads the
        target ``stackId`` from the body (the board/stack-scoped API route
        instead binds ``stackId`` from the URL — issue #469 — and 404s for a
        card that isn't already on that board). The controller derives ``owner``
        from the session user and does not accept a ``done`` value, so a "done"
        card is re-marked done after the move; Deck stamps the current time
        there, so the original done timestamp is not preserved (a limitation of
        what this route exposes).

        The done re-mark is best-effort: the move itself has already committed
        by then, so if that follow-up fails the card is left on the target
        board without its done state (logged as a warning) rather than raising
        and implying the move failed.
        """
        # Validate the destination so target_board_id is load-bearing: the move
        # itself is driven by stackId, so without this a stack on another board
        # would relocate the card while the reported board is wrong.
        target_stack_ids = {
            stack.id for stack in await self.get_stacks(target_board_id)
        }
        if target_stack_id not in target_stack_ids:
            raise ValueError(
                f"target_stack_id {target_stack_id} is not a stack on target "
                f"board {target_board_id}."
            )

        current = await self.get_card(source_board_id, source_stack_id, card_id)

        json_data: dict[str, Any] = {
            # The route placeholder is {cardId} but the controller reads the
            # card id from the body, so it must be sent explicitly.
            "id": card_id,
            "title": current.title,
            "type": current.type,
            "stackId": target_stack_id,
            "order": order,
            "description": current.description or "",
            # Sent explicitly as None when absent (update_card omits the key);
            # both are equivalent here — the route reads duedate and there's
            # nothing to clear on a card that never had one.
            "duedate": _normalize_duedate(_isoformat(current.duedate)),
            # Deck 1.18.x nulls startdate and color when the key is omitted.
            "startdate": _normalize_duedate(_isoformat(current.startdate)),
            "color": current.color,
            # 0 keeps the card live (a positive value would soft-delete it)
            "deletedAt": current.deletedAt or 0,
        }
        headers = self._get_deck_headers()
        response = await self._make_request(
            "PUT",
            f"/apps/deck/cards/{card_id}",
            json=json_data,
            headers=headers,
        )
        moved = DeckCard(**response.json())

        # This route clears `done`; restore the done *state* if the card had it
        # (the timestamp is refreshed to now — see the docstring note). The move
        # has already committed, so this is best-effort: on failure, warn with
        # the card's new location rather than raising as if the move failed.
        if current.done is not None:
            try:
                await self._make_request(
                    "PUT", f"/apps/deck/cards/{card_id}/done", headers=headers
                )
                moved = await self.get_card(target_board_id, target_stack_id, card_id)
            except (HTTPStatusError, RequestError) as e:
                logger.warning(
                    "Card %s moved to board %s stack %s but restoring done "
                    "state failed: %s",
                    card_id,
                    target_board_id,
                    target_stack_id,
                    e,
                )

        return moved

    # Labels
    async def get_label(self, board_id: int, label_id: int) -> DeckLabel:
        headers = self._get_deck_headers()
        response = await self._make_request(
            "GET",
            f"/apps/deck/api/v1.0/boards/{board_id}/labels/{label_id}",
            headers=headers,
        )
        return DeckLabel(**response.json())

    async def create_label(self, board_id: int, title: str, color: str) -> DeckLabel:
        json_data = {"title": title, "color": color}
        headers = self._get_deck_headers()
        response = await self._make_request(
            "POST",
            f"/apps/deck/api/v1.0/boards/{board_id}/labels",
            json=json_data,
            headers=headers,
        )
        return DeckLabel(**response.json())

    async def update_label(
        self,
        board_id: int,
        label_id: int,
        title: Optional[str] = None,
        color: Optional[str] = None,
    ) -> None:
        json_data = {}
        if title is not None:
            json_data["title"] = title
        if color is not None:
            json_data["color"] = color
        await self._make_request(
            "PUT",
            f"/apps/deck/api/v1.0/boards/{board_id}/labels/{label_id}",
            json=json_data,
        )

    async def delete_label(self, board_id: int, label_id: int) -> None:
        await self._make_request(
            "DELETE", f"/apps/deck/api/v1.0/boards/{board_id}/labels/{label_id}"
        )

    # Attachments
    async def get_attachments(
        self, board_id: int, stack_id: int, card_id: int
    ) -> List[DeckAttachment]:
        # v1.1 for the same reason as get_card: v1.0 returns only deck_file.
        response = await self._make_request(
            "GET",
            f"/apps/deck/api/v1.1/boards/{board_id}/stacks/{stack_id}/cards/{card_id}/attachments",
        )
        return [DeckAttachment(**attachment) for attachment in response.json()]

    async def get_attachment_file(
        self,
        board_id: int,
        stack_id: int,
        card_id: int,
        attachment_id: int,
        file_type: str = "deck_file",
    ) -> Any:
        # Every route that addresses one attachment by id resolves that id
        # against ``type`` (server-side default deck_file), so a Files-share
        # attachment is only found with type=file. Applies equally to
        # update/delete/restore below.
        # This endpoint returns the raw file, so we return the raw response content
        response = await self._make_request(
            "GET",
            f"/apps/deck/api/v1.0/boards/{board_id}/stacks/{stack_id}/cards/{card_id}/attachments/{attachment_id}",
            params={"type": file_type},
            max_response_bytes=None,  # Raw file content, not a listing.
        )
        return response.content

    async def upload_attachment(
        self,
        board_id: int,
        stack_id: int,
        card_id: int,
        file_data: bytes,
        file_type: str = "file",
    ) -> DeckAttachment:
        # The API expects binary data directly, not JSON
        headers = {"Content-Type": "application/octet-stream"}
        params = {"type": file_type}
        response = await self._make_request(
            "POST",
            f"/apps/deck/api/v1.0/boards/{board_id}/stacks/{stack_id}/cards/{card_id}/attachments",
            headers=headers,
            params=params,
            data=file_data,
        )
        return DeckAttachment(**response.json())

    async def update_attachment(
        self,
        board_id: int,
        stack_id: int,
        card_id: int,
        attachment_id: int,
        file_data: bytes,
        file_type: str = "deck_file",
    ) -> DeckAttachment:
        headers = {"Content-Type": "application/octet-stream"}
        params = {"type": file_type}
        response = await self._make_request(
            "PUT",
            f"/apps/deck/api/v1.0/boards/{board_id}/stacks/{stack_id}/cards/{card_id}/attachments/{attachment_id}",
            headers=headers,
            params=params,
            data=file_data,
        )
        return DeckAttachment(**response.json())

    async def delete_attachment(
        self,
        board_id: int,
        stack_id: int,
        card_id: int,
        attachment_id: int,
        file_type: str = "deck_file",
    ) -> None:
        # See get_attachment_file on why ``type`` has to be sent.
        await self._make_request(
            "DELETE",
            f"/apps/deck/api/v1.0/boards/{board_id}/stacks/{stack_id}/cards/{card_id}/attachments/{attachment_id}",
            params={"type": file_type},
        )

    async def restore_attachment(
        self,
        board_id: int,
        stack_id: int,
        card_id: int,
        attachment_id: int,
        file_type: str = "deck_file",
    ) -> None:
        await self._make_request(
            "PUT",
            f"/apps/deck/api/v1.0/boards/{board_id}/stacks/{stack_id}/cards/{card_id}/attachments/{attachment_id}/restore",
            params={"type": file_type},
        )

    # OCS API Endpoints (Config, Comments, Sessions)
    async def get_config(self) -> DeckConfig:
        headers = self._OCS_HEADERS
        response = await self._make_request(
            "GET", "/ocs/v2.php/apps/deck/api/v1.0/config", headers=headers
        )
        return DeckConfig(**response.json()["ocs"]["data"])

    async def set_config_value(
        self, key: str, value: Any, board_id: Optional[int] = None
    ) -> Any:
        path = f"/ocs/v2.php/apps/deck/api/v1.0/config/{key}"
        if board_id:
            path = f"/ocs/v2.php/apps/deck/api/v1.0/config/board:{board_id}:{key}"
        json_data = {"value": value}
        response = await self._make_request(
            "POST",
            path,
            json=json_data,
            headers=self._OCS_HEADERS,
        )
        return response.json()["ocs"]["data"]

    async def get_comments(
        self, card_id: int, limit: int = 20, offset: int = 0
    ) -> List[DeckComment]:
        params = {"limit": limit, "offset": offset}
        response = await self._make_request(
            "GET",
            f"/ocs/v2.php/apps/deck/api/v1.0/cards/{card_id}/comments",
            params=params,
            headers=self._OCS_HEADERS,
        )
        return [DeckComment(**comment) for comment in response.json()["ocs"]["data"]]

    async def create_comment(
        self, card_id: int, message: str, parent_id: Optional[int] = None
    ) -> DeckComment:
        """Post one comment, retrying transient failures without duplicating it.

        A 503 or a connect error is retried like any other request. A failure
        after which the comment may have been stored (500/502/504, a read or
        write timeout, a protocol error) is not re-sent blindly: the newest
        ``COMMENT_LANDED_CHECK_LIMIT`` comments are read first, and a comment
        with the same trimmed message and parent, by the current user, created
        since the first attempt (less ``COMMENT_LANDED_CLOCK_SKEW``) is returned
        as the result. Otherwise the POST is sent again, within the same
        attempt and deadline budget. If that check fails, the original error
        is raised and nothing more is posted.
        """
        path = f"/ocs/v2.php/apps/deck/api/v1.0/cards/{card_id}/comments"
        json_data: Dict[str, Any] = {"message": message}
        if parent_id is not None:
            json_data["parentId"] = parent_id
        budget = ServerErrorRetryBudget(
            operation=f"POST {self._resolve_url(path)}", app=self.app_name
        )
        started = datetime.now(timezone.utc)
        while True:
            try:
                response = await self._make_request(
                    "POST",
                    path,
                    json=json_data,
                    headers=self._OCS_HEADERS,
                    retry_budget=budget,
                )
            except (HTTPStatusError, RequestError) as e:
                if not is_ambiguous_failure(e):
                    raise
                try:
                    landed = await self._find_landed_comment(
                        card_id, message, parent_id, started
                    )
                except (HTTPStatusError, RequestError) as check_error:
                    logger.warning(
                        "Could not check whether a failed comment POST on card "
                        "%s was stored: %s",
                        card_id,
                        check_error,
                    )
                    raise e
                if landed is not None:
                    logger.info(
                        "Comment POST on card %s failed but was stored as %s",
                        card_id,
                        landed.id,
                    )
                    return landed
                await budget.wait_or_raise(e)
                continue
            return DeckComment(**response.json()["ocs"]["data"])

    async def _find_landed_comment(
        self,
        card_id: int,
        message: str,
        parent_id: Optional[int],
        started: datetime,
    ) -> Optional[DeckComment]:
        """The newest comment matching a POST that may have been stored, if any."""
        comments = await self.get_comments(card_id, limit=COMMENT_LANDED_CHECK_LIMIT)
        actors = {self.username, self._principal_or_username()}
        not_before = started - COMMENT_LANDED_CLOCK_SKEW
        expected = message.strip()
        for comment in comments:
            created = comment.creationDateTime
            if created.tzinfo is None:
                created = created.replace(tzinfo=timezone.utc)
            if (
                comment.message.strip() == expected
                and _reply_to_id(comment.replyTo) == parent_id
                and comment.actorId in actors
                and created >= not_before
            ):
                return comment
        return None

    async def create_split_comment(
        self,
        card_id: int,
        message: str,
        parent_id: Optional[int] = None,
        *,
        resume_from: Optional[list[DeckComment]] = None,
    ) -> list[DeckComment]:
        """Post ``message`` as one comment, or as a thread if it is too long.

        The parts come from ``split_comment``. Part 1 replies to ``parent_id``
        (if given) and parts 2..N reply to part 1, so the card shows one thread.
        Everything checkable is checked before the first write.

        Each part goes through ``create_comment``, which retries a transient
        failure in place (see there), so a part that fails once is re-posted
        without re-posting the earlier parts, and later parts still reply to
        part 1.

        ``resume_from`` continues a run that raised ``PartialSplitCommentError``
        (pass its ``posted``): the message is split again (deterministically),
        the first ``len(resume_from)`` parts are skipped, and the rest are
        posted as replies to ``resume_from[0]``. ``parent_id`` is then unused.

        Returns:
            The posted comments in order; ``[0]`` is part 1. With
            ``resume_from``, it is followed by the newly posted parts.

        Raises:
            ValueError: The message is blank, or ``resume_from`` is empty or
                holds as many parts as the message has, or more. Nothing was
                posted.
            CommentTooLongToSplitError: It needs more than
                ``MAX_SPLIT_COMMENT_PARTS`` parts. Nothing was posted.
            PartialSplitCommentError: A part failed with an HTTP or transport
                error once its retries were spent. Its ``posted`` lists every
                part that was posted, earlier resumed ones included (empty if
                part 1 failed), and ``failed_part`` counts from 1 within the
                whole message. Any other error (e.g. an unparseable
                response) propagates as-is: the failing part may then have been
                created, so it cannot honestly be reported as not posted.
        """
        parts = split_comment(message)
        if resume_from is not None:
            if not resume_from:
                raise ValueError("resume_from is empty; omit it to post from part 1")
            if len(resume_from) >= len(parts):
                raise ValueError(
                    f"resume_from holds {len(resume_from)} part(s) but the message "
                    f"splits into {len(parts)}; nothing is left to post"
                )
        posted: list[DeckComment] = list(resume_from or [])
        start = len(posted)
        for index, part in enumerate(parts[start:], start + 1):
            reply_to = parent_id if index == 1 else posted[0].id
            try:
                posted.append(
                    await self.create_comment(card_id, part, parent_id=reply_to)
                )
            except (HTTPStatusError, RequestError) as e:
                raise PartialSplitCommentError(
                    card_id=card_id,
                    posted=list(posted),
                    failed_part=index,
                    total_parts=len(parts),
                ) from e
        if len(posted) > 1:
            logger.info(
                "Split a %d-character comment into %d parts on card %s",
                measured_length(message),
                len(posted),
                card_id,
            )
        return posted

    async def update_comment(
        self, card_id: int, comment_id: int, message: str
    ) -> DeckComment:
        json_data = {"message": message}
        response = await self._make_request(
            "PUT",
            f"/ocs/v2.php/apps/deck/api/v1.0/cards/{card_id}/comments/{comment_id}",
            json=json_data,
            headers=self._OCS_HEADERS,
        )
        return DeckComment(**response.json()["ocs"]["data"])

    async def delete_comment(self, card_id: int, comment_id: int) -> None:
        await self._make_request(
            "DELETE",
            f"/ocs/v2.php/apps/deck/api/v1.0/cards/{card_id}/comments/{comment_id}",
            headers=self._OCS_HEADERS,
        )

    async def create_session(self, board_id: int) -> DeckSession:
        json_data = {"boardId": board_id}
        response = await self._make_request(
            "PUT",
            "/ocs/v2.php/apps/deck/api/v1.0/session/create",
            json=json_data,
            headers=self._OCS_HEADERS,
        )
        return DeckSession(**response.json()["ocs"]["data"])

    async def sync_session(self, board_id: int, token: str) -> None:
        json_data = {"boardId": board_id, "token": token}
        await self._make_request(
            "POST",
            "/ocs/v2.php/apps/deck/api/v1.0/session/sync",
            json=json_data,
            headers=self._OCS_HEADERS,
        )

    async def close_session(self, board_id: int, token: str) -> None:
        json_data = {"boardId": board_id, "token": token}
        await self._make_request(
            "POST",
            "/ocs/v2.php/apps/deck/api/v1.0/session/close",
            json=json_data,
            headers=self._OCS_HEADERS,
        )
