"""Integration tests for Calendar VTODO (task) operations."""

import logging
import uuid
from datetime import datetime, timedelta

import pytest
from caldav.elements import cdav
from httpx2 import HTTPStatusError
from nextcloud_client import NextcloudClient

logger = logging.getLogger(__name__)

# Mark all tests in this module as integration tests
pytestmark = pytest.mark.integration


@pytest.fixture
async def temporary_todo(nc_client: NextcloudClient, temporary_calendar: str):
    """Create a temporary todo for testing and clean up afterward."""
    todo_uid = None
    calendar_name = temporary_calendar

    # Create a test todo
    tomorrow = datetime.now() + timedelta(days=1)
    todo_data = {
        "summary": f"Test Task {uuid.uuid4().hex[:8]}",
        "description": "Test todo created by integration tests",
        "status": "NEEDS-ACTION",
        "priority": 5,
        "due": tomorrow.strftime("%Y-%m-%dT18:00:00"),
        "categories": "testing",
    }

    try:
        logger.info("Creating temporary todo in calendar: %s", calendar_name)
        result = await nc_client.calendar.create_todo(calendar_name, todo_data)
        todo_uid = result.get("uid")

        if not todo_uid:
            pytest.fail("Failed to create temporary todo")

        logger.info("Created temporary todo with UID: %s", todo_uid)
        yield {"uid": todo_uid, "calendar_name": calendar_name, "data": todo_data}

    finally:
        # Cleanup
        if todo_uid:
            try:
                logger.info("Cleaning up temporary todo: %s", todo_uid)
                await nc_client.calendar.delete_todo(calendar_name, todo_uid)
                logger.info("Successfully deleted temporary todo: %s", todo_uid)
            except HTTPStatusError as e:
                if e.response.status_code != 404:
                    logger.error("Error deleting temporary todo %s: %s", todo_uid, e)
            except Exception as e:
                logger.error(
                    "Unexpected error deleting temporary todo %s: %s", todo_uid, e
                )


# ============= Basic CRUD Tests =============


async def test_create_and_delete_todo(
    nc_client: NextcloudClient, temporary_calendar: str
):
    """Test creating and deleting a basic todo."""
    calendar_name = temporary_calendar

    # Create todo
    tomorrow = datetime.now() + timedelta(days=1)
    todo_data = {
        "summary": "Integration Test Task",
        "description": "Test task for integration testing",
        "status": "NEEDS-ACTION",
        "priority": 3,
        "due": tomorrow.strftime("%Y-%m-%dT18:00:00"),
        "categories": "testing,integration",
    }

    try:
        result = await nc_client.calendar.create_todo(calendar_name, todo_data)
        assert "uid" in result
        assert result["status_code"] in [200, 201, 204]

        todo_uid = result["uid"]
        logger.info("Created todo with UID: %s", todo_uid)

        # Verify todo was created by listing todos
        todos = await nc_client.calendar.list_todos(calendar_name)
        todo_uids = [todo.get("uid") for todo in todos]
        assert todo_uid in todo_uids

        # Find our todo in the list
        our_todo = next((t for t in todos if t.get("uid") == todo_uid), None)
        assert our_todo is not None
        assert our_todo["summary"] == "Integration Test Task"
        assert our_todo["status"] == "NEEDS-ACTION"
        assert our_todo["priority"] == 3

        # Delete todo
        delete_result = await nc_client.calendar.delete_todo(calendar_name, todo_uid)
        assert delete_result["status_code"] in [200, 204, 404]

        logger.info("Successfully deleted todo: %s", todo_uid)

    except Exception as e:
        logger.error("Test failed: %s", e)
        raise


async def test_list_todos(nc_client: NextcloudClient, temporary_calendar: str):
    """Test listing todos in a calendar."""
    calendar_name = temporary_calendar

    # Create multiple todos
    todo_uids = []
    for i in range(3):
        todo_data = {
            "summary": f"Test Task {i + 1}",
            "description": f"Task number {i + 1}",
            "status": "NEEDS-ACTION",
            "priority": i + 1,
        }
        result = await nc_client.calendar.create_todo(calendar_name, todo_data)
        todo_uids.append(result["uid"])

    try:
        # List todos
        todos = await nc_client.calendar.list_todos(calendar_name)

        assert isinstance(todos, list)
        assert len(todos) >= 3  # At least our 3 todos

        # Check structure
        for todo in todos:
            assert "uid" in todo
            assert "summary" in todo
            assert "status" in todo
            assert "priority" in todo

        # Verify our todos are in the list
        listed_uids = [todo["uid"] for todo in todos]
        for uid in todo_uids:
            assert uid in listed_uids

        logger.info("Found %s todos in calendar", len(todos))

    finally:
        # Cleanup
        for uid in todo_uids:
            try:
                await nc_client.calendar.delete_todo(calendar_name, uid)
            except Exception:
                pass


async def test_update_todo(nc_client: NextcloudClient, temporary_todo: dict):
    """Test updating an existing todo."""
    calendar_name = temporary_todo["calendar_name"]
    todo_uid = temporary_todo["uid"]

    # Update todo data
    updated_data = {
        "summary": "Updated Test Task Title",
        "description": "Updated description for test task",
        "status": "IN-PROCESS",
        "priority": 1,  # High priority
        "percent_complete": 50,
    }

    try:
        result = await nc_client.calendar.update_todo(
            calendar_name, todo_uid, updated_data
        )
        assert result["uid"] == todo_uid

        # Verify updates by listing todos
        todos = await nc_client.calendar.list_todos(calendar_name)
        updated_todo = next((t for t in todos if t["uid"] == todo_uid), None)

        assert updated_todo is not None
        assert updated_todo["summary"] == "Updated Test Task Title"
        assert updated_todo["description"] == "Updated description for test task"
        assert updated_todo["status"] == "IN-PROCESS"
        assert updated_todo["priority"] == 1
        assert updated_todo["percent_complete"] == 50

        logger.info("Successfully updated todo: %s", todo_uid)

    except Exception as e:
        logger.error("Todo update test failed: %s", e)
        raise


async def test_todo_with_dates(nc_client: NextcloudClient, temporary_calendar: str):
    """Test creating a todo with start, due, and completed dates."""
    calendar_name = temporary_calendar

    now = datetime.now()
    start_date = now + timedelta(days=1)
    due_date = now + timedelta(days=7)

    todo_data = {
        "summary": "Task with Dates",
        "description": "Test task with various date fields",
        "status": "NEEDS-ACTION",
        "dtstart": start_date.strftime("%Y-%m-%dT09:00:00"),
        "due": due_date.strftime("%Y-%m-%dT17:00:00"),
    }

    try:
        result = await nc_client.calendar.create_todo(calendar_name, todo_data)
        todo_uid = result["uid"]
        logger.info("Created todo with dates, UID: %s", todo_uid)

        # Verify dates
        todos = await nc_client.calendar.list_todos(calendar_name)
        created_todo = next((t for t in todos if t["uid"] == todo_uid), None)

        assert created_todo is not None
        assert created_todo["summary"] == "Task with Dates"
        assert "dtstart" in created_todo
        assert "due" in created_todo

        # Cleanup
        await nc_client.calendar.delete_todo(calendar_name, todo_uid)

    except Exception as e:
        logger.error("Date handling test failed: %s", e)
        raise


# ============= Advanced Feature Tests =============


async def test_todo_status_transitions(
    nc_client: NextcloudClient, temporary_calendar: str
):
    """Test transitioning through different todo statuses."""
    calendar_name = temporary_calendar

    todo_data = {
        "summary": "Status Transition Test",
        "description": "Testing status changes",
        "status": "NEEDS-ACTION",
    }

    result = await nc_client.calendar.create_todo(calendar_name, todo_data)
    todo_uid = result["uid"]

    try:
        # Transition: NEEDS-ACTION → IN-PROCESS
        await nc_client.calendar.update_todo(
            calendar_name,
            todo_uid,
            {"status": "IN-PROCESS", "percent_complete": 25},
        )

        todos = await nc_client.calendar.list_todos(calendar_name)
        todo = next((t for t in todos if t["uid"] == todo_uid), None)
        assert todo["status"] == "IN-PROCESS"
        assert todo["percent_complete"] == 25

        # Transition: IN-PROCESS → COMPLETED
        completed_time = datetime.now().strftime("%Y-%m-%dT%H:%M:%S")
        await nc_client.calendar.update_todo(
            calendar_name,
            todo_uid,
            {
                "status": "COMPLETED",
                "percent_complete": 100,
                "completed": completed_time,
            },
        )

        todos = await nc_client.calendar.list_todos(calendar_name)
        todo = next((t for t in todos if t["uid"] == todo_uid), None)
        assert todo["status"] == "COMPLETED"
        assert todo["percent_complete"] == 100
        assert "completed" in todo

        logger.info("Successfully transitioned todo through statuses: %s", todo_uid)

    finally:
        await nc_client.calendar.delete_todo(calendar_name, todo_uid)


async def test_todo_priority_levels(
    nc_client: NextcloudClient, temporary_calendar: str
):
    """Test different priority levels (0=undefined, 1=highest, 9=lowest)."""
    calendar_name = temporary_calendar
    priorities = [0, 1, 5, 9]
    priority_labels = {0: "Undefined", 1: "Highest", 5: "Medium", 9: "Lowest"}
    todo_uids = []

    try:
        # Create todos with different priorities
        for priority in priorities:
            todo_data = {
                "summary": f"Priority {priority} Task ({priority_labels[priority]})",
                "status": "NEEDS-ACTION",
                "priority": priority,
            }
            result = await nc_client.calendar.create_todo(calendar_name, todo_data)
            todo_uids.append((result["uid"], priority))

        # Verify all priorities
        todos = await nc_client.calendar.list_todos(calendar_name)

        for uid, expected_priority in todo_uids:
            todo = next((t for t in todos if t["uid"] == uid), None)
            assert todo is not None
            assert todo["priority"] == expected_priority

        logger.info("Successfully tested priority levels: %s", priorities)

    finally:
        # Cleanup
        for uid, _ in todo_uids:
            try:
                await nc_client.calendar.delete_todo(calendar_name, uid)
            except Exception:
                pass


async def test_todo_with_categories(
    nc_client: NextcloudClient, temporary_calendar: str
):
    """Test creating a todo with multiple categories."""
    calendar_name = temporary_calendar

    todo_data = {
        "summary": "Task with Categories",
        "description": "Testing category support",
        "status": "NEEDS-ACTION",
        "categories": "work,meeting,important,quarterly",
    }

    try:
        result = await nc_client.calendar.create_todo(calendar_name, todo_data)
        todo_uid = result["uid"]
        logger.info("Created todo with categories, UID: %s", todo_uid)

        # Verify categories
        todos = await nc_client.calendar.list_todos(calendar_name)
        created_todo = next((t for t in todos if t["uid"] == todo_uid), None)

        assert created_todo is not None
        assert "categories" in created_todo
        categories_str = created_todo["categories"]
        assert "work" in categories_str
        assert "meeting" in categories_str
        assert "important" in categories_str
        assert "quarterly" in categories_str

        # Cleanup
        await nc_client.calendar.delete_todo(calendar_name, todo_uid)

    except Exception as e:
        logger.error("Categories test failed: %s", e)
        raise


async def test_search_todos_across_calendars(
    nc_client: NextcloudClient, temporary_calendar: str, shared_calendar_2: str
):
    """Test searching for todos across multiple calendars.

    Uses two shared test calendars to avoid rate limiting.
    """
    # Use existing shared calendars to avoid rate limits
    cal1_name = temporary_calendar  # First shared test calendar
    cal2_name = shared_calendar_2  # Second shared test calendar

    try:
        # Create todos in both calendars
        todo1_data = {"summary": "Task in Calendar 1", "status": "NEEDS-ACTION"}
        todo2_data = {"summary": "Task in Calendar 2", "status": "IN-PROCESS"}

        result1 = await nc_client.calendar.create_todo(cal1_name, todo1_data)
        result2 = await nc_client.calendar.create_todo(cal2_name, todo2_data)

        # Search across all calendars
        all_todos = await nc_client.calendar.search_todos_across_calendars()

        assert isinstance(all_todos, list)

        # Find our todos
        todo1 = next((t for t in all_todos if t["uid"] == result1["uid"]), None)
        todo2 = next((t for t in all_todos if t["uid"] == result2["uid"]), None)

        assert todo1 is not None
        assert todo2 is not None
        assert "calendar_name" in todo1
        assert "calendar_name" in todo2
        assert todo1["calendar_name"] == cal1_name
        assert todo2["calendar_name"] == cal2_name

        logger.info("Found %s todos across all calendars", len(all_todos))

    finally:
        # Cleanup: Delete only the todos we created (calendars are reused/built-in)
        try:
            await nc_client.calendar.delete_todo(cal1_name, result1["uid"])
        except Exception:
            pass
        try:
            await nc_client.calendar.delete_todo(cal2_name, result2["uid"])
        except Exception:
            pass


# ============= Edge Case Tests =============


async def test_get_nonexistent_todo(
    nc_client: NextcloudClient, temporary_calendar: str
):
    """Test attempting to retrieve a non-existent todo."""
    calendar_name = temporary_calendar
    fake_uid = f"nonexistent-{uuid.uuid4()}"

    # List todos to ensure it doesn't exist
    todos = await nc_client.calendar.list_todos(calendar_name)
    matching_todos = [t for t in todos if t.get("uid") == fake_uid]
    assert len(matching_todos) == 0

    logger.info("Verified nonexistent todo UID: %s", fake_uid)


async def test_delete_nonexistent_todo(
    nc_client: NextcloudClient, temporary_calendar: str
):
    """Test deleting a non-existent todo."""
    calendar_name = temporary_calendar
    fake_uid = f"nonexistent-{uuid.uuid4()}"

    result = await nc_client.calendar.delete_todo(calendar_name, fake_uid)
    assert result["status_code"] == 404
    logger.info("Correctly got 404 for deleting nonexistent todo: %s", fake_uid)


async def test_list_todos_with_filters(
    nc_client: NextcloudClient, temporary_calendar: str
):
    """Test listing todos with various filters."""
    calendar_name = temporary_calendar

    # Create todos with different statuses and priorities
    test_todos = [
        {
            "summary": "High Priority Task",
            "status": "NEEDS-ACTION",
            "priority": 1,
            "categories": "urgent",
        },
        {
            "summary": "In Progress Task",
            "status": "IN-PROCESS",
            "priority": 5,
            "categories": "work",
        },
        {
            "summary": "Low Priority Task",
            "status": "NEEDS-ACTION",
            "priority": 9,
            "categories": "someday",
        },
    ]

    created_uids = []

    try:
        # Create test todos
        for todo_data in test_todos:
            result = await nc_client.calendar.create_todo(calendar_name, todo_data)
            created_uids.append(result["uid"])

        # Test basic list without filters
        all_todos = await nc_client.calendar.list_todos(calendar_name)
        assert len(all_todos) >= 3

        # Verify all our todos are in the list
        our_todo_uids = [t["uid"] for t in all_todos if t["uid"] in created_uids]
        assert len(our_todo_uids) == 3

        logger.info("Successfully created and listed %s test todos", len(created_uids))

    finally:
        # Cleanup
        for uid in created_uids:
            try:
                await nc_client.calendar.delete_todo(calendar_name, uid)
            except Exception:
                pass


async def _raw_todo(
    nc_client: NextcloudClient, calendar_name: str, uid: str
) -> tuple[bytes, str, str]:
    """Fetch the server's stored VTODO data, ETag, and resource URL."""
    await nc_client.calendar._ensure_calendar_home()
    calendar = await nc_client.calendar._get_calendar(calendar_name)
    todo = await nc_client.calendar._async_object_by_uid(
        calendar, uid, cdav.CompFilter("VTODO")
    )
    await todo.load()
    response = await nc_client.calendar._dav_client.request(str(todo.url), "GET")
    return (
        response._raw_body,
        await nc_client.calendar._object_etag(todo),
        str(todo.url),
    )


async def test_subtask_parent_unchanged_on_create_reparent_and_clear(
    nc_client: NextcloudClient, temporary_calendar: str
):
    """Parent links belong only to the child and preserve the parent's old ETag."""
    calendar = temporary_calendar
    uids: list[str] = []
    try:
        parent_a = await nc_client.calendar.create_todo(
            calendar, {"summary": "Parent A"}
        )
        parent_b = await nc_client.calendar.create_todo(
            calendar, {"summary": "Parent B"}
        )
        uids.extend([parent_a["uid"], parent_b["uid"]])
        original = {uid: await _raw_todo(nc_client, calendar, uid) for uid in uids}

        child = await nc_client.calendar.create_todo(
            calendar, {"summary": "Child", "parent_uid": parent_a["uid"]}
        )
        uids.append(child["uid"])
        child_todo = next(
            item
            for item in await nc_client.calendar.list_todos(calendar)
            if item["uid"] == child["uid"]
        )
        assert child_todo["parent_uid"] == parent_a["uid"]
        assert (
            await _raw_todo(nc_client, calendar, parent_a["uid"])
            == original[parent_a["uid"]]
        )
        assert (
            await _raw_todo(nc_client, calendar, parent_b["uid"])
            == original[parent_b["uid"]]
        )

        await nc_client.calendar.update_todo(
            calendar, child["uid"], {"parent_uid": parent_b["uid"]}
        )
        child_todo = next(
            item
            for item in await nc_client.calendar.list_todos(calendar)
            if item["uid"] == child["uid"]
        )
        assert child_todo["parent_uid"] == parent_b["uid"]
        assert (
            await _raw_todo(nc_client, calendar, parent_a["uid"])
            == original[parent_a["uid"]]
        )
        assert (
            await _raw_todo(nc_client, calendar, parent_b["uid"])
            == original[parent_b["uid"]]
        )

        await nc_client.calendar.update_todo(calendar, child["uid"], {"parent_uid": ""})
        child_todo = next(
            item
            for item in await nc_client.calendar.list_todos(calendar)
            if item["uid"] == child["uid"]
        )
        assert child_todo.get("parent_uid") in (None, "")
        assert (
            await _raw_todo(nc_client, calendar, parent_a["uid"])
            == original[parent_a["uid"]]
        )
        assert (
            await _raw_todo(nc_client, calendar, parent_b["uid"])
            == original[parent_b["uid"]]
        )
        updated = await nc_client.calendar.update_todo(
            calendar,
            parent_a["uid"],
            {"summary": "Parent A updated"},
            etag=original[parent_a["uid"]][1],
        )
        assert updated["uid"] == parent_a["uid"]
    finally:
        for uid in reversed(uids):
            try:
                await nc_client.calendar.delete_todo(calendar, uid)
            except Exception:
                logger.exception("Could not clean up todo %s", uid)


async def test_move_todo_keeps_raw_resource_and_returns_target_details(
    nc_client: NextcloudClient, temporary_calendar: str, shared_calendar_2: str
):
    """A real cross-list MOVE retains the exact iCalendar payload."""
    source_name, target_name = temporary_calendar, shared_calendar_2
    created: list[tuple[str, str]] = []
    try:
        created_item = await nc_client.calendar.create_todo(
            source_name,
            {
                "summary": "Move fidelity",
                "dtstart": "2026-12-01T09:00:00",
                "due": "2026-12-01T10:00:00",
                "recurrence_rule": "FREQ=DAILY",
            },
        )
        uid = created_item["uid"]
        created.append((source_name, uid))
        raw, _, source_href = await _raw_todo(nc_client, source_name, uid)
        assert b"RRULE" in raw

        # Pin fields that a parse-and-reserialize move could silently rewrite.
        source_obj = await nc_client.calendar._async_object_by_uid(
            await nc_client.calendar._get_calendar(source_name),
            uid,
            cdav.CompFilter("VTODO"),
        )
        raw_with_extensions = raw.replace(
            b"END:VTODO", b"SEQUENCE:3\r\nX-UNKNOWN-PROP:keep\r\nEND:VTODO"
        )
        override = (
            b"BEGIN:VTODO\r\nUID:"
            + uid.encode()
            + b"\r\nRECURRENCE-ID:20261202T090000\r\n"
            b"DTSTART:20261202T110000\r\nDUE:20261202T120000\r\n"
            b"SUMMARY:Moved occurrence\r\nEND:VTODO\r\n"
        )
        raw_with_extensions = raw_with_extensions.replace(
            b"END:VCALENDAR", override + b"END:VCALENDAR"
        )
        response = await nc_client.calendar._dav_client.put(
            str(source_obj.url),
            raw_with_extensions,
            {"Content-Type": "text/calendar; charset=utf-8"},
        )
        assert response.status < 400
        raw, _, _ = await _raw_todo(nc_client, source_name, uid)
        assert b"SEQUENCE:3" in raw
        assert b"X-UNKNOWN-PROP:keep" in raw
        assert b"RECURRENCE-ID:20261202T090000" in raw

        # Test both a resource-path collision and UID uniqueness at another href.
        target_url = str((await nc_client.calendar._get_calendar(target_name)).url)
        for filename in (f"{uid}.ics", f"another-{uid}.ics"):
            collision_response = await nc_client.calendar._dav_client.put(
                f"{target_url}{filename}",
                raw,
                {"Content-Type": "text/calendar; charset=utf-8"},
            )
            assert collision_response.status in (201, 204)
            collision_raw, _, _ = await _raw_todo(nc_client, target_name, uid)
            with pytest.raises(HTTPStatusError) as collision_error:
                await nc_client.calendar.move_todo(source_name, target_name, uid)
            assert collision_error.value.response.status_code in (409, 412)
            assert (await _raw_todo(nc_client, source_name, uid))[0] == raw
            assert (await _raw_todo(nc_client, target_name, uid))[0] == collision_raw
            await nc_client.calendar.delete_todo(target_name, uid)

        moved = await nc_client.calendar.move_todo(source_name, target_name, uid)
        assert moved["uid"] == uid
        assert moved["calendar_name"] == target_name
        assert moved["href"] != source_href
        target_raw, target_etag, _ = await _raw_todo(nc_client, target_name, uid)
        assert target_raw == raw
        assert target_etag
        assert not any(
            todo["uid"] == uid
            for todo in await nc_client.calendar.list_todos(source_name)
        )
        created.remove((source_name, uid))
        created.append((target_name, uid))

        # A stale MOVE precondition is refused and preserves the moved resource.
        target_obj = await nc_client.calendar._async_object_by_uid(
            await nc_client.calendar._get_calendar(target_name),
            uid,
            cdav.CompFilter("VTODO"),
        )
        refused = await nc_client.calendar._dav_client.request(
            str(target_obj.url),
            "MOVE",
            headers={
                "Destination": source_href,
                "Overwrite": "F",
                "If-Match": '"stale-etag"',
            },
        )
        assert refused.status == 412
        assert (await _raw_todo(nc_client, target_name, uid))[0] == raw
    finally:
        for calendar_name, todo_uid in created:
            try:
                await nc_client.calendar.delete_todo(calendar_name, todo_uid)
            except Exception:
                logger.exception("Could not clean up todo %s", todo_uid)


async def test_move_todo_stale_source_etag_preserves_concurrent_edit(
    nc_client: NextcloudClient,
    temporary_calendar: str,
    shared_calendar_2: str,
    monkeypatch: pytest.MonkeyPatch,
):
    """A concurrent source edit between ETag read and MOVE survives a 412."""
    source_name, target_name = temporary_calendar, shared_calendar_2
    created = await nc_client.calendar.create_todo(
        source_name, {"summary": "Move race", "dtstart": "2026-12-01T09:00:00"}
    )
    uid = created["uid"]
    original_request = nc_client.calendar._dav_client.request
    try:
        original_raw, old_etag, source_href = await _raw_todo(
            nc_client, source_name, uid
        )
        edit_raw = original_raw.replace(
            b"SUMMARY:Move race", b"SUMMARY:Concurrent edit"
        )
        move_seen = False

        async def edit_before_move(url, method="GET", body="", headers=None, **kwargs):
            nonlocal move_seen
            if method == "MOVE" and not move_seen:
                move_seen = True
                edit_response = await nc_client.calendar._dav_client.put(
                    source_href,
                    edit_raw.decode("utf-8"),
                    {
                        "Content-Type": "text/calendar; charset=utf-8",
                        "If-Match": old_etag,
                    },
                )
                assert edit_response.status < 400
            return await original_request(url, method, body, headers, **kwargs)

        monkeypatch.setattr(nc_client.calendar._dav_client, "request", edit_before_move)
        with pytest.raises(HTTPStatusError) as stale_error:
            await nc_client.calendar.move_todo(source_name, target_name, uid)
        assert stale_error.value.response.status_code == 412
        assert move_seen
        stored_raw, _, _ = await _raw_todo(nc_client, source_name, uid)
        assert stored_raw == edit_raw
        assert not any(
            todo["uid"] == uid
            for todo in await nc_client.calendar.list_todos(target_name)
        )
    finally:
        monkeypatch.setattr(nc_client.calendar._dav_client, "request", original_request)
        for calendar_name in (source_name, target_name):
            try:
                await nc_client.calendar.delete_todo(calendar_name, uid)
            except Exception:
                logger.exception(
                    "Could not clean up todo %s from %s", uid, calendar_name
                )
