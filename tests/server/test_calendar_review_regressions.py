"""Integration coverage for calendar trash and cross-calendar bulk updates."""

import json
import logging
import uuid
from datetime import datetime, timedelta

import pytest
from mcp import ClientSession
from nextcloud_client import NextcloudClient

pytestmark = pytest.mark.integration
logger = logging.getLogger(__name__)


async def test_mcp_calendar_writes_and_occurrence_changes_in_trashed_calendar(
    nc_mcp_client: ClientSession, nc_client: NextcloudClient
) -> None:
    """MCP refuses writes and points callers to discovery after trashing."""
    calendar_name = f"review_trash_{uuid.uuid4().hex[:10]}"
    created_calendar = False
    calendar_trashed = False

    try:
        create_calendar = await nc_mcp_client.call_tool(
            "nc_calendar_manage_calendar",
            {
                "action": "create",
                "calendar_name": calendar_name,
                "display_name": f"Review trash test {calendar_name}",
            },
        )
        assert create_calendar.is_error is False, create_calendar.content
        created_calendar = True

        start = (datetime.now() + timedelta(days=7)).replace(
            hour=10, minute=0, second=0, microsecond=0
        )
        series_result = await nc_mcp_client.call_tool(
            "nc_calendar_create_event",
            {
                "calendar_name": calendar_name,
                "title": f"Trashed series {calendar_name}",
                "start_datetime": start.strftime("%Y-%m-%dT%H:%M:%S"),
                "end_datetime": (start + timedelta(minutes=30)).strftime(
                    "%Y-%m-%dT%H:%M:%S"
                ),
                "recurring": True,
                "recurrence_rule": "FREQ=DAILY;COUNT=3",
            },
        )
        assert series_result.is_error is False, series_result.content
        series_uid = json.loads(series_result.content[0].text)["uid"]

        occurrences = await nc_client.calendar.get_calendar_events(
            calendar_name,
            start_datetime=start - timedelta(days=1),
            end_datetime=start + timedelta(days=5),
        )
        recurrence_ids = sorted(
            event["recurrence_id"]
            for event in occurrences
            if event["uid"] == series_uid and event.get("recurrence_id")
        )
        assert len(recurrence_ids) == 3

        trash_result = await nc_mcp_client.call_tool(
            "nc_calendar_manage_calendar",
            {"action": "delete", "calendar_name": calendar_name},
        )
        assert trash_result.is_error is False, trash_result.content
        calendar_trashed = True

        list_result = await nc_mcp_client.call_tool("nc_calendar_list_calendars", {})
        assert list_result.is_error is False, list_result.content
        calendar_names = [
            calendar["name"]
            for calendar in json.loads(list_result.content[0].text)["calendars"]
        ]
        assert calendar_name not in calendar_names

        event_result = await nc_mcp_client.call_tool(
            "nc_calendar_create_event",
            {
                "calendar_name": calendar_name,
                "title": f"Created in trash {calendar_name}",
                "start_datetime": (start + timedelta(days=4)).strftime(
                    "%Y-%m-%dT%H:%M:%S"
                ),
                "end_datetime": (start + timedelta(days=4, minutes=30)).strftime(
                    "%Y-%m-%dT%H:%M:%S"
                ),
            },
        )
        assert event_result.is_error is True
        assert calendar_name in event_result.content[0].text
        assert "nc_calendar_list_calendars" in event_result.content[0].text

        todo_result = await nc_mcp_client.call_tool(
            "nc_calendar_create_todo",
            {
                "calendar_name": calendar_name,
                "summary": f"Task created in trash {calendar_name}",
                "due": (start + timedelta(days=5)).strftime("%Y-%m-%d"),
            },
        )
        assert todo_result.is_error is True
        assert calendar_name in todo_result.content[0].text
        assert "nc_calendar_list_calendars" in todo_result.content[0].text

        moved_start = datetime.fromisoformat(recurrence_ids[1]) + timedelta(days=1)
        update_result = await nc_mcp_client.call_tool(
            "nc_calendar_update_event",
            {
                "calendar_name": calendar_name,
                "event_uid": series_uid,
                "recurrence_id": recurrence_ids[1],
                "title": "Updated occurrence in trash",
                "start_datetime": moved_start.strftime("%Y-%m-%dT%H:%M:%S"),
                "end_datetime": (moved_start + timedelta(minutes=30)).strftime(
                    "%Y-%m-%dT%H:%M:%S"
                ),
            },
        )
        assert update_result.is_error is True
        assert calendar_name in update_result.content[0].text
        assert "nc_calendar_list_calendars" in update_result.content[0].text

        delete_result = await nc_mcp_client.call_tool(
            "nc_calendar_delete_event",
            {
                "calendar_name": calendar_name,
                "event_uid": series_uid,
                "recurrence_id": recurrence_ids[2],
            },
        )
        assert delete_result.is_error is True
        assert calendar_name in delete_result.content[0].text
        assert "nc_calendar_list_calendars" in delete_result.content[0].text
    finally:
        if created_calendar and not calendar_trashed:
            try:
                await nc_client.calendar.delete_calendar(calendar_name)
            except Exception:  # noqa: BLE001 - cleanup is best effort
                logger.warning(
                    "Could not clean up calendar %s", calendar_name, exc_info=True
                )


async def test_mcp_bulk_update_changes_only_the_requested_calendar(
    nc_mcp_client: ClientSession,
    nc_client: NextcloudClient,
    shared_calendar: str,
    shared_calendar_2: str,
) -> None:
    """Matching events in another calendar stay untouched by a scoped bulk update."""
    marker = uuid.uuid4().hex[:10]
    title = f"Bulk target {marker}"
    start = (datetime.now() + timedelta(days=7)).replace(
        hour=11, minute=0, second=0, microsecond=0
    )
    created: list[tuple[str, str]] = []

    try:
        for calendar_name in (shared_calendar, shared_calendar_2):
            result = await nc_mcp_client.call_tool(
                "nc_calendar_create_event",
                {
                    "calendar_name": calendar_name,
                    "title": title,
                    "start_datetime": start.strftime("%Y-%m-%dT%H:%M:%S"),
                    "end_datetime": (start + timedelta(minutes=30)).strftime(
                        "%Y-%m-%dT%H:%M:%S"
                    ),
                },
            )
            assert result.is_error is False, result.content
            created.append((calendar_name, json.loads(result.content[0].text)["uid"]))

        update_result = await nc_mcp_client.call_tool(
            "nc_calendar_bulk_operations",
            {
                "operation": "update",
                "calendar_name": shared_calendar,
                "title_contains": title,
                "new_title": f"Updated target {marker}",
                "start_date": start.strftime("%Y-%m-%d"),
                "end_date": (start + timedelta(days=1)).strftime("%Y-%m-%d"),
            },
        )
        assert update_result.is_error is False, update_result.content
        result_data = json.loads(update_result.content[0].text)
        assert result_data["updated_count"] == 1

        target, _ = await nc_client.calendar.get_event(shared_calendar, created[0][1])
        other, _ = await nc_client.calendar.get_event(shared_calendar_2, created[1][1])
        assert target["title"] == f"Updated target {marker}"
        assert other["title"] == title
    finally:
        for calendar_name, event_uid in created:
            try:
                await nc_client.calendar.delete_event(calendar_name, event_uid)
            except Exception:  # noqa: BLE001 - cleanup is best effort
                logger.warning(
                    "Could not clean up event %s in calendar %s",
                    event_uid,
                    calendar_name,
                    exc_info=True,
                )
