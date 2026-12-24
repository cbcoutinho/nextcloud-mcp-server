"""Unit tests for writing a VTODO recurrence (GH #1658).

The read side has expanded VTODO RRULEs since #1197, but nothing could create
one: ``_create_ical_todo`` never wrote an RRULE and ``_merge_ical_todo_properties``
only preserved a stored one. These pin the write side, which shares its update
semantics with events through ``_apply_recurrence_update``.
"""

import datetime as dt

import pytest
from icalendar import Calendar as ICalendar
from nextcloud_client.calendar import CalendarClient

pytestmark = pytest.mark.unit

NOW = dt.datetime(2026, 7, 30, 12, 0, tzinfo=dt.UTC)


def _client() -> CalendarClient:
    """A client for the pure iCal helpers; the constructor needs credentials."""
    return CalendarClient.__new__(CalendarClient)


def _vtodo(ical: str):
    return ICalendar.from_ical(ical).walk("VTODO")[0]


def _rrule(ical: str) -> str | None:
    rrule = _vtodo(ical).get("rrule")
    return rrule.to_ical().decode() if rrule else None


WHOLE_DAY_TODO = {
    "summary": "Pay rent",
    "dtstart": "2026-01-01",
    "due": "2026-01-01",
}

TIMED_TODO = {
    "summary": "Water plants",
    "dtstart": "2026-01-05T18:00:00Z",
    "due": "2026-01-05T19:00:00Z",
}


def test_create_writes_the_rule():
    ical = _client()._create_ical_todo(
        {**WHOLE_DAY_TODO, "recurrence_rule": "FREQ=MONTHLY;BYMONTHDAY=1"}, "uid-1"
    )

    assert _rrule(ical) == "FREQ=MONTHLY;BYMONTHDAY=1"


def test_create_without_a_rule_writes_none():
    ical = _client()._create_ical_todo(WHOLE_DAY_TODO, "uid-plain")

    assert _rrule(ical) is None


def test_created_rule_round_trips_through_the_read_side():
    """What create writes must be what list_todos expands, or the tool lies."""
    client = _client()
    ical = client._create_ical_todo(
        {**WHOLE_DAY_TODO, "recurrence_rule": "FREQ=MONTHLY;BYMONTHDAY=1"}, "uid-rt"
    )

    parsed = client._parse_ical_todo(ical, now=NOW)

    assert parsed["recurring"] is True
    assert parsed["recurrence_rule"] == "FREQ=MONTHLY;BYMONTHDAY=1"
    assert parsed["current_due"] == "2026-07-01"


@pytest.mark.parametrize(
    ("todo", "until"),
    [
        # A DATE DTSTART takes a DATE UNTIL; a date-time one a UTC date-time.
        (WHOLE_DAY_TODO, "UNTIL=20261231"),
        (TIMED_TODO, "UNTIL=20261231T235959Z"),
    ],
)
def test_create_end_date_matches_the_dtstart_value_type(todo, until):
    ical = _client()._create_ical_todo(
        {
            **todo,
            "recurrence_rule": "FREQ=WEEKLY",
            "recurrence_end_date": "2026-12-31",
        },
        "uid-until",
    )

    assert _rrule(ical) == f"FREQ=WEEKLY;{until}"


def test_create_end_date_rejects_a_rule_that_already_bounds_itself():
    todo_data = {
        **WHOLE_DAY_TODO,
        "recurrence_rule": "FREQ=WEEKLY;COUNT=3",
        "recurrence_end_date": "2026-12-31",
    }

    with pytest.raises(ValueError, match="conflicts with"):
        _client()._create_ical_todo(todo_data, "uid-conflict")


@pytest.mark.parametrize("dates", [{}, {"due": "2026-01-01"}])
def test_create_rejects_a_rule_without_dtstart(dates):
    """A rule with no DTSTART is stored but never resolves to an occurrence."""
    todo_data = {"summary": "x", **dates, "recurrence_rule": "FREQ=DAILY"}

    with pytest.raises(ValueError, match="needs dtstart"):
        _client()._create_ical_todo(todo_data, "uid-no-start")


def test_update_adds_a_rule_to_a_plain_todo():
    client = _client()
    stored = client._create_ical_todo(WHOLE_DAY_TODO, "uid-add")

    merged = client._merge_ical_todo_properties(
        stored, {"recurrence_rule": "FREQ=YEARLY"}
    )

    assert _rrule(merged) == "FREQ=YEARLY"


def test_update_without_recurrence_fields_keeps_the_stored_rule():
    client = _client()
    stored = client._create_ical_todo(
        {**WHOLE_DAY_TODO, "recurrence_rule": "FREQ=WEEKLY"}, "uid-keep"
    )

    merged = client._merge_ical_todo_properties(stored, {"summary": "Renamed"})

    assert _rrule(merged) == "FREQ=WEEKLY"


def test_update_with_an_empty_rule_removes_the_series():
    client = _client()
    stored = client._create_ical_todo(
        {**WHOLE_DAY_TODO, "recurrence_rule": "FREQ=WEEKLY"}, "uid-clear"
    )

    merged = client._merge_ical_todo_properties(stored, {"recurrence_rule": ""})

    assert _rrule(merged) is None


def test_update_end_date_alone_rebounds_the_stored_rule():
    client = _client()
    stored = client._create_ical_todo(
        {**WHOLE_DAY_TODO, "recurrence_rule": "FREQ=WEEKLY;COUNT=3"}, "uid-rebound"
    )

    merged = client._merge_ical_todo_properties(
        stored, {"recurrence_end_date": "2026-06-30"}
    )

    assert _rrule(merged) == "FREQ=WEEKLY;UNTIL=20260630"


def test_update_end_date_follows_a_dtstart_written_in_the_same_update():
    """UNTIL's value type tracks the new DTSTART, not the replaced one."""
    client = _client()
    stored = client._create_ical_todo(
        {**WHOLE_DAY_TODO, "recurrence_rule": "FREQ=WEEKLY"}, "uid-flip"
    )

    merged = client._merge_ical_todo_properties(
        stored,
        {
            "dtstart": "2026-02-01T08:00:00Z",
            "due": "2026-02-01T09:00:00Z",
            "recurrence_end_date": "2026-06-30",
        },
    )

    assert _rrule(merged) == "FREQ=WEEKLY;UNTIL=20260630T235959Z"


def test_update_rejects_a_rule_on_a_todo_without_dtstart():
    client = _client()
    stored = client._create_ical_todo(
        {"summary": "x", "due": "2026-01-01"}, "uid-no-start"
    )

    with pytest.raises(ValueError, match="needs dtstart"):
        client._merge_ical_todo_properties(stored, {"recurrence_rule": "FREQ=DAILY"})


def test_update_accepts_a_rule_with_the_dtstart_it_needs():
    client = _client()
    stored = client._create_ical_todo(
        {"summary": "x", "due": "2026-01-01"}, "uid-with-start"
    )

    merged = client._merge_ical_todo_properties(
        stored, {"dtstart": "2026-01-01", "recurrence_rule": "FREQ=DAILY"}
    )

    assert _rrule(merged) == "FREQ=DAILY"
