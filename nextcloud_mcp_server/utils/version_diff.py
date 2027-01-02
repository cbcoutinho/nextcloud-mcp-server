"""Bounded, byte-faithful comparison of two revisions of a text file.

Pure functions, no I/O. ``nc_webdav_diff_versions`` downloads both revisions
(each capped at :data:`DIFF_MAX_INPUT_BYTES`) and hands the bytes to
:func:`compare_revisions`.

Unlike :func:`nextcloud_mcp_server.utils.text_edit.unified_diff`, which is a
quick preview of an edit, this diff keeps every byte:

- Equality is decided on the complete bytes, before anything is cut.
- Lines are split on ``\\n`` only and keep their endings, so a CRLF to LF change,
  trailing whitespace or a missing final newline is a changed line. The missing
  final newline is marked with the usual ``\\ No newline at end of file``. The
  diff therefore applies back exactly (the unit tests check this).
- Changes that look invisible in a rendered line (line endings, final newline,
  BOM, whitespace only) are also reported as :data:`ChangeKind` values.

Bounds: the input is capped by the caller. The alignment step (``difflib``)
runs only on the lines between the common prefix and suffix, and if that middle
part is longer than :data:`DIFF_MAX_ALIGNED_LINES` on either side it is shown
as one replaced block instead (still a correct diff, just a coarse one). The
rendered diff is cut at ``max_output_bytes``, even inside a single long line.

With ``detail="ranges"`` no diff is rendered: :func:`compare_revisions` returns
the changed line ranges (:class:`ChangedRange`) built from the same opcodes,
on the same equality, decoding and coarse decision.
"""

import difflib
import re
from collections.abc import Iterator, Sequence
from dataclasses import dataclass, field
from typing import Literal, cast

#: Largest revision, in bytes, that is downloaded and compared.
DIFF_MAX_INPUT_BYTES = 1024 * 1024
#: Largest rendered diff, in UTF-8 bytes, returned in one response.
DIFF_MAX_OUTPUT_BYTES = 64 * 1024
#: Changed region, in lines per side, above which no line alignment is tried.
DIFF_MAX_ALIGNED_LINES = 2000
#: Most context lines a caller may ask for around each change.
DIFF_MAX_CONTEXT_LINES = 20
#: Changed ranges returned per page when the caller names no limit.
DIFF_RANGES_DEFAULT_LIMIT = 200
#: Most changed ranges a caller may ask for in one page. A page of this many
#: ranges with 7-digit line numbers stays under DIFF_MAX_OUTPUT_BYTES.
DIFF_RANGES_MAX_LIMIT = 500

ChangeKind = Literal["bom", "line_endings", "final_newline", "whitespace_only"]
Undiffable = Literal["binary", "not_utf8"]
DiffDetail = Literal["unified", "ranges"]
RangeOperation = Literal["insert", "delete", "replace"]

_BOM = b"\xef\xbb\xbf"
_WHITESPACE = re.compile(r"\s+")
_NO_NEWLINE = "\\ No newline at end of file\n"

Opcode = tuple[str, int, int, int, int]


@dataclass(frozen=True)
class ChangedRange:
    """One changed region, with 1-based line numbers on both sides.

    A side covers lines ``start`` to ``start + count - 1``. When its count is
    0, ``start`` is the line on that side before which the other side's lines
    go, and may be that side's line count + 1 (the end of the file).
    """

    operation: RangeOperation
    from_start: int
    from_count: int
    to_start: int
    to_count: int


@dataclass(frozen=True)
class RevisionDiff:
    """Outcome of :func:`compare_revisions`.

    ``diff`` is ``None`` when the bytes differ but are not UTF-8 text
    (``undiffable`` says why), and ``""`` when they are equal. In ``ranges``
    detail ``diff`` is always ``None`` and ``ranges`` holds the changed ranges
    (empty when equal, ``None`` when undiffable).
    """

    equal: bool
    diff: str | None
    truncated: bool = False
    coarse: bool = False
    undiffable: Undiffable | None = None
    change_kinds: tuple[ChangeKind, ...] = ()
    notes: tuple[str, ...] = field(default_factory=tuple)
    ranges: tuple[ChangedRange, ...] | None = None


def undiffable_reason(data: bytes) -> Undiffable | None:
    """Why ``data`` cannot be shown as a text diff, or ``None`` if it can."""
    if b"\x00" in data:
        return "binary"
    try:
        data.decode("utf-8")
    except UnicodeDecodeError:
        return "not_utf8"
    return None


def split_lines(text: str) -> list[str]:
    """Split on ``\\n`` only, keeping each line's ending.

    ``str.splitlines`` also splits on ``\\r``, form feeds and Unicode separators
    and drops the endings, which would hide exactly the changes this diff must
    show.
    """
    parts = text.split("\n")
    lines = [p + "\n" for p in parts[:-1]]
    if parts[-1]:
        lines.append(parts[-1])
    return lines


def _ending_styles(text: str) -> tuple[bool, bool]:
    """(uses CRLF, uses bare LF)."""
    crlf = text.count("\r\n")
    return crlf > 0, text.count("\n") > crlf


def _style_name(styles: tuple[bool, bool]) -> str:
    crlf, lf = styles
    if crlf and lf:
        return "mixed CRLF and LF"
    if crlf:
        return "CRLF"
    if lf:
        return "LF"
    return "no line breaks"


def _change_kinds(
    old: bytes, new: bytes, a: str, b: str
) -> tuple[tuple[ChangeKind, ...], tuple[str, ...]]:
    """Classify differences a rendered diff line would not make obvious."""
    kinds: list[ChangeKind] = []
    notes: list[str] = []
    old_bom, new_bom = old.startswith(_BOM), new.startswith(_BOM)
    if old_bom != new_bom:
        kinds.append("bom")
        notes.append(
            "A UTF-8 byte order mark was "
            + ("removed." if old_bom else "added at the start of the file.")
        )
    old_styles, new_styles = _ending_styles(a), _ending_styles(b)
    same_but_endings = a.replace("\r\n", "\n") == b.replace("\r\n", "\n")
    # Gaining the first line break is not a line-ending change, so the styles
    # are compared only when both sides have line breaks.
    restyled = any(old_styles) and any(new_styles) and old_styles != new_styles
    if restyled or same_but_endings:
        kinds.append("line_endings")
        notes.append(
            f"Line endings differ: the from side uses {_style_name(old_styles)}, "
            f"the to side uses {_style_name(new_styles)}."
        )
    # An empty side has no last line, so going from or to an empty file is
    # not a final-newline change. A whitespace-only file against an empty one
    # is still whitespace_only, below.
    if a and b and a.endswith("\n") != b.endswith("\n"):
        kinds.append("final_newline")
        notes.append(
            "The final newline was " + ("removed." if a.endswith("\n") else "added.")
        )
    if _WHITESPACE.sub("", a) == _WHITESPACE.sub("", b):
        kinds.append("whitespace_only")
        notes.append(
            "Only whitespace differs (spaces, tabs, line breaks or line endings)."
        )
    return tuple(kinds), tuple(notes)


def _opcodes(a: Sequence[str], b: Sequence[str]) -> tuple[list[Opcode], bool]:
    """Edit script from ``a`` to ``b``, and whether it is the coarse fallback."""
    limit = min(len(a), len(b))
    lo = 0
    while lo < limit and a[lo] == b[lo]:
        lo += 1
    hi = 0
    while hi < limit - lo and a[-1 - hi] == b[-1 - hi]:
        hi += 1
    a_end, b_end = len(a) - hi, len(b) - hi
    codes: list[Opcode] = []
    if lo:
        codes.append(("equal", 0, lo, 0, lo))
    coarse = (a_end - lo) > DIFF_MAX_ALIGNED_LINES or (
        b_end - lo
    ) > DIFF_MAX_ALIGNED_LINES
    if coarse:
        if lo < a_end and lo < b_end:
            codes.append(("replace", lo, a_end, lo, b_end))
        elif lo < a_end:
            codes.append(("delete", lo, a_end, lo, b_end))
        elif lo < b_end:
            codes.append(("insert", lo, a_end, lo, b_end))
    else:
        # Default autojunk is kept on purpose: above 200 lines it may treat
        # frequent lines (blank ones) as junk and align more coarsely, but the
        # opcodes stay exact and the diff still applies back, at a lower
        # worst-case cost than autojunk=False at the line cap. Distinct lines
        # shuffled or all replaced at the cap align in tens of milliseconds
        # (test_worst_case_alignment_at_the_line_cap_stays_fast).
        matcher = difflib.SequenceMatcher(None, a[lo:a_end], b[lo:b_end])
        for tag, i1, i2, j1, j2 in matcher.get_opcodes():
            codes.append((tag, i1 + lo, i2 + lo, j1 + lo, j2 + lo))
    if hi:
        codes.append(("equal", a_end, len(a), b_end, len(b)))
    return codes, coarse


def changed_ranges(codes: Sequence[Opcode]) -> list[ChangedRange]:
    """The non-``equal`` opcodes as 1-based :class:`ChangedRange` values."""
    return [
        ChangedRange(
            operation=cast(RangeOperation, tag),
            from_start=i1 + 1,
            from_count=i2 - i1,
            to_start=j1 + 1,
            to_count=j2 - j1,
        )
        for tag, i1, i2, j1, j2 in codes
        if tag != "equal"
    ]


def _groups(codes: list[Opcode], n: int) -> Iterator[list[Opcode]]:
    """Hunks with ``n`` lines of context, as ``SequenceMatcher.get_grouped_opcodes``."""
    if not codes:
        return
    codes = list(codes)
    tag, i1, i2, j1, j2 = codes[0]
    if tag == "equal":
        codes[0] = tag, max(i1, i2 - n), i2, max(j1, j2 - n), j2
    tag, i1, i2, j1, j2 = codes[-1]
    if tag == "equal":
        codes[-1] = tag, i1, min(i2, i1 + n), j1, min(j2, j1 + n)
    group: list[Opcode] = []
    for tag, i1, i2, j1, j2 in codes:
        if tag == "equal" and i2 - i1 > 2 * n:
            group.append((tag, i1, min(i2, i1 + n), j1, min(j2, j1 + n)))
            yield group
            group = []
            i1, j1 = max(i1, i2 - n), max(j1, j2 - n)
        group.append((tag, i1, i2, j1, j2))
    if group and not (len(group) == 1 and group[0][0] == "equal"):
        yield group


def _range(start: int, stop: int) -> str:
    """A unified-diff hunk range, as ``difflib`` formats it."""
    beginning = start + 1
    length = stop - start
    if length == 1:
        return str(beginning)
    if not length:
        beginning -= 1
    return f"{beginning},{length}"


def _body(prefix: str, line: str) -> str:
    if line.endswith("\n"):
        return prefix + line
    return prefix + line + "\n" + _NO_NEWLINE


def _header_label(label: str) -> str:
    # A header is one line, so a label must not break it.
    return label.replace("\r", "\\r").replace("\n", "\\n")


def render_unified(
    a: Sequence[str],
    b: Sequence[str],
    codes: list[Opcode],
    *,
    from_label: str,
    to_label: str,
    context: int,
) -> Iterator[str]:
    """Yield the unified diff piece by piece, so the caller can stop early."""
    started = False
    for group in _groups(codes, context):
        if not started:
            yield f"--- {_header_label(from_label)}\n"
            yield f"+++ {_header_label(to_label)}\n"
            started = True
        first, last = group[0], group[-1]
        yield f"@@ -{_range(first[1], last[2])} +{_range(first[3], last[4])} @@\n"
        for tag, i1, i2, j1, j2 in group:
            if tag == "equal":
                for line in a[i1:i2]:
                    yield _body(" ", line)
                continue
            for line in a[i1:i2]:
                yield _body("-", line)
            for line in b[j1:j2]:
                yield _body("+", line)


def _bounded(pieces: Iterator[str], max_bytes: int) -> tuple[str, bool]:
    """Join ``pieces`` up to ``max_bytes`` UTF-8 bytes, cutting the last one."""
    out: list[str] = []
    used = 0
    for piece in pieces:
        size = len(piece.encode("utf-8"))
        if used + size > max_bytes:
            room = max_bytes - used
            out.append(piece.encode("utf-8")[:room].decode("utf-8", errors="ignore"))
            return "".join(out), True
        out.append(piece)
        used += size
    return "".join(out), False


def compare_revisions(
    old: bytes,
    new: bytes,
    *,
    from_label: str,
    to_label: str,
    context: int = 3,
    max_output_bytes: int = DIFF_MAX_OUTPUT_BYTES,
    detail: DiffDetail = "unified",
) -> RevisionDiff:
    """Compare two complete revisions and render a bounded unified diff.

    The caller must pass the complete content of both sides: equality is
    decided here, on the bytes, and a cut input would make it wrong. With
    ``detail="ranges"`` the diff is not rendered and the full list of changed
    ranges is returned instead (the caller pages it).
    """
    ranges = detail == "ranges"
    if old == new:
        if ranges:
            return RevisionDiff(equal=True, diff=None, ranges=())
        return RevisionDiff(equal=True, diff="")
    reason = undiffable_reason(old) or undiffable_reason(new)
    if reason is not None:
        return RevisionDiff(equal=False, diff=None, undiffable=reason)
    # Plain utf-8, not utf-8-sig: a BOM stays in the first line, so a BOM
    # change is a changed line as well as a reported kind.
    a, b = old.decode("utf-8"), new.decode("utf-8")
    kinds, notes = _change_kinds(old, new, a, b)
    a_lines, b_lines = split_lines(a), split_lines(b)
    codes, coarse = _opcodes(a_lines, b_lines)
    if coarse:
        notes += (
            f"The changed region is longer than {DIFF_MAX_ALIGNED_LINES} lines, "
            f"so it is shown as one replaced block without line alignment.",
        )
    if ranges:
        return RevisionDiff(
            equal=False,
            diff=None,
            coarse=coarse,
            change_kinds=kinds,
            notes=notes,
            ranges=tuple(changed_ranges(codes)),
        )
    diff, truncated = _bounded(
        render_unified(
            a_lines,
            b_lines,
            codes,
            from_label=from_label,
            to_label=to_label,
            context=context,
        ),
        max_output_bytes,
    )
    if truncated:
        notes += (
            f"The diff is longer than {max_output_bytes} bytes and was cut off. "
            f"The comparison result covers the complete content.",
        )
    return RevisionDiff(
        equal=False,
        diff=diff,
        truncated=truncated,
        coarse=coarse,
        change_kinds=kinds,
        notes=notes,
    )
