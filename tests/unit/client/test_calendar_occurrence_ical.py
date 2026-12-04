"""Unit tests for changing or cancelling one occurrence of a recurring event.

A recurring event is one CalDAV resource: the series master (with RRULE) plus
any overrides, each tagged with a RECURRENCE-ID (RFC 5545 3.8.4.4). Cancelling
one occurrence adds an EXDATE (3.8.5.1); changing one writes an override.
Both must leave every other occurrence exactly as the series defines it.
"""

import datetime as dt
from zoneinfo import ZoneInfo

import pytest
import recurring_ical_events
from icalendar import Calendar

pytestmark = pytest.mark.unit

LA = ZoneInfo("America/Los_Angeles")

# Weekly on Tuesdays at 18:00 Los Angeles time, four occurrences:
# 2026-11-17, 11-24, 12-01, 12-08.
ZONED_SERIES = """BEGIN:VCALENDAR
VERSION:2.0
PRODID:-//test//EN
BEGIN:VEVENT
UID:series-zoned
DTSTAMP:20261101T000000Z
DTSTART;TZID=America/Los_Angeles:20261117T180000
DTEND;TZID=America/Los_Angeles:20261117T190000
RRULE:FREQ=WEEKLY;COUNT=4;BYDAY=TU
SUMMARY:Yoga
LOCATION:Studio
DESCRIPTION:Bring a mat
BEGIN:VALARM
ACTION:DISPLAY
DESCRIPTION:Yoga
TRIGGER:-PT30M
END:VALARM
END:VEVENT
END:VCALENDAR
"""

ALL_DAY_SERIES = """BEGIN:VCALENDAR
VERSION:2.0
PRODID:-//test//EN
BEGIN:VEVENT
UID:series-all-day
DTSTAMP:20261101T000000Z
DTSTART;VALUE=DATE:20261102
DTEND;VALUE=DATE:20261103
RRULE:FREQ=WEEKLY;COUNT=3
SUMMARY:Bin day
END:VEVENT
END:VCALENDAR
"""

SINGLE_EVENT = """BEGIN:VCALENDAR
VERSION:2.0
PRODID:-//test//EN
BEGIN:VEVENT
UID:single
DTSTAMP:20261101T000000Z
DTSTART:20261117T180000Z
DTEND:20261117T190000Z
SUMMARY:Dentist
END:VEVENT
END:VCALENDAR
"""


def _client():
    from nextcloud_client.calendar import CalendarClient

    return CalendarClient.__new__(CalendarClient)


def _occurrences(ical: str, start: dt.datetime, end: dt.datetime):
    cal = Calendar.from_ical(ical)
    return sorted(
        recurring_ical_events.of(cal).between(start, end),
        key=lambda c: c["DTSTART"].dt,
    )


def _zoned_window():
    return dt.datetime(2026, 11, 1, tzinfo=LA), dt.datetime(2026, 12, 31, tzinfo=LA)


def _master(ical: str):
    from nextcloud_client.calendar import _select_master_vevent

    return _select_master_vevent(Calendar.from_ical(ical))


def _overrides(ical: str):
    return [c for c in Calendar.from_ical(ical).walk("VEVENT") if "RECURRENCE-ID" in c]


# ---- cancelling one occurrence -------------------------------------------


def test_exclude_removes_only_that_occurrence():
    out = _client()._exclude_occurrence(ZONED_SERIES, "2026-11-24T18:00:00-08:00")

    starts = [o["DTSTART"].dt for o in _occurrences(out, *_zoned_window())]
    assert starts == [
        dt.datetime(2026, 11, 17, 18, tzinfo=LA),
        dt.datetime(2026, 12, 1, 18, tzinfo=LA),
        dt.datetime(2026, 12, 8, 18, tzinfo=LA),
    ]


def test_exclude_writes_exdate_in_the_series_zone():
    """An EXDATE in another value type or zone is ignored by clients."""
    out = _client()._exclude_occurrence(ZONED_SERIES, "2026-11-25T02:00:00+00:00")

    assert "EXDATE;TZID=America/Los_Angeles:20261124T180000" in out
    master = _master(out)
    assert "RRULE" in master
    assert str(master["SUMMARY"]) == "Yoga"


def test_exclude_all_day_writes_a_date_exdate():
    out = _client()._exclude_occurrence(ALL_DAY_SERIES, "2026-11-09")

    assert "EXDATE;VALUE=DATE:20261109" in out
    days = [
        o["DTSTART"].dt
        for o in _occurrences(out, dt.datetime(2026, 11, 1), dt.datetime(2026, 12, 1))
    ]
    assert days == [dt.date(2026, 11, 2), dt.date(2026, 11, 16)]


def test_exclude_drops_an_existing_override_for_that_occurrence():
    client = _client()
    moved = client._override_occurrence(
        ZONED_SERIES,
        "2026-11-24T18:00:00-08:00",
        {
            "start_datetime": "2026-11-27T12:00:00",
            "end_datetime": "2026-11-27T13:00:00",
        },
    )
    assert len(_overrides(moved)) == 1

    out = client._exclude_occurrence(moved, "2026-11-24T18:00:00-08:00")

    assert _overrides(out) == []
    starts = [o["DTSTART"].dt.date() for o in _occurrences(out, *_zoned_window())]
    assert dt.date(2026, 11, 27) not in starts
    assert dt.date(2026, 11, 24) not in starts


def test_exclude_rejects_a_start_the_series_never_produces():
    """A mistyped id must not write a stray EXDATE."""
    with pytest.raises(ValueError, match="No occurrence"):
        _client()._exclude_occurrence(ZONED_SERIES, "2026-11-25T18:00:00-08:00")


def test_exclude_rejects_an_already_cancelled_occurrence():
    client = _client()
    out = client._exclude_occurrence(ZONED_SERIES, "2026-11-24T18:00:00-08:00")

    with pytest.raises(ValueError, match="No occurrence"):
        client._exclude_occurrence(out, "2026-11-24T18:00:00-08:00")


def test_exclude_rejects_a_non_recurring_event():
    with pytest.raises(ValueError, match="does not repeat"):
        _client()._exclude_occurrence(SINGLE_EVENT, "2026-11-17T18:00:00Z")


def test_exclude_rejects_a_value_that_is_not_iso():
    with pytest.raises(ValueError, match="ISO 8601"):
        _client()._exclude_occurrence(ZONED_SERIES, "next Tuesday")


# ---- changing one occurrence ---------------------------------------------


def test_override_moves_one_occurrence_and_keeps_the_rest():
    out = _client()._override_occurrence(
        ZONED_SERIES,
        "2026-11-24T18:00:00-08:00",
        {
            "start_datetime": "2026-11-27T12:00:00",
            "end_datetime": "2026-11-27T13:00:00",
            "timezone": "America/Los_Angeles",
        },
    )

    occurrences = _occurrences(out, *_zoned_window())
    starts = [o["DTSTART"].dt for o in occurrences]
    assert starts == [
        dt.datetime(2026, 11, 17, 18, tzinfo=LA),
        dt.datetime(2026, 11, 27, 12, tzinfo=LA),
        dt.datetime(2026, 12, 1, 18, tzinfo=LA),
        dt.datetime(2026, 12, 8, 18, tzinfo=LA),
    ]
    moved = occurrences[1]
    # Unchanged fields come from the occurrence, not defaults.
    assert str(moved["SUMMARY"]) == "Yoga"
    assert str(moved["LOCATION"]) == "Studio"
    assert str(moved["DESCRIPTION"]) == "Bring a mat"
    assert [a for a in moved.subcomponents if a.name == "VALARM"]


def test_override_carries_recurrence_id_and_no_rule():
    out = _client()._override_occurrence(
        ZONED_SERIES, "2026-11-24T18:00:00-08:00", {"title": "Yoga (sub teacher)"}
    )

    (override,) = _overrides(out)
    assert override["RECURRENCE-ID"].dt == dt.datetime(2026, 11, 24, 18, tzinfo=LA)
    assert str(override["UID"]) == "series-zoned"
    for prop in ("RRULE", "RDATE", "EXDATE"):
        assert prop not in override
    # A title-only change keeps the occurrence's own time.
    assert override["DTSTART"].dt == dt.datetime(2026, 11, 24, 18, tzinfo=LA)
    assert override["DTEND"].dt == dt.datetime(2026, 11, 24, 19, tzinfo=LA)
    assert str(_master(out)["SUMMARY"]) == "Yoga"


def test_second_update_edits_the_same_override():
    client = _client()
    first = client._override_occurrence(
        ZONED_SERIES, "2026-11-24T18:00:00-08:00", {"title": "Yoga (sub)"}
    )
    second = client._override_occurrence(
        first, "2026-11-24T18:00:00-08:00", {"location": "Park"}
    )

    (override,) = _overrides(second)
    assert str(override["SUMMARY"]) == "Yoga (sub)"
    assert str(override["LOCATION"]) == "Park"


def test_override_matches_an_id_given_in_utc():
    """List output may carry another offset; ids compare as instants."""
    out = _client()._override_occurrence(
        ZONED_SERIES, "2026-11-25T02:00:00Z", {"title": "Yoga (sub)"}
    )

    (override,) = _overrides(out)
    assert override["RECURRENCE-ID"].dt == dt.datetime(2026, 11, 24, 18, tzinfo=LA)


def test_override_rejects_series_fields():
    with pytest.raises(ValueError, match="whole series"):
        _client()._override_occurrence(
            ZONED_SERIES,
            "2026-11-24T18:00:00-08:00",
            {"recurrence_rule": "FREQ=DAILY"},
        )


def test_override_all_day_occurrence():
    out = _client()._override_occurrence(
        ALL_DAY_SERIES, "2026-11-09", {"title": "Bin day (holiday)"}
    )

    (override,) = _overrides(out)
    assert override["RECURRENCE-ID"].dt == dt.date(2026, 11, 9)
    assert override["DTSTART"].dt == dt.date(2026, 11, 9)
    assert override["DTEND"].dt == dt.date(2026, 11, 10)


# ---- series updates and reads pick the master, not an override -------------


def test_series_update_targets_the_master_when_an_override_comes_first():
    """Overrides may precede the master in document order."""
    client = _client()
    with_override = client._override_occurrence(
        ZONED_SERIES, "2026-11-24T18:00:00-08:00", {"title": "Yoga (sub)"}
    )
    cal = Calendar.from_ical(with_override)
    cal.subcomponents.sort(key=lambda c: "RECURRENCE-ID" not in c)
    reordered = cal.to_ical().decode()
    assert "RECURRENCE-ID" in Calendar.from_ical(reordered).walk("VEVENT")[0]

    out = client._merge_ical_properties(reordered, {"location": "New studio"})

    assert str(_master(out)["LOCATION"]) == "New studio"
    (override,) = _overrides(out)
    assert str(override["LOCATION"]) == "Studio"


def test_parse_reads_the_master_when_an_override_comes_first():
    client = _client()
    with_override = client._override_occurrence(
        ZONED_SERIES, "2026-11-24T18:00:00-08:00", {"title": "Yoga (sub)"}
    )
    cal = Calendar.from_ical(with_override)
    cal.subcomponents.sort(key=lambda c: "RECURRENCE-ID" not in c)

    parsed = client._parse_ical_event(cal.to_ical().decode())

    assert parsed is not None
    assert parsed["title"] == "Yoga"
    assert parsed.get("recurring") is True
