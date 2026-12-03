"""Unit tests for the exact, line-ending-preserving version diff (GH #1985)."""

import time

import pytest
from hypothesis import assume, example, given
from hypothesis import strategies as st

from nextcloud_mcp_server.utils import text_diff
from nextcloud_mcp_server.utils.text_diff import (
    NO_NEWLINE_MARKER,
    diff_texts,
    split_lines,
)

pytestmark = pytest.mark.unit

# Lines built from a small alphabet so that drawn texts share lines often
# enough to produce real hunks, with every kind of ending and whitespace.
_lines = st.lists(
    st.tuples(
        st.sampled_from(["a", "b", "c", " a", "a ", "\t", ""]),
        st.sampled_from(["\n", "\r\n", "\r", ""]),
    ).map("".join),
    max_size=12,
).map("".join)


def _diff(before: str, after: str, **kw):
    return diff_texts(before, after, from_label="old", to_label="new", **kw)


def _body_lines(diff: str) -> list[str]:
    """Hunk body lines (no headers, no '@@', no no-newline markers)."""
    return [
        line
        for line in diff.split("\n")[2:]
        if not line.startswith("@@") and line != NO_NEWLINE_MARKER
    ]


@given(text=st.text(st.characters(codec="utf-8")))
@example(text="a\r\nb\rc\n")
@example(text="a\x0cb c")
def test_split_lines_round_trips_and_breaks_only_on_cr_lf(text):
    lines = split_lines(text)
    assert "".join(lines) == text
    for line in lines[:-1]:
        assert line.endswith(("\n", "\r"))
    # Form feed and the Unicode separators are not line breaks here.
    assert len(lines) == text.count("\n") + text.count("\r") - text.count("\r\n") + (
        0 if not text or text.endswith(("\n", "\r")) else 1
    )


@given(before=_lines, after=_lines)
def test_different_texts_always_show_a_change(before, after):
    assume(before != after)
    result = _diff(before, after)
    assert not result.diff_skipped
    assert result.diff is not None
    assert "@@" in result.diff
    assert (result.lines_added or 0) + (result.lines_removed or 0) > 0


@given(before=_lines, after=_lines)
def test_full_context_diff_accounts_for_every_line(before, after):
    assume(before != after)
    result = _diff(before, after, context=10_000)
    body = _body_lines(result.diff or "")
    old = [line for line in body if line[:1] in (" ", "-")]
    new = [line for line in body if line[:1] in (" ", "+")]
    assert len(old) == len(split_lines(before))
    assert len(new) == len(split_lines(after))
    assert result.lines_removed == sum(1 for line in body if line[:1] == "-")
    assert result.lines_added == sum(1 for line in body if line[:1] == "+")


@given(before=_lines, after=_lines)
def test_whitespace_only_matches_definition(before, after):
    assume(before != after)
    expected = "".join(before.split()) == "".join(after.split())
    assert _diff(before, after).whitespace_only is expected


def test_issue_example():
    before = 'depends_on:\n  - "[Requirement](../Other/Requirement.md)"\n'
    after = 'depends_on:\n  - "[Requirement](../Requirements/Requirement.md)"\n'
    result = _diff(before, after)
    assert result.diff == (
        "--- old\n+++ new\n@@ -1,2 +1,2 @@\n depends_on:\n"
        '-  - "[Requirement](../Other/Requirement.md)"\n'
        '+  - "[Requirement](../Requirements/Requirement.md)"'
    )
    assert (result.lines_added, result.lines_removed) == (1, 1)
    assert result.whitespace_only is False


def test_crlf_change_spells_out_the_endings():
    result = _diff("x\ny\n", "x\r\ny\n")
    assert '-x  [trailing "\\n"]' in result.diff
    assert '+x  [trailing "\\r\\n"]' in result.diff
    assert result.whitespace_only is True
    assert result.from_side.line_endings == "lf"
    assert result.to_side.line_endings == "mixed"


def test_trailing_whitespace_change_is_visible():
    result = _diff("x \n", "x\n")
    assert '-x   [trailing " \\n"]' in result.diff
    assert '+x  [trailing "\\n"]' in result.diff


def test_dropped_final_newline_uses_gnu_marker():
    result = _diff("x\ny\n", "x\ny")
    assert result.diff.endswith(f'+y  [trailing ""]\n{NO_NEWLINE_MARKER}')
    assert result.from_side.final_newline is True
    assert result.to_side.final_newline is False


def test_bom_is_reported():
    result = _diff("﻿x\n", "x\n")
    assert result.from_side.bom is True
    assert result.to_side.bom is False
    assert result.lines_removed == 1


def test_empty_side_has_no_endings():
    result = _diff("", "x\n")
    assert result.from_side.line_endings == "none"
    assert result.from_side.line_count == 0
    assert "@@ -0,0 +1 @@" in result.diff


def test_long_line_is_cut():
    result = _diff("a\n", "b" * 10_000 + "\n")
    assert "more characters, sha256 " in result.diff
    assert len(result.diff) < 3 * text_diff.MAX_LINE_CHARS


def test_long_lines_differing_after_the_cut_render_differently():
    prefix = "x" * (text_diff.MAX_LINE_CHARS + 10)
    result = _diff(prefix + "old\n", prefix + "new\n")
    removed = next(
        line
        for line in result.diff.split("\n")
        if line[:1] == "-" and not line.startswith("---")
    )
    added = next(
        line
        for line in result.diff.split("\n")
        if line[:1] == "+" and not line.startswith("+++")
    )
    assert removed[1:] != added[1:]


def test_trailing_annotation_pairs_lines_by_position():
    # "b" moved within the replaced block: it is not a trailing-only change of
    # the line it is paired with, so it gets no annotation.
    result = _diff("a\nb \n", "b\nc\n", context=0)
    assert "[trailing" not in result.diff


def test_long_trailing_whitespace_annotation_is_capped():
    result = _diff("x\n", "x" + " " * 1_000_000 + "\n")
    added = next(line for line in result.diff.split("\n") if line.startswith("+x"))
    # The body is cut first, then the annotation shows 40 escaped characters.
    assert '[trailing "' + " " * text_diff.MAX_TRAILING_CHARS + '" + ' in added
    assert added.endswith(" more]")
    assert result.truncated is False
    # The body is cut at MAX_LINE_CHARS and the trailing run at 40 characters.
    assert len(result.diff) < 2 * text_diff.MAX_LINE_CHARS


def test_identical_paired_lines_get_no_trailing_annotation():
    """A replaced block can pair an unchanged line with itself (the junk
    heuristic leaves '}' unmatched), which is not a trailing-only change."""
    assert list(text_diff._render_run("-", ["}\n"], ["}\n"])) == ["-}"]
    # The body keeps its own trailing space before the annotation.
    rendered = list(text_diff._render_run("-", ["} \n"], ["}\n"]))
    assert rendered == ['-}   [trailing " \\n"]']


def test_output_is_cut_at_a_line_boundary_but_counts_stay_exact():
    before = "".join(f"line {i}\n" for i in range(1_000))
    after = "".join(f"LINE {i}\n" for i in range(1_000))
    result = _diff(before, after, max_bytes=2_000)
    assert result.truncated is True
    assert len(result.diff.encode()) <= 2_000
    assert (result.lines_added, result.lines_removed) == (1_000, 1_000)
    assert all(
        line.startswith(("---", "+++", "@@", " ", "-", "+"))
        for line in result.diff.split("\n")
    )


def test_large_changed_region_is_skipped_not_computed(monkeypatch):
    monkeypatch.setattr(text_diff, "MAX_DIFF_CELLS", 100)
    before = "".join(f"a{i}\n" for i in range(20))
    after = "".join(f"b{i}\n" for i in range(20))
    result = _diff(before, after)
    assert result.diff_skipped is True
    assert result.diff is None
    assert result.lines_added is None


def test_common_prefix_and_suffix_do_not_count_against_the_budget(monkeypatch):
    monkeypatch.setattr(text_diff, "MAX_DIFF_CELLS", 1)
    same = "".join(f"s{i}\n" for i in range(1_000))
    result = _diff(same + "old\n" + same, same + "new\n" + same)
    assert result.diff_skipped is False
    assert (result.lines_added, result.lines_removed) == (1, 1)


@pytest.mark.parametrize(
    ("n_before", "n_after"), [(1_400, 1_400), (10_000, 199), (199, 10_000)]
)
def test_repetitive_input_within_budget_stays_fast(n_before, n_after):
    """Highly repetitive lines ('}' on every other line) took 16-30 s without
    the junk heuristic, inside a worker thread that cannot be cancelled."""

    def text(n: int, tag: str) -> str:
        return "".join("}\n" if i % 2 else f"{tag}{i}\n" for i in range(n))

    start = time.perf_counter()
    result = _diff(text(n_before, "x"), text(n_after, "y"))
    assert time.perf_counter() - start < 5
    assert result.diff_skipped is False


@pytest.mark.parametrize("empty_side", ["before", "after"])
def test_one_sided_change_needs_no_matcher(empty_side):
    """An empty changed side makes the cell product 0, so the budget never
    applies. It is a pure insertion or deletion, rendered lazily under the cap."""
    big = "".join(f"{i}\n" for i in range(200_000))
    before, after = ("", big) if empty_side == "before" else (big, "")
    start = time.perf_counter()
    result = _diff(before, after)
    assert time.perf_counter() - start < 5
    assert result.diff_skipped is False
    assert result.truncated is True
    counts = (result.lines_added, result.lines_removed)
    assert counts == ((200_000, 0) if empty_side == "before" else (0, 200_000))


def test_lopsided_changed_region_is_skipped():
    """One line against more than MAX_DIFF_SIDE_LINES stays under the cell
    budget, but the matcher would still index the long side."""
    long_side = "".join(f"{i}\n" for i in range(text_diff.MAX_DIFF_SIDE_LINES + 1))
    result = _diff("only\n", long_side)
    assert result.diff_skipped is True
    assert result.diff is None


def test_small_edit_in_a_large_repetitive_file_stays_minimal():
    """The junk heuristic sees only the changed region, so blank lines around a
    one-line edit in a long file still anchor the hunk."""
    before = "".join(f"l{i}\n" if i % 4 else "\n" for i in range(5_000))
    after = before.replace("l2001\n", "L2001\n")
    result = _diff(before, after)
    assert (result.lines_added, result.lines_removed) == (1, 1)
    assert "@@ -1999,7 +1999,7 @@" in result.diff
