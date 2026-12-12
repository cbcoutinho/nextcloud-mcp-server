"""The CalDAV client never sends a Nextcloud session cookie back.

Every request already carries Basic auth (or a bearer token), so a session
cookie adds nothing -- but it does cost: PHP locks the session for the whole
request, and Nextcloud answers requests that share one session one after
another. ``search_*_across_calendars`` fans one REPORT out per calendar, and
with the cookie from the first response those REPORTs queued up behind each
other on the server (8 calendars: ~0.5-0.9 s instead of ~0.25 s). The httpx2
client already strips cookies (``AsyncDisableCookieTransport``); caldav builds
its own session, so it needs the same rule.
"""

import threading
from http.server import BaseHTTPRequestHandler, HTTPServer

import pytest
from nextcloud_client.calendar import CalendarClient

pytestmark = pytest.mark.unit


class _CookieServer(BaseHTTPRequestHandler):
    seen: list[str | None] = []

    def do_PROPFIND(self):  # noqa: N802 - http.server dispatch name
        type(self).seen.append(self.headers.get("Cookie"))
        self.send_response(207)
        self.send_header("Set-Cookie", "nc_session=abc; Path=/")
        self.send_header("Content-Type", "application/xml")
        body = b'<?xml version="1.0"?><d:multistatus xmlns:d="DAV:"/>'
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, *args):
        pass


@pytest.fixture
def server():
    _CookieServer.seen = []
    httpd = HTTPServer(("127.0.0.1", 0), _CookieServer)
    thread = threading.Thread(target=httpd.serve_forever, daemon=True)
    thread.start()
    yield f"http://127.0.0.1:{httpd.server_address[1]}"
    httpd.shutdown()
    httpd.server_close()


async def test_a_session_cookie_from_nextcloud_is_not_sent_back(server):
    client = CalendarClient(server, "alice", password="pw")
    url = f"{server}/remote.php/dav/calendars/alice/"

    await client._dav_client.request(url, "PROPFIND", "", {"Depth": "0"})
    await client._dav_client.request(url, "PROPFIND", "", {"Depth": "0"})

    assert _CookieServer.seen == [None, None]
