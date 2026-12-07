"""Per-request Nextcloud clients share one connection pool per event loop.

The multi-user modes (multi_user_basic, Login Flow v2, OAuth) build a new
``NextcloudClient`` for every tool call, so every call paid a fresh TLS
handshake and SSL context (~100-250 ms) on both the httpx2 leg and caldav's
own session -- and nothing ever closed those per-request clients. Credentials
stay per request (they travel on each request, never on the pool); only the
connections are shared. Pinned here: two users' clients reuse one connection,
closing one client leaves the pool working for the next, and a cookie set for
one user never reaches another.
"""

import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import pytest
from httpx2 import BasicAuth
from nextcloud_client import NextcloudClient
from nextcloud_client.calendar import CalendarClient

pytestmark = pytest.mark.unit


class _Server(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"  # keep-alive, so a reused connection shows
    connections: set[tuple[str, int]] = set()
    cookies: list[str | None] = []

    def _answer(self) -> None:
        self.rfile.read(int(self.headers.get("Content-Length") or 0))
        type(self).connections.add(self.client_address)
        type(self).cookies.append(self.headers.get("Cookie"))
        body = b'<?xml version="1.0"?><d:multistatus xmlns:d="DAV:"/>'
        self.send_response(207)
        self.send_header("Set-Cookie", "nc_session=abc; Path=/")
        self.send_header("Content-Type", "application/xml")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    do_GET = do_PROPFIND = _answer  # noqa: N815 - http.server dispatch names

    def log_message(self, *args):
        pass


@pytest.fixture
def server():
    _Server.connections = set()
    _Server.cookies = []
    httpd = ThreadingHTTPServer(("127.0.0.1", 0), _Server)
    thread = threading.Thread(target=httpd.serve_forever, daemon=True)
    thread.start()
    yield f"http://127.0.0.1:{httpd.server_address[1]}"
    httpd.shutdown()
    httpd.server_close()


def _client(base: str, user: str) -> NextcloudClient:
    return NextcloudClient(
        base_url=base, username=user, auth=BasicAuth(user, "pw"), password="pw"
    )


async def test_two_users_clients_reuse_one_connection(server):
    alice, bob = _client(server, "alice"), _client(server, "bob")

    await alice._client.get("/status.php")
    await bob._client.get("/status.php")

    assert len(_Server.connections) == 1


async def test_a_closed_client_leaves_the_pool_to_the_next_one(server):
    alice = _client(server, "alice")
    await alice._client.get("/status.php")
    await alice.close()

    bob = _client(server, "bob")
    await bob._client.get("/status.php")

    assert len(_Server.connections) == 1


async def test_two_users_caldav_clients_reuse_one_connection(server):
    url = f"{server}/remote.php/dav/"
    alice = CalendarClient(server, "alice", password="pw")
    bob = CalendarClient(server, "bob", password="pw")

    await alice._dav_client.request(url, "PROPFIND", "", {"Depth": "0"})
    await alice.close()
    await bob._dav_client.request(url, "PROPFIND", "", {"Depth": "0"})

    assert len(_Server.connections) == 1


async def test_a_cookie_set_for_one_user_never_reaches_another(server):
    url = f"{server}/remote.php/dav/"
    alice, bob = _client(server, "alice"), _client(server, "bob")

    await alice._client.get("/status.php")
    await alice.calendar._dav_client.request(url, "PROPFIND", "", {"Depth": "0"})
    await bob._client.get("/status.php")
    await bob.calendar._dav_client.request(url, "PROPFIND", "", {"Depth": "0"})

    assert _Server.cookies == [None, None, None, None]


async def test_clients_built_with_other_tls_settings_get_their_own_pool():
    # verify and keepalive are per-client arguments: a shared transport would
    # hand one client's TLS settings to another
    def built(**kwargs):
        return NextcloudClient(
            base_url="http://127.0.0.1:1",
            username="alice",
            auth=BasicAuth("alice", "pw"),
            password="pw",
            **kwargs,
        )

    same, other_verify, other_keepalive = (
        built(),
        built(verify=False),
        built(keepalive=False),
    )

    assert built()._client._transport is same._client._transport
    assert other_verify._client._transport is not same._client._transport
    assert other_keepalive._client._transport is not same._client._transport
    assert (
        built(verify=False).calendar._dav_client.session._session
        is not same.calendar._dav_client.session._session
    )
