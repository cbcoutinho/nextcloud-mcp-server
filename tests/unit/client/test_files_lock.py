"""Releasing a collaborative lock, and reading a file's lock state.

The lock state is a set of WebDAV properties ``files_lock`` adds to every file.
The shapes below are the ones Nextcloud 34 / files_lock 34.0.1 returns:
an unlocked file answers ``nc:lock`` empty in the 200 block and the owner
properties in a 404 block, a file Text has open answers an app lock (type 1,
editor ``text``) with ``nc:lock-owner`` empty, and a server without the app
answers ``nc:lock`` itself in the 404 block.
"""

import httpx2
import pytest
from httpx2 import AsyncClient, HTTPStatusError
from nextcloud_client.files_lock import FilesLockClient
from nextcloud_client.ocs import is_unknown_ocs_route
from nextcloud_client.webdav import WebDAVClient

pytestmark = pytest.mark.unit

_UNKNOWN_ROUTE_BODY = {
    "ocs": {
        "meta": {"status": "failure", "statuscode": 998, "message": "Invalid query"},
        "data": [],
    }
}


def _response(
    status: int, *, json: object = None, content: bytes | None = None
) -> httpx2.Response:
    request = httpx2.Request("DELETE", "https://nc.example/ocs/v2.php/apps/files_lock")
    if json is not None:
        return httpx2.Response(status, json=json, request=request)
    return httpx2.Response(status, content=content or b"", request=request)


@pytest.fixture
def no_sleep(mocker):
    """The shared transport retries 423 with a backoff; keep it from elapsing."""
    return mocker.patch("nextcloud_client.base.anyio.sleep")


def _lock_client(mocker, *responses: httpx2.Response):
    http = mocker.AsyncMock(spec=AsyncClient)
    http.request.side_effect = list(responses)
    return FilesLockClient(http, "alice"), http


class TestUnlock:
    async def test_released_lock_returns_true(self, mocker):
        client, http = _lock_client(mocker, _response(200, json={"ocs": {}}))

        assert await client.unlock(42) is True

        method, url = http.request.call_args.args
        assert (method, url) == ("DELETE", "/ocs/v2.php/apps/files_lock/lock/42")
        # JSON envelope asked for; OCS-APIRequest comes from the shared client.
        assert http.request.call_args.kwargs["headers"] == {
            "Accept": "application/json"
        }

    async def test_not_locked_is_an_answer_not_an_error(self, mocker):
        """files_lock answers 412 when there is no lock to release."""
        client, _ = _lock_client(mocker, _response(412, json={"ocs": {}}))

        assert await client.unlock(42) is False

    async def test_lock_held_by_someone_else_raises_423(self, mocker, no_sleep):
        """423 is retried by the transport, then surfaces unchanged."""
        locked = [_response(423, json={"ocs": {}}) for _ in range(4)]
        client, http = _lock_client(mocker, *locked)

        with pytest.raises(HTTPStatusError) as exc:
            await client.unlock(42)

        assert exc.value.response.status_code == 423
        assert http.request.await_count == 4  # first try + LOCK_MAX_RETRIES

    async def test_missing_app_raises_with_unknown_route(self, mocker):
        client, _ = _lock_client(mocker, _response(404, json=_UNKNOWN_ROUTE_BODY))

        with pytest.raises(HTTPStatusError) as exc:
            await client.unlock(42)

        assert is_unknown_ocs_route(exc.value.response)


class TestIsUnknownOcsRoute:
    def test_code_998_is_an_unknown_route(self):
        assert is_unknown_ocs_route(_response(404, json=_UNKNOWN_ROUTE_BODY))

    def test_an_app_404_is_not(self):
        """An app's own "not found" carries OCS code 404, not 998."""
        body = {"ocs": {"meta": {"statuscode": 404, "message": ""}, "data": []}}
        assert not is_unknown_ocs_route(_response(404, json=body))

    def test_a_non_json_body_is_not(self):
        assert not is_unknown_ocs_route(_response(404, content=b"<html>404</html>"))


_NS = 'xmlns:d="DAV:" xmlns:nc="http://nextcloud.org/ns"'


def _multistatus(ok_props: str, missing_props: str = "") -> bytes:
    missing = (
        f"<d:propstat><d:prop>{missing_props}</d:prop>"
        "<d:status>HTTP/1.1 404 Not Found</d:status></d:propstat>"
        if missing_props
        else ""
    )
    return (
        f'<?xml version="1.0"?><d:multistatus {_NS}><d:response>'
        "<d:href>/remote.php/dav/files/alice/notes.md</d:href>"
        f"<d:propstat><d:prop>{ok_props}</d:prop>"
        "<d:status>HTTP/1.1 200 OK</d:status></d:propstat>"
        f"{missing}</d:response></d:multistatus>"
    ).encode()


_OWNER_PROPS_MISSING = (
    "<nc:lock-owner-type/><nc:lock-owner/><nc:lock-owner-displayname/>"
    "<nc:lock-owner-editor/><nc:lock-time/><nc:lock-timeout/>"
)


def _webdav_client(mocker, content: bytes) -> tuple[WebDAVClient, object]:
    http = mocker.AsyncMock(spec=AsyncClient)
    request = httpx2.Request("PROPFIND", "https://nc.example/remote.php/dav")
    http.request.return_value = httpx2.Response(207, content=content, request=request)
    client = WebDAVClient(http, "alice")
    client._principal_discovered = True
    return client, http


class TestGetLock:
    async def test_unlocked_file(self, mocker):
        client, http = _webdav_client(
            mocker, _multistatus("<nc:lock></nc:lock>", _OWNER_PROPS_MISSING)
        )

        lock = await client.get_lock("notes.md")

        assert lock == {
            "supported": True,
            "locked": False,
            "owner_type": None,
            "owner": None,
            "owner_display_name": None,
            "editor": None,
            "lock_time": None,
            "lock_timeout": None,
        }
        method, url = http.request.call_args.args
        assert (method, url) == ("PROPFIND", "/remote.php/dav/files/alice/notes.md")
        assert http.request.call_args.kwargs["headers"]["Depth"] == "0"

    async def test_text_editor_lock(self, mocker):
        """The shape of a note open in Text: an app lock with no user owner."""
        client, _ = _webdav_client(
            mocker,
            _multistatus(
                "<nc:lock>1</nc:lock><nc:lock-owner-type>1</nc:lock-owner-type>"
                "<nc:lock-owner-displayname>Text</nc:lock-owner-displayname>"
                "<nc:lock-owner-editor>text</nc:lock-owner-editor>"
                "<nc:lock-time>1794755325</nc:lock-time>"
                "<nc:lock-timeout>-60</nc:lock-timeout>",
                "<nc:lock-owner/>",
            ),
        )

        lock = await client.get_lock("notes.md")

        assert lock["supported"] and lock["locked"]
        assert lock["owner_type"] == 1
        assert lock["owner"] is None
        assert (lock["owner_display_name"], lock["editor"]) == ("Text", "text")
        assert (lock["lock_time"], lock["lock_timeout"]) == (1794755325, -60)

    async def test_server_without_files_lock(self, mocker):
        client, _ = _webdav_client(
            mocker,
            _multistatus("", "<nc:lock/>" + _OWNER_PROPS_MISSING),
        )

        lock = await client.get_lock("notes.md")

        assert lock["supported"] is False
        assert lock["locked"] is False

    async def test_non_numeric_time_costs_only_that_field(self, mocker):
        client, _ = _webdav_client(
            mocker,
            _multistatus(
                "<nc:lock>1</nc:lock><nc:lock-owner-type>0</nc:lock-owner-type>"
                "<nc:lock-owner>bob</nc:lock-owner>"
                "<nc:lock-time>soon</nc:lock-time>"
            ),
        )

        lock = await client.get_lock("notes.md")

        assert (lock["locked"], lock["owner_type"], lock["owner"]) == (True, 0, "bob")
        assert lock["lock_time"] is None

    async def test_empty_multistatus_raises(self, mocker):
        client, _ = _webdav_client(
            mocker, f'<?xml version="1.0"?><d:multistatus {_NS}/>'.encode()
        )

        with pytest.raises(ValueError, match="returned no response"):
            await client.get_lock("notes.md")
