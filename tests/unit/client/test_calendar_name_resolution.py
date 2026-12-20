"""How a caller-supplied ``calendar_name`` is resolved to a collection URL.

Names arrive in two forms: decoded, as ``list_calendars`` hands them out, and
percent-encoded, as they appear in a raw href (``Ada%20Lovelace``). Nextcloud
calendar URIs can contain a literal ``%`` -- Google-imported calendars are
stored as ``My+Calendar+%28Google+Calendar+import%29`` -- so decoding every
name unconditionally addressed a collection that does not exist, and the
calendar read as empty (GH #2023). ``_resolve_calendar_url`` is the one place
both readings are reconciled.
"""

import datetime as dt
from unittest.mock import AsyncMock, Mock
from urllib.parse import quote
from xml.sax.saxutils import escape

import anyio
import pytest
from hypothesis import example, given
from hypothesis import strategies as st
from nextcloud_client.calendar import CalendarClient, CalendarNotFoundError

pytestmark = pytest.mark.unit

HOME_PATH = "/remote.php/dav/calendars/alice/"
HOME = f"https://cloud.example.org{HOME_PATH}"
GOOGLE_IMPORT = "My+Calendar+%28Google+Calendar+import%29"


def _multistatus(hrefs: list[str]) -> str:
    """A calendar-home PROPFIND answer listing one calendar per href."""
    calendars = "".join(
        f"""<d:response><d:href>{escape(href)}</d:href><d:propstat><d:prop>
        <d:resourcetype><d:collection/><c:calendar/></d:resourcetype>
        </d:prop><d:status>HTTP/1.1 200 OK</d:status></d:propstat></d:response>"""
        for href in hrefs
    )
    return f"""<?xml version="1.0" encoding="utf-8"?>
<d:multistatus xmlns:d="DAV:" xmlns:c="urn:ietf:params:xml:ns:caldav">
<d:response><d:href>{HOME_PATH}</d:href><d:propstat><d:prop>
<d:resourcetype><d:collection/></d:resourcetype>
</d:prop><d:status>HTTP/1.1 200 OK</d:status></d:propstat></d:response>
{calendars}
</d:multistatus>"""


def _client(stored_uris: list[str], safe: str = "") -> CalendarClient:
    """A client whose calendar home holds *stored_uris*, as the server encodes them.

    Unmocked apart from the DAV PROPFIND, so ``list_calendars`` really parses
    the hrefs. ``safe`` varies which characters the server leaves unescaped in
    an href (Sabre keeps e.g. parentheses), which must not matter.
    """
    client = CalendarClient("https://cloud.example.org", "alice")
    client._principal_resolved = True
    hrefs = [f"{HOME_PATH}{quote(uri, safe=safe)}/" for uri in stored_uris]
    client._dav_client.propfind = AsyncMock(  # type: ignore[method-assign]
        return_value=Mock(raw=_multistatus(hrefs))
    )
    return client


def _url(stored_uri: str) -> str:
    return f"{HOME}{quote(stored_uri, safe='')}/"


# --- the three readings, pinned ---


async def test_a_google_import_name_from_list_calendars_round_trips():
    """``%28`` in the stored URI must not be decoded a second time to ``(``."""
    client = _client(["personal", GOOGLE_IMPORT])
    (name,) = [c["name"] for c in await client.list_calendars() if "%" in c["name"]]

    assert name == GOOGLE_IMPORT
    url = await client._resolve_calendar_url(name)
    assert url == f"{HOME}My%2BCalendar%2B%2528Google%2BCalendar%2Bimport%2529/"


async def test_an_href_encoded_name_still_resolves_without_double_encoding():
    """``Ada%20Lovelace`` addresses ``Ada Lovelace``, not ``Ada%2520Lovelace``."""
    client = _client(["personal", "Ada Lovelace"])

    url = await client._resolve_calendar_url("Ada%20Lovelace")

    assert url == f"{HOME}Ada%20Lovelace/"
    assert "%25" not in url


async def test_the_literal_match_wins_when_both_readings_exist():
    client = _client(["Ada Lovelace", "Ada%20Lovelace"])

    assert await client._resolve_calendar_url("Ada%20Lovelace") == _url(
        "Ada%20Lovelace"
    )
    # The decoded name has no ``%``, so it is only ever read literally.
    assert await client._resolve_calendar_url("Ada Lovelace") == _url("Ada Lovelace")


async def test_matching_is_case_sensitive():
    client = _client(["Ada Lovelace"])

    with pytest.raises(CalendarNotFoundError):
        await client._resolve_calendar_url("ada%20lovelace")


async def test_an_unknown_name_with_a_percent_is_an_error_naming_the_calendar():
    client = _client(["personal"])

    with pytest.raises(CalendarNotFoundError) as exc_info:
        await client._resolve_calendar_url("missing%28cal%29")

    message = str(exc_info.value)
    assert "missing%28cal%29" in message
    assert "nc_calendar_list_calendars" in message


async def test_a_name_without_a_percent_is_checked_against_the_cached_list():
    """Ordinary names are validated too, and repeated lookups reuse the list."""
    client = _client(["personal"])

    assert await client._resolve_calendar_url("personal") == _url("personal")
    assert await client._resolve_calendar_url("personal") == _url("personal")
    client._dav_client.propfind.assert_awaited_once()  # type: ignore[attr-defined]


# --- the round trip as a property ---

#: Calendar URI text, heavy on the characters that caused trouble. ``/`` would
#: be a path separator, so it never occurs in a single collection name.
_uri_chars = st.sampled_from("%+()# ") | st.characters(
    codec="utf-8", exclude_characters="/"
)
_stored_uris = st.text(_uri_chars, min_size=1, max_size=20).filter(
    lambda s: s not in {".", ".."}
)


@given(_stored_uris, st.sampled_from(["", "()+", "()+@:!$&'*,;="]))
@example(GOOGLE_IMPORT, "")
@example(GOOGLE_IMPORT, "()+")
@example("100%", "")
@example("Ada%20Lovelace", "")
@example("My #1 Calendar", "")
def test_every_listed_name_resolves_back_to_its_own_collection(stored_uri, safe):
    """Whatever the server stores, ``list_calendars``' name addresses it."""

    async def run() -> None:
        client = _client([stored_uri], safe=safe)
        (calendar,) = await client.list_calendars()
        assert calendar["name"] == stored_uri
        assert await client._resolve_calendar_url(calendar["name"]) == _url(stored_uri)

    anyio.run(run)


# --- operations go through the resolver ---


async def test_delete_calendar_addresses_the_literal_collection():
    client = _client([GOOGLE_IMPORT])
    client._dav_client.delete = AsyncMock()  # type: ignore[method-assign]

    await client.delete_calendar(GOOGLE_IMPORT)

    client._dav_client.delete.assert_awaited_once_with(_url(GOOGLE_IMPORT))


async def test_create_calendar_encodes_a_literal_percent_once(mocker):
    """Create addresses a collection that does not exist yet: no lookup, no decode."""
    client = _client([])
    client._dav_client.mkcalendar = AsyncMock(  # type: ignore[method-assign]
        return_value=Mock(status=201)
    )
    mocker.patch.object(client, "_wait_for_calendar_propagation", AsyncMock())

    await client.create_calendar("100%25 (import)")

    assert client._dav_client.mkcalendar.await_args.args[0] == (
        f"{HOME}100%2525%20%28import%29/"
    )


async def test_a_missing_collection_is_an_error_not_an_empty_listing():
    """Without ``%`` no pre-check runs; the server's 404 surfaces instead."""
    client = _client(["personal"])
    client._dav_client.report = AsyncMock(  # type: ignore[method-assign]
        return_value=Mock(status=404)
    )

    with pytest.raises(CalendarNotFoundError, match="nope"):
        await client.get_calendar_events(
            "nope",
            dt.datetime(2026, 9, 1, tzinfo=dt.UTC),
            dt.datetime(2026, 9, 30, tzinfo=dt.UTC),
        )


async def test_cross_calendar_reads_include_a_calendar_with_a_literal_percent(
    mocker,
):
    client = _client(["personal", GOOGLE_IMPORT])
    ics = (
        "BEGIN:VCALENDAR\r\nVERSION:2.0\r\nBEGIN:VEVENT\r\nUID:imported-1\r\n"
        "DTSTART:20260901T090000Z\r\nDTEND:20260901T100000Z\r\n"
        "SUMMARY:Imported\r\nEND:VEVENT\r\nEND:VCALENDAR\r\n"
    )
    requested: list[str] = []

    async def search(calendar, *args):
        requested.append(str(calendar.url))
        if str(calendar.url) != _url(GOOGLE_IMPORT):
            return []
        event = Mock(data=ics, etag='"e1"', url=f"{_url(GOOGLE_IMPORT)}imported-1.ics")
        event.load.return_value = None
        return [event]

    mocker.patch.object(client, "_search_events_by_date", side_effect=search)

    events = await client.search_events_across_calendars(
        dt.datetime(2026, 9, 1, tzinfo=dt.UTC),
        dt.datetime(2026, 9, 30, tzinfo=dt.UTC),
    )

    assert _url(GOOGLE_IMPORT) in requested
    assert [(e["uid"], e["calendar_name"]) for e in events] == [
        ("imported-1", GOOGLE_IMPORT)
    ]
