"""An in-memory stand-in for the Qdrant scroll the document viewer makes."""

from types import SimpleNamespace
from typing import Any


class FakeQdrant:
    """Scroll over payloads, honouring the chunk conditions the viewer filters on.

    The file, placeholder and image conditions are not modelled: every payload
    belongs to the one file under test.
    Paging uses list positions as offsets, where real Qdrant uses point ids.
    """

    KEYS = {"chunk_index", "chunk_start_offset", "chunk_end_offset"}

    def __init__(self, payloads: list[dict[str, Any]]):
        self.payloads = payloads

    def _keeps(self, payload: dict[str, Any], condition: Any) -> bool:
        nested = getattr(condition, "must", None)
        if nested is not None and not hasattr(condition, "key"):
            # A nested filter, as the store sends a translated ``And``.
            return all(self._keeps(payload, c) for c in nested)
        if getattr(condition, "key", None) not in self.KEYS:
            return True
        value = payload.get(condition.key)
        if condition.match is not None:
            return value == condition.match.value
        r = condition.range
        return (
            value is not None
            and value >= (r.gte or 0)
            and (r.lt is None or value < r.lt)
        )

    async def scroll(
        self, *, scroll_filter: Any, limit: int, offset: int | None = None, **_: Any
    ) -> tuple[list[SimpleNamespace], int | None]:
        hits = [
            pl
            for pl in self.payloads
            if all(self._keeps(pl, c) for c in scroll_filter.must or [])
        ]
        start = offset or 0
        page = hits[start : start + limit]
        more = start + limit < len(hits)
        return [
            SimpleNamespace(id=start + i, payload=pl, vector=None)
            for i, pl in enumerate(page)
        ], (start + limit if more else None)
