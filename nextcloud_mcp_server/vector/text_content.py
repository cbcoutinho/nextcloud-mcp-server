"""The text a Deck card is embedded from, and its change-detection hash.

The scanner and the processor must build the same text and the same location
payload from a card, or the scanner's "text unchanged" check would never match
what the processor stored. Both import these helpers instead of each building
their own.

``content_hash`` is generic: any doc type whose embedded text the scanner can
rebuild without a fetch can reuse it.
"""

from __future__ import annotations

import hashlib
from typing import Any, Protocol


class _Titled(Protocol):
    id: int
    title: str


class _Card(Protocol):
    title: str
    description: str | None
    duedate: Any


def content_hash(text: str) -> str:
    """SHA-256 hex digest of the text a document is embedded from."""
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def deck_card_text(title: str, description: str | None) -> str:
    """The text a Deck card's chunks are built from: title, then description."""
    parts = [title]
    if description:
        parts.append(description)
    return "\n\n".join(parts)


def deck_card_location(board: _Titled, stack: _Titled, card: _Card) -> dict[str, Any]:
    """Payload fields that change when a card moves but its text does not.

    ``board_id`` and ``stack_id`` back the search-time access check, so a card
    whose text is unchanged still gets these refreshed in place.
    """
    return {
        "board_id": board.id,
        "board_title": board.title,
        "stack_id": stack.id,
        "stack_title": stack.title,
        "duedate": card.duedate.isoformat() if card.duedate else None,
    }
