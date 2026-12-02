"""A calendar whose stored URI contains a literal ``%`` is readable (GH #2023).

Calendars imported from Google are stored under URIs such as
``My+Calendar+%28Google+Calendar+import%29``. The name ``list_calendars``
returns still carries the ``%28``; decoding it a second time addressed a
collection that does not exist, and every read came back empty.
"""

import json
import logging
import uuid
from datetime import datetime, timedelta

import pytest
from mcp import ClientSession
from nextcloud_client import NextcloudClient

logger = logging.getLogger(__name__)
pytestmark = pytest.mark.integration


async def test_calendar_with_a_literal_percent_in_its_uri_round_trips(
    nc_mcp_client: ClientSession, nc_client: NextcloudClient
):
    suffix = uuid.uuid4().hex[:8]
    # A decoded name: the client encodes the ``%`` once, to ``%25``, so the
    # server stores the URI with a literal ``%28``/``%29``.
    stored_uri = f"mcp-test+Import+%28{suffix}%29"
    await nc_client.calendar.create_calendar(stored_uri, display_name="Import test")

    try:
        # 1. The listed name is the stored URI, ``%`` and all.
        list_result = await nc_mcp_client.call_tool("nc_calendar_list_calendars", {})
        assert list_result.is_error is False, list_result.content
        names = [
            c["name"] for c in json.loads(list_result.content[0].text)["calendars"]
        ]
        (calendar_name,) = [n for n in names if suffix in n]
        assert calendar_name == stored_uri

        tomorrow = datetime.now() + timedelta(days=1)
        create_result = await nc_mcp_client.call_tool(
            "nc_calendar_create_event",
            {
                "calendar_name": calendar_name,
                "title": f"Percent URI {suffix}",
                "start_datetime": tomorrow.strftime("%Y-%m-%dT10:00:00"),
                "end_datetime": tomorrow.strftime("%Y-%m-%dT11:00:00"),
            },
        )
        assert create_result.is_error is False, create_result.content
        event_uid = json.loads(create_result.content[0].text)["uid"]

        # 2. A single-calendar read with the listed name finds the event.
        events_result = await nc_mcp_client.call_tool(
            "nc_calendar_list_events",
            {
                "calendar_name": calendar_name,
                "start_date": datetime.now().strftime("%Y-%m-%d"),
                "end_date": (tomorrow + timedelta(days=1)).strftime("%Y-%m-%d"),
            },
        )
        assert events_result.is_error is False, events_result.content
        events = json.loads(events_result.content[0].text)["events"]
        assert [e["uid"] for e in events] == [event_uid]

        # 3. The cross-calendar read includes it too.
        upcoming_result = await nc_mcp_client.call_tool(
            "nc_calendar_get_upcoming_events", {"days_ahead": 3, "limit": 500}
        )
        assert upcoming_result.is_error is False, upcoming_result.content
        upcoming = json.loads(upcoming_result.content[0].text)
        assert event_uid in [e["uid"] for e in upcoming["events"]]
        assert not [e for e in upcoming["errors"] if suffix in e["calendar_name"]]
    finally:
        try:
            await nc_client.calendar.delete_calendar(stored_uri)
        except Exception as e:
            logger.warning(
                "Could not delete calendar %s: %s", stored_uri, e, exc_info=True
            )
