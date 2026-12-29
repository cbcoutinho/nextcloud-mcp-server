"""Unit tests for completing one occurrence of a recurring VTODO.

The completion writes an RFC 5545 override (RECURRENCE-ID) carrying STATUS,
PERCENT-COMPLETE and COMPLETED, so every other occurrence keeps the series'
values and the series itself is left as is. These tests pin the properties that
matter:

- the written resource round-trips through the read side (the backlog expander
  sees the occurrence as done) — "what the write produces must be what the
  read side expands, or the tool lies";
- completing an already-complete occurrence writes nothing at all
  (``already_complete``), reporting the stored completion timestamp instead;
- a fresh completion is confirmed against the *stored* resource (``verified``),
  not merely against the 2xx of the PUT;
- an occurrence that was cancelled is refused, not completed.
"""

import datetime as dt

import pytest
from icalendar import Calendar as ICalendar
from nextcloud_client.calendar import CalendarClient

pytestmark = pytest.mark.unit

# 2026-12-18T19:00Z: after the 2026-12-17 occurrence finished and the 12-18 one
# has started and is past due — 12-17 is the one under test (the override marks
# it done), 12-18 stays open in the expander's view.
NOW = dt.datetime(2026, 12, 18, 19, 0, tzinfo=dt.UTC)
OCCURRENCE_ID = "20261217T183000Z"

RECURRING_TODO = """BEGIN:VCALENDAR
VERSION:2.0
PRODID:-//test//EN
BEGIN:VTODO
UID:todo-uid-1
SUMMARY:Daily task
DTSTART:20261217T183000Z
DUE:20261217T190000Z
RRULE:FREQ=DAILY
STATUS:NEEDS-ACTION
DTSTAMP:20261201T000000Z
END:VTODO
END:VCALENDAR
"""

# What a previous completion of the same occurrence stored: the master still on
# 12-17, the override done. Hand-written so the no-write test does not depend on
# the rewrite it is testing.
ALREADY_COMPLETE_TODO = RECURRING_TODO.replace(
    "END:VTODO",
    """END:VTODO
BEGIN:VTODO
UID:todo-uid-1
SUMMARY:Daily task
DTSTART:20261217T183000Z
DUE:20261217T190000Z
RECURRENCE-ID:20261217T183000Z
STATUS:COMPLETED
PERCENT-COMPLETE:100
COMPLETED:20261217T184500Z
DTSTAMP:20261201T000000Z
END:VTODO""",
)


def _todo_with_master_dtstart(dtstart: str, due: str, overrides: str = "") -> str:
    """A resource whose master carries ``dtstart``/``due``, plus any overrides."""
    body = RECURRING_TODO.replace(
        "DTSTART:20261217T183000Z", f"DTSTART:{dtstart}"
    ).replace("DUE:20261217T190000Z", f"DUE:{due}")
    if not overrides:
        return body
    return body.replace("END:VCALENDAR", f"{overrides}\nEND:VCALENDAR")


def _client() -> CalendarClient:
    """A client for the pure iCal helpers; the constructor needs credentials."""
    return CalendarClient.__new__(CalendarClient)


def _parse(ical):
    """Accept either iCal text or an already-parsed Calendar."""
    return ical if isinstance(ical, ICalendar) else ICalendar.from_ical(ical)


def _master(ical):
    return _client()._select_master_vtodo(_parse(ical))


def _override(ical):
    for component in _parse(ical).walk("VTODO"):
        if "recurrence-id" in component:
            return component
    return None


def _master_start(ical):
    return _master(ical)["DTSTART"].dt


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
    todo.url = "https://nc.example.com/dav/todo-uid-1.ics"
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
    instance._todo = todo
    return instance


# ---- the write path ---------------------------------------------------------


async def test_fresh_completion_writes_the_override_and_leaves_the_series(client):
    """The override carries the completion; the series and the master are not
    touched."""
    result = await client.complete_todo_occurrence("tasks", "todo-uid-1", OCCURRENCE_ID)

    out = client._store["body"]
    master = _master(out)
    # The master is still the rule it was: series fields intact, dates unmoved.
    assert master.get("rrule") is not None
    assert str(master.get("status", "NEEDS-ACTION")) == "NEEDS-ACTION"
    assert master.get("completed") is None
    assert _master_start(out) == dt.datetime(2026, 12, 17, 18, 30, tzinfo=dt.UTC)
    assert master["DUE"].dt == dt.datetime(2026, 12, 17, 19, 0, tzinfo=dt.UTC)

    override = _override(out)
    assert override is not None
    assert str(override.get("status")) == "COMPLETED"
    assert int(override.get("percent-complete")) == 100
    assert override.get("completed") is not None
    assert "recurrence-id" in override
    # An override is one instance, not a rule: no series fields survive.
    for prop in ("RRULE", "RDATE", "EXDATE"):
        assert prop not in override


async def test_fresh_completion_is_verified_against_the_stored_resource(client):
    """The 2xx is not the proof: the re-read must find the complete override."""
    result = await client.complete_todo_occurrence("tasks", "todo-uid-1", OCCURRENCE_ID)

    assert result["verified"] is True
    assert result["already_complete"] is False


async def test_verification_failure_is_reported_not_raised(client, mocker):
    """A completion whose override did not survive must say so, not lie."""
    mocker.patch.object(
        CalendarClient,
        "_verify_todo_occurrence_done",
        mocker.AsyncMock(return_value=False),
    )

    result = await client.complete_todo_occurrence("tasks", "todo-uid-1", OCCURRENCE_ID)

    assert result["verified"] is False


async def test_already_complete_writes_nothing(client):
    """An occurrence that is already done must not churn the ETag: the
    short-circuit reports the stored completion and writes nothing at all —
    there is no master-heal write to make."""
    client._store["body"] = ALREADY_COMPLETE_TODO

    result = await client.complete_todo_occurrence("tasks", "todo-uid-1", OCCURRENCE_ID)

    assert result["already_complete"] is True
    # The stored timestamp, not a fresh one this call never wrote.
    assert result["completed"] == "2026-12-17T18:45:00+00:00"
    client._put.assert_not_called()


async def test_already_complete_survives_an_explicit_etag(client):
    """The short-circuit is about the occurrence's state, not the guard."""
    client._store["body"] = ALREADY_COMPLETE_TODO

    result = await client.complete_todo_occurrence(
        "tasks", "todo-uid-1", OCCURRENCE_ID, etag='"old"'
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
        await client.complete_todo_occurrence("tasks", "todo-uid-1", "20261225T183000Z")
    client._put.assert_not_called()


async def test_completion_refuses_a_cancelled_occurrence(client):
    # A CANCELLED override is "not pending" for the backlog, but it is not a
    # completed one: no COMPLETED timestamp, no PERCENT-COMPLETE. Reporting
    # already_complete here would claim a completion this call never wrote.
    cancelled = RECURRING_TODO.replace(
        "END:VTODO",
        """END:VTODO
BEGIN:VTODO
UID:todo-uid-1
SUMMARY:Daily task
DTSTART:20261217T183000Z
DUE:20261217T190000Z
RECURRENCE-ID:20261217T183000Z
STATUS:CANCELLED
DTSTAMP:20261201T000000Z
END:VTODO""",
    )
    client._store["body"] = cancelled

    with pytest.raises(ValueError, match="cancelled"):
        await client.complete_todo_occurrence("tasks", "todo-uid-1", OCCURRENCE_ID)
    client._put.assert_not_called()


async def test_completion_accepts_a_cancelled_occurrence_that_carries_a_completion(
    client,
):
    # CANCELLED plus a real COMPLETED timestamp: something completed the
    # instance and then cancelled it. That is a completion state, not a bare
    # removal, so the already-complete path stands: the stored timestamp is
    # reported and nothing is written.
    cancelled_complete = RECURRING_TODO.replace(
        "END:VTODO",
        """END:VTODO
BEGIN:VTODO
UID:todo-uid-1
SUMMARY:Daily task
DTSTART:20261217T183000Z
DUE:20261217T190000Z
RECURRENCE-ID:20261217T183000Z
STATUS:CANCELLED
PERCENT-COMPLETE:100
COMPLETED:20261217T184500Z
DTSTAMP:20261201T000000Z
END:VTODO""",
    )
    client._store["body"] = cancelled_complete

    result = await client.complete_todo_occurrence("tasks", "todo-uid-1", OCCURRENCE_ID)

    assert result["already_complete"] is True
    assert result["completed"] == "2026-12-17T18:45:00+00:00"
    # Nothing written: the completion was not re-stamped, and no master write
    # either.
    client._put.assert_not_called()


async def test_completion_rejects_a_series_with_no_dtstart_anchor(client):
    # VTODO may legally carry DUE without DTSTART (stored data from #2154 has
    # such series). Without the DTSTART anchor the occurrence id cannot be
    # resolved; the raw KeyError that used to escape here must be an
    # explanatory ValueError instead.
    client._store["body"] = RECURRING_TODO.replace("DTSTART:20261217T183000Z\n", "")
    with pytest.raises(ValueError, match="no DTSTART"):
        await client.complete_todo_occurrence("tasks", "todo-uid-1", OCCURRENCE_ID)
    client._put.assert_not_called()


# ---- the read-back semantics -----------------------------------------------


async def test_written_resource_round_trips_through_the_backlog_expander(client):
    """What the write produces must be what _parse_ical_todo expands, or the
    per-occurrence completion is invisible to every read path."""
    await client.complete_todo_occurrence("tasks", "todo-uid-1", OCCURRENCE_ID)

    parsed = _client()._parse_ical_todo(client._store["body"], now=NOW)

    assert parsed is not None
    assert parsed["recurrence_resolved"] is True
    # The expander reads the override: 12-17 is done, 12-18 has started and
    # stays open. The master still sits on 12-17 and the backlog
    # is computed from the expansion, not the master's dates.
    assert parsed["pending_count"] == 1
    assert parsed["current_dtstart"] == "2026-12-18T18:30:00+00:00"


async def test_expansion_failure_reports_unresolved_not_zero_pending(client, mocker):
    """The misleading ``pending_count=0`` that started this investigation: an
    unexpandable series must say ``recurrence_resolved=False`` — "unknown",
    never silently "nothing pending"."""
    mocker.patch(
        "nextcloud_client.calendar.recurring_ical_events.of",
        side_effect=RuntimeError("server rejected the REPORT"),
    )

    parsed = _client()._parse_ical_todo(RECURRING_TODO, now=NOW)

    assert parsed is not None
    assert parsed["recurrence_resolved"] is False
    # Every pending field must be absent: present-but-zero would re-create
    # the original confusion.
    assert "pending_count" not in parsed
    assert "current_dtstart" not in parsed


async def test_verification_survives_a_broken_re_read(client, mocker):
    """A completion whose confirming read blew up is unverified, never a
    failed completion: the PUT landed, and raising here would report a
    success as an error."""
    loads = 0

    def _load(**kwargs):
        nonlocal loads
        loads += 1
        if loads > 1:
            # The write's own read succeeded; the verification read fails.
            raise RuntimeError("connection reset during verification")
        client._todo.data = client._store["body"]

    client._todo.load = mocker.AsyncMock(side_effect=_load)

    result = await client.complete_todo_occurrence("tasks", "todo-uid-1", OCCURRENCE_ID)

    assert result["verified"] is False
    assert result["already_complete"] is False
    # The write still went through — the failure is in the confirmation only.
    client._put.assert_called_once()
