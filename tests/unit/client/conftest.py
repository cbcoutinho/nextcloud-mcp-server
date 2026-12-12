"""Fixtures shared by the client unit tests."""

import pytest
from nextcloud_client import calendar


@pytest.fixture(autouse=True)
def _forget_discovered_calendar_homes():
    """The calendar home is kept per process (nextcloud_client.calendar): each test discovers its own."""
    calendar._CALENDAR_HOMES.clear()
    yield
    calendar._CALENDAR_HOMES.clear()
