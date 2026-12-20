# Calendar App

### Calendar Tools

| Tool | Description |
|------|-------------|
| `nc_calendar_list_calendars` | List all available calendars for the user |
| `nc_calendar_create_event` | Create a comprehensive calendar event with full feature support (recurring, reminders, attendees, etc.) |
| `nc_calendar_list_events` | **Enhanced:** List events with advanced filtering (min attendees, duration, categories, status, search across all calendars). `calendar_name` is optional when `search_all_calendars=True`. Filters run before `limit`, the earliest matches are kept, and `truncated: true` means more matched than `limit` |
| `nc_calendar_get_event` | Get detailed information about a specific event |
| `nc_calendar_update_event` | Update any aspect of an existing event, or of one occurrence of a recurring event (`recurrence_id`) |
| `nc_calendar_delete_event` | Delete a calendar event, or cancel one occurrence of a recurring event (`recurrence_id`) |
| `nc_calendar_create_meeting` | Quick meeting creation with smart defaults |
| `nc_calendar_get_upcoming_events` | Get upcoming events in the next N days |
| `nc_calendar_find_availability` | Find free time slots for meetings, from your own calendars plus any attendees' free/busy |
| `nc_calendar_bulk_operations` | **New:** Bulk update, delete, or move events matching filter criteria |
| `nc_calendar_manage_calendar` | **New:** Create, delete, and manage calendar properties |
| `nc_calendar_complete_todo` | **New:** Mark a todo complete, setting `STATUS`, `PERCENT-COMPLETE` and `COMPLETED` together |
| `nc_calendar_move_todo` | Move a task to another calendar atomically, preserving its UID and complete iCalendar resource |

### Calendar Integration

The server provides comprehensive calendar integration through CalDAV, enabling you to:

- List all available calendars, including external read-only subscriptions
- Create, read, update, and delete calendar events  
- Handle recurring events with RRULE support
- Manage event reminders and notifications
- Support all-day and timed events
- Handle attendees and meeting invitations
- Organize events with categories and priorities

**Usage Examples:**

```python
# List available calendars. External subscriptions (webcal/ICS feeds) are
# included and reported with read_only=True and a `source` URL pointing at the
# upstream feed. Their events are readable through the normal event tools, but
# attempts to modify them will be rejected by Nextcloud.
calendars = await nc_calendar_list_calendars()

# Create a simple event
await nc_calendar_create_event(
    calendar_name="personal",
    title="Team Meeting",
    start_datetime="2025-07-28T14:00:00",
    end_datetime="2025-07-28T15:00:00",
    description="Weekly team sync",
    location="Conference Room A",
)

# Create a recurring weekly meeting
await nc_calendar_create_event(
    calendar_name="work",
    title="Weekly Standup",
    start_datetime="2025-07-28T09:00:00",
    end_datetime="2025-07-28T09:30:00",
    recurring=True,
    recurrence_rule="FREQ=WEEKLY;BYDAY=MO",
)

# Quick meeting creation. `timezone` defaults to the user's Nextcloud
# timezone setting; pass an IANA name to override it.
await nc_calendar_create_meeting(
    title="Client Call",
    date="2025-07-28",
    time="15:00",
    duration_minutes=60,
    attendees="client@example.com,colleague@company.com",
)

# Get upcoming events
events = await nc_calendar_get_upcoming_events(days_ahead=7)

# Advanced search - find all meetings with 5+ attendees lasting 2+ hours
long_meetings = await nc_calendar_list_events(
    calendar_name="",  # Search all calendars
    search_all_calendars=True,
    start_date="2025-07-01",
    end_date="2025-07-31",
    min_attendees=5,
    min_duration_minutes=120,
    title_contains="meeting",
)

# Find availability for a 1-hour meeting with specific attendees
availability = await nc_calendar_find_availability(
    duration_minutes=60,
    attendees="sarah@company.com,mike@company.com",
    date_range_start="2025-07-28",
    date_range_end="2025-08-04",
    business_hours_only=True,
    exclude_weekends=True,
    preferred_times="09:00-12:00,14:00-17:00",
    timezone="Europe/Amsterdam",
)

# Bulk update all team meetings to new location
bulk_result = await nc_calendar_bulk_operations(
    operation="update",
    title_contains="team meeting",
    start_date="2025-08-01",
    end_date="2025-08-31",
    new_location="Conference Room B",
    new_reminder_minutes=15,
)
# Each stored event is acted on once. A matched occurrence of a recurring
# event stands for its whole series, so update/delete skip it (status
# "skipped") unless apply_to_series=True. Move never takes a recurring series.

# Create a new project calendar
new_calendar = await nc_calendar_manage_calendar(
    action="create",
    calendar_name="project-alpha",
    display_name="Project Alpha Calendar",
    description="Calendar for Project Alpha team",
    color="#FF5722",
)
```

## One occurrence of a recurring event

A recurring event is one stored object: the series, plus an override for each
occurrence that differs from it. Without `recurrence_id`,
`nc_calendar_update_event` and `nc_calendar_delete_event` act on that whole
object, so on every occurrence. Pass `recurrence_id` to act on one occurrence
only. Its value is the occurrence's original start, exactly as
`nc_calendar_list_events` reports it in `recurrence_id`; an instant in another
UTC offset matches too.

```python
# The weekly lunch on 24 November moves to the Friday, nothing else changes.
await nc_calendar_update_event(
    calendar_name="personal",
    event_uid="lunch-series-uid",
    recurrence_id="2026-11-24T12:00:00-08:00",
    start_datetime="2026-11-27T12:00:00",
    end_datetime="2026-11-27T13:00:00",
)

# The one on 1 December is cancelled; the series keeps the rest.
await nc_calendar_delete_event(
    calendar_name="personal",
    event_uid="lunch-series-uid",
    recurrence_id="2026-12-01T12:00:00-08:00",
)
```

- **Update** writes an RFC 5545 override (`RECURRENCE-ID`) that starts as a
  copy of the occurrence, so fields you leave out keep their values. Updating
  the same occurrence again edits that override. The series fields
  (`recurring`, `recurrence_rule`, `recurrence_end_date`) are rejected with
  `recurrence_id`.
- **Delete** adds an `EXDATE` to the series, in the series' own value type and
  zone, and removes any override for that occurrence.
- A `recurrence_id` that names no occurrence (a typo, a cancelled one, a
  non-recurring event) is an error. Nothing is written.
- Series-wide updates and `nc_calendar_get_event` always use the series
  itself, never one of its overrides, whatever order they are stored in.

## Finding availability

`nc_calendar_find_availability` subtracts busy time from the windows you are
willing to meet in and returns what is left.

**Slots are maximal free windows, not a grid.** A free morning comes back once
as a single 09:00-12:00 slot of 180 minutes rather than as five overlapping
60-minute candidates. Pick any sub-range of at least `duration_minutes` from a
slot.

**Not everything on a calendar consumes time.** Ignored as busy:

- events marked free (`TRANSP:TRANSPARENT`);
- events on a calendar set to "never show me as busy"
  (`schedule-calendar-transp: transparent`, RFC 4791 5.2.9);
- cancelled events;
- all-day events, unless you pass `include_all_day=True`. Birthdays, name days
  and subscribed school-holiday feeds are all-day and opaque, and honouring
  them would blank out entire working days.

**Attendees are looked up for real.** Each address in `attendees` is resolved
through an RFC 6638 free/busy request to the scheduling outbox, and their busy
time is merged with yours. An attendee the server will not report on raises an
error rather than being quietly treated as free.

**The window.** `date_range_start` defaults to now and is never allowed into the
past; `date_range_end` defaults to a week later. The response reports the window
that was actually searched.

`timezone` (an IANA name) is the zone `business_hours_only` (09:00-17:00) and
`preferred_times` are expressed in. An unknown name is an **error**, not a
fallback -- business hours in the wrong zone are a confidently wrong answer.
Omitting it uses the server's current UTC offset, which is why a window that
crosses a daylight-saving change is better served by naming the zone.

`preferred_times`, when given, *replaces* business hours rather than narrowing
them -- so `preferred_times="19:00-21:00"` finds evening slots without also
having to unset `business_hours_only`. Overlapping ranges are merged (so the
same free time is never returned twice), and a malformed range is logged and
skipped rather than failing the whole query.

**A calendar that cannot be read is an error too.** If one of your calendars
fails to load during the search it is not skipped: it would contribute no busy
time and its booked hours would be offered as free. The same holds for an
attendee the server will not report free/busy for.

```python
availability = await nc_calendar_find_availability(
    duration_minutes=45,
    date_range_start="2025-07-28",
    date_range_end="2025-07-30",
    timezone="Europe/Amsterdam",
)
# -> {"available_slots": [{"start": "2025-07-28T09:00:00+02:00",
#                          "end":   "2025-07-28T11:00:00+02:00",
#                          "duration_minutes": 120,
#                          "date":  "2025-07-28"}, ...],
#     "duration_requested": 45,
#     "date_range_start": "2025-07-28T09:14:03+02:00",
#     "date_range_end":   "2025-07-30T23:59:59+02:00",
#     "attendees_checked": [],
#     "business_hours_only": true}
```

## Subtasks and parent links

`nc_calendar_create_todo` accepts `parent_uid` to create a subtask. Only the
child stores `RELATED-TO;RELTYPE=PARENT:<uid>`; creating or changing this link
does not rewrite either parent. `nc_calendar_list_todos` and
`nc_calendar_search_todos` return `parent_uid` (or `null` for a task with no
parent).

```python
child = await nc_calendar_create_todo(
    calendar_name="personal", summary="Collect documents", parent_uid="parent-uid"
)
await nc_calendar_update_todo(
    calendar_name="personal", todo_uid=child["uid"], parent_uid="another-parent-uid"
)
await nc_calendar_update_todo(
    calendar_name="personal", todo_uid=child["uid"], parent_uid=""
)
```

On update, omitting `parent_uid` (or passing `None`) keeps the current parent;
an empty string removes the parent relation. Other `RELATED-TO` relations
are preserved. The parent UID is a reference; the tools do not validate the
hierarchy or prevent cycles.

## Moving a task between lists

```python
result = await nc_calendar_move_todo(
    source_calendar_name="personal",
    target_calendar_name="work",
    todo_uid="task-uid",
)
# result contains success, timestamp, uid, calendar_name and the new href.
```

The destination calendar must already exist and differ from the source.
CalDAV `MOVE` preserves the entire resource, including recurrence overrides,
parent links and unknown properties, without reserializing it. The request
uses `Overwrite: F` and the source ETag in `If-Match`: a destination conflict
or a concurrent source edit refuses the move and leaves the source in place.
Re-read the task before retrying after a concurrent edit.

Moving a parent does **not** move its subtasks. They remain in their current
list and continue pointing to the same parent UID, now in another calendar.
Move each subtask separately if the whole hierarchy should share a list.

## Completing a todo

`nc_calendar_complete_todo` exists because RFC 5545 treats `STATUS`,
`PERCENT-COMPLETE` and `COMPLETED` as independent properties. Setting only
`status="COMPLETED"` via `nc_calendar_update_todo` leaves `PERCENT-COMPLETE` at
its previous value and writes no completion timestamp, so clients that surface
progress or completion dates disagree about whether the task is done.

```python
# Sets all three properties; `completed` defaults to now (UTC).
await nc_calendar_complete_todo(
    calendar_name="Personal",
    todo_uid="abc-123",
)

# Backdate the completion.
await nc_calendar_complete_todo(
    calendar_name="Personal",
    todo_uid="abc-123",
    completed="2026-01-01T09:00:00+00:00",
)
```

The response reports `verified: true` when the stored resource was re-read and
confirmed to carry the completion. `verified: false` means the write was sent
but the confirmation could not be read back — treat it as "probably done, check
before believing it", not as a failure. A todo completed without a
`recurrence_id` takes a different path with no re-read step at all, so its
`verified` is `null` — no claim is made about the stored resource either way.

Not idempotent: a second call without an explicit `completed` restamps the
timestamp. (Completing an already-completed *occurrence* is the exception — see
below.)

## Guarding a todo update against a concurrent change

`nc_calendar_update_todo` and `nc_calendar_complete_todo` both take an optional
`etag`. Pass the one you read the todo with and the write is refused if
anything changed in between, so a read-modify-write cycle cannot silently
discard someone else's edit.

```python
todos = await nc_calendar_list_todos(calendar_name="Personal")
todo = next(t for t in todos["todos"] if t["uid"] == "abc-123")

result = await nc_calendar_update_todo(
    calendar_name="Personal",
    todo_uid="abc-123",
    summary="Revised title",
    etag=todo["etag"],
)

# The write returns the next ETag, so a follow-up update stays guarded
# without re-reading.
await nc_calendar_update_todo(
    calendar_name="Personal",
    todo_uid="abc-123",
    priority=1,
    etag=result["etag"],
)
```

If the todo moved on, the call fails with a message naming the recovery —
re-read it, re-apply your change on the current copy, and retry. Omitting
`etag` still guards the instant inside the call itself, but not the window
since your read.

One caveat on chaining: `etag` comes back empty if the server sent no `ETag`
header on the write. Passing an empty value is the same as passing none, so a
chain built on it degrades to unguarded silently rather than failing. If a
write is worth guarding, check the returned `etag` is non-empty before
chaining it, and re-read with `nc_calendar_list_todos` if it is not.

On `nc_calendar_complete_todo` the `etag` is rarely wanted: marking a task done
is usually the intended outcome whatever else changed. It is offered so that a
caller who *does* want a guarded completion is not pushed back onto
`nc_calendar_update_todo` and its three-property footgun.

## Recurring todos

CalDAV does not expand VTODO recurrences: a `calendar-query` returns only the
master component, whose `DTSTART`/`DUE` describe the **first** instance of the
series. A chore created in 2023 that repeats every June therefore keeps
reporting `due: "2023-06-15"` forever, which reads as "three years overdue" even
though the current instance ran a few weeks ago.

`nc_calendar_list_todos` and `nc_calendar_search_todos` expand the recurrence
set client-side and describe the **unfinished backlog** of the series:

| Field | Meaning |
|-------|---------|
| `recurring` | `true` when the todo has an `RRULE` |
| `recurrence_rule` | The RFC 5545 rule, e.g. `FREQ=MONTHLY;BYMONTHDAY=28` |
| `pending_count` | How many occurrences have started and are not done (`0` = up to date) |
| `oldest_pending_dtstart` / `oldest_pending_due` | The oldest unfinished occurrence — how far the backlog reaches back |
| `current_dtstart` / `current_due` | The most recent unfinished occurrence — the one to work on now |
| `recurrence_resolved` | `false` when the expansion failed, so the fields above are absent because they could not be computed — not because the backlog is empty |

An occurrence is **pending** when it has started (`DTSTART <= now`) and is not
done. Expansion applies `EXDATE` and `RECURRENCE-ID` overrides, which is what
makes per-instance completion visible: clients that materialise recurrences
(jtx Board via DAVx5, for one) write one override per instance and mark
finished ones `STATUS:COMPLETED`. `PERCENT-COMPLETE:100` counts as done too,
since some clients set only that. The result therefore matches the open items
such an app shows for the same series.

For a series with no overrides at all, every started occurrence counts as
pending — there is nothing recording that any of them were done.

**When judging whether a recurring todo is overdue, read `current_due` (or
`oldest_pending_due`), never `due`.** `dtstart`/`due` are deliberately left as
stored so that updates keep addressing the series rather than a single
instance.

Two bounds worth knowing: the backlog is searched over the last three years, so
`pending_count` is a lower bound for a long-abandoned series; and if the
recurrence cannot be resolved at all (no `DTSTART` to anchor the rule, or an
unexpandable rule) every field above is omitted and `recurrence_resolved` is
`false` — "unknown", never silently "nothing pending".

### Completing one occurrence

`nc_calendar_complete_todo` takes an optional `recurrence_id`. The completion is
written as an RFC 5545 override for that single instance — a component tagged
with `RECURRENCE-ID` — so the rest of the series keeps repeating and `status` on
the master keeps reading `NEEDS-ACTION`. The master's own `DTSTART`/`DUE` are
not touched: the series, the rule and every other occurrence are left as they
are, and the completed occurrence is out of the backlog because the expansion
reads the override, not the master's dates.

| field | meaning |
| --- | --- |
| `verified` | the stored override was re-read and confirmed complete |
| `already_complete` | the occurrence was already done before the call; the original completion timestamp is reported back instead of a new one, and nothing is written |

An `already_complete` occurrence writes nothing (re-stamping an existing
completion would churn the `ETag`). A **cancelled** occurrence is the exception
that writes nothing at all: it is **refused** with an error, because completing
it would rewrite a deliberate removal and the tool will not report a completion
it never wrote.

### Creating and changing a recurring todo

`nc_calendar_create_todo` and `nc_calendar_update_todo` take the same
`recurrence_rule` / `recurrence_end_date` pair as the event tools. A recurring
todo needs a `dtstart`: RFC 5545 anchors the rule there, and the expansion above
has nothing to resolve without it, so a rule without one is rejected.

```python
# Rent is due on the 1st of every month, until the end of the year
await nc_calendar_create_todo(
    calendar_name="Personal",
    summary="Pay rent",
    dtstart="2026-01-01",
    due="2026-01-01",
    recurrence_rule="FREQ=MONTHLY;BYMONTHDAY=1",
    recurrence_end_date="2026-12-31",
)
```

On update, `recurrence_rule=""` removes the series, and `recurrence_end_date`
alone re-bounds the stored rule. A todo updated without either keeps its rule.
