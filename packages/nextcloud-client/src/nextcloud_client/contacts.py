"""CardDAV client for NextCloud contacts operations."""

import logging
import os
import re
import traceback
import xml.etree.ElementTree as ET
from datetime import date
from typing import Any
from urllib.parse import unquote, urlparse

from pythonvCard4.vcard import Contact, escape_text, fold_line, unfold_lines

from .base import BaseNextcloudClient

logger = logging.getLogger(__name__)


# Canonical keys accepted by _build_contact_from_data. Callers normalise aliases
# (``phone``→``tel``, ``organization``→``org``, ``address``→``adr``) via
# _normalize_contact_data beforehand
# so the set never needs to list them.
_SUPPORTED_CONTACT_KEYS = frozenset(
    {
        "fn",
        "n",
        "email",
        "tel",
        "org",
        "note",
        "title",
        "nickname",
        "bday",
        "categories",
        "url",
        "adr",
    }
)

# vCard ADR components, in RFC 6350 §6.3.1 order.
_ADR_COMPONENTS = (
    "po_box",
    "extended",
    "street",
    "locality",
    "region",
    "postal_code",
    "country",
)
_PARAM_TOKEN = re.compile(r"[A-Za-z0-9-]+")


def _adr_entries(value: Any) -> list[dict[str, Any]]:
    """Normalise ``adr`` input into pythonvCard4's ``[{value, type}]`` shape.

    Accepts a dict keyed by ``_ADR_COMPONENTS`` plus an optional ``type`` (str or
    list), a raw ``"pobox;ext;street;locality;region;code;country"`` string
    (split on ``;`` as-is, like ``n``, so a component containing ``;`` or ``,``
    needs the dict form), or a list of either. Entries with no
    non-empty component are dropped. ``type`` is omitted when not given.
    """
    if value is None:
        return []
    items = value if isinstance(value, list) else [value]
    return [e for e in map(_adr_entry, items) if e is not None]


def _adr_entry(item: Any) -> dict[str, Any] | None:
    """One ``adr`` item to ``{value, type}``; ``None`` (logged) if unusable."""
    types: Any = None
    if isinstance(item, str):
        comps = item.split(";")
        if len(comps) > len(_ADR_COMPONENTS):
            # Shape only: address values are personal data.
            logger.warning("Truncating ADR string from %d to 7 components", len(comps))
    elif isinstance(item, dict):
        if unknown := set(item) - {*_ADR_COMPONENTS, "type"}:
            logger.warning("Ignoring unknown ADR keys: %s", sorted(unknown))
        comps = [_name_component_str(item.get(k) or "") for k in _ADR_COMPONENTS]
        types = item.get("type")
    else:
        logger.warning(
            "Ignoring ADR entry that is not a dict or str: %s", type(item).__name__
        )
        return None
    # Normalise CR here: pythonvCard4's escape_text (create path) escapes
    # only LF, so a bare CR was written raw and lost on read.
    comps = [c.replace("\r\n", "\n").replace("\r", "\n") for c in comps]
    comps = (comps + [""] * len(_ADR_COMPONENTS))[: len(_ADR_COMPONENTS)]
    if not any(c.strip() for c in comps):
        return None
    entry: dict[str, Any] = {"value": comps}
    if safe := _safe_param_tokens(types):
        entry["type"] = safe
    return entry


def _safe_param_tokens(types: Any) -> list[str]:
    """Keep only RFC 6350 param tokens, logging the rest.

    TYPE lands unescaped in the property head on both write paths, so a value
    like ``"work\\nEMAIL:x"`` would otherwise inject a line.
    """
    if types is None:
        return []
    # Only a str or a list/tuple is a TYPE value; anything else (5, True, a
    # dict, which would iterate its keys) is one rejected value, not a crash.
    candidates = list(types) if isinstance(types, (list, tuple)) else [types]
    safe: list[str] = []
    rejected: list[Any] = []
    for t in candidates:
        if isinstance(t, str) and _PARAM_TOKEN.fullmatch(t):
            safe.append(t)
        else:
            rejected.append(t)
    if rejected:
        # Count only: a rejected value is arbitrary caller input.
        logger.warning("Ignoring %d invalid ADR type value(s)", len(rejected))
    return safe


def _adr_line(entry: dict[str, Any]) -> str:
    params = f";TYPE={','.join(entry['type'])}" if entry.get("type") else ""
    comps = ";".join(_escape_n_component(c) for c in entry["value"])
    return f"ADR{params}:{comps}"


# vCard N components, in RFC 6350 §6.2.2 order.
_N_COMPONENTS = (
    "family_name",
    "given_name",
    "additional_names",
    "honorific_prefix",
    "honorific_suffix",
)


def _pop_name_parts(data: dict[str, Any]) -> dict[str, str]:
    """Pop structured-name input from ``data`` into ``{component: value}``.

    Accepts the flat keys in ``_N_COMPONENTS`` and/or ``n`` as a dict with those
    keys, a positional list, or a raw ``"Family;Given;Additional;Prefix;Suffix"``
    string (split on ``;`` as-is, not unescaped — use the flat keys for a
    component containing ``;``). Flat keys win over ``n``. Only components
    actually supplied are returned, so an update can change one part and keep
    the rest (issue #1749). ``None`` means "not supplied", not "clear it"; pass
    ``""`` to clear a component.
    """
    raw = data.pop("n", None)
    if isinstance(raw, str):
        raw = raw.split(";") if raw.strip() else None
    if isinstance(raw, list):
        raw = dict(zip(_N_COMPONENTS, raw))
    parts = (
        {k: v for k, v in raw.items() if k in _N_COMPONENTS}
        if isinstance(raw, dict)
        else {}
    )
    for key in _N_COMPONENTS:
        value = data.pop(key, None)
        if value is not None:
            parts[key] = value
    return {k: _name_component_str(v) for k, v in parts.items() if v is not None}


def _name_component_str(value: Any) -> str:
    """A list (e.g. several additional names) is space-joined."""
    if isinstance(value, list):
        return " ".join(str(v) for v in value if v)
    return str(value)


def _fn_from_name_parts(parts: dict[str, str]) -> str:
    """Derive a display name: prefix, given, additional, family, suffix."""
    order = (
        "honorific_prefix",
        "given_name",
        "additional_names",
        "family_name",
        "honorific_suffix",
    )
    return " ".join(parts[k] for k in order if parts.get(k))


def _escape_n_component(value: str) -> str:
    return escape_text(value.replace("\r\n", "\n").replace("\r", "\n"))


def _split_unescaped(value: str, sep: str = ";") -> list[str]:
    """Split a raw (still escaped) structured value on its unescaped ``sep``.

    Escape pairs are consumed whole, so ``\\\\;`` -- an escaped backslash, then
    a separator -- splits, while ``\\;`` does not. A ``(?<!\\);`` lookbehind
    gets the first case wrong and shifts every later component one slot.
    """
    comps: list[str] = []
    current: list[str] = []
    chars = iter(value)
    for char in chars:
        if char == "\\":
            current.append(char + next(chars, ""))
        elif char == sep:
            comps.append("".join(current))
            current = []
        else:
            current.append(char)
    comps.append("".join(current))
    return comps


def _unescape_component(component: str) -> str:
    """Single-pass vCard unescape (RFC 6350 §3.4).

    ``pythonvCard4.unescape_text`` chains ``replace`` calls, so it decodes an
    escaped backslash followed by ``n`` as a line break.
    """
    return re.sub(r"\\(.)", lambda m: "\n" if m[1] in "nN" else m[1], component)


def _merge_n_value(existing: str, parts: dict[str, str]) -> str:
    """Overwrite the supplied components of an existing raw N value.

    Existing components are split on unescaped ``;`` and kept verbatim (still
    escaped); supplied components are escaped and written in their slot.
    """
    comps = _split_unescaped(existing) if existing else []
    comps += [""] * (len(_N_COMPONENTS) - len(comps))
    for i, key in enumerate(_N_COMPONENTS):
        if key in parts:
            comps[i] = _escape_n_component(parts[key])
    return ";".join(comps)


def _normalize_contact_data(contact_data: dict[str, Any]) -> dict[str, Any]:
    """Map documented aliases to canonical keys.

    ``phone`` → ``tel``, ``organization`` → ``org``, ``address`` → ``adr``. A
    ``None`` value counts as not supplied. The canonical key wins if both
    are supplied, so callers who set ``tel`` don't lose it to a stray ``phone`` entry.
    Structured-name keys (``given_name``, ``family_name``, …, or ``n``) collapse
    into ``n`` as a ``{component: value}`` dict — see ``_pop_name_parts``.
    Returns a new dict — does not mutate the caller's argument.
    """
    normalised = dict(contact_data)
    name_parts = _pop_name_parts(normalised)
    if name_parts:
        normalised["n"] = name_parts
    for alias, canonical in (
        ("phone", "tel"),
        ("organization", "org"),
        ("address", "adr"),
    ):
        # ``None`` = not supplied (as for name parts): an update keeps the
        # property, and a ``None`` canonical key doesn't shadow its alias.
        if normalised.get(canonical) is None:
            normalised.pop(canonical, None)
            if normalised.get(alias) is not None:
                normalised[canonical] = normalised[alias]
        normalised.pop(alias, None)
    if "adr" in normalised:
        # Parsed once here; both write paths consume ``adr`` as ready entries.
        raw_adr = normalised["adr"]
        normalised["adr"] = _adr_entries(raw_adr)
        if raw_adr != [] and not normalised["adr"]:
            # Only a literal ``[]`` clears addresses on update. Input that yields
            # no entry (all empty, misspelled keys) is far likelier a mistake.
            logger.warning(
                "Ignoring adr with no usable address (%s)", type(raw_adr).__name__
            )
            del normalised["adr"]
    unknown = set(normalised) - _SUPPORTED_CONTACT_KEYS
    if unknown:
        # Warning, not debug: a dropped key is otherwise invisible (GH #1814).
        logger.warning("Ignoring unknown contact_data keys: %s", sorted(unknown))
        for key in unknown:
            del normalised[key]
    return normalised


def _wrap_contact_field(
    value: str | dict[str, Any] | list[str | dict[str, Any]] | None,
) -> list[dict[str, Any]]:
    """Normalize an email/tel input into pythonvCard4's list-of-dicts shape.

    Accepts a plain string, a dict already in ``{value, type}`` form, or a list of
    either. Empty strings and dicts without a ``value`` key are dropped. Always
    returns a list (possibly empty).
    """
    if value is None or value == "":
        return []
    items = value if isinstance(value, list) else [value]
    out: list[dict[str, Any]] = []
    for item in items:
        if isinstance(item, dict) and item.get("value"):
            types = item.get("type") or ["HOME"]
            # Wrap a bare string so ``list("WORK")`` doesn't iterate it into
            # ``["W", "O", "R", "K"]`` — same char-iteration footgun this whole
            # helper exists to avoid for the outer ``value``.
            if isinstance(types, str):
                types = [types]
            out.append({"value": item["value"], "type": list(types)})
        elif isinstance(item, str) and item:
            out.append({"value": item, "type": ["HOME"]})
    return out


def _as_str_list(value: str | list[str]) -> list[str]:
    """Wrap a bare string in a list. Does NOT split on commas.

    Used for ORG/NICKNAME/URL where commas are part of the value (e.g.
    ``"Smith, Jones & Associates"``) and only the list wrapper is needed to
    prevent pythonvCard4 from iterating the string character-by-character.
    """
    return value if isinstance(value, list) else [value]


def _split_categories(value: str | list[str]) -> list[str]:
    """Normalise CATEGORIES input: a comma-separated string is split into a list.

    Unlike ORG/NICKNAME, CATEGORIES is canonically comma-separated in vCards
    (``CATEGORIES:a,b,c``) so splitting a bare string is the expected shape.
    Lists pass through unchanged — callers that already provide ``["a,b"]`` keep
    their exact item, no double-splitting.
    """
    if isinstance(value, list):
        return value
    return [item.strip() for item in value.split(",") if item.strip()]


def _parse_bday(value: str | date | None) -> date | None:
    """Parse a BDAY input to a ``date``. Logs and returns ``None`` if unparseable.

    Shared by the create path (``_build_contact_from_data``) and the update path
    (``_merge_vcard_properties``) so a non-ISO BDAY is rejected consistently
    instead of being written raw on update.
    """
    if value is None or value == "":
        return None
    if isinstance(value, date):
        return value
    if isinstance(value, str):
        try:
            return date.fromisoformat(value)
        except ValueError:
            # Not the value itself: a birthday is personal data.
            logger.warning("Ignoring non-ISO bday value (expected YYYY-MM-DD)")
    return None


def _first_custom(custom: dict[str, str | list[str]], key: str) -> str | None:
    """Return the first raw value pythonvCard4 stashed in ``custom[key]``.

    The library has no typed parser for ORG / TITLE / unencoded PHOTO, so they
    end up in ``Contact.custom`` keyed by property name. The library's typeshed
    declares the values as ``str | list[str]`` even though the current parser
    always appends to a list — accept both shapes so we don't break on a future
    library version that switches to bare strings. Returns ``None`` when the
    key is absent or the value is empty.
    """
    values = custom.get(key)
    if isinstance(values, list):
        return values[0] if values else None
    if isinstance(values, str):
        return values or None
    return None


def _split_property_head(line: str) -> tuple[str, str]:
    """Split a logical vCard line into its group prefix and upper-cased name.

    ``FN:Alice``                   -> ``("", "FN")``
    ``email;TYPE=WORK:a@b``        -> ``("", "EMAIL")``
    ``item1.URL:https://x``        -> ``("item1.", "URL")``

    Property names are case-insensitive per RFC 6350 §3.3, and Apple-produced
    cards group related properties (``item1.URL`` + ``item1.X-ABLabel``). Matching
    on the raw text missed both shapes, so a lower-cased ``fn:`` or a grouped
    ``item1.EMAIL:`` was treated as unknown — preserved verbatim *and* then
    duplicated by the add-new loop. The group prefix is returned so a rewritten
    line can keep it and stay attached to its ``X-ABLabel``.
    """
    head = line.split(":", 1)[0].split(";", 1)[0]
    group, sep, name = head.rpartition(".")
    return group + sep, name.upper()


def _existing_parameters(line: str) -> str:
    """Return a logical line's parameter section verbatim, including the leading ``;``.

    ``EMAIL;PREF=1;TYPE=work:a@b`` -> ``";PREF=1;TYPE=work"``
    ``item1.EMAIL:a@b``            -> ``""``

    Copying the whole section rather than re-deriving a single ``TYPE=`` value
    preserves *every* parameter on a rewritten line. The previous approach
    reconstructed the line as ``EMAIL;TYPE=<value>:``, which silently dropped any
    other parameter — ``PREF``, ``X-ABLabel``, ``CHARSET`` — and dropped ``TYPE``
    itself whenever it was not the parameter being matched. Verbatim copying also
    sidesteps casing entirely: no case-insensitive search, so no dependence on
    ``str.upper()`` being length-preserving (it isn't — ``"ß".upper() == "SS"``).

    Known limitation, unchanged from the original: the value separator is taken
    as the first ``:``, so a quoted parameter value containing a colon
    (``TYPE="a:b"``, legal per RFC 6350 §3.3) would split early. No producer we
    have seen emits one.
    """
    head, separator, _ = line.partition(":")
    if not separator:
        return ""
    param_start = head.find(";")
    return head[param_start:] if param_start != -1 else ""


# Properties pythonvCard4 stashes in ``Contact.custom`` that the projection
# already surfaces under their own key. Everything else in ``custom`` is a
# genuine extension (``X-*``) and is passed through. PHOTO is excluded
# deliberately: it is already returned as ``photo``, and re-emitting a base64
# image per contact would roughly double every list_contacts response.
_CUSTOM_KEYS_ALREADY_SURFACED = frozenset({"FN", "N", "ORG", "TITLE", "PHOTO"})


def _custom_extras(custom: dict[str, str | list[str]]) -> dict[str, str | list[str]]:
    """Return the ``X-*`` extensions from ``Contact.custom``, minus duplicates."""
    return {
        key: value
        for key, value in custom.items()
        if key.upper() not in _CUSTOM_KEYS_ALREADY_SURFACED
    }


def _exc_summary(exc: BaseException) -> str:
    """Exception class and raising frame, without the message.

    Contact data is personal data and must not reach the logs. pythonvCard4's
    parse errors carry the offending value in their message (``date.fromisoformat``
    -> ``Invalid isoformat string: '<the birthday>'``), so log handlers around
    vCard parsing use this instead of ``exc_info=True``.
    """
    frames = traceback.extract_tb(exc.__traceback__)
    last = frames[-1] if frames else None
    where = f" at {os.path.basename(last.filename)}:{last.lineno}" if last else ""
    return f"{type(exc).__name__}{where}"


def _parses_alone(line: str) -> bool:
    # Relies on from_vcard ignoring BEGIN/END/VERSION and taking the first FN,
    # so structural lines probe clean. If a future release validates the
    # envelope, every line "fails", the retry raises, and callers fall back to
    # the pre-#1551 empty projection — degraded, never crashed.
    try:
        Contact.from_vcard(f"FN:x\n{line}")
    except Exception:
        return False
    return True


def _parse_vcard(vcard_text: str) -> Contact:
    """Parse a vCard, dropping only the properties pythonvCard4 chokes on.

    The library raises on shapes real servers store — a reduced-form
    ``BDAY:--1226`` (issue #1551), a vCard 3.0 ``GEO:lat,lon`` — and a raise
    loses every field of the contact. On failure, retry without the lines that
    fail in isolation, so the contact keeps its name, phone and email.
    """
    lines = unfold_lines(vcard_text.splitlines())
    try:
        contact = Contact.from_vcard(vcard_text)
    except Exception:
        dropped = [line for line in lines if not _parses_alone(line)]
        if not dropped:
            raise
        logger.warning(
            "Dropped unparseable vCard properties: %s",
            [line.split(":", 1)[0] for line in dropped],
        )
        lines = [line for line in lines if line not in dropped]
        contact = Contact.from_vcard("\n".join(lines))
    _resplit_structured(contact, lines)
    return contact


#: Structured properties pythonvCard4 splits, and the separator it splits on.
#: NICKNAME is ``,``-separated in RFC 6350; ``;`` matches what the library writes.
_STRUCTURED_SEPARATORS = {"N": ";", "ADR": ";", "NICKNAME": ";", "CATEGORIES": ","}


def _resplit_structured(contact: Contact, lines: list[str]) -> None:
    """Re-split N, ADR, NICKNAME and CATEGORIES from their raw lines.

    ponytail: workaround for pythonvCard4 <= 0.2.0, whose ``from_vcard``
    unescapes these values *before* splitting them, so an escaped separator
    inside one component (``N:Doe\\;Jr;John``) splits it and shifts every later
    field. Remove this, and its call in ``_parse_vcard``, once a pythonvCard4
    release ships https://github.com/sharf-shawon/pythonvCard4/pull/6, and raise
    the dependency floor to that release.

    Mirrors which line the library keeps: the first N, the last NICKNAME and
    CATEGORIES, and every ADR in order, so ``contact.adr`` keeps its TYPEs.
    """
    adr_entries = iter(contact.adr)
    n_done = False
    for line in lines:
        key, colon, raw = line.partition(":")
        name = key.split(";", 1)[0].upper()
        sep = _STRUCTURED_SEPARATORS.get(name)
        if not colon or sep is None:
            continue
        comps = [_unescape_component(c) for c in _split_unescaped(raw, sep)]
        if name == "N" and not n_done:
            contact.n, n_done = comps, True
        elif name == "ADR":
            entry = next(adr_entries, None)
            if entry is not None:
                entry["value"] = comps
        elif name == "NICKNAME":
            contact.nickname = comps
        elif name == "CATEGORIES":
            contact.categories = comps


def _project_contact(contact: Contact) -> dict[str, Any]:
    """Project a parsed vCard into the flat dict the server layer maps to a model.

    Single projection point shared by ``list_contacts`` and ``update_contact`` so
    the read-after-write shape cannot drift from the read shape.

    pythonvCard4's parser has no branch for ORG / TITLE — they fall through into
    ``contact.custom`` as a list of raw values. PHOTO only gets typed-parsed when
    the line carries an ``ENCODING=`` parameter; otherwise it lands in ``custom``
    too. Pull them out here so the read side surfaces what the write side
    persisted (issue #716 follow-up).
    """
    return {
        "fullname": contact.fn,
        "nickname": contact.nickname,
        "birthday": contact.bday.isoformat()
        if isinstance(contact.bday, date)
        else contact.bday,
        "email": contact.email,
        "tel": contact.tel,
        "org": _first_custom(contact.custom, "ORG"),
        "title": _first_custom(contact.custom, "TITLE"),
        "note": contact.note,
        "url": contact.url,
        "categories": contact.categories,
        "photo": contact.photo_data or _first_custom(contact.custom, "PHOTO"),
        # ADR and N are parsed by the library but were never projected, so the
        # model's ``addresses`` list was declared and permanently empty and
        # ``given_name``/``family_name`` were never populated.
        "adr": contact.adr,
        "n": contact.n,
        "custom": _custom_extras(contact.custom),
    }


def _safe_vcard_value(value: Any) -> Any:
    """Escape newlines in a value so it can't inject additional vCard properties.

    Per RFC 6350 §3.4 newlines inside a property value are encoded as ``\\n``.
    Unfolding this on the read side is pythonvCard4's job; we only need to make
    sure ``contact_data`` strings don't terminate the line on the way out.
    """
    if isinstance(value, str):
        return value.replace("\r\n", "\\n").replace("\n", "\\n").replace("\r", "\\n")
    return value


def _build_contact_from_data(contact_data: dict[str, Any], uid: str) -> Contact:
    """Build a pythonvCard4 Contact from an MCP ``contact_data`` dict.

    Maps every key documented on ``nc_contacts_create_contact`` onto the underlying
    library, normalising shapes (list/str) to avoid pythonvCard4's char-by-char
    iteration of bare strings — see issue #716.

    Callers must pre-normalise aliases via ``_normalize_contact_data`` before
    invoking this helper; it assumes canonical keys only.
    """
    data = contact_data
    name_parts = data.get("n") or {}
    fn = data.get("fn") or _fn_from_name_parts(name_parts)

    if not fn:
        logger.warning(
            "contact_data missing required 'fn' field; pythonvCard4 may reject or "
            "produce an invalid vCard"
        )

    # N is always written (empty components when none were given): vCard 3.0
    # requires it and clients sort by it. No splitting of ``fn`` — that guesses
    # wrong on titles and particles ("Dr. Jane van Doe"), see issue #1749.
    kwargs: dict[str, Any] = {
        "fn": fn,
        "uid": uid,
        "n": [name_parts.get(k, "") for k in _N_COMPONENTS],
    }

    emails = _wrap_contact_field(data.get("email"))
    if emails:
        kwargs["email"] = emails

    tels = _wrap_contact_field(data.get("tel"))
    if tels:
        kwargs["tel"] = tels

    if data.get("org"):
        kwargs["org"] = _as_str_list(data["org"])

    if data.get("note"):
        kwargs["note"] = data["note"]

    if data.get("title"):
        kwargs["title"] = data["title"]

    if data.get("nickname"):
        kwargs["nickname"] = _as_str_list(data["nickname"])

    if data.get("categories"):
        kwargs["categories"] = _split_categories(data["categories"])

    if data.get("url"):
        kwargs["url"] = _as_str_list(data["url"])

    bday = _parse_bday(data.get("bday"))
    if bday is not None:
        kwargs["bday"] = bday

    if data.get("adr"):
        kwargs["adr"] = data["adr"]  # already entries, see _normalize_contact_data

    # kwargs built dynamically from contact_data; pythonvCard4's Contact typeshed
    # has specific typed params and doesn't accept **dict[str, Any].
    return Contact(**kwargs)  # type: ignore[arg-type]


class ContactsClient(BaseNextcloudClient):
    """Client for NextCloud CardDAV contact operations."""

    app_name = "contacts"

    def _get_carddav_base_path(self) -> str:
        """Helper to get the base CardDAV path for contacts."""
        return f"/remote.php/dav/addressbooks/users/{self._principal_or_username()}"

    async def _list_object_names(self, addressbook: str) -> list[str]:
        """Return the CardDAV object filenames stored in ``addressbook``.

        A lightweight ``PROPFIND`` (Depth: 1, ``getetag`` only) over the
        collection. The DAV object filename is independent of the vCard's
        internal ``UID`` and is *not* guaranteed to be ``<uid>.vcf`` — see
        issue #874 — so callers that need to address a specific object must
        discover its real name rather than constructing one.
        """
        await self._ensure_principal_id()
        carddav_path = self._get_carddav_base_path()
        propfind_body = """<?xml version="1.0" encoding="utf-8"?>
        <d:propfind xmlns:d="DAV:"><d:prop><d:getetag/></d:prop></d:propfind>"""
        headers = {
            "Depth": "1",
            "Content-Type": "application/xml",
            "Accept": "application/xml",
        }
        response = await self._make_request(
            "PROPFIND",
            f"{carddav_path}/{addressbook}",
            content=propfind_body,
            headers=headers,
        )

        ns = {"d": "DAV:"}
        root = ET.fromstring(response.content)
        names: list[str] = []
        for response_elem in root.findall(".//d:response", ns):
            href = response_elem.find(".//d:href", ns)
            if href is None or not href.text:
                continue
            # The collection itself is reported with a trailing slash; skip it
            # so only contact objects remain. The guard means href.text never
            # ends with "/" below, so the bare split is sufficient.
            if href.text.endswith("/"):
                continue
            names.append(href.text.split("/")[-1])
        return names

    async def _resolve_object_name(self, addressbook: str, uid: str) -> str | None:
        """Map a surfaced contact id back to its real CardDAV object filename.

        ``list_contacts`` surfaces ``vcard_id`` with a trailing ``.vcf`` suffix
        stripped, so reverse that transform here: return the object whose
        filename reduces to ``uid``. The conventional ``<uid>.vcf`` is
        preferred when present (deterministic for the common case), otherwise
        the first matching name is returned. ``None`` when no object matches.
        """
        candidates = [
            name
            for name in await self._list_object_names(addressbook)
            if name.removesuffix(".vcf") == uid
        ]
        if not candidates:
            return None
        conventional = f"{uid}.vcf"
        return conventional if conventional in candidates else candidates[0]

    async def list_addressbooks(self):
        """List all available addressbooks for the user."""

        await self._ensure_principal_id()
        carddav_path = self._get_carddav_base_path()

        propfind_body = """<?xml version="1.0" encoding="utf-8"?>
        <d:propfind xmlns:d="DAV:" xmlns:cs="http://calendarserver.org/ns/">
            <d:prop>
                <d:displayname/>
                <d:getctag />
            </d:prop>
        </d:propfind>"""

        headers = {
            # "Depth": "0",
            "Content-Type": "application/xml",
            "Accept": "application/xml",
        }

        response = await self._make_request(
            "PROPFIND", carddav_path, content=propfind_body, headers=headers
        )

        ns = {"d": "DAV:"}

        # logger.info(response.content)
        root = ET.fromstring(response.content)
        addressbooks = []
        for response_elem in root.findall(".//d:response", ns):
            href = response_elem.find(".//d:href", ns)
            if href is None:
                continue

            href_text = href.text or ""
            if not href_text.endswith("/"):
                continue  # Skip non-addressbook resources

            # Skip the addressbook home collection itself. Compare the full
            # path rather than the last segment so an addressbook whose URI
            # equals the principal/username is still listed (GH #1998).
            # Match as a path suffix so subdirectory installs, absolute URLs
            # and percent-encoded principals are handled too.
            href_path = unquote(urlparse(href_text).path).rstrip("/")
            if href_path.endswith(carddav_path):
                continue

            # Extract addressbook name from href
            addressbook_name = href_text.rstrip("/").split("/")[-1]
            if not addressbook_name:
                continue

            # Get properties
            propstat = response_elem.find(".//d:propstat", ns)
            if propstat is None:
                continue

            prop = propstat.find(".//d:prop", ns)
            if prop is None:
                continue

            displayname_elem = prop.find(".//d:displayname", ns)
            displayname = (
                displayname_elem.text
                if displayname_elem is not None
                else addressbook_name
            )

            getctag_elem = prop.find(".//d:getctag", ns)
            getctag = getctag_elem.text if getctag_elem is not None else None

            addressbooks.append(
                {
                    "name": addressbook_name,
                    "display_name": displayname,
                    "getctag": getctag,
                }
            )

        logger.debug("Found %s addressbooks", len(addressbooks))
        return addressbooks

    async def create_addressbook(
        self, *, name: str, display_name: str
    ) -> dict[str, Any]:
        """Create an addressbook and return supplied metadata without re-fetching."""
        await self._ensure_principal_id()
        carddav_path = self._get_carddav_base_path()
        url = f"{carddav_path}/{name}/"

        prop_body = f"""<?xml version="1.0" encoding="utf-8"?>
        <d:mkcol xmlns:d="DAV:" xmlns:c="urn:ietf:params:xml:ns:carddav">
            <d:set>
                <d:prop>
                    <d:resourcetype>
                        <d:collection/>
                        <c:addressbook/>
                    </d:resourcetype>
                    <d:displayname>{display_name}</d:displayname>
                </d:prop>
            </d:set>
        </d:mkcol>"""

        headers = {
            "Content-Type": "application/xml",
        }

        response = await self._make_request(
            "MKCOL", url, content=prop_body, headers=headers
        )
        return {
            "addressbook": {"uri": name, "displayname": display_name},
            "status_code": response.status_code,
        }

    async def delete_addressbook(self, *, name: str) -> dict[str, Any]:
        """Delete an addressbook and return a receipt after the DELETE succeeds."""
        await self._ensure_principal_id()
        carddav_path = self._get_carddav_base_path()
        url = f"{carddav_path}/{name}/"
        response = await self._make_request("DELETE", url)
        return {"deleted_name": name, "status_code": response.status_code}

    async def create_contact(
        self, *, addressbook: str, uid: str, contact_data: dict[str, Any]
    ) -> dict[str, Any]:
        """Create a contact and return mutation metadata without a read-after-write."""
        await self._ensure_principal_id()
        carddav_path = self._get_carddav_base_path()
        url = f"{carddav_path}/{addressbook}/{uid}.vcf"

        # Normalise aliases here so the helper's invariant (canonical keys only) holds.
        contact_data = _normalize_contact_data(contact_data)
        vcard = _build_contact_from_data(contact_data, uid).to_vcard()

        headers = {
            "Content-Type": "text/vcard; charset=utf-8",
            "If-None-Match": "*",
        }

        response = await self._make_request("PUT", url, content=vcard, headers=headers)
        return {
            "uid": uid,
            "addressbook": addressbook,
            "status_code": response.status_code,
            "etag": response.headers.get("etag"),
        }

    async def delete_contact(self, *, addressbook: str, uid: str) -> dict[str, Any]:
        """Delete a contact regardless of its CardDAV object filename.

        The object filename is independent of the vCard ``UID`` and may lack a
        ``.vcf`` extension (e.g. the stock ``default`` sample contact), so the
        real object name is resolved before deleting rather than assuming
        ``<uid>.vcf`` (issue #874). Falls back to the conventional name when no
        object matches so a genuinely missing contact still surfaces a 404.
        Returns mutation metadata only after the DELETE succeeds.
        """
        await self._ensure_principal_id()
        carddav_path = self._get_carddav_base_path()
        object_name = await self._resolve_object_name(addressbook, uid) or f"{uid}.vcf"
        url = f"{carddav_path}/{addressbook}/{object_name}"
        response = await self._make_request("DELETE", url)
        return {
            "deleted_uid": uid,
            "addressbook": addressbook,
            "status_code": response.status_code,
        }

    async def update_contact(
        self,
        *,
        addressbook: str,
        uid: str,
        contact_data: dict[str, Any],
        etag: str = "",
    ) -> dict[str, Any]:
        """Update an existing contact while preserving all existing properties.

        The existing vCard is **always** fetched and merged into. Previously the
        fetch was skipped whenever the caller supplied an ``etag``, so the
        concurrency-correct call silently fell through to a rebuild from the
        handful of supported keys — destroying PHOTO, ADR, N, X-*, IMPP, GEO and
        REV. There is no rebuild path any more: if the existing card cannot be
        read, this raises rather than replacing it with a synthesised one.

        Returns the same shape as one ``list_contacts`` entry, carrying the new
        ETag so callers can chain updates without a re-read. ``getetag`` is an
        empty string when the server omitted the header from the PUT response
        (some proxies strip it); chaining then requires a fresh read first.

        Failures before the PUT raise. Failures *after* it do not: once the write
        has landed, an error building the response projection would misreport a
        successful update, so ``contact`` degrades to ``{}`` and the raw
        ``addressdata`` plus the new ETag are still returned.
        """
        await self._ensure_principal_id()
        carddav_path = self._get_carddav_base_path()
        # Resolve the real object filename (may differ from ``<uid>.vcf``) so the
        # GET and the PUT target the same resource — see issue #874.
        object_name = await self._resolve_object_name(addressbook, uid) or f"{uid}.vcf"
        url = f"{carddav_path}/{addressbook}/{object_name}"

        contact_data = _normalize_contact_data(contact_data)

        # Always read the current card: it is the only source of the properties
        # this method has no vocabulary for. A failure here propagates — a raised
        # error is recoverable, a silent rebuild is not.
        raw_vcard_content, current_etag = await self._fetch_raw_vcard(
            addressbook, object_name
        )
        # The caller's etag wins: it is their concurrency assertion, and honouring
        # the freshly-read one instead would defeat the check they asked for.
        if not etag:
            etag = current_etag

        vcard_content = self._merge_vcard_properties(raw_vcard_content, contact_data)

        headers = {
            "Content-Type": "text/vcard; charset=utf-8",
        }
        if etag:
            headers["If-Match"] = etag

        response = await self._make_request(
            "PUT", url, content=vcard_content, headers=headers
        )

        # Re-parse the card we just wrote rather than issuing a second GET.
        #
        # Deliberately fail-open, unlike every other error path in this method:
        # the PUT has already landed, so raising here would report a *successful*
        # write as a failure and invite a pointless — possibly destructive —
        # retry. The contract this method exists to protect ("never silently lose
        # data") is already satisfied at this point; only the convenience
        # projection is at risk. The caller still gets the new ETag and the full
        # ``addressdata``, so nothing is withheld.
        try:
            contact_projection = _project_contact(_parse_vcard(vcard_content))
        except Exception as exc:
            # Broad by intent: pythonvCard4 is third-party and its parse failure
            # modes aren't enumerable. Whatever it raises, the write stands.
            # _exc_summary, not logger.exception: the message carries card data.
            # Warning, not error: the write itself succeeded.
            logger.warning(
                "Contact %s was updated successfully but the written vCard could "
                "not be re-parsed for the response projection (%s); returning the "
                "raw card and ETag instead",
                uid,
                _exc_summary(exc),
            )
            contact_projection = {}

        return {
            "vcard_id": object_name.removesuffix(".vcf"),
            "object_path": url,
            "object_name": object_name,
            "getetag": response.headers.get("etag", ""),
            "contact": contact_projection,
            "addressdata": vcard_content,
        }

    async def list_contacts(self, *, addressbook: str):
        """List all available contacts for addressbook."""

        await self._ensure_principal_id()
        carddav_path = self._get_carddav_base_path()

        report_body = """<?xml version="1.0" encoding="utf-8"?>
        <card:addressbook-query xmlns:d="DAV:" xmlns:card="urn:ietf:params:xml:ns:carddav">
            <d:prop>
                <d:getetag />
                <card:address-data />
            </d:prop>
        </card:addressbook-query>"""

        headers = {
            "Depth": "1",
            "Content-Type": "application/xml",
            "Accept": "application/xml",
        }

        response = await self._make_request(
            "REPORT",
            f"{carddav_path}/{addressbook}",
            content=report_body,
            headers=headers,
            # Full vCards (photos included) for the whole address book, on
            # purpose; a partial list would be wrong. Unbounded until paged.
            max_response_bytes=None,
        )

        ns = {"d": "DAV:", "card": "urn:ietf:params:xml:ns:carddav"}

        # logger.info(response.text)
        root = ET.fromstring(response.content)
        contacts = []
        for response_elem in root.findall(".//d:response", ns):
            href = response_elem.find(".//d:href", ns)
            if href is None:
                logger.info("Skip missing href")
                continue

            href_text = href.text or ""
            # logger.info("Href text: %s", href_text)
            # if not href_text.endswith("/"):
            # logger.info("# Skip non-addressbook resources")
            # continue

            # The real CardDAV object: its full DAV path and bare filename. The
            # filename is independent of the vCard UID and may lack a ``.vcf``
            # extension, so preserve it verbatim for callers that need to
            # address the object reliably (issue #874).
            object_path = href_text
            object_name = href_text.rstrip("/").split("/")[-1]
            if not object_name:
                logger.info("Skip missing vcard_id")
                continue
            # ``vcard_id`` keeps the historical ``.vcf``-stripped form for
            # backward compatibility with callers that use it as the contact id.
            # Must use the same trailing-suffix strip as ``_resolve_object_name``
            # so the surface-then-resolve round-trip stays lossless (issue #874).
            vcard_id = object_name.removesuffix(".vcf")

            # Get properties
            propstat = response_elem.find(".//d:propstat", ns)
            if propstat is None:
                logger.info("Skip missing propstat")
                continue

            prop = propstat.find(".//d:prop", ns)
            if prop is None:
                logger.info("Skip missing prop")
                continue

            getetag_elem = prop.find(".//d:getetag", ns)
            getetag = getetag_elem.text if getetag_elem is not None else None

            addressdata_elem = prop.find(".//card:address-data", ns)
            addressdata = (
                addressdata_elem.text if addressdata_elem is not None else None
            )
            if addressdata is None:
                logger.info("Skip missing addressdata")
                continue

            # Isolate the parse per contact. pythonvCard4 raises on shapes real
            # servers store — e.g. a vCard 3.0 ``GEO:lat,lon`` (RFC 2426 uses a
            # comma; the library splits on ";"). Unguarded, one such contact made
            # the entire addressbook unlistable. Degrade to the raw card instead:
            # ``addressdata`` still carries everything, so the caller loses the
            # parsed convenience fields for that one contact, not the listing.
            try:
                contact_projection = _project_contact(_parse_vcard(addressdata))
            except Exception as exc:
                # _exc_summary, not exc_info: the message carries card data.
                logger.warning(
                    "Could not parse vCard for %s in addressbook %s (%s); returning "
                    "it with raw addressdata only",
                    object_name,
                    addressbook,
                    _exc_summary(exc),
                )
                contact_projection = {}

            contacts.append(
                {
                    "vcard_id": vcard_id,
                    "object_path": object_path,
                    "object_name": object_name,
                    "getetag": getetag,
                    "contact": contact_projection,
                    "addressdata": addressdata,
                }
            )

        logger.debug("Found %s contacts", len(contacts))
        return contacts

    async def _fetch_raw_vcard(
        self, addressbook: str, object_name: str
    ) -> tuple[str, str]:
        """Fetch raw vCard content + etag for an already-resolved object name.

        Callers that only have a surfaced ``uid`` (not the real object name)
        must resolve it first via ``_resolve_object_name`` — see issue #874.
        ``update_contact`` does exactly that and passes the resolved name here.
        """
        await self._ensure_principal_id()
        carddav_path = self._get_carddav_base_path()
        url = f"{carddav_path}/{addressbook}/{object_name}"

        try:
            response = await self._make_request("GET", url)
            etag = response.headers.get("etag", "")
            return response.text, etag
        except Exception as e:
            logger.error("Error getting raw vCard for %s: %s", object_name, e)
            raise

    def _merge_vcard_properties(
        self, raw_vcard: str, contact_data: dict[str, Any]
    ) -> str:
        """Merge new contact data into existing raw vCard while preserving all properties.

        The card's own ``UID`` line is carried through from ``raw_vcard`` like any
        other unrecognised property, so no ``uid`` argument is needed. (One used to
        be required solely by the removed rebuild fallback.)

        Limitation: dict / list-form ``email`` and ``tel`` inputs are not applied
        by this text-merge path. Existing EMAIL/TEL lines are preserved unchanged,
        and no new lines are written for the dict/list inputs. Pass plain strings
        to update EMAIL/TEL here, or recreate via ``create_contact`` for full
        multi-entry support with TYPE annotations.

        Unrecognised properties are copied through verbatim, but a property this
        method *rewrites* is re-emitted with its name upper-cased — a lower-cased
        ``fn:`` comes back as ``FN:``. Property names are case-insensitive per
        RFC 6350 §3.3 so this is semantically identical, but it is a visible
        formatting change and the only place the "preserve exact formatting"
        intent above does not hold literally. Group prefixes and the whole
        parameter section are copied verbatim.

        Raises on any merge failure rather than substituting a synthesised card.
        This function previously caught every exception and returned a four-line
        vCard built from ``fn``/``email``/``tel``, which silently destroyed PHOTO,
        ADR, N, X-* and every other property while reporting success. A raised
        error is recoverable; a silent rebuild is not.
        """
        # Surface dict/list email/tel up front rather than silently no-op in the
        # add-new loop below (where the isinstance(value, str) guard skips them).
        for _key in ("email", "tel"):
            _value = contact_data.get(_key)
            if _value is not None and not isinstance(_value, str):
                logger.warning(
                    "update_contact: %s (a %s, dict/list shape) is not applied via "
                    "the text-merge update path; existing %s lines are preserved "
                    "unchanged. Use a plain string to update %s here, or recreate "
                    "via create_contact for multi-entry support.",
                    _key,
                    type(_value).__name__,  # not the value: it is personal data
                    _key.upper(),
                    _key.upper(),
                )
        # Instead of using pythonvCard4 which has formatting issues,
        # let's do a simple text-based merge to preserve exact formatting.
        #
        # Unfold first: RFC 6350 §3.2 continuation lines start with a single
        # space/tab and belong to the property above them. The previous code
        # split on "\n" and ``.strip()``ed each physical line, which stripped that
        # leading space and re-emitted the continuation as a standalone property —
        # corrupting every long NOTE/ADR and every base64 PHOTO on any update.
        # ``splitlines()`` also handles CRLF, which ``split("\n")`` left as a
        # trailing "\r" on every line.
        lines = unfold_lines(raw_vcard.strip().splitlines())
        updated_lines = []

        # Track what we've updated to avoid duplicates
        updated_properties = set()

        for line in lines:
            if not line.strip():
                continue

            group_prefix, property_name = _split_property_head(line)

            # Skip the END:VCARD line for now
            if property_name == "END":
                continue

            # Handle updates for specific properties
            if property_name == "FN" and "fn" in contact_data:
                updated_lines.append(
                    f"{group_prefix}FN:{_safe_vcard_value(contact_data['fn'])}"
                )
                updated_properties.add("fn")
            elif property_name == "N" and "n" in contact_data:
                if "n" not in updated_properties:
                    merged_n = _merge_n_value(line.partition(":")[2], contact_data["n"])
                    params = _existing_parameters(line)
                    updated_lines.append(f"{group_prefix}N{params}:{merged_n}")
                    updated_properties.add("n")
                else:
                    # Malformed card with a second N: preserve it untouched.
                    updated_lines.append(line)
            elif property_name == "EMAIL" and "email" in contact_data:
                # Replace first email with new one, preserve others
                if "email" not in updated_properties:
                    if isinstance(contact_data["email"], str):
                        email_value = _safe_vcard_value(contact_data["email"])
                        # Try to preserve the original format as much as possible
                        params = _existing_parameters(line)
                        updated_lines.append(
                            f"{group_prefix}EMAIL{params}:{email_value}"
                        )
                        updated_properties.add("email")
                    else:
                        # Dict / list inputs aren't translatable to a single
                        # text-merge replacement; keep the original line so we
                        # don't silently drop the contact's email.
                        updated_lines.append(line)
                else:
                    # Keep additional emails unchanged
                    updated_lines.append(line)
            elif property_name == "TEL" and "tel" in contact_data:
                # Similar handling for phone numbers
                if "tel" not in updated_properties:
                    if isinstance(contact_data["tel"], str):
                        tel_value = _safe_vcard_value(contact_data["tel"])
                        params = _existing_parameters(line)
                        updated_lines.append(f"{group_prefix}TEL{params}:{tel_value}")
                        updated_properties.add("tel")
                    else:
                        # Same reasoning as the EMAIL branch above: don't drop.
                        updated_lines.append(line)
                else:
                    # Keep additional phone numbers unchanged
                    updated_lines.append(line)
            elif property_name == "NOTE" and "note" in contact_data:
                updated_lines.append(
                    f"{group_prefix}NOTE:{_safe_vcard_value(contact_data['note'])}"
                )
                updated_properties.add("note")
            elif property_name == "NICKNAME" and "nickname" in contact_data:
                nickname_value = contact_data["nickname"]
                if isinstance(nickname_value, list):
                    nickname_value = ",".join(nickname_value)
                updated_lines.append(
                    f"{group_prefix}NICKNAME:{_safe_vcard_value(nickname_value)}"
                )
                updated_properties.add("nickname")
            elif property_name == "BDAY" and "bday" in contact_data:
                parsed_bday = _parse_bday(contact_data["bday"])
                if parsed_bday is not None:
                    updated_lines.append(
                        f"{group_prefix}BDAY:{parsed_bday.isoformat()}"
                    )
                    updated_properties.add("bday")
                else:
                    # Invalid input — keep the existing BDAY rather than
                    # writing a malformed line or silently dropping it.
                    updated_lines.append(line)
            elif property_name == "CATEGORIES" and "categories" in contact_data:
                categories_value = contact_data["categories"]
                if isinstance(categories_value, list):
                    categories_value = ",".join(categories_value)
                updated_lines.append(
                    f"{group_prefix}CATEGORIES:{_safe_vcard_value(categories_value)}"
                )
                updated_properties.add("categories")
            elif property_name == "ORG" and "org" in contact_data:
                org_value = contact_data["org"]
                # ORG is structured (Company;Department;…) per RFC 6350 §6.6.4;
                # join list components with ';' so callers using the same shape
                # ``_build_contact_from_data`` accepts don't get a Python repr.
                if isinstance(org_value, list):
                    org_value = ";".join(org_value)
                updated_lines.append(
                    f"{group_prefix}ORG:{_safe_vcard_value(org_value)}"
                )
                updated_properties.add("org")
            elif property_name == "TITLE" and "title" in contact_data:
                updated_lines.append(
                    f"{group_prefix}TITLE:{_safe_vcard_value(contact_data['title'])}"
                )
                updated_properties.add("title")
            elif property_name == "URL" and "url" in contact_data:
                if "url" not in updated_properties:
                    url_value = contact_data["url"]
                    # Only the first URL from a list is written; multi-URL
                    # contacts are rare and this text merge doesn't attempt
                    # position-stable mapping to existing URL lines.
                    if isinstance(url_value, list):
                        url_value = url_value[0] if url_value else ""
                    if url_value:
                        updated_lines.append(
                            f"{group_prefix}URL:{_safe_vcard_value(url_value)}"
                        )
                    updated_properties.add("url")
                else:
                    # Keep additional URLs unchanged
                    updated_lines.append(line)
            elif property_name == "ADR" and "adr" in contact_data:
                # A supplied ``adr`` is the contact's full address set: emit it in
                # place of the first existing ADR and drop the rest.
                if "adr" not in updated_properties:
                    updated_lines.extend(_adr_line(e) for e in contact_data["adr"])
                    updated_properties.add("adr")
            else:
                # Keep all other properties unchanged (preserves all extended/custom fields)
                updated_lines.append(line)

        # Add any new properties that weren't in the original vCard
        for key, value in contact_data.items():
            if key not in updated_properties:
                if key == "fn":
                    updated_lines.append(f"FN:{_safe_vcard_value(value)}")
                elif key == "n":
                    updated_lines.append(f"N:{_merge_n_value('', value)}")
                elif key == "email" and isinstance(value, str):
                    updated_lines.append(f"EMAIL:{_safe_vcard_value(value)}")
                elif key == "tel" and isinstance(value, str):
                    updated_lines.append(f"TEL:{_safe_vcard_value(value)}")
                elif key == "note":
                    updated_lines.append(f"NOTE:{_safe_vcard_value(value)}")
                elif key == "nickname":
                    nickname_value = (
                        value if isinstance(value, str) else ",".join(value)
                    )
                    updated_lines.append(
                        f"NICKNAME:{_safe_vcard_value(nickname_value)}"
                    )
                elif key == "bday":
                    parsed_bday = _parse_bday(value)
                    if parsed_bday is not None:
                        updated_lines.append(f"BDAY:{parsed_bday.isoformat()}")
                elif key == "categories":
                    categories_value = (
                        value if isinstance(value, str) else ",".join(value)
                    )
                    updated_lines.append(
                        f"CATEGORIES:{_safe_vcard_value(categories_value)}"
                    )
                elif key == "org":
                    # See ORG note in update-existing branch above.
                    org_value = ";".join(value) if isinstance(value, list) else value
                    updated_lines.append(f"ORG:{_safe_vcard_value(org_value)}")
                elif key == "title":
                    updated_lines.append(f"TITLE:{_safe_vcard_value(value)}")
                elif key == "url":
                    # Only the first URL is written on add-new; see note in the
                    # update-existing branch above.
                    url_value = value[0] if isinstance(value, list) and value else value
                    if url_value:
                        updated_lines.append(f"URL:{_safe_vcard_value(url_value)}")
                elif key == "adr":
                    updated_lines.extend(_adr_line(e) for e in value)

        # Add the END:VCARD line
        updated_lines.append("END:VCARD")

        # Re-fold on the way out and join with CRLF, so an updated card is framed
        # exactly like a created one (``Contact.to_vcard()``) instead of the LF
        # this used to emit. Caveat: ``fold_line`` counts characters, not octets,
        # so a multibyte line can exceed RFC 6350's 75-octet target — it never
        # splits a codepoint, Sabre accepts it, and using the library helper keeps
        # create and update on one folding rule rather than inventing a second.
        physical_lines: list[str] = []
        for logical_line in updated_lines:
            physical_lines.extend(fold_line(logical_line))
        return "\r\n".join(physical_lines) + "\r\n"
