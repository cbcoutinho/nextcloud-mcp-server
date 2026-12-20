"""Unit tests for completing one occurrence of a recurring VTODO.

The completion writes an RFC 5545 override (RECURRENCE-ID) carrying STATUS,
PERCENT-COMPLETE and COMPLETED, so the series master keeps its values and
every other occurrence stays open. These tests pin the properties the live
trace exposed as unverified:

- the master is never touched by an occurrence completion;
- the written resource round-trips through the read side (the backlog expander
  sees the occurrence as done) — "what the write produces must be what the
  read side expands, or the tool lies";
- completing an already-complete occurrence makes no write and reports the
  stored completion (``already_complete``), instead of churning the ETag;
- a fresh completion is confirmed against the *stored* resource (``verified``),
  not merely against the 2xx of the PUT.

The async tests drive the real :meth:`complete_todo_occurrence` against a fake
server store: the mocked ``_conditional_put`` records the body the production
rewrite produced, and the mocked object's ``load`` hands that body back — so
both the write and the verification read what a real server would have stored.
"""

import datetime as dt

import pytest
from icalendar import Calendar as ICalendar
from nextcloud_client.calendar import CalendarClient

pytestmark = pytest.mark.unit

# 2026-12-18T19:00Z: after the 2026-12-17 occurrence, before the 12-18 one
# finishes — 12-17 is the one under test, 12-18 stays open.
NOW = dt.datetime(2026, 12, 18, 19, 0, tzinfo=dt.UTC)
OCCURRENCE_ID = "20261217T183000Z"

RECURRING_TODO = """BEGIN:VCALENDAR
VERSION:2.0
PRODID:-//test//EN
BEGIN:VTODO
UID:2808c82d
SUMMARY:Evening meds
DTSTART:20261217T183000Z
DUE:20261217T190000Z
RRULE:FREQ=DAILY
STATUS:NEEDS-ACTION
DTSTAMP:20261201T000000Z
END:VTODO
END:VCALENDAR
"""

# What a previous completion of the same occurrence stored: the master open,
# the override done. Hand-written so the short-circuit test does not depend on
# the rewrite it is testing.
ALREADY_COMPLETE_TODO = RECURRING_TODO.replace(
    "END:VTODO",
    """END:VTODO
BEGIN:VTODO
UID:2808c82d
SUMMARY:Evening meds
DTSTART:20261217T183000Z
DUE:20261217T190000Z
RECURRENCE-ID:20261217T183000Z
STATUS:COMPLETED
PERCENT-COMPLETE:100
COMPLETED:20261217T184500Z
DTSTAMP:20261201T000000Z
END:VTODO""",
)


def _client() -> CalendarClient:
    """A client for the pure iCal helpers; the constructor needs credentials."""
    return CalendarClient.__new__(CalendarClient)


def _master(ical: str):
    return _client()._select_master_vtodo(ICalendar.from_ical(ical))


def _override(ical: str):
    for component in ICalendar.from_ical(ical).walk("VTODO"):
        if "recurrence-id" in component:
            return component
    return None


@pytest.fixture
def client(mocker):
    """A CalendarClient talking to a fake server store.

    ``store`` holds the resource as the server has it. The mocked PUT records
    the body the production rewrite produced; the mocked object's ``load``
    hands the stored body back, so ``_rewrite_event`` reads the current
    resource and ``_verify_todo_occurrence_done`` re-reads what was stored.
    """
    mocker.patch("nextcloud_client.calendar.AsyncDAVClient")
    instance = CalendarClient("https://nc.example.com", "alice", password="pw")
    store = {"body": RECURRING_TODO}

    mocker.patch.object(
        CalendarClient, "_ensure_calendar_home", mocker.AsyncMock(return_value=None)
    )
    mocker.patch.object(
        CalendarClient, "_get_calendar", return_value=mocker.MagicMock()
    )

    todo = mocker.MagicMock()
    todo.url = "https://nc.example.com/dav/2808c82d.ics"
    todo.etag = '"old"'

    def _load(**kwargs):
        todo.data = store["body"]

    todo.load = mocker.AsyncMock(side_effect=_load)
    mocker.patch.object(
        CalendarClient, "_async_object_by_uid", mocker.AsyncMock(return_value=todo)
    )

    def _put(url, ical, etag, *, kind, uid):
        store["body"] = ical
        response = mocker.Mock(status=204, headers={"etag": '"new"'})

        async def _coro():
            return response

        return _coro()

    put = mocker.Mock(side_effect=_put)
    mocker.patch.object(CalendarClient, "_conditional_put", put)
    instance._store = store
    instance._put = put
    return instance


# ---- the write path ---------------------------------------------------------


async def test_fresh_completion_writes_the_override_and_leaves_the_master_open(
    client,
):
    await client.complete_todo_occurrence("tasks", "2808c82d", OCCURRENCE_ID)

    out = client._store["body"]
    master = _master(out)
    assert str(master.get("status", "NEEDS-ACTION")) == "NEEDS-ACTION"
    assert master.get("completed") is None
    assert master.get("rrule") is not None

    override = _override(out)
    assert override is not None
    assert str(override.get("status")) == "COMPLETED"
    assert int(override.get("percent-complete")) == 100
    assert override.get("completed") is not None
    assert "recurrence-id" in override
    # An override is one instance, not a rule: no series fields survive.
    for prop in ("RRULE", "RDATE", "EXDATE"):
        assert prop not in override


async def test_written_resource_round_trips_through_the_backlog_expander(client):
    """What the write produces must be what _parse_ical_todo expands, or the
    per-occurrence completion is invisible to every read path."""
    await client.complete_todo_occurrence("tasks", "2808c82d", OCCURRENCE_ID)

    parsed = _client()._parse_ical_todo(client._store["body"], now=NOW)

    assert parsed is not None
    assert parsed["recurrence_resolved"] is True
    # 12-17 is done via the override; 12-18 has started and stays open.
    assert parsed["pending_count"] == 1
    assert parsed["current_dtstart"] == "2026-12-18T18:30:00+00:00"


async def test_fresh_completion_is_verified_against_the_stored_resource(client):
    """The 2xx is not the proof: the re-read must find the complete override."""
    result = await client.complete_todo_occurrence("tasks", "2808c82d", OCCURRENCE_ID)

    assert result["verified"] is True
    assert result["already_complete"] is False


async def test_verification_failure_is_reported_not_raised(client, mocker):
    """A completion whose override did not survive must say so, not lie."""
    mocker.patch.object(
        CalendarClient,
        "_verify_todo_occurrence_done",
        mocker.AsyncMock(return_value=False),
    )

    result = await client.complete_todo_occurrence("tasks", "2808c82d", OCCURRENCE_ID)

    assert result["verified"] is False


async def test_already_complete_short_circuits_without_a_put(client):
    """An occurrence that is already done must not churn the ETag."""
    client._store["body"] = ALREADY_COMPLETE_TODO

    result = await client.complete_todo_occurrence("tasks", "2808c82d", OCCURRENCE_ID)

    assert result["already_complete"] is True
    assert result["verified"] is True
    # The stored timestamp, not a fresh one this call never wrote.
    assert result["completed"] == "2026-12-17T18:45:00+00:00"
    client._put.assert_not_called()


async def test_already_complete_survives_an_explicit_etag(client):
    """The short-circuit is about the occurrence's state, not the guard."""
    client._store["body"] = ALREADY_COMPLETE_TODO

    result = await client.complete_todo_occurrence(
        "tasks", "2808c82d", OCCURRENCE_ID, etag='"old"'
    )

    assert result["already_complete"] is True
    client._put.assert_not_called()


async def test_completion_rejects_an_id_the_series_never_produces(client):
    # FREQ=DAILY produces every day, so the id must be outside any EXDATE or
    # before the series start to name no occurrence.
    client._store["body"] = RECURRING_TODO.replace(
        "RRULE:FREQ=DAILY", "RRULE:FREQ=DAILY;UNTIL=20261220T000000Z"
    )
    with pytest.raises(ValueError, match="No occurrence"):
        await client.complete_todo_occurrence("tasks", "2808c82d", "20261225T183000Z")
    client._put.assert_not_called()
