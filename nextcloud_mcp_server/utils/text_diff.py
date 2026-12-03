"""Exact, bounded line diff of two revisions of a text file (GH #1985).

Equality is decided on the raw bytes, before anything is decoded or cut, so
``equal`` always refers to the complete content. The rendered diff is the only
part that is bounded: it may be truncated, or skipped when the differing region
is too large to diff cheaply, and the result then says so.

Line endings are part of a line. ``"a\\r\\n"`` and ``"a\\n"`` are different
lines, so a CRLF/LF conversion or a dropped final newline shows up as a change.
A changed line is rendered with its ending made visible when the ending is the
only difference.
"""

from __future__ import annotations

import difflib
import hashlib
import json
import re
from collections.abc import Iterator
from dataclasses import dataclass
from typing import Literal

LineEndings = Literal["lf", "crlf", "cr", "mixed", "none"]

# The differing middle of both texts (after the common prefix and suffix are
# skipped) is diffed only while the product of its line counts stays under
# this, about 1,400 x 1,400 changed lines. It is the bound on computation that
# a cap on output lines would not give. The matcher runs with autojunk on (see
# _middle_opcodes) because, with it off, repetitive lines took tens of seconds
# inside this budget. A worker thread cannot be cancelled, so the budget stays
# small rather than tuned to the average case. Typical edits are a few lines
# inside a large unchanged file, which the prefix/suffix skip removes before
# this budget applies.
MAX_DIFF_CELLS = 2_000_000
# And while neither side of that region is longer than this many lines.
MAX_DIFF_SIDE_LINES = 50_000
# A single rendered line is cut after this many characters, so one minified
# line cannot fill the response on its own.
MAX_LINE_CHARS = 2_000
# The escaped trailing whitespace shown for a trailing-only change is cut too.
MAX_TRAILING_CHARS = 40
NO_NEWLINE_MARKER = "\\ No newline at end of file"


@dataclass(frozen=True)
class TextSide:
    """Line-ending facts about one side of a comparison."""

    line_count: int
    line_endings: LineEndings
    final_newline: bool
    bom: bool


@dataclass(frozen=True)
class DiffResult:
    """Outcome of :func:`diff_texts`.

    ``diff`` is None only when ``diff_skipped`` is set: the texts differ but
    the differing region exceeded :data:`MAX_DIFF_CELLS`.
    """

    diff: str | None
    truncated: bool
    diff_skipped: bool
    whitespace_only: bool
    lines_added: int | None
    lines_removed: int | None
    from_side: TextSide
    to_side: TextSide


def _ending(line: str) -> str:
    if line.endswith("\r\n"):
        return "\r\n"
    if line.endswith(("\n", "\r")):
        return line[-1]
    return ""


def describe(text: str, lines: list[str]) -> TextSide:
    """Line-ending facts of ``text``, already split into ``lines``."""
    endings = {_ending(line) for line in lines} - {""}
    kind: LineEndings
    if not endings:
        kind = "none"
    elif len(endings) > 1:
        kind = "mixed"
    else:
        kind = {"\n": "lf", "\r\n": "crlf", "\r": "cr"}[endings.pop()]
    return TextSide(
        line_count=len(lines),
        line_endings=kind,
        final_newline=bool(lines) and _ending(lines[-1]) != "",
        bom=text.startswith("﻿"),
    )


def split_lines(text: str) -> list[str]:
    r"""Split on ``\n``, ``\r\n`` and ``\r`` only, keeping each line's ending.

    ``str.splitlines`` also breaks on form feeds, ``\x1c``-``\x1e``, NEL and
    the Unicode separators, which would invent line breaks a line-based tool
    such as ``diff`` or ``git`` does not see.
    """
    lines = _LINE.findall(text)
    # The pattern can match empty only at the very end of the text.
    if lines and not lines[-1]:
        lines.pop()
    return lines


# A line's text (possessive, so it never backtracks) and then its ending, or
# the end of the text for a last line without one.
_LINE = re.compile(r"[^\r\n]*+(?:\r\n|\r|\n|\Z)")


def _render(line: str, show_trailing: bool) -> list[str]:
    """The body of one diff line, plus GNU's marker if it has no ending.

    ``show_trailing`` appends the line's trailing whitespace and ending,
    escaped, for a line whose only change is there and would otherwise print
    identically on both sides.
    """
    ending = _ending(line)
    body = line[: len(line) - len(ending)]
    if len(body) > MAX_LINE_CHARS:
        cut = len(body) - MAX_LINE_CHARS
        # The digest of the whole line tells apart two long lines that differ
        # only after the cut, which would otherwise render identically.
        digest = hashlib.sha256(line.encode("utf-8")).hexdigest()
        body = f"{body[:MAX_LINE_CHARS]}… [{cut} more characters, sha256 {digest[:12]}]"
    if show_trailing:
        trailing = line[len(line.rstrip()) :]
        # Capped like the body: a line can end in megabytes of whitespace.
        more = ""
        if len(trailing) > MAX_TRAILING_CHARS:
            more = f" + {len(trailing) - MAX_TRAILING_CHARS} more"
            trailing = trailing[:MAX_TRAILING_CHARS]
        body = f"{body}  [trailing {json.dumps(trailing)}{more}]"
    out = [body]
    if not ending:
        out.append(NO_NEWLINE_MARKER)
    return out


def _trailing_only(line: str, counterpart: str | None) -> bool:
    """Whether ``line`` differs from ``counterpart`` only after its text.

    Identical lines do not count: with the junk heuristic, a replaced block
    can hold an unchanged line (a ``}``) at the same position on both sides.
    """
    return (
        counterpart is not None
        and line != counterpart
        and line.rstrip() == counterpart.rstrip()
    )


def _hunk_range(start: int, length: int) -> str:
    # The unified format numbers from 1, and an empty range names the line
    # before it.
    first = start + 1
    if length == 1:
        return f"{first}"
    if length == 0:
        first -= 1
    return f"{first},{length}"


def _whitespace_only(a: str, b: str) -> bool:
    return "".join(a.split()) == "".join(b.split())


def _common_affixes(a: list[str], b: list[str]) -> tuple[int, int]:
    """Line counts of the common prefix and common suffix of ``a`` and ``b``."""
    prefix = 0
    limit = min(len(a), len(b))
    while prefix < limit and a[prefix] == b[prefix]:
        prefix += 1
    suffix = 0
    while suffix < limit - prefix and a[len(a) - 1 - suffix] == b[len(b) - 1 - suffix]:
        suffix += 1
    return prefix, suffix


_SWAPPED_TAG = {"insert": "delete", "delete": "insert"}
Opcode = tuple[str, int, int, int, int]


def _middle_opcodes(a: list[str], b: list[str]) -> list[Opcode]:
    """Opcodes for two changed regions, with the junk heuristic on the longer.

    ``autojunk`` is deliberately left on (difflib's default). It ignores lines
    that make up over 1% of the second sequence (blank lines, ``}``) as match
    anchors once that sequence has 200 lines or more. With ``autojunk=False``,
    highly repetitive input took tens of seconds within the cell budget, and a
    worker thread cannot be cancelled. The price is a less minimal diff for a
    changed region of 200+ lines, where such lines may show as removed and
    re-added rather than unchanged. The heuristic only looks at the second
    sequence, so the longer side goes second and the opcodes are mirrored back.
    """
    # A pure insertion or deletion needs no matcher, whose index over the other
    # side would cost seconds for a few million lines.
    if not a or not b:
        tag = "insert" if b else "delete"
        return [(tag, 0, len(a), 0, len(b))] if a or b else []
    if len(b) >= len(a):
        return list(difflib.SequenceMatcher(None, a, b).get_opcodes())
    return [
        (_SWAPPED_TAG.get(tag, tag), j1, j2, i1, i2)
        for tag, i1, i2, j1, j2 in difflib.SequenceMatcher(None, b, a).get_opcodes()
    ]


def _grouped_opcodes(
    a: list[str], b: list[str], prefix: int, suffix: int, context: int
) -> list[list[Opcode]]:
    """Hunks as ``SequenceMatcher.get_grouped_opcodes`` would build them, but
    with only the changed region given to the matcher.

    Matching only the region between the common ``prefix`` and ``suffix``
    keeps the junk heuristic (see :func:`_middle_opcodes`) away from a small
    edit in a large file.
    """
    end_a, end_b = len(a) - suffix, len(b) - suffix
    codes: list[Opcode] = []
    if prefix:
        codes.append(("equal", 0, prefix, 0, prefix))
    codes.extend(
        (tag, i1 + prefix, i2 + prefix, j1 + prefix, j2 + prefix)
        for tag, i1, i2, j1, j2 in _middle_opcodes(a[prefix:end_a], b[prefix:end_b])
        if i1 != i2 or j1 != j2
    )
    if suffix:
        codes.append(("equal", end_a, len(a), end_b, len(b)))
    return _group(codes, context)


def _group(codes: list[Opcode], n: int) -> list[list[Opcode]]:
    """Split opcodes into hunks with ``n`` lines of context, the same way
    ``difflib.SequenceMatcher.get_grouped_opcodes`` does.

    Trims the first and last entries of ``codes`` in place; callers pass a
    list built for this call.
    """
    if not codes:
        return []
    if codes[0][0] == "equal":
        _, i1, i2, j1, j2 = codes[0]
        codes[0] = ("equal", max(i1, i2 - n), i2, max(j1, j2 - n), j2)
    if codes[-1][0] == "equal":
        _, i1, i2, j1, j2 = codes[-1]
        codes[-1] = ("equal", i1, min(i2, i1 + n), j1, min(j2, j1 + n))
    groups: list[list[Opcode]] = []
    group: list[Opcode] = []
    for tag, i1, i2, j1, j2 in codes:
        # An unchanged run longer than two contexts ends one hunk and starts
        # the next.
        if tag == "equal" and i2 - i1 > 2 * n:
            group.append((tag, i1, min(i2, i1 + n), j1, min(j2, j1 + n)))
            groups.append(group)
            group = []
            i1, j1 = max(i1, i2 - n), max(j1, j2 - n)
        group.append((tag, i1, i2, j1, j2))
    if group and not (len(group) == 1 and group[0][0] == "equal"):
        groups.append(group)
    return groups


def _render_hunk(a: list[str], b: list[str], group: list[Opcode]) -> Iterator[str]:
    """The lines of one hunk, rendered lazily: a hunk can hold millions of
    lines while the output cap keeps only the first few thousand."""
    first, last = group[0], group[-1]
    yield (
        f"@@ -{_hunk_range(first[1], last[2] - first[1])} "
        f"+{_hunk_range(first[3], last[4] - first[3])} @@"
    )
    for tag, i1, i2, j1, j2 in group:
        if tag == "equal":
            yield from _render_run(" ", a[i1:i2], [])
            continue
        yield from _render_run("-", a[i1:i2], b[j1:j2])
        yield from _render_run("+", b[j1:j2], a[i1:i2])


def _render_run(sign: str, lines: list[str], counterparts: list[str]) -> Iterator[str]:
    """Render a run of ``lines`` prefixed with ``sign``.

    When a line changed only in trailing whitespace or its ending, the text
    alone would print two identical-looking lines, so the trailing characters
    are spelled out. A line is paired with the counterpart at the same position
    in the replaced block, which is how a reader compares '-' and '+' runs.
    """
    for k, line in enumerate(lines):
        counterpart = counterparts[k] if k < len(counterparts) else None
        # One item per source line, so the output cap never separates a line
        # from its "\ No newline at end of file" marker.
        yield "\n".join(
            _prefixed(sign, _render(line, _trailing_only(line, counterpart)))
        )


def _count_changes(groups: list[list[Opcode]]) -> tuple[int, int]:
    """``(added, removed)`` line counts over every hunk."""
    added = removed = 0
    for group in groups:
        for tag, i1, i2, j1, j2 in group:
            if tag in ("replace", "delete"):
                removed += i2 - i1
            if tag in ("replace", "insert"):
                added += j2 - j1
    return added, removed


def _cost(line: str) -> int:
    return len(line.encode("utf-8")) + 1


def diff_texts(
    before: str,
    after: str,
    *,
    from_label: str,
    to_label: str,
    context: int = 3,
    max_bytes: int = 64 * 1024,
) -> DiffResult:
    """A unified diff of ``before`` → ``after`` that keeps line endings.

    The caller decides equality on the raw bytes; this is only called for
    texts that differ. Output is cut at a line boundary once it would exceed
    ``max_bytes`` (UTF-8), and ``truncated`` is set. The last hunk shown may
    then be incomplete, so its ``@@`` header can count more lines than follow.
    """
    a = split_lines(before)
    b = split_lines(after)
    common = {
        "whitespace_only": _whitespace_only(before, after),
        "from_side": describe(before, a),
        "to_side": describe(after, b),
    }

    # Skipping the common prefix and suffix is linear and leaves the matcher
    # only the region that changed, which is usually small.
    prefix, suffix = _common_affixes(a, b)
    mid_a, mid_b = len(a) - prefix - suffix, len(b) - prefix - suffix
    # The product alone does not bound a lopsided region (1 line against a
    # million): the matcher still indexes the long side. An empty side is a
    # pure insertion or deletion and needs no matcher (see _middle_opcodes).
    too_long = min(mid_a, mid_b) > 0 and max(mid_a, mid_b) > MAX_DIFF_SIDE_LINES
    if mid_a * mid_b > MAX_DIFF_CELLS or too_long:
        return DiffResult(
            diff=None,
            truncated=False,
            diff_skipped=True,
            lines_added=None,
            lines_removed=None,
            **common,
        )

    groups = _grouped_opcodes(a, b, prefix, suffix, context)
    added, removed = _count_changes(groups)
    header = [f"--- {from_label}", f"+++ {to_label}"]
    body = (line for group in groups for line in _render_hunk(a, b, group))
    out, truncated = _take_within(header, body, max_bytes)
    return DiffResult(
        diff="\n".join(out),
        truncated=truncated,
        diff_skipped=False,
        lines_added=added,
        lines_removed=removed,
        **common,
    )


def _take_within(
    head: list[str], rest: Iterator[str], max_bytes: int
) -> tuple[list[str], bool]:
    """``head`` plus lines of ``rest`` while the total fits in ``max_bytes``.

    Returns the lines and whether ``rest`` was cut short. Lines are rendered
    lazily, so nothing past the cut is ever built.
    """
    out = list(head)
    used = sum(_cost(line) for line in out)
    for line in rest:
        if used + _cost(line) > max_bytes:
            return out, True
        out.append(line)
        used += _cost(line)
    return out, False


def _prefixed(sign: str, rendered: list[str]) -> list[str]:
    # The "\ No newline" marker is not prefixed, as in GNU diff.
    return [f"{sign}{x}" if i == 0 else x for i, x in enumerate(rendered)]
