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
from dataclasses import dataclass
from typing import Literal

LineEndings = Literal["lf", "crlf", "cr", "mixed", "none"]

# The differing middle of both texts (after the common prefix and suffix are
# skipped) is diffed only while the product of its line counts stays under
# this, about 1,400 x 1,400 changed lines. It is the bound on computation that
# a cap on output lines would not give. SequenceMatcher without autojunk can
# exceed quadratic time on highly repetitive lines, and a worker thread cannot
# be cancelled, so the budget is kept small rather than tuned to the average
# case. Typical edits are a few lines inside a large unchanged file, which the
# prefix/suffix skip removes before this budget applies.
MAX_DIFF_CELLS = 2_000_000
# A single rendered line is cut after this many characters, so one minified
# line cannot fill the response on its own.
MAX_LINE_CHARS = 2_000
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
    lines: list[str] = []
    start = 0
    i = 0
    n = len(text)
    while i < n:
        ch = text[i]
        if ch == "\n":
            lines.append(text[start : i + 1])
            start = i + 1
        elif ch == "\r":
            end = i + 2 if i + 1 < n and text[i + 1] == "\n" else i + 1
            lines.append(text[start:end])
            start = end
            i = end - 1
        i += 1
    if start < n:
        lines.append(text[start:])
    return lines


def _render(line: str, show_trailing: bool) -> list[str]:
    """The body of one diff line, plus GNU's marker if it has no ending.

    ``show_trailing`` appends the line's trailing whitespace and ending,
    escaped, for a line whose only change is there and would otherwise print
    identically on both sides.
    """
    ending = _ending(line)
    body = line[: len(line) - len(ending)]
    trailing = line[len(line.rstrip()) :]
    if len(body) > MAX_LINE_CHARS:
        cut = len(body) - MAX_LINE_CHARS
        # The digest of the whole line tells apart two long lines that differ
        # only after the cut, which would otherwise render identically.
        digest = hashlib.sha256(line.encode("utf-8")).hexdigest()
        body = f"{body[:MAX_LINE_CHARS]}… [{cut} more characters, sha256 {digest[:12]}]"
    if show_trailing:
        body = f"{body}  [trailing {json.dumps(trailing)}]"
    out = [body]
    if not ending:
        out.append(NO_NEWLINE_MARKER)
    return out


def _trailing_only(line: str, counterpart: str | None) -> bool:
    """Whether ``line`` differs from ``counterpart`` only after its text."""
    return counterpart is not None and line.rstrip() == counterpart.rstrip()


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
    ``max_bytes`` (UTF-8), and ``truncated`` is set.
    """
    a = split_lines(before)
    b = split_lines(after)
    from_side = describe(before, a)
    to_side = describe(after, b)
    whitespace_only = _whitespace_only(before, after)

    # Skipping the common prefix and suffix is linear and leaves the matcher
    # only the region that changed, which is usually small.
    prefix = 0
    limit = min(len(a), len(b))
    while prefix < limit and a[prefix] == b[prefix]:
        prefix += 1
    suffix = 0
    while suffix < limit - prefix and a[len(a) - 1 - suffix] == b[len(b) - 1 - suffix]:
        suffix += 1
    mid_a = len(a) - prefix - suffix
    mid_b = len(b) - prefix - suffix
    if mid_a * mid_b > MAX_DIFF_CELLS:
        return DiffResult(
            diff=None,
            truncated=False,
            diff_skipped=True,
            whitespace_only=whitespace_only,
            lines_added=None,
            lines_removed=None,
            from_side=from_side,
            to_side=to_side,
        )

    # autojunk=False: the heuristic treats frequent lines (blank lines, "}")
    # as junk in files over 200 lines, which produces needlessly large hunks.
    matcher = difflib.SequenceMatcher(None, a, b, autojunk=False)
    out: list[str] = [f"--- {from_label}", f"+++ {to_label}"]
    used = sum(len(line.encode("utf-8")) + 1 for line in out)
    truncated = False
    added = removed = 0

    for group in matcher.get_grouped_opcodes(context):
        for tag, i1, i2, j1, j2 in group:
            if tag in ("replace", "delete"):
                removed += i2 - i1
            if tag in ("replace", "insert"):
                added += j2 - j1
        if truncated:
            continue
        first, last = group[0], group[-1]
        hunk = [
            f"@@ -{_hunk_range(first[1], last[2] - first[1])} "
            f"+{_hunk_range(first[3], last[4] - first[3])} @@"
        ]
        for tag, i1, i2, j1, j2 in group:
            if tag == "equal":
                for line in a[i1:i2]:
                    hunk.extend(_prefixed(" ", _render(line, show_trailing=False)))
                continue
            olds, news = a[i1:i2], b[j1:j2]
            # When a line changed only in trailing whitespace or its ending,
            # the text alone would print two identical-looking lines; spell
            # the trailing characters out instead. Lines are paired by their
            # position within the replaced block, which is how a reader
            # compares the '-' and '+' runs.
            for k, line in enumerate(olds):
                show = _trailing_only(line, news[k] if k < len(news) else None)
                hunk.extend(_prefixed("-", _render(line, show)))
            for k, line in enumerate(news):
                show = _trailing_only(line, olds[k] if k < len(olds) else None)
                hunk.extend(_prefixed("+", _render(line, show)))
        size = sum(len(line.encode("utf-8")) + 1 for line in hunk)
        if used + size > max_bytes:
            # Keep whole lines of this hunk while they fit, then stop.
            for line in hunk:
                cost = len(line.encode("utf-8")) + 1
                if used + cost > max_bytes:
                    break
                out.append(line)
                used += cost
            truncated = True
            continue
        out.extend(hunk)
        used += size

    return DiffResult(
        diff="\n".join(out),
        truncated=truncated,
        diff_skipped=False,
        whitespace_only=whitespace_only,
        lines_added=added,
        lines_removed=removed,
        from_side=from_side,
        to_side=to_side,
    )


def _prefixed(sign: str, rendered: list[str]) -> list[str]:
    # The "\ No newline" marker is not prefixed, as in GNU diff.
    return [f"{sign}{x}" if i == 0 else x for i, x in enumerate(rendered)]
