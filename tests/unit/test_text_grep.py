"""Unit tests for :func:`grep_lines`, the matcher behind ``nc_webdav_grep_file``."""

import io

import pytest
from hypothesis import example, given
from hypothesis import strategies as st

from nextcloud_mcp_server.utils.text_edit import (
    GrepQueryError,
    NotUtf8Error,
    grep_lines,
)

pytestmark = pytest.mark.unit

BOM = chr(0xFEFF)


def _grep(body: bytes, query: str, **kwargs):
    return grep_lines(io.BytesIO(body), query, **kwargs)


def _positions(result) -> list[tuple[int, int]]:
    return [(m.line, m.column) for m in result.matches]


def test_brackets_and_backslashes_are_literal():
    body = b"deck=[]\ndeck=[1]\ndeck=\\[\\]\ndeck\n"

    result = _grep(body, "deck=[]")

    assert _positions(result) == [(1, 1)]
    assert result.matches[0].text == "deck=[]"
    assert result.scan_complete
    assert not result.truncated


def test_backslash_query_matches_only_the_escaped_line():
    body = b"deck=[]\ndeck=\\[\\]\n"

    assert _positions(_grep(body, "deck=\\[\\]")) == [(2, 1)]


def test_case_and_whitespace_are_significant():
    body = b"Key: 1\nkey: 2\nkey:  3\nkey:\t4\n"

    assert _positions(_grep(body, "key: 2")) == [(2, 1)]
    assert _positions(_grep(body, "key:  ")) == [(3, 1)]
    assert _positions(_grep(body, "Key")) == [(1, 1)]
    assert _positions(_grep(body, "key:\t")) == [(4, 1)]


def test_overlapping_occurrences_on_one_line_each_have_a_column():
    result = _grep(b"xaaay\n", "aa")

    assert _positions(result) == [(1, 2), (1, 3)]


def test_crlf_and_bom_do_not_shift_columns_or_leak():
    body = b"\xef\xbb\xbfname=a\r\nname=b\r\n"

    result = _grep(body, "name=", context=1)

    assert _positions(result) == [(1, 1), (2, 1)]
    assert [m.text for m in result.matches] == ["name=a", "name=b"]
    assert result.matches[0].after[0].text == "name=b"
    assert result.matches[1].before[0].text == "name=a"


def test_no_match_on_a_complete_scan():
    result = _grep(b"a\nb\nc", "z")

    assert result.matches == []
    assert result.scan_complete
    assert not result.truncated
    assert result.stop_reason is None
    assert result.lines_scanned == 3


def test_match_limit_marks_the_result_truncated_and_incomplete():
    result = _grep(b"x\n" * 10, "x", max_matches=3)

    assert len(result.matches) == 3
    assert result.truncated
    assert not result.scan_complete
    assert result.stop_reason == "match_limit"


def test_exactly_max_matches_is_not_truncated():
    result = _grep(b"x\n" * 3, "x", max_matches=3)

    assert len(result.matches) == 3
    assert result.scan_complete
    assert not result.truncated


def test_time_limit_is_an_incomplete_scan_even_without_matches():
    ticks = iter(range(100))

    result = _grep(b"a\n" * 50, "z", time_limit=2.5, clock=lambda: next(ticks))

    assert result.matches == []
    assert not result.scan_complete
    assert not result.truncated
    assert result.stop_reason == "time_limit"
    assert result.lines_scanned < 50


def test_response_limit_stops_with_truncated():
    body = (b"y" * 150 + b"x\n") * 50

    result = _grep(body, "x", context=0, max_bytes=1000)

    assert 1 <= len(result.matches) < 50
    assert result.truncated
    assert result.stop_reason == "response_limit"


def test_a_long_line_is_returned_as_a_bounded_excerpt():
    line = b'{"a":' + b"1," * 500_000 + b'"needle":2}'
    body = line + b"\n" + line + b"\n"

    result = _grep(body, '"needle"', context=1, excerpt_radius=50)

    match = result.matches[0]
    assert len(match.text) <= len('"needle"') + 100
    assert match.clipped
    assert match.text[match.column - match.text_column :].startswith('"needle"')
    assert len(match.after[0].text) == 100
    assert match.after[0].clipped


def test_context_lines_before_and_after():
    body = b"l1\nl2\nhit\nl4\nl5\n"

    match = _grep(body, "hit", context=2).matches[0]

    assert [c.line for c in match.before] == [1, 2]
    assert [c.line for c in match.after] == [4, 5]


def test_context_is_filled_after_the_match_limit():
    match = _grep(b"x\na\nx\nb\n", "x", max_matches=1, context=1).matches[0]

    assert [c.text for c in match.after] == ["a"]


def test_invalid_utf8_raises_with_the_line():
    with pytest.raises(NotUtf8Error) as exc:
        _grep(b"ok\nbad \xff\n", "zz")

    assert exc.value.line == 2


def test_invalid_utf8_in_after_context_past_a_limit_cuts_the_context():
    body = b"x\nok\nx\nbad \xff\nmore\n"

    result = _grep(body, "x", max_matches=1, context=3)

    assert _positions(result) == [(1, 1)]
    assert [c.text for c in result.matches[0].after] == ["ok", "x"]
    assert result.stop_reason == "match_limit"
    assert result.truncated


def test_invalid_utf8_after_a_match_still_raises_while_scanning():
    with pytest.raises(NotUtf8Error) as exc:
        _grep(b"x\nbad \xff\n", "x", context=0)

    assert exc.value.line == 2


def test_a_stop_without_context_reads_no_further_line():
    read: list[bytes] = []

    def lines():
        for raw in (b"x\n", b"x\n", b"never\n"):
            read.append(raw)
            yield raw

    result = grep_lines(lines(), "x", max_matches=1, context=0)

    assert result.stop_reason == "match_limit"
    assert read == [b"x\n", b"x\n"]


@pytest.mark.parametrize("query", ["", "a\nb", "a\r"])
def test_empty_or_multiline_query_is_refused(query):
    with pytest.raises(GrepQueryError):
        _grep(b"a\n", query)


# ── property ────────────────────────────────────────────────────────────────

_text = st.text(
    alphabet=st.characters(codec="utf-8", exclude_characters="\r\n" + BOM),
    max_size=30,
)


@st.composite
def files_and_queries(draw):
    """``(lines, eol, bom, query, expected)``, expected computed by brute force.

    The query is drawn as a slice of one of the lines half the time, so a
    match is common rather than rare.
    """
    lines = draw(st.lists(_text, min_size=1, max_size=8))
    eol = draw(st.sampled_from(["\n", "\r\n"]))
    bom = draw(st.booleans())
    if draw(st.booleans()):
        source = draw(st.sampled_from(lines))
        start = draw(st.integers(0, len(source)))
        end = draw(st.integers(start, len(source)))
        query = source[start:end]
    else:
        query = draw(_text)
    query = query or "q"
    expected = [
        (number, column + 1)
        for number, line in enumerate(lines, start=1)
        for column in range(len(line))
        if line.startswith(query, column)
    ]
    return lines, eol, bom, query, expected


@given(files_and_queries())
@example(
    (["deck=[]", "deck=[1]", "deck=\\[\\]", "deck"], "\n", False, "deck=[]", [(1, 1)])
)
@example((["aaa"], "\r\n", True, "aa", [(1, 1), (1, 2)]))
def test_grep_finds_exactly_the_literal_occurrences(case):
    lines, eol, bom, query, expected = case
    body = (BOM if bom else "") + eol.join(lines) + eol

    result = _grep(body.encode("utf-8"), query, max_matches=10_000, max_bytes=10**9)

    assert _positions(result) == expected
    assert result.scan_complete
    for match in result.matches:
        assert match.text[match.column - match.text_column :].startswith(query)
        assert "\r" not in match.text
        assert BOM not in match.text
