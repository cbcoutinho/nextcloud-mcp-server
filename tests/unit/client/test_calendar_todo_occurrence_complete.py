"""Unit tests for completing one occurrence of a recurring VTODO.

The completion writes an RFC 5545 override (RECURRENCE-ID) carrying STATUS,
PERCENT-COMPLETE and COMPLETED, so every other occurrence keeps the series'
values, and then rolls the master's DTSTART/DUE to the next occurrence the way
a web-UI tick does — otherwise the master reads "due today, NEEDS-ACTION" and
master-centric readers (the Nextcloud web UI included) show the finished
occurrence as still pending. These tests pin the properties that matter:

- the master's dates advance to the next occurrence, keeping its value shape
  (floating, UTC or TZID) and the DTSTART→DUE span;
- the roll loops, so a master left several intervals behind by completions
  written before the roll convention heals fully in one call and one PUT;
- the written resource round-trips through the read side (the backlog expander
  sees the occurrence as done) — "what the write produces must be what the
  read side expands, or the tool lies";
- completing an already-complete occurrence writes nothing when the master is
  already current (``already_complete``), but still rolls a stale master, since
  that staleness is exactly what makes the occurrence look pending;
- a fresh completion is confirmed against the *stored* resource (``verified``),
  not merely against the 2xx of the PUT;
- a roll that cannot be computed is reported (``master_stale``) rather than
  swallowed — the completion is not failed, but the caller must be able to see
  that master-centric readers will still show old dates.

The async tests drive the real :meth:`complete_todo_occurrence` against a fake
server store: the mocked ``_conditional_put`` records the body the production
rewrite produced, and the mocked object's ``load`` hands that body back — so
both the write and the verification read what a real server would have stored.
"""

import datetime as dt

import pytest
import recurring_ical_events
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
# 12-17 (it never advanced), the override done. Hand-written so the heal test
# does not depend on the rewrite it is testing — this is the state a completion
# written before the roll convention leaves behind.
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
    body = RECURRING_TODO.replace("DTSTART:20261217T183000Z", f"DTSTART:{dtstart}").replace(
        "DUE:20261217T190000Z", f"DUE:{due}"
    )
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


async def test_fresh_completion_writes_the_override_and_rolls_the_master(client):
    """The master must not stay on the completed occurrence: that is the whole
    disagreement — a master-centric reader shows the occurrence as pending."""
    await client.complete_todo_occurrence("tasks", "todo-uid-1", OCCURRENCE_ID)

    out = client._store["body"]
    master = _master(out)
    # Series fields survive the roll; the master is still a rule, not an instance.
    assert master.get("rrule") is not None
    assert str(master.get("status", "NEEDS-ACTION")) == "NEEDS-ACTION"
    assert master.get("completed") is None
    # The master advanced one interval past the completed occurrence.
    assert _master_start(out) == dt.datetime(2026, 12, 18, 18, 30, tzinfo=dt.UTC)
    # DUE kept its 30-minute span rather than being dropped or left behind.
    assert master["DUE"].dt == dt.datetime(2026, 12, 18, 19, 0, tzinfo=dt.UTC)

    override = _override(out)
    assert override is not None
    assert str(override.get("status")) == "COMPLETED"
    assert int(override.get("percent-complete")) == 100
    assert override.get("completed") is not None
    assert "recurrence-id" in override
    # An override is one instance, not a rule: no series fields survive.
    for prop in ("RRULE", "RDATE", "EXDATE"):
        assert prop not in override


async def test_roll_reports_where_the_master_landed(client):
    """The caller must be able to see the roll, not infer it from a 2xx."""
    result = await client.complete_todo_occurrence("tasks", "todo-uid-1", OCCURRENCE_ID)

    assert result["master_rolled"] is True
    assert result["master_stale"] is False
    assert result["new_master_dtstart"] == "2026-12-18T18:30:00+00:00"
    assert result["already_complete"] is False
    assert result["verified"] is True


async def test_master_already_on_the_next_occurrence_does_not_roll(client):
    """Completing an occurrence the master has already moved past is not stale.

    The master sits on 12-19 while the 12-18 occurrence is completed — a series
    whose master outran the occurrence under test, so there is nothing to heal.
    """
    client._store["body"] = RECURRING_TODO.replace(
        "RRULE:FREQ=DAILY",
        "RRULE:FREQ=DAILY;UNTIL=20261220T000000Z\nX-MASTER-START:20261219T183000Z",
    ).replace("DTSTART:20261217T183000Z", "DTSTART:20261219T183000Z").replace(
        "DUE:20261217T190000Z", "DUE:20261219T190000Z"
    )
    # The 12-18 occurrence exists in the rule but the master is past it.
    client._store["body"] = _todo_with_master_dtstart(
        "20261219T183000Z",
        "20261219T190000Z",
        overrides="""BEGIN:VTODO
UID:todo-uid-1
SUMMARY:Daily task
DTSTART:20261218T183000Z
DUE:20261218T190000Z
RECURRENCE-ID:20261218T183000Z
STATUS:NEEDS-ACTION
DTSTAMP:20261201T000000Z
END:VTODO""",
    )

    result = await client.complete_todo_occurrence("tasks", "todo-uid-1", "20261218T183000Z")

    assert result["master_rolled"] is False
    assert result["master_stale"] is False
    assert result["new_master_dtstart"] is None
    # The override is still written; only the master was already consistent.
    assert _override(client._store["body"]) is not None


async def test_stale_master_heals_every_interval_in_one_put(client):
    """A series completed by several API calls is several intervals behind.

    Healing one interval per call would leave it visibly wrong after the call
    meant to fix it, so the roll loops — and the loop still costs one PUT.
    """
    # Master on 12-16 with 12-16 and 12-17 already completed by override;
    # completing 12-18 must land the master on 12-19.
    def _override_for(day: str) -> str:
        return (
            "BEGIN:VTODO\r\n"
            "UID:todo-uid-1\r\n"
            "SUMMARY:Daily task\r\n"
            f"DTSTART:202612{day}T183000Z\r\n"
            f"DUE:202612{day}T190000Z\r\n"
            f"RECURRENCE-ID:202612{day}T183000Z\r\n"
            "STATUS:COMPLETED\r\n"
            "PERCENT-COMPLETE:100\r\n"
            f"COMPLETED:202612{day}T184500Z\r\n"
            "DTSTAMP:20261201T000000Z\r\n"
            "END:VTODO\r\n"
        )

    client._store["body"] = _todo_with_master_dtstart(
        "20261216T183000Z",
        "20261216T190000Z",
        overrides=_override_for("16") + _override_for("17"),
    )

    result = await client.complete_todo_occurrence("tasks", "todo-uid-1", "20261218T183000Z")

    assert result["master_rolled"] is True
    assert _master_start(client._store["body"]) == dt.datetime(
        2026, 12, 19, 18, 30, tzinfo=dt.UTC
    )
    # Every interval crossed, but still a single write.
    client._put.assert_called_once()


async def test_roll_keeps_a_tzid_master_in_its_own_zone(client):
    """The roll must not silently normalise a zone-bound series to floating or UTC."""
    body = """BEGIN:VCALENDAR
VERSION:2.0
PRODID:-//test//EN
BEGIN:VTIMEZONE
TZID:Europe/London
BEGIN:STANDARD
DTSTART:20261025T020000
RRULE:FREQ=YEARLY;BYMONTH=10;BYDAY=-1SU
TZOFFSETFROM:+0100
TZOFFSETTO:+0000
TZNAME:GMT
END:STANDARD
BEGIN:DAYLIGHT
DTSTART:20260329T010000
RRULE:FREQ=YEARLY;BYMONTH=3;BYDAY=-1SU
TZOFFSETFROM:+0000
TZOFFSETTO:+0100
TZNAME:BST
END:DAYLIGHT
END:VTIMEZONE
BEGIN:VTODO
UID:weekly-review-1
SUMMARY:Weekly review
DTSTART;TZID=Europe/London:20261217T183000
DUE;TZID=Europe/London:20261217T190000
RRULE:FREQ=WEEKLY;BYDAY=TH
STATUS:NEEDS-ACTION
DTSTAMP:20261201T000000Z
END:VTODO
END:VCALENDAR
"""
    client._store["body"] = body

    result = await client.complete_todo_occurrence("tasks", "weekly-review-1", "20261217T183000")

    out = ICalendar.from_ical(client._store["body"])
    master = _master(out)
    assert result["master_rolled"] is True
    # TZID survives the roll rather than becoming floating or UTC.
    assert master["DTSTART"].params.get("TZID") == "Europe/London"
    assert master["DTSTART"].dt.hour == 18
    assert master["DTSTART"].dt.day == 24
    assert master["DUE"].params.get("TZID") == "Europe/London"


async def test_roll_keeps_a_floating_master_floating(client):
    """A master with no zone must not acquire one from the expansion."""
    # Both DTSTART and DUE lose their zone: a series with one floating and one
    # zoned value is not a shape the expander resolves.
    body = (
        RECURRING_TODO.replace("DTSTART:20261217T183000Z", "DTSTART:20261217T183000")
        .replace("DUE:20261217T190000Z", "DUE:20261217T190000")
    )
    client._store["body"] = body

    await client.complete_todo_occurrence("tasks", "todo-uid-1", "20261217T183000")

    start = _master(client._store["body"])["DTSTART"]
    assert start.dt.tzinfo is None
    assert "TZID" not in start.params
    assert start.dt == dt.datetime(2026, 12, 18, 18, 30)
    # DUE rolled with it, keeping the floating shape.
    assert _master(client._store["body"])["DUE"].dt == dt.datetime(2026, 12, 18, 19, 0)


async def test_roll_keeps_an_all_day_master_a_date(client):
    """An all-day series stays a DATE across the roll, moved by whole days."""
    body = """BEGIN:VCALENDAR
VERSION:2.0
PRODID:-//test//EN
BEGIN:VTODO
UID:all-day-1
SUMMARY:Weekly review
DTSTART;VALUE=DATE:20261217
RRULE:FREQ=WEEKLY;BYDAY=TH
STATUS:NEEDS-ACTION
DTSTAMP:20261201T000000Z
END:VTODO
END:VCALENDAR
"""
    client._store["body"] = body

    await client.complete_todo_occurrence("tasks", "all-day-1", "20261217")

    start = _master(client._store["body"])["DTSTART"]
    assert isinstance(start.dt, dt.date)
    assert not isinstance(start.dt, dt.datetime)
    assert start.dt == dt.date(2026, 12, 24)


async def test_exhausted_rule_is_reported_stale_not_swallowed(client):
    """A rule that runs out while the master is behind has no next occurrence to
    roll to; the caller must see that rather than a plain success."""
    body = RECURRING_TODO.replace(
        "RRULE:FREQ=DAILY", "RRULE:FREQ=DAILY;UNTIL=20261217T183001Z"
    )
    client._store["body"] = body

    result = await client.complete_todo_occurrence("tasks", "todo-uid-1", OCCURRENCE_ID)

    assert result["master_rolled"] is False
    assert result["master_stale"] is True
    # The completion itself still stands — the occurrence is the authoritative record.
    assert result["verified"] is True
    assert _override(client._store["body"]) is not None


async def test_roll_failure_is_reported_not_raised(client, mocker):
    """A roll that cannot be computed must not fail the completion, but must be
    visible: the failure mode this codebase has already shipped twice is a tool
    that reports success while master-centric readers still show old dates."""
    real_of = recurring_ical_events.of
    calls = {"n": 0}

    def _fail_after_validation(*args, **kwargs):
        # The pre-write occurrence check expands once and legitimately succeeds;
        # only the roll's own expansion fails.
        calls["n"] += 1
        if calls["n"] > 1:
            raise RuntimeError("server rejected the REPORT")
        return real_of(*args, **kwargs)

    mocker.patch(
        "nextcloud_client.calendar.recurring_ical_events.of",
        side_effect=_fail_after_validation,
    )

    result = await client.complete_todo_occurrence("tasks", "todo-uid-1", OCCURRENCE_ID)

    assert result["master_rolled"] is False
    assert result["master_stale"] is True
    assert result["verified"] is True
    # The completion went through; only the roll did not.
    client._put.assert_called_once()
    assert _master_start(client._store["body"]) == dt.datetime(
        2026, 12, 17, 18, 30, tzinfo=dt.UTC
    )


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


async def test_already_complete_with_a_current_master_writes_nothing(client):
    """An occurrence that is already done and whose master is consistent must
    not churn the ETag."""
    # Master on 12-18: the stored completion of 12-17 is behind it, so nothing
    # to heal — this is the case the ETag-churn rationale protects.
    client._store["body"] = _todo_with_master_dtstart(
        "20261218T183000Z",
        "20261218T190000Z",
        overrides="""BEGIN:VTODO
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

    result = await client.complete_todo_occurrence("tasks", "todo-uid-1", OCCURRENCE_ID)

    assert result["already_complete"] is True
    assert result["master_rolled"] is False
    assert result["master_stale"] is False
    # The stored timestamp, not a fresh one this call never wrote.
    assert result["completed"] == "2026-12-17T18:45:00+00:00"
    client._put.assert_not_called()


async def test_already_complete_still_heals_a_stale_master(client):
    """The short-circuit exists to avoid a pointless PUT, not to preserve a
    master that is behind: that staleness is what makes the occurrence look
    pending, so it is healed here instead."""
    client._store["body"] = ALREADY_COMPLETE_TODO

    result = await client.complete_todo_occurrence("tasks", "todo-uid-1", OCCURRENCE_ID)

    assert result["already_complete"] is True
    assert result["master_rolled"] is True
    assert result["completed"] == "2026-12-17T18:45:00+00:00"
    client._put.assert_called_once()
    assert _master_start(client._store["body"]) == dt.datetime(
        2026, 12, 18, 18, 30, tzinfo=dt.UTC
    )


async def test_already_complete_survives_an_explicit_etag(client):
    """The short-circuit is about the occurrence's state, not the guard."""
    # Master already current, so the state stays a pure no-write path.
    client._store["body"] = _todo_with_master_dtstart(
        "20261218T183000Z",
        "20261218T190000Z",
        overrides="""BEGIN:VTODO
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


# ---- the read-back semantics -----------------------------------------------


async def test_written_resource_round_trips_through_the_backlog_expander(client):
    """What the write produces must be what _parse_ical_todo expands, or the
    per-occurrence completion is invisible to every read path."""
    await client.complete_todo_occurrence("tasks", "todo-uid-1", OCCURRENCE_ID)

    parsed = _client()._parse_ical_todo(client._store["body"], now=NOW)

    assert parsed is not None
    assert parsed["recurrence_resolved"] is True
    # The master now sits on 12-18, which has started and stays open.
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
