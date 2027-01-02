"""Tests for the byte-faithful version diff behind nc_webdav_diff_versions (GH #1985)."""

import io
import json
import random
import re
import time
from dataclasses import asdict
from unittest.mock import patch

import pytest
from hypothesis import example, given
from hypothesis import strategies as st

from nextcloud_mcp_server.models.webdav import DiffRange
from nextcloud_mcp_server.server.webdav import _range_page
from nextcloud_mcp_server.utils import version_diff
from nextcloud_mcp_server.utils.text_edit import line_window
from nextcloud_mcp_server.utils.version_diff import (
    DIFF_MAX_OUTPUT_BYTES,
    DIFF_RANGES_MAX_LIMIT,
    ChangedRange,
    compare_revisions,
    split_lines,
)

pytestmark = pytest.mark.unit

_HUNK = re.compile(r"@@ -(\d+)(?:,(\d+))? \+\d+(?:,\d+)? @@\n")
_NO_NEWLINE = "\\ No newline at end of file\n"


def apply_unified(source: str, diff: str) -> str:
    """Apply a diff from compare_revisions to ``source``, checking every line."""
    if not diff:
        return source
    src = split_lines(source)
    ops: list[tuple[str, str | int]] = []
    for line in split_lines(diff)[2:]:
        hunk = _HUNK.fullmatch(line)
        if hunk:
            start, count = int(hunk[1]), 1 if hunk[2] is None else int(hunk[2])
            ops.append(("@", start if count == 0 else start - 1))
        elif line == _NO_NEWLINE:
            kind, payload = ops[-1]
            assert isinstance(payload, str)
            ops[-1] = (kind, payload[:-1])
        else:
            ops.append((line[0], line[1:]))
    out: list[str] = []
    pos = 0
    for kind, payload in ops:
        if kind == "@":
            assert isinstance(payload, int)
            out.extend(src[pos:payload])
            pos = payload
        elif kind in (" ", "-"):
            assert src[pos] == payload
            pos += 1
            if kind == " ":
                out.append(str(payload))
        else:
            assert kind == "+"
            out.append(str(payload))
    out.extend(src[pos:])
    return "".join(out)


def _diff(old: bytes, new: bytes, **kwargs):
    return compare_revisions(old, new, from_label="f@1", to_label="f@2", **kwargs)


BOM = chr(0xFEFF)
_texts = st.text(alphabet="ab \t\r\né" + BOM, max_size=80)


@st.composite
def text_pairs(draw) -> tuple[str, str]:
    """A text and a second one that is often a small edit of it."""
    a = draw(_texts)
    lines = split_lines(a)
    b = draw(
        st.one_of(
            st.just(a),
            _texts,
            st.lists(st.sampled_from(lines or ["x\n"]), max_size=12).map("".join),
            st.builds(
                lambda i, s: a[:i] + s + a[i:],
                st.integers(0, len(a)),
                st.sampled_from([" ", "\r", "\n", "\r\n", "z\n", BOM]),
            ),
        )
    )
    return a, b


@given(text_pairs(), st.integers(0, 4))
@example(("a\r\nb\r\n", "a\nb\n"), 3)
@example(("a", "a\n"), 0)
@example((BOM + "a\n", "a\n"), 1)
def test_equal_iff_bytes_equal_and_diff_applies(pair, context):
    a, b = pair
    outcome = _diff(a.encode(), b.encode(), context=context, max_output_bytes=10**7)
    assert outcome.equal is (a.encode() == b.encode())
    assert not outcome.truncated
    assert outcome.diff is not None
    assert (outcome.diff == "") is outcome.equal
    assert apply_unified(a, outcome.diff) == b


@given(text_pairs())
def test_coarse_fallback_still_applies(pair):
    a, b = pair
    with patch.object(version_diff, "DIFF_MAX_ALIGNED_LINES", 1):
        outcome = _diff(a.encode(), b.encode(), max_output_bytes=10**7)
    assert outcome.diff is not None
    assert apply_unified(a, outcome.diff) == b


@given(text_pairs(), st.integers(1, 200))
def test_output_never_exceeds_the_byte_cap(pair, cap):
    a, b = pair
    outcome = _diff(a.encode(), b.encode(), max_output_bytes=cap)
    assert outcome.diff is not None
    assert len(outcome.diff.encode("utf-8")) <= cap
    # Equality is decided on the full input, never on what fits.
    assert outcome.equal is (a == b)


def test_identical():
    outcome = _diff(b"a\nb\n", b"a\nb\n")
    assert outcome.equal
    assert outcome.diff == ""
    assert outcome.change_kinds == ()


def test_reversed_direction_swaps_the_signs():
    forward = _diff(b"a\nold\n", b"a\nnew\n")
    backward = _diff(b"a\nnew\n", b"a\nold\n")
    assert "-old\n+new\n" in (forward.diff or "")
    assert "-new\n+old\n" in (backward.diff or "")


def test_whitespace_only_change():
    outcome = _diff(b"a b\n", b"a  b\n")
    assert not outcome.equal
    assert outcome.change_kinds == ("whitespace_only",)
    assert "-a b\n+a  b\n" in (outcome.diff or "")


def test_trailing_whitespace_is_a_changed_line():
    outcome = _diff(b"x\na\n", b"x\na \n")
    assert not outcome.equal
    assert "-a\n+a \n" in (outcome.diff or "")
    assert "whitespace_only" in outcome.change_kinds


def test_final_newline_is_marked():
    outcome = _diff(b"a\nb", b"a\nb\n")
    assert outcome.change_kinds == ("final_newline", "whitespace_only")
    assert f"-b\n{_NO_NEWLINE}+b\n" in (outcome.diff or "")
    assert any("final newline was added" in n for n in outcome.notes)


def test_crlf_versus_lf_keeps_the_carriage_return():
    outcome = _diff(b"a\r\nb\r\n", b"a\nb\n")
    assert not outcome.equal
    assert "line_endings" in outcome.change_kinds
    assert "-a\r\n-b\r\n+a\n+b\n" in (outcome.diff or "")
    assert any("CRLF" in n and "LF" in n for n in outcome.notes)


def test_empty_side_is_whitespace_only_but_not_a_final_newline_change():
    # Pinned choice: an empty file has no last line to gain or lose a newline.
    outcome = _diff(b"", b" \n")
    assert not outcome.equal
    assert "final_newline" not in outcome.change_kinds
    assert "whitespace_only" in outcome.change_kinds


def test_first_line_break_is_not_a_line_ending_change():
    outcome = _diff(b"a", b"a\nb")
    assert "line_endings" not in outcome.change_kinds


def test_bom_change_is_reported():
    outcome = _diff(b"\xef\xbb\xbfa\n", b"a\n")
    assert outcome.change_kinds == ("bom",)
    assert f"-{BOM}a\n+a\n" in (outcome.diff or "")
    assert any("byte order mark was removed" in n for n in outcome.notes)


@pytest.mark.parametrize(
    ("old", "new", "reason"),
    [
        (b"a\x00b", b"a\x00c", "binary"),
        (b"text\n", b"\x89PNG\x00", "binary"),
        (b"caf\xe9\n", b"cafe\n", "not_utf8"),
    ],
)
def test_undiffable_content_is_compared_without_a_diff(old, new, reason):
    outcome = _diff(old, new)
    assert not outcome.equal
    assert outcome.diff is None
    assert outcome.undiffable == reason


def test_equal_binary_content_is_equal():
    outcome = _diff(b"\x00\xff", b"\x00\xff")
    assert outcome.equal
    assert outcome.undiffable is None


def test_long_single_line_is_cut_at_the_byte_cap():
    outcome = _diff(b"\xc3\xa9" * 100_000, b"x", max_output_bytes=1001)
    assert outcome.truncated
    assert not outcome.equal
    assert len((outcome.diff or "").encode("utf-8")) <= 1001
    assert any("cut off" in n for n in outcome.notes)


def test_large_changed_region_falls_back_to_one_block():
    old = "".join(f"a{i}\n" for i in range(3000)).encode()
    new = "".join(f"b{i}\n" for i in range(3000)).encode()
    outcome = _diff(old, new, max_output_bytes=10**7)
    assert outcome.coarse
    assert apply_unified(old.decode(), outcome.diff or "") == new.decode()


@pytest.mark.parametrize("shuffled", [True, False])
def test_worst_case_alignment_at_the_line_cap_stays_fast(shuffled):
    """Distinct lines at the cap, shuffled or all replaced, are still aligned.

    This is the adversarial input for ``SequenceMatcher``. The bound is loose
    so the test does not flake on a loaded runner; locally it takes well
    under a second.
    """
    n = version_diff.DIFF_MAX_ALIGNED_LINES
    old_lines = [f"line {i}\n" for i in range(n)]
    if shuffled:
        new_lines = list(old_lines)
        random.Random(0).shuffle(new_lines)
    else:
        new_lines = [f"other {i}\n" for i in range(n)]
    old, new = "".join(old_lines).encode(), "".join(new_lines).encode()
    start = time.perf_counter()
    outcome = _diff(old, new, max_output_bytes=10**7)
    elapsed = time.perf_counter() - start
    assert not outcome.coarse
    assert apply_unified(old.decode(), outcome.diff or "") == new.decode()
    assert elapsed < 10, elapsed


def test_output_is_deterministic():
    old, new = b"a\nb\nc\nd\n", b"a\nB\nc\nD\n"
    assert _diff(old, new) == _diff(old, new)


def test_header_label_cannot_break_the_header():
    outcome = compare_revisions(b"a", b"b", from_label="x\ny@1", to_label="x\ny@2")
    assert (outcome.diff or "").startswith("--- x\\ny@1\n+++ x\\ny@2\n")


# --- detail="ranges" (Deck card #2982) --------------------------------------


def _ranges(old: bytes, new: bytes) -> list[tuple[str, int, int, int, int]]:
    outcome = _diff(old, new, detail="ranges")
    assert outcome.diff is None
    assert outcome.ranges is not None
    return [
        (r.operation, r.from_start, r.from_count, r.to_start, r.to_count)
        for r in outcome.ranges
    ]


def rebuild(a: str, ranges: tuple[ChangedRange, ...], b: str) -> str:
    """Replace each range's from lines by its to lines, working from the end."""
    out = split_lines(a)
    to_lines = split_lines(b)
    for r in reversed(ranges):
        start = r.from_start - 1
        out[start : start + r.from_count] = to_lines[
            r.to_start - 1 : r.to_start - 1 + r.to_count
        ]
    return "".join(out)


def test_ranges_exemplar_replace_and_insert_at_end():
    old = b"alpha\nbravo\ncharlie\ndelta\necho\n"
    new = b"alpha\nbravo!\ndelta\necho\nfoxtrot"
    # The insert at the end of the file starts at the old line count + 1.
    assert _ranges(old, new) == [("replace", 2, 2, 2, 1), ("insert", 6, 0, 5, 1)]


def test_ranges_delete_has_a_zero_to_count():
    old = b"alpha\nbravo\ncharlie\ndelta\n"
    new = b"alpha\nbravo\ndelta\n"
    # The to start is the line before which the deleted lines were.
    assert _ranges(old, new) == [("delete", 3, 1, 3, 0)]


def test_ranges_insert_at_the_start_and_in_the_middle():
    assert _ranges(b"b\nc\n", b"a\nb\nc\n") == [("insert", 1, 0, 1, 1)]
    assert _ranges(b"a\nc\n", b"a\nb\nc\n") == [("insert", 2, 0, 2, 1)]


def test_ranges_replace_of_one_line():
    assert _ranges(b"a\nb\nc\n", b"a\nB\nc\n") == [("replace", 2, 1, 2, 1)]


def test_ranges_delete_at_the_end_of_the_file():
    assert _ranges(b"a\nb\n", b"a\n") == [("delete", 2, 1, 2, 0)]


def test_ranges_for_equal_content_are_empty():
    outcome = _diff(b"same\n", b"same\n", detail="ranges")
    assert outcome.equal is True
    assert outcome.ranges == ()
    assert outcome.diff is None


def test_ranges_are_not_set_in_unified_mode():
    assert _diff(b"a\n", b"b\n").ranges is None
    assert _diff(b"a\n", b"a\n").ranges is None


def test_ranges_keep_change_kinds_and_notes():
    outcome = _diff(b"a\r\nb\r\n", b"a\nb\n", detail="ranges")
    assert outcome.change_kinds == _diff(b"a\r\nb\r\n", b"a\nb\n").change_kinds
    assert outcome.truncated is False
    assert [(r.operation, r.from_start, r.from_count) for r in outcome.ranges] == [
        ("replace", 1, 2)
    ]


def test_ranges_coarse_fallback_is_one_range():
    old = "".join(f"a{i}\n" for i in range(3000)).encode()
    new = "".join(f"b{i}\n" for i in range(3000)).encode()
    outcome = _diff(old, new, detail="ranges")
    assert outcome.coarse is True
    assert _ranges(old, new) == [("replace", 1, 3000, 1, 3000)]
    assert any("without line alignment" in n for n in outcome.notes)


@pytest.mark.parametrize(
    ("old", "new", "reason"),
    [
        (b"\x00\x01", b"text\n", "binary"),
        (b"caf\xe9\n", b"text\n", "not_utf8"),
    ],
)
def test_ranges_for_undiffable_content_are_none(old, new, reason):
    outcome = _diff(old, new, detail="ranges")
    assert outcome.equal is False
    assert outcome.undiffable == reason
    assert outcome.ranges is None
    assert outcome.diff is None


def test_ranges_do_not_render_the_diff():
    with patch.object(version_diff, "render_unified") as render:
        _diff(b"a\n", b"b\n", detail="ranges")
    render.assert_not_called()


@given(text_pairs(), st.integers(1, 5))
@example(("a\r\nb\r\n", "a\nb\n"), 1)
@example((BOM + "a\n", "a\n"), 1)
@example(("a", "a\n"), 2)
def test_ranges_rebuild_the_to_version_and_page_cleanly(pair, limit):
    a, b = pair
    outcome = _diff(a.encode(), b.encode(), detail="ranges")
    assert outcome.ranges is not None
    assert outcome.equal == (a == b)
    assert outcome.equal == (outcome.ranges == ())
    assert rebuild(a, outcome.ranges, b) == b
    full = [DiffRange(**asdict(r)) for r in outcome.ranges]
    joined: list[DiffRange] = []
    offset = 0
    while True:
        page = _range_page(outcome.ranges, "ranges", offset, limit)
        assert page["range_total"] == len(full)
        assert page["offset"] == offset
        joined += page["ranges"]
        offset += len(page["ranges"])
        assert page["has_more"] == (offset < len(full))
        if not page["has_more"]:
            break
    assert joined == full


def _window(data: bytes, start: int, count: int) -> str:
    return line_window(io.BytesIO(data), start, start + count - 1).content


@given(text_pairs())
@example((BOM + "a\r\nb\n", "a\r\nc"))
@example(("x\ny\n", BOM + "x\nz\n"))
def test_ranges_read_back_through_line_window(pair):
    a, b = pair
    old, new = a.encode(), b.encode()
    outcome = _diff(old, new, detail="ranges")
    a_lines, b_lines = split_lines(a), split_lines(b)
    for r in outcome.ranges or ():
        if r.from_count:
            want = "".join(a_lines[r.from_start - 1 : r.from_start - 1 + r.from_count])
            assert _window(old, r.from_start, r.from_count) == want
        if r.to_count:
            want = "".join(b_lines[r.to_start - 1 : r.to_start - 1 + r.to_count])
            assert _window(new, r.to_start, r.to_count) == want


def test_bom_stays_in_line_one_for_line_window():
    old = (BOM + "first\nsecond\n").encode()
    new = b"first\nsecond\n"
    outcome = _diff(old, new, detail="ranges")
    assert [asdict(r) for r in outcome.ranges] == [
        {
            "operation": "replace",
            "from_start": 1,
            "from_count": 1,
            "to_start": 1,
            "to_count": 1,
        }
    ]
    assert _window(old, 1, 1) == BOM + "first\n"
    assert _window(new, 1, 1) == "first\n"


def test_a_full_page_of_seven_digit_ranges_fits_the_output_cap():
    page = [
        DiffRange(
            operation="replace",
            from_start=9_999_999,
            from_count=9_999_999,
            to_start=9_999_999,
            to_count=9_999_999,
        ).model_dump(mode="json")
        for _ in range(DIFF_RANGES_MAX_LIMIT)
    ]
    assert len(json.dumps(page).encode("utf-8")) < DIFF_MAX_OUTPUT_BYTES
