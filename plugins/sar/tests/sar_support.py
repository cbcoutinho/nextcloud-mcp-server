"""Test helpers the SAR plugin's tests need, kept here so they run without
core's ``tests`` package (the plugin is extractable, ADR-044).

``json_values``, ``fixed_draw_lists`` and ``fixed_draw_one_of`` are copies of
``tests/strategies.py``; ``FakeQdrant`` is a copy of
``tests/support/fake_qdrant.py``.
"""

from types import SimpleNamespace
from typing import Any

from hypothesis import strategies as st

_MAX_LEAVES = 8
_MAX_ITEMS = 3
_MAX_TOKENS = 8
_LEAF = ("leaf", 0, "")


def _json(floats: st.SearchStrategy[float]) -> st.SearchStrategy:
    """JSON trees of up to 8 scalar leaves and up to 3 items per container.

    Not ``st.recursive``: the shape is drawn first, as 8 preorder tokens
    (leaf, or a list or dict of up to 3 items; nodes past the 8th are
    leaves), then 8 leaves. Unused tokens and leaves are drawn all the same,
    so every draw makes the same choices whatever the shape. When Hypothesis
    mutates an example (it copies one part's choices over another's) the
    example then never needs more choices than it has. With ``st.recursive``
    that happened on ~10% of examples, each discarded as ``gave_up``. For the
    same reason ``None`` is drawn like the other scalars, from one choice,
    rather than from ``st.none()``, which makes none.
    """
    scalars = (
        st.booleans().map(lambda _: None)
        | st.booleans()
        | st.integers()
        | floats
        | st.text()
    )
    tokens = st.tuples(
        st.sampled_from(["leaf", "list", "dict"]),
        st.integers(0, _MAX_ITEMS),
        st.text(),  # its key, if its parent is a dict
    )

    @st.composite
    def json_trees(draw):
        shape = iter([draw(tokens) for _ in range(_MAX_TOKENS)])
        leaves = iter([draw(scalars) for _ in range(_MAX_LEAVES)])

        def build() -> tuple[str, object]:
            """The next node in preorder, as ``(its key, its value)``."""
            kind, size, key = next(shape, _LEAF)  # tokens used up: a leaf
            if kind == "leaf":
                return key, next(leaves)  # StopIteration ends the parent
            items = []
            for _ in range(size):
                try:
                    items.append(build())
                except StopIteration:
                    break
            return key, dict(items) if kind == "dict" else [v for _, v in items]

        return build()[1]  # the first leaf is always left for the root

    return json_trees()


#: Any JSON value, floats (inf/nan) included: ``json.loads`` accepts ``Infinity``.
json_values = _json(st.floats())


@st.composite
def fixed_draw_lists(
    draw, elements: st.SearchStrategy, *, min_size: int = 0, max_size: int
) -> list:
    """``st.lists(elements, min_size=..., max_size=...)``, drawn as a length
    and always ``max_size`` elements, of which the first ``length`` are kept.

    ``st.lists`` decides element by element whether to go on, so a mutation
    that flips one of those decisions needs more choices than the example has,
    and the example is discarded as ``gave_up``. Here the number of draws is
    fixed.
    """
    if not 0 <= min_size <= max_size:
        raise ValueError(f"need 0 <= min_size <= max_size, got {min_size}, {max_size}")
    length = draw(st.integers(min_size, max_size))
    return [draw(elements) for _ in range(max_size)][:length]


@st.composite
def fixed_draw_one_of(draw, *alternatives: st.SearchStrategy):
    """``st.one_of(*alternatives)``, drawn as an index and every alternative.

    For a ``one_of`` used several times in one example whose alternatives
    make different numbers of choices: a mutation that copies one branch
    index over another then never needs more choices than the example has.

    Every alternative is drawn on every call, so each draw costs the sum of
    all alternatives. Keep the alternatives cheap; use plain ``st.one_of``
    for a heavy one.
    """
    index = draw(st.integers(0, len(alternatives) - 1))
    return [draw(alternative) for alternative in alternatives][index]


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
