"""``list_todos`` parses each VTODO once and keeps the due/priority order.

caldav's ``todos()`` sorts by ``("due", "priority")`` by default, and sorting
parses every object into an icalendar instance; reading ``.data`` afterwards
serialises it back to text, which ``_parse_ical_todo`` then parses again. Two
parses and a serialisation per todo made icalendar ~85% of the time of
``nc_calendar_search_todos`` (about 1 s for a few calendars with ~70 todos).
The listing asks caldav for no sort and orders the parsed todos itself, by the
same keys and defaults.
"""

import threading
from http.server import BaseHTTPRequestHandler, HTTPServer

import icalendar
import pytest
from nextcloud_client.calendar import CalendarClient

pytestmark = pytest.mark.unit


def _vtodo(uid: str, extra: str) -> str:
    return (
        "BEGIN:VCALENDAR\r\nVERSION:2.0\r\nPRODID:-//test//EN\r\n"
        f"BEGIN:VTODO\r\nUID:{uid}\r\nSUMMARY:{uid}\r\n{extra}"
        "END:VTODO\r\nEND:VCALENDAR\r\n"
    )


# Deliberately out of order on the wire.
TODOS = {
    "no-due": _vtodo("no-due", ""),
    "later": _vtodo("later", "DUE;VALUE=DATE:20261210\r\n"),
    "sooner-low": _vtodo("sooner-low", "DUE:20261208T090000Z\r\nPRIORITY:9\r\n"),
    "sooner-high": _vtodo("sooner-high", "DUE:20261208T090000Z\r\nPRIORITY:1\r\n"),
}


def _multistatus(with_data: bool) -> bytes:
    responses = "".join(
        f"<d:response><d:href>/remote.php/dav/calendars/alice/tasks/{uid}.ics</d:href>"
        "<d:propstat><d:prop>"
        + (
            f"<c:calendar-data>{data}</c:calendar-data>"
            if with_data
            else f'<d:getetag>"{uid}"</d:getetag>'
        )
        + "</d:prop><d:status>HTTP/1.1 200 OK</d:status></d:propstat></d:response>"
        for uid, data in TODOS.items()
    )
    return (
        '<?xml version="1.0"?><d:multistatus xmlns:d="DAV:" '
        f'xmlns:c="urn:ietf:params:xml:ns:caldav">{responses}</d:multistatus>'
    ).encode()


class _CalDAV(BaseHTTPRequestHandler):
    def _answer(self, body: bytes) -> None:
        self.rfile.read(int(self.headers.get("Content-Length") or 0))
        self.send_response(207)
        self.send_header("Content-Type", "application/xml")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def do_REPORT(self):  # noqa: N802 - http.server dispatch name
        self._answer(_multistatus(with_data=True))

    def do_PROPFIND(self):  # noqa: N802 - http.server dispatch name
        self._answer(_multistatus(with_data=False))

    def log_message(self, *args):
        pass


@pytest.fixture
def client():
    httpd = HTTPServer(("127.0.0.1", 0), _CalDAV)
    thread = threading.Thread(target=httpd.serve_forever, daemon=True)
    thread.start()
    client = CalendarClient(
        f"http://127.0.0.1:{httpd.server_address[1]}", "alice", password="pw"
    )
    client._principal_resolved = True
    yield client
    httpd.shutdown()
    httpd.server_close()


async def test_each_todo_is_parsed_once(client, mocker):
    parse = mocker.spy(icalendar.Calendar, "from_ical")

    todos = await client.list_todos("tasks")

    assert len(todos) == len(TODOS)
    assert parse.call_count == len(TODOS)


async def test_todos_keep_the_due_then_priority_order(client):
    todos = await client.list_todos("tasks")

    assert [t["uid"] for t in todos] == ["sooner-high", "sooner-low", "later", "no-due"]
    assert all(t["etag"] == f'"{t["uid"]}"' for t in todos)
