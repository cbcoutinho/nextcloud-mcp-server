"""Regex-based PII redaction for MCP tool results.

An LLM provider sees everything a tool returns. This module masks the
structured identifiers that regexes can recognise reliably (e-mail addresses,
phone numbers, IBANs, card numbers, Italian tax codes, IPv4 addresses) *before*
a result leaves the server, so the model never receives them.

It is deliberately small: stdlib only, no ML and no service to run. It is also
deliberately limited. A regex cannot find names, addresses or free-text
secrets, so this lowers exposure and does not guarantee anonymity. Checksummed
identifiers (IBAN, card, codice fiscale, partita IVA) are validated before they
are masked, which keeps false positives on ordinary numbers low.

Off by default; see ``PII_REDACTION`` in ``docs/configuration.md``.
"""

import json
import re
from collections.abc import Callable
from dataclasses import dataclass
from functools import lru_cache
from typing import Any

from mcp.types import CallToolResult, TextContent

__all__ = [
    "build_redactor",
    "BUILTIN_PATTERNS",
    "PIIConfigError",
    "Placeholders",
    "Redactor",
    "get_redactor",
    "redact_tool_result",
]


class PIIConfigError(ValueError):
    """Invalid PII redaction configuration (fail closed: refuse to start)."""


def _digits(text: str) -> str:
    return "".join(c for c in text if c.isdigit())


def _luhn(number: str) -> bool:
    total = 0
    for i, ch in enumerate(reversed(number)):
        d = int(ch)
        if i % 2 == 1:
            d *= 2
            if d > 9:
                d -= 9
        total += d
    return total % 10 == 0


def _valid_card(match: str) -> bool:
    digits = _digits(match)
    # A repeated single digit passes Luhn trivially but is never a real card.
    return 13 <= len(digits) <= 19 and _luhn(digits) and len(set(digits)) > 1


def _valid_iban(match: str) -> bool:
    iban = re.sub(r"\s", "", match).upper()
    if not 15 <= len(iban) <= 34:
        return False
    rearranged = iban[4:] + iban[:4]
    try:
        number = int("".join(str(int(c, 36)) for c in rearranged))
    except ValueError:
        return False
    return number % 97 == 1


_CF_ODD = dict(
    zip(
        "0123456789ABCDEFGHIJKLMNOPQRSTUVWXYZ",
        [1, 0, 5, 7, 9, 13, 15, 17, 19, 21, 1, 0, 5, 7, 9, 13, 15, 17, 19, 21]
        + [2, 4, 18, 20, 11, 3, 6, 8, 12, 14, 16, 10, 22, 25, 24, 23],
        strict=True,
    )
)
_CF_OMOCODIA = {c: str(i) for i, c in enumerate("LMNPQRSTUV")}


def _valid_codice_fiscale(match: str) -> bool:
    cf = match.upper()
    total = 0
    for i, ch in enumerate(cf[:15]):
        if i % 2 == 0:
            total += _CF_ODD[ch]
        else:
            total += int(ch) if ch.isdigit() else ord(ch) - ord("A")
    return cf[15] == chr(ord("A") + total % 26)


def _valid_partita_iva(match: str) -> bool:
    digits = _digits(match)
    if len(digits) != 11 or digits == "0" * 11:
        return False
    total = 0
    for i, ch in enumerate(digits[:10]):
        d = int(ch)
        if i % 2 == 1:
            d *= 2
            if d > 9:
                d -= 9
        total += d
    return (10 - total % 10) % 10 == int(digits[10])


def _valid_phone(match: str) -> bool:
    return 8 <= len(_digits(match)) <= 15


def _valid_ipv4(match: str) -> bool:
    return all(int(part) <= 255 for part in match.split("."))


@dataclass(frozen=True)
class _Pattern:
    regex: re.Pattern[str]
    validate: Callable[[str], bool] | None = None


# Order matters: longer / more specific identifiers first, so an IBAN is never
# half-eaten by the card or phone pattern. A masked span is replaced by a
# ``<anonymised_<name>_<n>>`` placeholder, which no later built-in pattern matches.
BUILTIN_PATTERNS: dict[str, _Pattern] = {
    "email": _Pattern(
        re.compile(r"[A-Za-z0-9._%+-]+@[A-Za-z0-9-]+(?:\.[A-Za-z0-9-]+)*\.[A-Za-z]{2,}")
    ),
    "iban": _Pattern(
        re.compile(
            r"(?<![A-Za-z0-9])[A-Z]{2}\d{2}(?: ?[A-Z0-9]{4}){2,7}(?: ?[A-Z0-9]{1,3})?(?![A-Za-z0-9])"
        ),
        _valid_iban,
    ),
    "credit_card": _Pattern(
        re.compile(r"(?<![\d-])\d(?:[ -]?\d){12,18}(?![\d-])"), _valid_card
    ),
    "codice_fiscale": _Pattern(
        re.compile(
            r"(?<![A-Za-z0-9])[A-Z]{6}[0-9LMNPQRSTUV]{2}[ABCDEHLMPRST]"
            r"[0-9LMNPQRSTUV]{2}[A-Z][0-9LMNPQRSTUV]{3}[A-Z](?![A-Za-z0-9])",
            re.IGNORECASE,
        ),
        _valid_codice_fiscale,
    ),
    "partita_iva": _Pattern(
        re.compile(r"(?<![\w.+-])(?:IT ?)?\d{11}(?![\w-])", re.IGNORECASE),
        _valid_partita_iva,
    ),
    "phone": _Pattern(
        re.compile(
            # International: +CC then 2-5 digit groups (E.164, loosely spaced).
            r"(?<![\w+/.-])\+\d{1,3}[ .-]?(?:\(?\d{1,4}\)?[ .-]?){2,5}\d(?![\w-])"
            # Italian: optional 0039 prefix, then a mobile (3xx, 9-10 digits)
            # or a landline (0 + area code) that is separated by a space,
            # dot or dash, so bare zero-padded ids are left alone.
            r"|(?<![\w+/.-])(?:0039[ .-]?)?(?:3\d{2}[ .-]?\d{3}[ .-]?\d{3,4}"
            r"|0\d{1,3}[ .-]\d{5,8}(?:[ .-]\d{1,4})?)(?![\w-])"
        ),
        _valid_phone,
    ),
    "ipv4": _Pattern(
        re.compile(r"(?<![\d.])(?:\d{1,3}\.){3}\d{1,3}(?![\d.])"), _valid_ipv4
    ),
}


class Placeholders:
    """Numbers the values masked within one tool result.

    The same value always gets the same placeholder (``<anonymised_email_1>``
    twice for the same address), so the model can still tell "same person" from
    "two people" without seeing either. Numbering restarts for every result:
    nothing is remembered between calls, and nothing is kept that could map a
    placeholder back to the original.
    """

    def __init__(self) -> None:
        self._numbers: dict[tuple[str, str], int] = {}
        self._counts: dict[str, int] = {}

    def token(self, name: str, value: str) -> str:
        # Case and separators are formatting, not identity.
        key = (name, re.sub(r"[\s.-]", "", value).lower())
        if key not in self._numbers:
            self._counts[name] = self._counts.get(name, 0) + 1
            self._numbers[key] = self._counts[name]
        return f"<anonymised_{name}_{self._numbers[key]}>"


class Redactor:
    """Applies a fixed, ordered list of patterns to strings."""

    def __init__(self, patterns: dict[str, _Pattern]) -> None:
        self._patterns = patterns

    def new_placeholders(self) -> Placeholders:
        return Placeholders()

    def redact_text(self, text: str, placeholders: Placeholders | None = None) -> str:
        ph = placeholders or Placeholders()
        for name, pat in self._patterns.items():

            def _sub(
                m: re.Match[str],
                name: str = name,
                validate: Callable[[str], bool] | None = pat.validate,
            ) -> str:
                value = m.group(0)
                if validate is not None and not validate(value):
                    return value
                return ph.token(name, value)

            text = pat.regex.sub(_sub, text)
        return text

    def redact_value(self, value: Any, placeholders: Placeholders | None = None) -> Any:
        """Redact every string inside a JSON-like value (keys are left alone)."""
        ph = placeholders or Placeholders()
        if isinstance(value, str):
            return self.redact_text(value, ph)
        if isinstance(value, list):
            return [self.redact_value(v, ph) for v in value]
        if isinstance(value, dict):
            return {k: self.redact_value(v, ph) for k, v in value.items()}
        return value


def _parse_names(raw: str) -> list[str]:
    return [n.strip().lower() for n in raw.split(",") if n.strip()]


def build_redactor(patterns: str = "", custom: str = "") -> Redactor:
    """Build a :class:`Redactor` from the two config strings.

    ``patterns`` is a comma-separated subset of :data:`BUILTIN_PATTERNS`
    (empty = all). ``custom`` is a JSON object ``{"name": "regex"}`` whose
    patterns run after the built-ins. Anything invalid raises
    :class:`PIIConfigError`: redaction is a protective control, so a typo must
    stop the server rather than silently disable it.
    """
    names = _parse_names(patterns) or list(BUILTIN_PATTERNS)
    if unknown := [n for n in names if n not in BUILTIN_PATTERNS]:
        raise PIIConfigError(
            f"PII_REDACTION_PATTERNS: unknown pattern(s) {', '.join(unknown)}; "
            f"valid: {', '.join(BUILTIN_PATTERNS)}"
        )
    selected = {n: BUILTIN_PATTERNS[n] for n in BUILTIN_PATTERNS if n in names}

    if custom.strip():
        try:
            extra = json.loads(custom)
        except ValueError as e:
            raise PIIConfigError(f"PII_REDACTION_CUSTOM is not valid JSON: {e}") from e
        if not isinstance(extra, dict) or not all(
            isinstance(k, str) and isinstance(v, str) for k, v in extra.items()
        ):
            raise PIIConfigError(
                'PII_REDACTION_CUSTOM must be a JSON object of {"name": "regex"} strings'
            )
        for name, regex in extra.items():
            if not re.fullmatch(r"[a-z0-9_]+", name):
                raise PIIConfigError(
                    f"PII_REDACTION_CUSTOM: name {name!r} must match [a-z0-9_]+"
                )
            if name in selected or name in BUILTIN_PATTERNS:
                raise PIIConfigError(
                    f"PII_REDACTION_CUSTOM: name {name!r} clashes with a built-in pattern"
                )
            try:
                selected[name] = _Pattern(re.compile(regex))
            except re.error as e:
                raise PIIConfigError(
                    f"PII_REDACTION_CUSTOM: invalid regex for {name!r}: {e}"
                ) from e
    return Redactor(selected)


@lru_cache(maxsize=4)
def _cached(patterns: str, custom: str) -> Redactor:
    return build_redactor(patterns, custom)


def get_redactor() -> Redactor | None:
    """The configured redactor, or ``None`` when ``PII_REDACTION`` is off."""
    from nextcloud_mcp_server.config import get_settings  # noqa: PLC0415

    settings = get_settings()
    if not settings.pii_redaction:
        return None
    return _cached(settings.pii_redaction_patterns, settings.pii_redaction_custom)


def redact_tool_result(result: Any, redactor: Redactor | None = None) -> Any:
    """Redact the text a ``MCPServer.call_tool`` result carries.

    Handles the mcp 2.x ``CallToolResult`` (text blocks and
    ``structured_content``) and the 1.x shapes (block list, or an
    ``(unstructured, structured)`` pair) that ``compact_tool_result`` also
    accepts. Image and embedded-resource blocks are not inspected.
    """
    redactor = redactor or get_redactor()
    if redactor is None:
        return result
    return _redact(result, redactor, redactor.new_placeholders())


def _redact(result: Any, redactor: Redactor, ph: Placeholders) -> Any:
    # One Placeholders for the whole result: text blocks and structured_content
    # carry the same data, so a value gets the same number in both.
    if isinstance(result, CallToolResult):
        update: dict[str, Any] = {
            "content": [_redact_block(b, redactor, ph) for b in result.content]
        }
        if result.structured_content is not None:
            update["structured_content"] = redactor.redact_value(
                result.structured_content, ph
            )
        return result.model_copy(update=update)
    if isinstance(result, tuple) and len(result) == 2:
        unstructured, structured = result
        return (
            _redact(unstructured, redactor, ph),
            redactor.redact_value(structured, ph),
        )
    if isinstance(result, list):
        return [_redact_block(b, redactor, ph) for b in result]
    return result


def _redact_block(block: Any, redactor: Redactor, ph: Placeholders) -> Any:
    if not isinstance(block, TextContent):
        return block
    text = redactor.redact_text(block.text, ph)
    return block if text == block.text else block.model_copy(update={"text": text})
