"""Tests for the byte-faithful version diff behind nc_webdav_diff_versions (GH #1985)."""

import random
import re
import time
from unittest.mock import patch

import pytest
from hypothesis import example, given
from hypothesis import strategies as st

from nextcloud_mcp_server.utils import version_diff
from nextcloud_mcp_server.utils.version_diff import compare_revisions, split_lines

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
