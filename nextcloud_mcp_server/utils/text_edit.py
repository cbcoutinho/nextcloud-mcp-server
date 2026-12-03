"""Exact-match text edits and line windows for the WebDAV text tools.

Pure functions, no I/O. ``nc_webdav_edit_file`` downloads a file, checks with
:func:`is_editable_text` that it is plain text, runs :func:`apply_edits` on it
and writes the result back, so a caller sends only the passage it changes
instead of the whole file. ``nc_webdav_read_file`` uses :func:`line_window` to
return part of a text file, and ``nc_webdav_grep_file`` uses :func:`grep_lines`
to find a literal string in one.

The edit semantics follow the ``str_replace`` convention models are trained on:
``old_string`` must match exactly and occur once, unless ``replace_all`` says
otherwise. Anchoring on content rather than on line numbers keeps an edit
correct even after earlier edits have shifted the lines.
"""

import difflib
import posixpath
import re
import time
from collections import deque
from collections.abc import Iterable, Sequence
from dataclasses import dataclass

#: How many occurrence line numbers an "ambiguous match" error lists.
_MAX_REPORTED_LINES = 10

#: Content types that are not ``text/*`` but are plain UTF-8 text. ``+json`` and
#: ``+xml`` suffix types are accepted on top of these. ``application/xhtml+xml``
#: and ``image/svg+xml`` are listed although the suffix rule covers them, since
#: SVG is the one image type this tool edits.
_TEXT_APPLICATION_TYPES = frozenset(
    {
        "application/json",
        "application/xml",
        "application/yaml",
        "application/x-yaml",
        "application/toml",
        "application/javascript",
        "application/x-javascript",
        "application/ecmascript",
        "application/x-sh",
        "application/x-shellscript",
        "application/x-perl",
        "application/x-php",
        "application/x-httpd-php",
        "application/sql",
        "application/x-tex",
        "application/x-latex",
        "application/xhtml+xml",
        "image/svg+xml",
    }
)

#: File extensions (lower case, no dot) that mark a file as text when the server
#: could not tell: Nextcloud answers ``application/octet-stream`` for types it
#: has no mapping for, such as ``.ts``, ``.ini`` or ``.log``. Office,
#: PDF, image, audio, video and archive formats never belong here.
_TEXT_EXTENSIONS = frozenset(
    (
        # Documents and markup
        "md markdown txt text rst adoc org tex log html htm xml svg "
        # Data
        "json jsonl ndjson yaml yml toml csv tsv ics vcf "
        # Configuration
        "ini cfg conf env properties "
        # Source code and patches
        "js mjs cjs jsx ts tsx css scss py rb php sh bash zsh sql java c h cpp "
        "go rs diff patch"
    ).split()
)

#: What a server reports for a file it cannot classify.
_UNKNOWN_CONTENT_TYPES = frozenset({"", "application/octet-stream"})


def normalize_content_type(content_type: str | None) -> str:
    """The bare media type: parameters dropped, lower case, ``""`` for none."""
    return (content_type or "").split(";", 1)[0].strip().lower()


def is_editable_text(content_type: str | None, path: str) -> bool:
    """Whether a file is plain text that ``nc_webdav_edit_file`` may edit.

    An allow-list, so an unknown type is refused. The decode check alone is not
    enough: a PDF that happens to be all ASCII decodes as UTF-8, and a text edit
    would then shift every offset in its cross-reference table and corrupt it.

    Allowed: any ``text/*``, ``+json`` and ``+xml`` types, and the application
    types in :data:`_TEXT_APPLICATION_TYPES`. A file the server could not
    classify (``application/octet-stream`` or no type) is allowed when its name
    has no extension (``Makefile``, ``Dockerfile``, ``.env``) or one of the
    well-known text extensions. Everything else is refused: PDF, Office and
    ODF documents, images other than SVG, audio, video and archives.

    ``content_type`` is normalised first, so ``Text/Plain; charset=UTF-8``
    counts as ``text/plain``. ``path`` only matters for an unclassified file.
    """
    media_type = normalize_content_type(content_type)
    if media_type in _UNKNOWN_CONTENT_TYPES:
        extension = posixpath.splitext(posixpath.basename(path))[1].lstrip(".")
        return not extension or extension.lower() in _TEXT_EXTENSIONS
    return (
        media_type.startswith("text/")
        or media_type.endswith(("+json", "+xml"))
        or media_type in _TEXT_APPLICATION_TYPES
    )


class EditError(ValueError):
    """An edit that cannot be applied. The message is written for the caller."""


class LineRangeError(ValueError):
    """A line range outside the file. The message is written for the caller."""


@dataclass(frozen=True)
class TextEdit:
    """Replace ``old_string`` with ``new_string`` (once, or everywhere)."""

    old_string: str
    new_string: str
    replace_all: bool = False


@dataclass(frozen=True)
class EditResult:
    """The edited text and how many occurrences were replaced in total."""

    text: str
    replacements: int


def _line_of(text: str, index: int) -> int:
    """1-based line number of the character at ``index``."""
    return text.count("\n", 0, index) + 1


def _occurrence_lines(text: str, pattern: re.Pattern[str]) -> list[int]:
    """1-based line numbers where ``pattern`` matches, in order."""
    return [_line_of(text, match.start()) for match in pattern.finditer(text)]


def _match_pattern(old: str) -> re.Pattern[str]:
    r"""Literal matcher for ``old`` that never starts or ends inside a CRLF pair.

    A quote that begins with ``\n`` would otherwise match the LF half of a
    ``\r\n`` and leave the CR behind on its own: deleting ``"\nb"`` from
    ``"a\r\nb\r\n"`` produced ``"a\r\r\n"``. The mirror case, a quote that
    ends with ``\r``, would match the CR half and leave a lone LF.
    """
    head = r"(?<!\r)" if old.startswith("\n") else ""
    tail = r"(?!\n)" if old.endswith("\r") else ""
    return re.compile(head + re.escape(old) + tail)


#: A line feed that is not part of a CRLF pair.
_BARE_LF = re.compile(r"(?<!\r)\n")


def _to_crlf(value: str) -> str:
    """Turn bare LF into CRLF, leaving existing CRLF alone."""
    return value.replace("\r\n", "\n").replace("\n", "\r\n")


def apply_edits(text: str, edits: Sequence[TextEdit]) -> EditResult:
    """Apply ``edits`` to ``text`` in order, each to the previous result.

    All or nothing: the first edit that cannot be applied raises
    :class:`EditError` and the caller writes nothing.

    Line endings: models send ``\\n``, whatever the file uses. Each edit is
    matched as given first, so an edit to an LF-only passage works in a file
    that mixes LF and CRLF. Only when ``old_string`` is not found, contains a
    line break but no ``\\r``, and the file has a CRLF passage that matches, is
    it matched in its CRLF form instead, and ``new_string`` is converted the
    same way unless it carries a ``\\r`` of its own. The two forms are never
    combined within one edit: uniqueness and ``replace_all`` apply to the form
    that matched. In a file that uses CRLF throughout, ``new_string`` is
    always converted, so an edit that adds lines keeps the file CRLF-only. The
    file's line endings stay as they were.

    Raises:
        EditError: No edits, an empty ``old_string``, an edit that changes
            nothing, an ``old_string`` that is not found, or one that occurs
            more than once without ``replace_all``.
    """
    if not edits:
        raise EditError("No edits given.")

    replacements = 0
    for number, edit in enumerate(edits, start=1):
        label = f"Edit {number} of {len(edits)}" if len(edits) > 1 else "The edit"
        old, new = edit.old_string, edit.new_string
        if not old:
            raise EditError(
                f"{label}: old_string is empty. Quote the text to replace, "
                "including enough context to make it unique."
            )
        if old == new:
            raise EditError(
                f"{label}: old_string and new_string are identical, so it would "
                "change nothing."
            )

        pattern = _match_pattern(old)
        count = len(pattern.findall(text))
        crlf_new = False
        if count == 0 and "\r" not in old and "\n" in old:
            # Not found as given. The file may still have this passage with
            # CRLF line breaks, which is how a model's "\n" quote looks there.
            crlf_pattern = _match_pattern(_to_crlf(old))
            crlf_count = len(crlf_pattern.findall(text))
            if crlf_count:
                pattern, count = crlf_pattern, crlf_count
                crlf_new = True
        elif count and "\r\n" in text and not _BARE_LF.search(text):
            # Found as given in a file that uses CRLF throughout (old_string
            # has no line break then). Lines the edit adds get CRLF too, so
            # the file does not end up mixing the two.
            crlf_new = True
        if crlf_new and "\r" not in new:
            new = _to_crlf(new)
        if count == 0:
            hint = (
                " The file contains Windows line endings (CRLF)."
                if "\r\n" in text
                else ""
            )
            after = " after the previous edits in this call" if number > 1 else ""
            raise EditError(
                f"{label}: old_string was not found in the file{after}. It has to "
                f"match exactly, including whitespace, indentation and line "
                f"breaks.{hint} Re-read the passage and copy it verbatim."
            )
        if count > 1 and not edit.replace_all:
            lines = _occurrence_lines(text, pattern)
            shown = ", ".join(str(n) for n in lines[:_MAX_REPORTED_LINES])
            more = (
                f" and {count - _MAX_REPORTED_LINES} more"
                if count > _MAX_REPORTED_LINES
                else ""
            )
            raise EditError(
                f"{label}: old_string occurs {count} times (starting on lines "
                f"{shown}{more}). Include more surrounding text so it matches "
                "exactly once, or set replace_all to replace every occurrence."
            )

        # A function replacement, so backslashes in new_string stay literal.
        text = pattern.sub(
            lambda _, replacement=new: replacement,
            text,
            count=0 if edit.replace_all else 1,
        )
        replacements += count if edit.replace_all else 1

    return EditResult(text=text, replacements=replacements)


def unified_diff(
    before: str, after: str, path: str, *, max_lines: int = 200
) -> tuple[str, bool]:
    """A unified diff of an edit, for checking it without re-reading the file.

    Returns ``(diff, truncated)``. Two lines of context, cut after
    ``max_lines`` lines so a sweeping ``replace_all`` cannot flood the response.
    """
    lines = list(
        difflib.unified_diff(
            before.splitlines(),
            after.splitlines(),
            fromfile=path,
            tofile=path,
            n=2,
            lineterm="",
        )
    )
    if len(lines) <= max_lines:
        return "\n".join(lines), False
    return "\n".join(lines[:max_lines]), True


@dataclass(frozen=True)
class LineWindow:
    """Part of a text file, as returned by :func:`line_window`.

    ``truncated`` means the window stops short of the range asked for because of
    ``max_bytes``. ``last_line_cut`` says that the last line in ``content`` is
    itself incomplete: it alone was larger than ``max_bytes``.
    """

    content: str
    first: int
    last: int
    total: int
    truncated: bool
    last_line_cut: bool = False


def _utf8_prefix(raw: bytes, limit: int) -> bytes:
    """The longest prefix of ``raw`` of at most ``limit`` bytes that ends between
    two characters, so decoding it never fails on a split multi-byte character.
    """
    if len(raw) <= limit:
        return raw
    cut = limit
    # ``raw[cut]`` is the first byte left out. While it is a continuation byte
    # (0b10xxxxxx) the cut falls inside a character, so step back to its first
    # byte. A UTF-8 character has at most three continuation bytes. Invalid data
    # with more is left to the caller's decode to reject.
    for _ in range(3):
        if cut > 0 and raw[cut] & 0xC0 == 0x80:
            cut -= 1
    return raw[:cut]


def line_window(
    lines: Iterable[bytes],
    start: int,
    end: int | None,
    *,
    numbered: bool = False,
    max_bytes: int | None = None,
) -> LineWindow:
    """Lines ``start`` to ``end`` (1-based, inclusive) of a UTF-8 text file.

    Takes the file as an iterable of byte lines (an open binary file works), so
    a large file is never held in memory, only the window. Only the window is
    decoded. Without ``numbered`` the content is returned byte-exact, line
    endings included. With it, each line is prefixed by its number and a tab,
    the way ``cat -n`` prints it.

    ``max_bytes`` caps the window: lines past it are left out and ``truncated``
    is set, ``last`` then names the last line actually returned. A first line
    that is larger than ``max_bytes`` by itself is neither dropped nor returned
    whole. Its start is returned, as much as fits in ``max_bytes`` without
    splitting a multi-byte character, with ``truncated`` and ``last_line_cut``
    set. The rest of that line is not available, but the lines after it are.

    Raises:
        LineRangeError: ``start`` lies past the end of the file.
        UnicodeDecodeError: The window is not valid UTF-8.
    """
    picked: list[str] = []
    picked_bytes = 0
    truncated = False
    cut = False
    last = start - 1
    total = 0
    for total, raw in enumerate(lines, start=1):
        if total < start or (end is not None and total > end) or truncated:
            continue
        if max_bytes is not None and picked_bytes + len(raw) > max_bytes:
            truncated = True
            if picked:
                continue
            # Nothing fits yet and this line alone is over the cap: return its
            # start rather than the whole line, which can be megabytes long.
            raw = _utf8_prefix(raw, max_bytes)
            cut = True
        line = raw.decode("utf-8")
        picked_bytes += len(raw)
        if numbered:
            bare = line.rstrip("\r\n")
            picked.append(f"{total:>6}\t{bare}")
        else:
            picked.append(line)
        last = total

    # An empty file has no line 1, but asking for it is not an error.
    if start > max(total, 1):
        raise LineRangeError(
            f"line_start={start} is past the end of the file, which has {total} lines."
        )
    content = "\n".join(picked) if numbered else "".join(picked)
    return LineWindow(
        content=content,
        first=start,
        last=last,
        total=total,
        truncated=truncated,
        last_line_cut=cut,
    )


@dataclass(frozen=True)
class GrepResult:
    """What :func:`grep_lines` found.

    ``matches`` holds ``(line, columns)`` for at most ``max_matches`` matching
    lines, both 1-based, one column per occurrence (overlapping ones included).
    ``matching_lines`` and ``occurrences`` count every match in the lines that
    were scanned. ``complete`` is false when the deadline stopped the scan
    before the end of the file. ``content_truncated`` means ``content`` hit
    ``max_bytes``; ``lines_cut`` that at least one shown line was shortened;
    ``columns_cut`` that at least one line had more than ``max_columns``.
    """

    matches: list[tuple[int, list[int]]]
    content: str
    matching_lines: int
    occurrences: int
    lines_scanned: int
    complete: bool
    content_truncated: bool
    lines_cut: bool
    columns_cut: bool


def _columns(text: str, query: str, limit: int) -> tuple[list[int], int]:
    """The first ``limit`` 1-based start columns of ``query``, and the count of all."""
    columns = []
    count = 0
    i = text.find(query)
    while i != -1:
        count += 1
        if count <= limit:
            columns.append(i + 1)
        i = text.find(query, i + 1)
    return columns, count


def _strip_eol(raw: bytes) -> bytes:
    """Drop one ``\\n`` or ``\\r\\n``. A lone ``\\r`` is content, so it stays."""
    if raw.endswith(b"\r\n"):
        return raw[:-2]
    return raw.removesuffix(b"\n")


def _clip(text: str, focus: int, limit: int) -> str:
    """At most ``limit`` characters of ``text`` around index ``focus``, with
    ``…`` where something was cut."""
    start = max(0, min(focus - limit // 2, len(text) - limit))
    end = start + limit
    return ("…" if start else "") + text[start:end] + ("…" if end < len(text) else "")


class _Excerpt:
    """Numbered lines for :func:`grep_lines`, capped at ``max_bytes``."""

    def __init__(self, max_bytes: int, max_line_chars: int) -> None:
        self.max_bytes = max_bytes
        self.max_line_chars = max_line_chars
        self.out: list[str] = []
        self.size = 0
        self.last = 0
        self.truncated = False
        self.cut = False

    def show(self, num: int, text: str, focus: int = 0) -> None:
        if self.truncated:
            return
        if len(text) > self.max_line_chars:
            text = _clip(text, focus, self.max_line_chars)
            self.cut = True
        gap = "--\n" if self.last and num > self.last + 1 else ""
        entry = f"{gap}{num:>6}\t{text}\n"
        size = len(entry.encode())
        if self.size + size > self.max_bytes:
            self.truncated = True
            return
        self.out.append(entry)
        self.size += size
        self.last = num


def grep_lines(
    lines: Iterable[bytes],
    query: str,
    *,
    context: int,
    max_matches: int,
    max_bytes: int,
    max_line_chars: int,
    max_columns: int,
    deadline: float | None = None,
) -> GrepResult:
    """Find ``query`` literally (case, whitespace and punctuation kept) in the
    lines of a UTF-8 text file.

    Takes the file as an iterable of byte lines, like :func:`line_window`. Each
    line is matched without its line ending, so ``query`` must not contain one.
    ``content`` shows the matching lines with ``context`` lines around them,
    numbered the way ``line_window(numbered=True)`` numbers them, with ``--``
    between groups that are not adjacent. A shown line longer than
    ``max_line_chars`` is cut to a window around its first occurrence. At most
    ``max_columns`` columns are kept per line; ``occurrences`` still counts all.
    ``deadline`` is a :func:`time.monotonic` value checked every 1024 lines.

    Raises:
        UnicodeDecodeError: A line is not valid UTF-8. The search is then not
            known to be complete, so it is not reported as one.
    """
    matches: list[tuple[int, list[int]]] = []
    excerpt = _Excerpt(max_bytes, max_line_chars)
    before: deque[tuple[int, str]] = deque(maxlen=context)
    after_until = 0
    matching = occurrences = scanned = 0
    columns_cut = False
    complete = True

    for num, raw in enumerate(lines, start=1):
        # Checked every 1024 lines only: the download ceiling bounds what a few
        # huge lines between checks can cost.
        if deadline is not None and num % 1024 == 0 and time.monotonic() > deadline:
            complete = False
            break
        scanned = num
        # utf-8-sig on line 1 drops a byte-order mark, so columns count from
        # the first real character.
        text = _strip_eol(raw).decode("utf-8-sig" if num == 1 else "utf-8")
        columns, count = _columns(text, query, max_columns)
        if count:
            matching += 1
            occurrences += count
            columns_cut = columns_cut or count > len(columns)
        if count and len(matches) < max_matches:
            matches.append((num, columns))
            for line in before:
                excerpt.show(*line)
            before.clear()
            excerpt.show(num, text, columns[0] - 1)
            after_until = num + context
        elif num <= after_until:
            # A match past max_matches can show up here as context only.
            excerpt.show(num, text)
        else:
            before.append((num, text))

    return GrepResult(
        matches=matches,
        content="".join(excerpt.out),
        matching_lines=matching,
        occurrences=occurrences,
        lines_scanned=scanned,
        complete=complete,
        content_truncated=excerpt.truncated,
        lines_cut=excerpt.cut,
        columns_cut=columns_cut,
    )
