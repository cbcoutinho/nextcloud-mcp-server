"""Unit tests: CalDAV requests reuse a bearer token's Nextcloud session.

caldav sends its requests through niquests, not the httpx client that keeps
the per-token session jar (``session_cookies.py``). Without the jar every
CalDAV request is a fresh Nextcloud login. These tests run caldav's real
niquests stack against a small in-process HTTP server that behaves like
Nextcloud on the points that matter:

* a request without a known session cookie is a login, and the answer sets
  the session cookies, every one ``Secure`` (``overwriteprotocol=https``);
* a request with a session cookie must pass the CSRF check (Nextcloud's DAV
  auth demands it for every method but GET/HEAD/OPTIONS once logged in),
  which ``OCS-APIRequest: true`` does.

The server listens on plain http, so a ``Secure`` cookie only comes back if the
jar is built to return it over http.
"""

import secrets
import threading
from collections.abc import Iterator
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import pytest

from nextcloud_mcp_server import session_cookies as sc
from nextcloud_mcp_server.client import NextcloudClient
from nextcloud_mcp_server.client.calendar import (
    CalendarClient,
    _SessionCookieDAVClient,
)

pytestmark = pytest.mark.unit

SESSION_COOKIE = "oc_sessionPassphrase"
MULTISTATUS = (
    b'<?xml version="1.0"?><d:multistatus xmlns:d="DAV:"><d:response>'
    b"<d:href>/remote.php/dav/</d:href><d:propstat><d:prop/>"
    b"<d:status>HTTP/1.1 200 OK</d:status></d:propstat></d:response>"
    b"</d:multistatus>"
)


class _FakeNextcloud(ThreadingHTTPServer):
    daemon_threads = True

    def __init__(self) -> None:
        super().__init__(("127.0.0.1", 0), _Handler)
        self.logins: list[str] = []
        self.csrf_failures = 0
        self.cookies_seen: list[str] = []
        self.sessions: dict[str, str] = {}  # session id -> Authorization
        self.lock = threading.Lock()

    @property
    def url(self) -> str:
        return f"http://127.0.0.1:{self.server_address[1]}"


class _Handler(BaseHTTPRequestHandler):
    server: _FakeNextcloud

    def log_message(self, *args: object) -> None:
        pass

    def do_PROPFIND(self) -> None:  # noqa: N802 (HTTP verb)
        length = int(self.headers.get("Content-Length") or 0)
        if length:
            self.rfile.read(length)
        authorization = self.headers.get("Authorization", "")
        cookie_header = self.headers.get("Cookie", "")
        cookies = dict(
            part.partition("=")[::2] for part in cookie_header.split("; ") if part
        )
        srv = self.server
        set_cookies: list[str] = []
        with srv.lock:
            srv.cookies_seen.append(cookie_header)
            session = cookies.get(SESSION_COOKIE)
            if session and srv.sessions.get(session) == authorization:
                if self.headers.get("OCS-APIRequest") != "true":
                    srv.csrf_failures += 1
                    self.send_response(401)
                    self.send_header("Content-Length", "0")
                    self.end_headers()
                    return
            else:
                session = secrets.token_hex(8)
                srv.sessions[session] = authorization
                srv.logins.append(authorization)
                set_cookies = [
                    f"{SESSION_COOKIE}={session}; path=/; secure; HttpOnly; "
                    "SameSite=Lax",
                    "__Host-nc_sameSiteCookielax=true; path=/; httponly;secure; "
                    "expires=Fri, 31-Dec-2100 23:59:59 GMT; SameSite=lax",
                ]
        self.send_response(207)
        for value in set_cookies:
            self.send_header("Set-Cookie", value)
        self.send_header("Content-Type", "application/xml; charset=utf-8")
        self.send_header("Content-Length", str(len(MULTISTATUS)))
        self.end_headers()
        self.wfile.write(MULTISTATUS)


@pytest.fixture
def nextcloud() -> Iterator[_FakeNextcloud]:
    server = _FakeNextcloud()
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        yield server
    finally:
        server.shutdown()
        server.server_close()


async def _propfind(calendar: CalendarClient, times: int) -> None:
    dav = calendar._dav_client
    try:
        for _ in range(times):
            response = await dav.propfind(dav.url, depth=0)
            assert response.status == 207
    finally:
        await dav.close()


async def test_bearer_with_jar_logs_in_once(nextcloud: _FakeNextcloud) -> None:
    jar = sc.new_session_cookies()
    calendar = CalendarClient(nextcloud.url, "pm", token="tok-a", session_cookies=jar)
    assert isinstance(calendar._dav_client, _SessionCookieDAVClient)

    await _propfind(calendar, 3)

    assert nextcloud.logins == ["Bearer tok-a"]
    assert nextcloud.csrf_failures == 0
    # The Secure session cookie came back over plain http.
    assert all(SESSION_COOKIE in c for c in nextcloud.cookies_seen[1:])
    assert SESSION_COOKIE in {cookie.name for cookie in jar.jar}


async def test_session_survives_a_new_client(nextcloud: _FakeNextcloud) -> None:
    """The server builds a new NextcloudClient per MCP request; the jar outlives it."""
    jar = sc.new_session_cookies()
    for _ in range(3):
        await _propfind(
            CalendarClient(nextcloud.url, "pm", token="tok-a", session_cookies=jar),
            1,
        )
    assert nextcloud.logins == ["Bearer tok-a"]


async def test_jar_is_shared_with_the_httpx_leg(nextcloud: _FakeNextcloud) -> None:
    """NextcloudClient hands its calendar the same jar its httpx transport uses."""
    jar = sc.new_session_cookies()
    client = NextcloudClient.from_token(
        nextcloud.url, token="tok-a", username="pm", session_cookies=jar
    )
    try:
        assert client.calendar._dav_client._session_cookies is jar
        await _propfind(client.calendar, 2)
    finally:
        await client.close()
    assert nextcloud.logins == ["Bearer tok-a"]


async def test_one_token_never_gets_another_tokens_session(
    nextcloud: _FakeNextcloud,
) -> None:
    jar_a, jar_b = sc.new_session_cookies(), sc.new_session_cookies()
    await _propfind(
        CalendarClient(nextcloud.url, "pm", token="tok-a", session_cookies=jar_a), 1
    )
    await _propfind(
        CalendarClient(nextcloud.url, "pm", token="tok-b", session_cookies=jar_b), 1
    )
    assert nextcloud.logins == ["Bearer tok-a", "Bearer tok-b"]
    assert nextcloud.cookies_seen[1] == ""


async def test_without_a_jar_nothing_changes(nextcloud: _FakeNextcloud) -> None:
    """Basic auth and bearer without a jar keep the old stateless behaviour."""
    basic = CalendarClient(nextcloud.url, "pm", password="app-password")
    bearer = CalendarClient(nextcloud.url, "pm", token="tok-a")
    assert type(basic._dav_client) is not _SessionCookieDAVClient
    assert type(bearer._dav_client) is not _SessionCookieDAVClient
    assert "OCS-APIRequest" not in basic._dav_client.headers
    await _propfind(bearer, 2)
    assert len(nextcloud.logins) == 2
