"""Integration tests: change or cancel one occurrence of a recurring event.

Round-trips through a real Nextcloud: the series is created, one occurrence is
moved, another cancelled, and the expanded listing must show exactly those two
changes while every other occurrence keeps the series' values.
"""

import logging
import uuid
from datetime import datetime, timedelta

import pytest
from nextcloud_client import NextcloudClient

logger = logging.getLogger(__name__)

pytestmark = pytest.mark.integration


@pytest.fixture
async def weekly_series(nc_client: NextcloudClient, temporary_calendar: str):
    """A four-week series starting next week, Tuesdays 18:00 Europe/Berlin."""
    start = datetime.now() + timedelta(days=7)
    start = start - timedelta(days=(start.weekday() - 1) % 7)  # a Tuesday
    first = start.strftime("%Y-%m-%dT18:00:00")
    event_data = {
        "title": f"Occurrence test {uuid.uuid4().hex[:8]}",
        "start_datetime": first,
        "end_datetime": start.strftime("%Y-%m-%dT19:00:00"),
        "timezone": "Europe/Berlin",
        "location": "Studio",
        "recurring": True,
        "recurrence_rule": "FREQ=WEEKLY;COUNT=4;BYDAY=TU",
    }
    result = await nc_client.calendar.create_event(temporary_calendar, event_data)
    uid = result["uid"]
    try:
        yield {"uid": uid, "calendar": temporary_calendar, "first": start}
    finally:
        await nc_client.calendar.delete_event(temporary_calendar, uid)


async def _occurrences(nc_client: NextcloudClient, series: dict) -> list[dict]:
    first = series["first"]
    events = await nc_client.calendar.get_calendar_events(
        series["calendar"],
        start_datetime=first - timedelta(days=1),
        end_datetime=first + timedelta(days=40),
    )
    return sorted(
        (e for e in events if e["uid"] == series["uid"]),
        key=lambda e: e["start_datetime"],
    )


async def test_move_one_and_cancel_one_occurrence(
    nc_client: NextcloudClient, weekly_series: dict
):
    before = await _occurrences(nc_client, weekly_series)
    assert len(before) == 4
    second, third = before[1]["recurrence_id"], before[2]["recurrence_id"]

    moved_day = datetime.fromisoformat(second) + timedelta(days=3)
    await nc_client.calendar.update_event_occurrence(
        weekly_series["calendar"],
        weekly_series["uid"],
        second,
        {
            "title": "Moved one",
            "start_datetime": moved_day.strftime("%Y-%m-%dT12:00:00"),
            "end_datetime": moved_day.strftime("%Y-%m-%dT13:00:00"),
        },
    )
    await nc_client.calendar.delete_event_occurrence(
        weekly_series["calendar"], weekly_series["uid"], third
    )

    after = await _occurrences(nc_client, weekly_series)
    assert len(after) == 3
    titles = [e["title"] for e in after]
    assert titles.count("Moved one") == 1
    moved = next(e for e in after if e["title"] == "Moved one")
    assert moved["start_datetime"].startswith(moved_day.strftime("%Y-%m-%dT12:00"))
    assert moved["location"] == "Studio"
    untouched = [e for e in after if e["title"] != "Moved one"]
    assert [e["recurrence_id"] for e in untouched] == [
        before[0]["recurrence_id"],
        before[3]["recurrence_id"],
    ]

    # The series itself is unchanged.
    master, _ = await nc_client.calendar.get_event(
        weekly_series["calendar"], weekly_series["uid"]
    )
    assert master["title"] == before[0]["title"]
    assert master.get("recurring") is True


async def test_unknown_occurrence_changes_nothing(
    nc_client: NextcloudClient, weekly_series: dict
):
    before = await _occurrences(nc_client, weekly_series)
    not_an_occurrence = (
        datetime.fromisoformat(before[0]["recurrence_id"]) + timedelta(days=1)
    ).isoformat()

    with pytest.raises(ValueError, match="No occurrence"):
        await nc_client.calendar.delete_event_occurrence(
            weekly_series["calendar"], weekly_series["uid"], not_an_occurrence
        )

    assert await _occurrences(nc_client, weekly_series) == before
