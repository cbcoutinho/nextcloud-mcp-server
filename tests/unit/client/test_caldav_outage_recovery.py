"""A CalDAV outage must not be cached as "no calendars" (Deck card #2664).

caldav's ``get_principal`` falls back to the DAV root URL when the
current-user-principal PROPFIND yields nothing, which includes a 502/503. The
client used to derive the id ``dav`` from that URL, cache the bogus
``calendars/dav/`` home for its whole life, and parse the error page of its
listing as an empty calendar list. These tests pin that a failed discovery is
retried and a failed listing raises.
"""

from __future__ import annotations

import logging
import threading
from collections.abc import Iterator
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from types import SimpleNamespace
from typing import Any

import httpx2
import pytest

pytestmark = pytest.mark.unit

_APP_PW = "app-password"  # NOSONAR(S2068) invented test credential
LOGIN = "sam"
USER_ID = "sam_7f3a"
OUTAGE_BODY = b"<html><body>Maintenance</body></html>"


def _multistatus(*responses: str) -> bytes:
    return (
        '<?xml version="1.0" encoding="utf-8"?>'
        '<d:multistatus xmlns:d="DAV:" xmlns:cs="http://calendarserver.org/ns/"'
        ' xmlns:c="urn:ietf:params:xml:ns:caldav">'
        + "".join(responses)
        + "</d:multistatus>"
    ).encode()


def _prop_response(href: str, prop: str) -> str:
    return (
        f"<d:response><d:href>{href}</d:href><d:propstat><d:prop>{prop}</d:prop>"
        "<d:status>HTTP/1.1 200 OK</d:status></d:propstat></d:response>"
    )


def _home_collection(home: str) -> str:
    return _prop_response(home, "<d:resourcetype><d:collection/></d:resourcetype>")


def _calendar(home: str, name: str) -> str:
    return _prop_response(
        f"{home}{name}/",
        f"<d:displayname>{name}</d:displayname>"
        "<d:resourcetype><d:collection/><c:calendar/></d:resourcetype>",
    )


class _FakeNextcloud:
    """Answers the three PROPFINDs of CalDAV discovery and listing."""

    def __init__(self, user_id: str, calendars: list[str]) -> None:
        self.user_id = user_id
        self.calendars = calendars
        self.outage_status: int | None = None
        self.paths: list[str] = []

    def answer(self, path: str) -> tuple[int, bytes]:
        self.paths.append(path)
        if self.outage_status is not None:
            return self.outage_status, OUTAGE_BODY
        principal = f"/remote.php/dav/principals/users/{self.user_id}/"
        home = f"/remote.php/dav/calendars/{self.user_id}/"
        if path == "/remote.php/dav/":
            return 207, _multistatus(
                _prop_response(
                    path,
                    f"<d:current-user-principal><d:href>{principal}</d:href>"
                    "</d:current-user-principal>",
                )
            )
        if path == principal:
            return 207, _multistatus(
                _prop_response(
                    path,
                    '<c:calendar-home-set xmlns:c="urn:ietf:params:xml:ns:caldav">'
                    f"<d:href>{home}</d:href></c:calendar-home-set>",
                )
            )
        if path == home:
            return 207, _multistatus(
                _home_collection(home), *(_calendar(home, c) for c in self.calendars)
            )
        return 404, b""


@pytest.fixture
def serve() -> Iterator[Any]:
    servers: list[ThreadingHTTPServer] = []

    def start(fake: _FakeNextcloud) -> str:
        class Handler(BaseHTTPRequestHandler):
            def do_PROPFIND(self) -> None:  # noqa: N802 - http.server naming
                length = int(self.headers.get("Content-Length") or 0)
                self.rfile.read(length)
                status, body = fake.answer(self.path)
                self.send_response(status)
                content_type = "text/html" if body == OUTAGE_BODY else "application/xml"
                self.send_header("Content-Type", content_type)
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

            def log_message(self, *args: Any) -> None:
                pass

        server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        threading.Thread(target=server.serve_forever, daemon=True).start()
        servers.append(server)
        return f"http://127.0.0.1:{server.server_address[1]}"

    yield start
    for server in servers:
        server.shutdown()
        server.server_close()


def _client(base_url: str):
    from nextcloud_client.calendar import CalendarClient

    return CalendarClient(base_url, LOGIN, password=_APP_PW)


@pytest.mark.parametrize("outage_status", [502, 503])
async def test_outage_is_not_cached_and_recovery_lists_calendars(serve, outage_status):
    """The same client lists the calendars once the server is back (AC-1)."""
    fake = _FakeNextcloud(USER_ID, ["personal", "work-shifts"])
    fake.outage_status = outage_status
    client = _client(serve(fake))

    with pytest.raises(httpx2.HTTPStatusError) as excinfo:
        await client.list_calendars()
    assert excinfo.value.response.status_code == outage_status
    assert client._principal_resolved is False

    fake.outage_status = None
    calendars = await client.list_calendars()

    assert [c["name"] for c in calendars] == ["personal", "work-shifts"]
    assert client._principal_resolved is True
    assert fake.paths[-1] == f"/remote.php/dav/calendars/{USER_ID}/"
    assert not any(p.startswith("/remote.php/dav/calendars/dav") for p in fake.paths)


async def test_user_literally_named_dav_resolves(serve):
    """``principals/users/dav/`` is a real principal, not the DAV root (AC-5)."""
    fake = _FakeNextcloud("dav", ["personal"])
    client = _client(serve(fake))

    calendars = await client.list_calendars()

    assert [c["name"] for c in calendars] == ["personal"]
    assert client._principal_resolved is True
    assert client._calendar_home_url.endswith("/remote.php/dav/calendars/dav/")


# --- mocked caldav client: DAV-root principal shapes and the listing status ---


def _mocked_client(mocker, base_url: str = "https://cloud.example.org"):
    mock_dav_client = mocker.patch("nextcloud_client.calendar.AsyncDAVClient")
    dav_client = mock_dav_client.return_value
    from nextcloud_client.calendar import CalendarClient

    return CalendarClient(base_url, LOGIN, password=_APP_PW), dav_client


def _listing(status: int, body: bytes) -> SimpleNamespace:
    return SimpleNamespace(status=status, raw=body.decode())


@pytest.mark.parametrize(
    "principal_url",
    [
        "https://cloud.example.org/remote.php/dav/",
        "https://cloud.example.org/remote.php/dav",
        "/remote.php/dav/",
        "/remote.php/dav",
    ],
)
async def test_dav_root_principal_is_not_resolved(mocker, caplog, principal_url):
    """caldav's DAV-root fallback never becomes the ``calendars/dav/`` home (AC-2)."""
    client, dav_client = _mocked_client(mocker)
    principal = mocker.Mock(url=principal_url)
    principal.get_property = mocker.AsyncMock(
        return_value="/remote.php/dav/calendars/dav/"
    )
    dav_client.get_principal = mocker.AsyncMock(return_value=principal)
    home = f"/remote.php/dav/calendars/{LOGIN}/"
    dav_client.propfind = mocker.AsyncMock(
        return_value=_listing(207, _multistatus(_home_collection(home)))
    )

    with caplog.at_level(logging.WARNING, logger="nextcloud_client.calendar"):
        await client.list_calendars()
        await client.list_calendars()

    assert client._principal_resolved is False
    assert dav_client.get_principal.await_count == 2
    principal.get_property.assert_not_called()
    requested = [call.args[0] for call in dav_client.propfind.await_args_list]
    assert requested == [f"https://cloud.example.org{home}"] * 2
    assert not any("/calendars/dav" in url for url in requested)
    warnings = [r.getMessage() for r in caplog.records if r.levelno == logging.WARNING]
    assert any("no principal" in message for message in warnings)
    for message in warnings:
        assert LOGIN not in message
        assert "dav/" not in message


async def test_subpath_outage_then_recovery_has_no_doubled_subpath(mocker):
    """The DAV-root check uses the subpath root (AC-6)."""
    client, dav_client = _mocked_client(mocker, "https://cloud.example.org/nextcloud")
    real_principal = SimpleNamespace(
        url="https://cloud.example.org/nextcloud/remote.php/dav/principals/users/"
        f"{USER_ID}/"
    )
    dav_client.get_principal = mocker.AsyncMock(
        side_effect=[
            SimpleNamespace(url="https://cloud.example.org/nextcloud/remote.php/dav/"),
            real_principal,
        ]
    )
    home = f"/nextcloud/remote.php/dav/calendars/{USER_ID}/"
    dav_client.propfind = mocker.AsyncMock(
        side_effect=[
            _listing(503, OUTAGE_BODY),
            _listing(
                207, _multistatus(_home_collection(home), _calendar(home, "personal"))
            ),
        ]
    )

    with pytest.raises(httpx2.HTTPStatusError):
        await client.list_calendars()
    assert client._principal_resolved is False

    calendars = await client.list_calendars()

    assert [c["name"] for c in calendars] == ["personal"]
    assert client._principal_resolved is True
    assert client._calendar_home_url == f"https://cloud.example.org{home}"


@pytest.mark.parametrize("status", [502, 503, 404])
async def test_failed_listing_raises_typed_dav_error(mocker, status):
    """A non-207 listing raises, whichever home was used (AC-3)."""
    client, dav_client = _mocked_client(mocker)
    client._principal_resolved = True
    dav_client.propfind = mocker.AsyncMock(return_value=_listing(status, OUTAGE_BODY))

    with pytest.raises(httpx2.HTTPStatusError) as excinfo:
        await client.list_calendars()

    assert excinfo.value.response.status_code == status
    assert excinfo.value.request.method == "PROPFIND"


async def test_listing_with_only_the_home_collection_is_empty(mocker):
    """A real empty account is still ``[]`` (AC-4)."""
    client, dav_client = _mocked_client(mocker)
    client._principal_resolved = True
    home = f"/remote.php/dav/calendars/{LOGIN}/"
    dav_client.propfind = mocker.AsyncMock(
        return_value=_listing(207, _multistatus(_home_collection(home)))
    )

    assert await client.list_calendars() == []
