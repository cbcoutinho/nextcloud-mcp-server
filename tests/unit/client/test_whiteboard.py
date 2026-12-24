"""Unit tests for reading Whiteboard board files.

A board is a file that any app or user with write access can fill, so the
parser is tested as a parser of untrusted input. The rest pins how the compact
view reads each feature of the format.
"""

import copy
import json
from collections.abc import Callable
from typing import NamedTuple

import pytest
from hypothesis import assume, event, example, given
from hypothesis import strategies as st
from nextcloud_client.models.whiteboard import (
    MAX_GROUPS,
    MAX_ID_LENGTH,
    MAX_LINK_LENGTH,
    MAX_TEXT_LENGTH,
    InvalidBoardError,
    WhiteboardElement,
    parse_board,
    summarize_board,
)

from tests.strategies import (
    fixed_draw_lists,
    fixed_draw_one_of,
    json_values,
)

pytestmark = pytest.mark.unit


#: How many arbitrary JSON values one list of elements draws.
_POOL_SIZE = 24


class _Slot(NamedTuple):
    """Where an element holds an arbitrary JSON value: its index in the pool."""

    index: int


#: An arbitrary JSON value, filled in from the pool by ``element_lists``.
_any = st.integers(0, _POOL_SIZE - 1).map(_Slot)


@st.composite
def _element_shapes(draw) -> dict:
    """Objects with the keys the summary reads, each holding an arbitrary value
    (a slot) or a plausible one, so that generation reaches past the first type
    check.

    Every branch and every optional value is drawn whether it is used or not,
    as ``fixed_draw_one_of``, ``fixed_draw_lists`` and
    ``dictionaries_with_optional_keys`` do. They are not called here because
    each gives all its calls one span label whatever the arguments (as does
    ``st.fixed_dictionaries``), and Hypothesis mutates an example by copying a
    span over another with the same label. Copying the two-way ``id`` branch
    over the three-way ``customData`` one then asks for more choices than the
    example has, and it is discarded as ``gave_up``. Built from single draws,
    every span with a given label has the same size.
    """

    def slot() -> _Slot:
        return draw(_any)

    def one_of(*branches: Callable[[], object]) -> object:
        index = draw(st.integers(0, len(branches) - 1))
        return [branch() for branch in branches][index]

    def or_any(plausible: Callable[[], object]) -> object:
        return one_of(plausible, slot)

    def up_to_two(item: Callable[[], object]) -> list:
        length = draw(st.integers(0, 2))
        return [item(), item()][:length]

    def sampled(*values: str) -> Callable[[], str]:
        return lambda: draw(st.sampled_from(values))

    def text() -> str:
        return draw(st.text())

    def comment() -> dict:
        return {"text": slot(), "author": slot()}

    def table() -> dict:
        return {"isTable": draw(st.booleans()), "tableHtml": or_any(text)}

    def comments() -> list:
        return up_to_two(lambda: or_any(comment))

    def comment_data() -> dict:
        return {
            "type": "comment",
            "commentThread": one_of(slot, lambda: {"comments": or_any(comments)}),
        }

    out = {
        "id": or_any(sampled("a", "b", "\ud800")),
        "type": or_any(sampled("text", "rectangle", "frame")),
    }
    optional: dict[str, Callable[[], object]] = {
        key: slot
        for key in ("x", "y", "width", "height", "link", "frameId", "isDeleted")
    } | {
        "text": lambda: or_any(text),
        "name": slot,
        "originalText": slot,
        "containerId": lambda: or_any(sampled("a", "b")),
        "groupIds": lambda: or_any(lambda: up_to_two(slot)),
        "startBinding": lambda: or_any(lambda: {"elementId": slot()}),
        "endBinding": slot,
        "customData": lambda: one_of(slot, table, comment_data),
    }
    # Headroom: every key above is drawn on every element, used or not, so each
    # one adds to the size of every example. With these keys the largest of
    # 1,000 fresh lists of up to 5 elements was 6.2 KiB of Hypothesis's 8 KiB.
    # After adding a key, measure again (or watch gave_up in observability).
    for key, value in optional.items():
        drawn = value()
        if draw(st.booleans()):
            out[key] = drawn
    return out


def _fill(shape, pool: list):
    """``shape`` with each slot replaced by a copy of its pool value."""
    if isinstance(shape, _Slot):
        return copy.deepcopy(pool[shape.index])
    if isinstance(shape, dict):
        return {key: _fill(value, pool) for key, value in shape.items()}
    if isinstance(shape, list):
        return [_fill(value, pool) for value in shape]
    return shape


@st.composite
def element_lists(
    draw, elements: st.SearchStrategy | None = None, *, max_size: int
) -> list:
    """Lists of up to ``max_size`` elements, made with a fixed number of draws.

    With ``st.lists`` and ``st.fixed_dictionaries`` the number of draws
    varied, and ~12% of examples were discarded as ``gave_up``. But a
    ``json_values`` draw takes ~190 of the 8 KiB a Hypothesis example may
    use, and an element has ~20 places that can hold one: drawing a value for
    each, used or not, would not fit two elements.

    So the elements hold a slot (a pool index) wherever they hold an arbitrary
    value, and ``_POOL_SIZE`` values are drawn once for all slots to share. A
    list then holds at most that many distinct arbitrary values, close to the
    ~40 the 8 KiB already allowed.

    ``elements`` defaults to ``_element_shapes()``. A custom strategy may emit
    ``_Slot`` values anywhere, top level included (as ``_any`` does when mixed
    in with ``fixed_draw_one_of``): they are filled from the pool like the
    slots inside an element. Each item is recorded as an ``event`` ("element"
    or "bare value"), so ``--hypothesis-show-statistics`` shows the split.
    """
    if elements is None:
        elements = _element_shapes()
    shapes = draw(fixed_draw_lists(elements, max_size=max_size))
    for shape in shapes:
        event(
            "element_lists item",
            "bare value" if isinstance(shape, _Slot) else "element",
        )
    pool = [draw(json_values) for _ in range(_POOL_SIZE)]
    return _fill(shapes, pool)


def _element(element_id: str, element_type: str, **fields) -> dict:
    return {"id": element_id, "type": element_type, "isDeleted": False, **fields}


def _summary(*elements: dict) -> dict[str, dict]:
    """Serialized summary of a board of ``elements``, by element id."""
    content = json.dumps({"elements": elements, "files": {}}).encode()
    return {e.id: e.model_dump() for e in summarize_board(parse_board(content))}


# ── Parsing ─────────────────────────────────────────────────────────────


#: Raw bytes are nearly always refused. JSON documents, some carrying an
#: element list (bare or under ``data``), reach the accepting branch too.
board_contents = (
    st.binary()
    | json_values.map(lambda v: json.dumps(v).encode())
    | st.fixed_dictionaries(
        {"elements": st.lists(json_values, max_size=3)},
        optional={"files": json_values, "appState": json_values},
    )
    .flatmap(lambda scene: st.sampled_from([scene, {"data": scene}]))
    .map(lambda doc: json.dumps(doc).encode())
)


@given(content=board_contents)
@example(content=b"[" * 100_000)
@example(content=b'{"elements": [' + b"1" * 5000 + b"]}")
@example(content=b'{"elements": "\xff"}')
def test_parse_board_raises_only_invalid_board(content: bytes):
    """Any bytes either parse to a scene or are refused."""
    try:
        scene = parse_board(content)
    except InvalidBoardError:
        return  # refusing is a valid outcome; the property is "nothing else"
    assert isinstance(scene["elements"], list)


#: Objects wrapping another object in ``data``, the older file layout. Arbitrary
#: JSON almost never has a ``data`` object, so the unwrapping went unchecked.
_data_wrapped = st.fixed_dictionaries(
    {"data": st.dictionaries(st.text(), json_values)},
    optional={"type": json_values, "version": json_values},
)


@given(value=json_values | _data_wrapped)
def test_json_without_an_element_list_is_not_a_board(value):
    """An unrelated JSON file must not read as an empty board."""
    for candidate in (value, value.get("data") if isinstance(value, dict) else None):
        assume(not isinstance(candidate, dict) or "elements" not in candidate)
    wrapped = isinstance(value, dict) and isinstance(value.get("data"), dict)
    event("data object unwrapped" if wrapped else "no data object")
    content = json.dumps(value).encode()
    with pytest.raises(InvalidBoardError):
        parse_board(content)


@pytest.mark.parametrize("content", [b"", b" \r\n\t"])
def test_new_board_is_an_empty_file(content: bytes):
    """Whiteboard creates a board as an empty file."""
    assert summarize_board(parse_board(content)) == []


def test_scene_may_be_wrapped_in_data():
    """Older files wrap the scene; the wrapper is removed."""
    scene = {"elements": [_element("a", "rectangle")], "unknown": {"kept": 1}}
    assert parse_board(json.dumps({"data": scene}).encode()) == scene


def test_unknown_keys_are_kept():
    """Keys of a newer app version come through unchanged."""
    scene = {"type": "excalidraw", "version": 2, "elements": [], "later": [1]}
    assert parse_board(json.dumps(scene).encode()) == scene


# ── Summary ─────────────────────────────────────────────────────────────


@given(elements=element_lists(fixed_draw_one_of(_element_shapes(), _any), max_size=5))
def test_summary_never_raises_and_always_serializes(elements: list):
    """A malformed field never fails the board or the response."""
    for element in summarize_board({"elements": elements}):
        assert element.id
        assert element.type
        element.model_dump_json().encode()


@given(elements=element_lists(max_size=5))
def test_absent_fields_are_not_serialized(elements: list):
    """No nulls in the output, and it still validates."""
    for element in summarize_board({"elements": elements}):
        dumped = element.model_dump()
        assert None not in dumped.values()
        assert WhiteboardElement.model_validate(dumped) == element


def test_styling_and_images_are_left_out():
    """Only id, type and rounded geometry are left of a bare image."""
    board = _summary(
        _element(
            "a",
            "image",
            x=1.4,
            y=-2.6,
            width=10,
            height=20.5001,
            seed=1,
            version=4,
            strokeColor="#1e1e1e",
            fileId="f",
        )
    )
    assert board == {
        "a": {
            "id": "a",
            "type": "image",
            "x": 1,
            "y": -3,
            "width": 10,
            "height": 21,
        }
    }


def test_deleted_elements_are_dropped():
    """The app keeps deleted elements in the file as tombstones."""
    assert _summary(_element("a", "rectangle") | {"isDeleted": True}) == {}


def test_label_becomes_the_text_of_its_container():
    """The label is folded in, without its wrapping line breaks."""
    board = _summary(
        _element("box", "rectangle"),
        _element(
            "label",
            "text",
            text="Two\nlines",
            originalText="Two lines",
            containerId="box",
        ),
    )
    assert board == {"box": {"id": "box", "type": "rectangle", "text": "Two lines"}}


def test_label_of_a_deleted_container_stands_alone():
    """A text whose container is gone is still shown."""
    board = _summary(
        _element("box", "rectangle") | {"isDeleted": True},
        _element("label", "text", text="Left", containerId="box"),
    )
    assert board == {"label": {"id": "label", "type": "text", "text": "Left"}}


def test_texts_that_contain_each_other_do_not_disappear():
    """A text is never a container, so a cycle hides nothing."""
    board = _summary(
        _element("a", "text", text="A", containerId="b"),
        _element("b", "text", text="B", containerId="a"),
    )
    assert {e["text"] for e in board.values()} == {"A", "B"}


def test_arrow_names_what_it_connects():
    """An attached end has the id; a free end has none."""
    board = _summary(
        _element("box", "rectangle"),
        _element(
            "arrow",
            "arrow",
            startBinding={"elementId": "box", "focus": 0, "gap": 4},
            endBinding=None,
        ),
        _element("label", "text", text="yes", containerId="arrow"),
    )
    assert board["arrow"] == {
        "id": "arrow",
        "type": "arrow",
        "text": "yes",
        "start": "box",
    }


def test_frame_group_and_link():
    """A frame's name is its text; members name their frame and groups."""
    board = _summary(
        _element("frame", "frame", name="Sprint 1"),
        _element(
            "box",
            "diamond",
            frameId="frame",
            groupIds=["inner", "outer"],
            link="https://example.com",
        ),
    )
    assert board["frame"]["text"] == "Sprint 1"
    assert board["box"] == {
        "id": "box",
        "type": "diamond",
        "frame": "frame",
        "groups": ["inner", "outer"],
        "link": "https://example.com",
    }


def test_table_reads_as_its_cells():
    """A table is an image with its HTML in customData."""
    html = (
        "<table><thead><tr><th>Name</th><th>Due</th></tr></thead>"
        "<tbody><tr><td><p>Ship</p><p>it</p></td><td>1 &amp; 2</td></tr></tbody></table>"
    )
    board = _summary(
        _element("t", "image", customData={"isTable": True, "tableHtml": html})
    )
    assert board["t"] == {
        "id": "t",
        "type": "table",
        "text": "Name | Due\nShip it | 1 & 2",
    }


def test_comment_reads_as_its_thread():
    """A comment is an invisible ellipse with its thread in customData."""
    thread = {
        "id": "1",
        "comments": [
            {"author": "Alice", "text": "Why?"},
            {"author": "Bob", "text": "Because."},
        ],
    }
    board = _summary(
        _element(
            "c", "ellipse", customData={"type": "comment", "commentThread": thread}
        )
    )
    assert board["c"] == {
        "id": "c",
        "type": "comment",
        "text": "Alice: Why?\nBob: Because.",
    }


# ── Bounds ──────────────────────────────────────────────────────────────


@given(excess=st.integers(min_value=-2, max_value=2))
def test_long_text_is_cut_off_and_says_so(excess: int):
    """Text over the limit is cut, and only then marked."""
    text = "x" * (MAX_TEXT_LENGTH + excess)
    element = _summary(_element("a", "text", text=text))["a"]
    assert element["text"] == text[:MAX_TEXT_LENGTH]
    assert element.get("text_truncated", False) is (excess > 0)


def test_labels_and_text_share_the_limit():
    """The cut applies to the joined text, not to each label."""
    half = "x" * (MAX_TEXT_LENGTH // 2)
    board = _summary(
        _element("box", "rectangle"),
        *(_element(f"l{i}", "text", text=half, containerId="box") for i in range(3)),
    )
    assert len(board["box"]["text"]) == MAX_TEXT_LENGTH
    assert board["box"]["text_truncated"] is True


def test_overlong_link_and_references_are_dropped():
    """Cutting a link or an id would point somewhere else."""
    long_id = "x" * (MAX_ID_LENGTH + 1)
    board = _summary(
        _element(
            "a",
            "arrow",
            link="x" * (MAX_LINK_LENGTH + 1),
            frameId=long_id,
            startBinding={"elementId": long_id},
            groupIds=[long_id, *(f"g{i}" for i in range(MAX_GROUPS + 5))],
        ),
        _element(long_id, "rectangle"),
    )
    assert board.keys() == {"a"}
    assert board["a"].keys() == {"id", "type", "groups"}
    assert len(board["a"]["groups"]) < MAX_GROUPS + 1


@given(elements=element_lists(max_size=3), size=st.integers(0, 200_000))
def test_one_element_is_bounded(elements: list, size: int):
    """However large its strings, one element stays well below a page."""
    for element in elements:
        for key in ("text", "originalText", "name", "link", "frameId"):
            element[key] = "x" * size
    for element in summarize_board({"elements": elements}):
        assert len(element.model_dump_json()) < 40_000
