"""Calendar name resolution and its short-lived listing cache."""

import datetime as dt
from types import SimpleNamespace
from typing import Any
from unittest.mock import Mock

import anyio
import pytest
from nextcloud_client.calendar import CalendarClient, CalendarNotFoundError

from tests.unit.client.test_calendar_name_resolution import HOME_PATH, _multistatus

pytestmark = pytest.mark.unit

HOME = "https://cloud.example.org/remote.php/dav/calendars/alice/"


def _client() -> CalendarClient:
    client = CalendarClient("https://cloud.example.org", "alice", password="pw")
    client._calendar_home_url = HOME
    return client


def _listed(name: str) -> dict[str, str]:
    return {"name": name}


async def test_existing_calendar_resolves_from_the_current_list(mocker: Any) -> None:
    client = _client()
    mocker.patch.object(
        client,
        "list_calendars",
        return_value=[_listed("personal"), _listed("studies-1")],
    )

    assert await client._resolve_calendar_url("studies-1") == f"{HOME}studies-1/"


async def test_visible_shared_calendar_resolves_with_neutral_name(mocker: Any) -> None:
    client = _client()
    mocker.patch.object(
        client, "list_calendars", return_value=[_listed("shared-calendar")]
    )

    assert await client._resolve_calendar_url("shared-calendar") == (
        f"{HOME}shared-calendar/"
    )


async def test_unknown_calendar_raises_calendar_not_found_with_available_names(
    mocker: Any,
) -> None:
    client = _client()
    mocker.patch.object(
        client, "list_calendars", return_value=[_listed("personal"), _listed("shared")]
    )

    with pytest.raises(CalendarNotFoundError, match="personal, shared"):
        await client._resolve_calendar_url("missing")


async def test_search_seeds_calendar_cache_before_parallel_event_reads(
    mocker: Any,
) -> None:
    """The listing seeds validation cache before the per-calendar REPORT fanout."""
    calendars = [_listed(f"calendar-{i}") for i in range(8)]
    client = CalendarClient("https://cloud.example.org", "alice", password="pw")
    client._principal_resolved = True
    propfind_started = anyio.Event()
    propfind_release = anyio.Event()

    async def propfind(*args: Any, **kwargs: Any) -> Mock:
        propfind_started.set()
        await propfind_release.wait()
        hrefs = [f"{HOME_PATH}{calendar['name']}/" for calendar in calendars]
        return Mock(raw=_multistatus(hrefs))

    client._dav_client.propfind = mocker.AsyncMock(  # type: ignore[method-assign]
        side_effect=propfind
    )
    report = mocker.AsyncMock(
        return_value=Mock(
            status=207,
            raw='<d:multistatus xmlns:d="DAV:"></d:multistatus>',
            expand_simple_props=Mock(return_value=[]),
        )
    )
    client._dav_client.report = report
    results: list[list[dict[str, Any]]] = []

    async def search() -> None:
        results.append(
            await client.search_events_across_calendars(
                dt.datetime(2026, 9, 1, tzinfo=dt.UTC),
                dt.datetime(2026, 9, 2, tzinfo=dt.UTC),
            )
        )

    async with anyio.create_task_group() as group:
        group.start_soon(search)
        await propfind_started.wait()
        # Release only after the actual calendar-home PROPFIND is in flight.
        await anyio.sleep(0)
        propfind_release.set()

    assert client._dav_client.propfind.await_count == 1  # type: ignore[attr-defined]
    assert report.await_count == 8
    assert results == [[]]


async def test_warm_cache_miss_refreshes_calendar_list_once(mocker: Any) -> None:
    """A calendar created elsewhere becomes visible without waiting for TTL."""
    client = CalendarClient("https://cloud.example.org", "alice", password="pw")
    client._principal_resolved = True
    client._dav_client.propfind = mocker.AsyncMock(  # type: ignore[method-assign]
        side_effect=[
            Mock(raw=_multistatus([f"{HOME_PATH}personal/"])),
            Mock(raw=_multistatus([f"{HOME_PATH}personal/", f"{HOME_PATH}new/"])),
        ]
    )
    # Populate the warm cache, then simulate another client creating a calendar.
    await client.list_calendars()

    assert await client._resolve_calendar_url("new") == f"{HOME}new/"
    assert client._dav_client.propfind.await_count == 2  # type: ignore[attr-defined]


async def test_concurrent_warm_cache_misses_share_one_refresh(mocker: Any) -> None:
    """Overlapping cache misses share one refresh DAV request."""
    client = CalendarClient("https://cloud.example.org", "alice", password="pw")
    client._principal_resolved = True
    refresh_started = anyio.Event()
    finish_refresh = anyio.Event()
    all_lookups_ready = anyio.Event()
    request_count = 0

    async def propfind(*args: Any, **kwargs: Any) -> Mock:
        nonlocal request_count
        request_count += 1
        if request_count == 2:
            refresh_started.set()
            await finish_refresh.wait()
            hrefs = [f"{HOME_PATH}personal/", f"{HOME_PATH}new/"]
        else:
            hrefs = [f"{HOME_PATH}personal/"]
        return Mock(raw=_multistatus(hrefs))

    client._dav_client.propfind = mocker.AsyncMock(  # type: ignore[method-assign]
        side_effect=propfind
    )
    await client.list_calendars()

    resolved: list[str] = []
    ready_count = 0

    async def resolve_new() -> None:
        nonlocal ready_count
        ready_count += 1
        if ready_count == 8:
            all_lookups_ready.set()
        await all_lookups_ready.wait()
        resolved.append(await client._resolve_calendar_url("new"))

    with anyio.fail_after(2):
        async with anyio.create_task_group() as group:
            for _ in range(8):
                group.start_soon(resolve_new)
            await refresh_started.wait()
            # Let the other lookups reach the in-flight refresh before it completes.
            for _ in range(8):
                await anyio.sleep(0)
            finish_refresh.set()

    assert resolved == [f"{HOME}new/"] * 8
    assert request_count == 2


async def test_calendar_name_cache_expires_after_five_seconds(mocker: Any) -> None:
    client = CalendarClient("https://cloud.example.org", "alice", password="pw")
    client._principal_resolved = True
    clock = mocker.patch("nextcloud_client.calendar.time.monotonic", return_value=10.0)
    client._dav_client.propfind = mocker.AsyncMock(  # type: ignore[method-assign]
        side_effect=[
            Mock(raw=_multistatus([f"{HOME_PATH}personal/"])),
            Mock(raw=_multistatus([f"{HOME_PATH}personal/"])),
        ]
    )

    assert await client._resolve_calendar_url("personal") == f"{HOME}personal/"
    clock.return_value = 15.001

    assert await client._resolve_calendar_url("personal") == f"{HOME}personal/"

    assert client._dav_client.propfind.await_count == 2  # type: ignore[attr-defined]


async def test_create_calendar_invalidates_name_cache(mocker: Any) -> None:
    client = _client()
    mocker.patch.object(client, "_ensure_calendar_home", mocker.AsyncMock())
    client._calendar_names_cache = (0, frozenset({"personal"}))
    client._dav_client.mkcalendar = mocker.AsyncMock(
        return_value=SimpleNamespace(status=201)
    )
    mocker.patch.object(client, "_wait_for_calendar_propagation", mocker.AsyncMock())

    await client.create_calendar("new-calendar")

    assert client._calendar_names_cache is None


async def test_delete_calendar_invalidates_name_cache(mocker: Any) -> None:
    client = _client()
    mocker.patch.object(client, "_ensure_calendar_home", mocker.AsyncMock())
    mocker.patch("nextcloud_client.calendar.time.monotonic", return_value=10.0)
    client._calendar_names_cache = (10.0, frozenset({"personal"}))
    client._dav_client.delete = mocker.AsyncMock()

    await client.delete_calendar("personal")

    assert client._calendar_names_cache is None


async def test_filtered_search_prefers_literal_percent_name(mocker: Any) -> None:
    """The literal calendar is preferred when the decoded spelling also exists."""
    client = _client()
    mocker.patch.object(client, "_ensure_calendar_home", mocker.AsyncMock())
    mocker.patch.object(
        client,
        "list_calendars",
        return_value=[_listed("Ada Lovelace"), _listed("Ada%20Lovelace")],
    )
    from_calendar = mocker.patch.object(
        client, "_events_from_calendar", mocker.AsyncMock(return_value=[])
    )

    await client.search_events_across_calendars(
        filters={"calendar_name": "Ada%20Lovelace"}
    )

    assert [call.args[0]["name"] for call in from_calendar.await_args_list] == [
        "Ada%20Lovelace"
    ]


async def test_filtered_search_refreshes_once_before_rejecting_unknown_calendar(
    mocker: Any,
) -> None:
    """An unknown search scope raises after the initial list and one refresh."""
    client = _client()
    mocker.patch.object(client, "_ensure_calendar_home", mocker.AsyncMock())
    listings = mocker.patch.object(
        client,
        "list_calendars",
        mocker.AsyncMock(
            side_effect=[
                [_listed("personal")],
                [_listed("personal"), _listed("shared")],
            ]
        ),
    )

    with pytest.raises(CalendarNotFoundError, match="missing"):
        await client.search_events_across_calendars(
            filters={"calendar_name": "missing"}
        )

    assert listings.await_count == 2
