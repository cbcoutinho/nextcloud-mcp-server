"""``_make_request`` reads a buffered response body under a byte limit.

The body is read with ``send(..., stream=True)`` and counted after
decompression. Over the limit the response is closed and ``ResponseTooLarge``
is raised, never a partly read body or a partial listing. File content and the
two deliberately complete collections opt out with ``max_response_bytes=None``.
All tests run against a real ``httpx2.AsyncClient`` over a ``MockTransport``.
"""

from __future__ import annotations

import gzip
import json
import logging
from collections.abc import AsyncIterator, Callable

import httpx2
import pytest
from nextcloud_client import (
    MAX_BUFFERED_RESPONSE_BYTES as EXPORTED_LIMIT,
)
from nextcloud_client import (
    ResponseTooLarge as ExportedResponseTooLarge,
)
from nextcloud_client import base as base_module
from nextcloud_client import (
    log_response,
)
from nextcloud_client.base import (
    MAX_BUFFERED_RESPONSE_BYTES,
    BaseNextcloudClient,
    ResponseTooLarge,
)
from nextcloud_client.contacts import ContactsClient
from nextcloud_client.dav_errors import DavInsufficientStorage
from nextcloud_client.news import NewsClient
from nextcloud_client.webdav import WebDAVClient

pytestmark = pytest.mark.unit

LIMIT = 4096
CHUNK = 1024


class _CountingStream(httpx2.AsyncByteStream):
    """Yields ``chunks`` chunks of ``CHUNK`` bytes and records how far it got."""

    def __init__(self, chunks: int, byte: bytes = b"a") -> None:
        self.chunks = chunks
        self.byte = byte
        self.yielded = 0
        self.closed = False

    async def __aiter__(self) -> AsyncIterator[bytes]:
        for _ in range(self.chunks):
            self.yielded += 1
            yield self.byte * CHUNK

    async def aclose(self) -> None:
        self.closed = True


class _Client(BaseNextcloudClient):
    app_name = "test"


def _http(
    handler: Callable[[httpx2.Request], httpx2.Response], **kwargs
) -> httpx2.AsyncClient:
    return httpx2.AsyncClient(
        transport=httpx2.MockTransport(handler), base_url="https://nc", **kwargs
    )


def _resolved(client: BaseNextcloudClient) -> BaseNextcloudClient:
    """Skip principal discovery, which would be a request of its own."""
    client._principal_id = "u"
    client._principal_discovered = True
    return client


@pytest.fixture
def small_limit(mocker):
    """Patch the default limit; it is read at call time."""
    mocker.patch.object(base_module, "MAX_BUFFERED_RESPONSE_BYTES", LIMIT)
    return LIMIT


@pytest.fixture
def no_sleep(mocker):
    return mocker.patch("nextcloud_client.base.anyio.sleep")


def _multistatus(rows: list[tuple[str, int]], padding: int = 0) -> bytes:
    """A DAV multistatus with one ``(href, fileid)`` row each, plus padding."""
    responses = "".join(
        f"<d:response><d:href>{href}</d:href><d:propstat><d:prop>"
        f"<oc:fileid>{file_id}</oc:fileid><d:resourcetype/>"
        "</d:prop><d:status>HTTP/1.1 200 OK</d:status></d:propstat></d:response>"
        for href, file_id in rows
    )
    return (
        '<?xml version="1.0"?>'
        '<d:multistatus xmlns:d="DAV:" xmlns:oc="http://owncloud.org/ns">'
        f"{responses}<!-- {'x' * padding} --></d:multistatus>"
    ).encode()


# --- the bounded read itself -------------------------------------------------


async def test_oversized_stream_is_aborted_without_reading_to_the_end(small_limit):
    stream = _CountingStream(chunks=100)
    client = _Client(_http(lambda r: httpx2.Response(200, stream=stream)), "u")

    with pytest.raises(ResponseTooLarge) as exc_info:
        await client._make_request("GET", "/ocs/v2.php/apps/x/list")

    error = exc_info.value
    assert error.limit == LIMIT
    assert error.received == LIMIT + CHUNK
    assert error.declared is None
    assert "GET /ocs/v2.php/apps/x/list" in str(error)
    assert str(LIMIT) in str(error)
    # Stopped one chunk past the limit, far from the 100 on offer, and closed.
    assert stream.yielded == LIMIT // CHUNK + 1
    assert stream.closed


async def test_chunked_response_without_content_length_over_limit_raises(
    small_limit,
):
    async def body() -> AsyncIterator[bytes]:
        for _ in range(10):
            yield b"b" * CHUNK

    def handler(request: httpx2.Request) -> httpx2.Response:
        response = httpx2.Response(200, content=body())
        assert "content-length" not in response.headers
        assert response.headers["transfer-encoding"] == "chunked"
        return response

    client = _Client(_http(handler), "u")
    with pytest.raises(ResponseTooLarge) as exc_info:
        await client._make_request("GET", "/ocs/v2.php/x")
    assert exc_info.value.declared is None


async def test_gzip_body_small_on_the_wire_but_over_limit_decoded_raises(
    small_limit,
):
    compressed = gzip.compress(b"c" * (LIMIT * 50))
    assert len(compressed) < LIMIT

    def handler(request: httpx2.Request) -> httpx2.Response:
        return httpx2.Response(
            200, content=compressed, headers={"Content-Encoding": "gzip"}
        )

    client = _Client(_http(handler), "u")
    with pytest.raises(ResponseTooLarge) as exc_info:
        await client._make_request("GET", "/ocs/v2.php/x")
    # The compressed Content-Length is not comparable with decoded bytes.
    assert exc_info.value.declared is None
    assert exc_info.value.received > LIMIT


async def test_gzip_body_under_limit_is_decoded_exactly_once(small_limit):
    original = json.dumps({"rows": ["d" * 100] * 10}).encode()
    assert len(original) < LIMIT

    def handler(request: httpx2.Request) -> httpx2.Response:
        return httpx2.Response(
            200, content=gzip.compress(original), headers={"Content-Encoding": "gzip"}
        )

    client = _Client(_http(handler), "u")
    response = await client._make_request("GET", "/ocs/v2.php/x")

    assert response.content == original
    assert response.json() == json.loads(original)
    # Reading again goes through aread()/aiter_bytes, not the decoder.
    assert await response.aread() == original


def _json_body_of_size(size: int) -> bytes:
    skeleton = json.dumps({"pad": ""}).encode()
    body = json.dumps({"pad": "e" * (size - len(skeleton))}).encode()
    assert len(body) == size
    return body


async def test_body_of_exactly_the_limit_is_returned_whole(small_limit):
    body = _json_body_of_size(LIMIT)
    client = _Client(_http(lambda r: httpx2.Response(200, content=body)), "u")

    response = await client._make_request("GET", "/ocs/v2.php/x")

    assert response.content == body
    assert response.text == body.decode()
    assert response.json() == json.loads(body)


async def test_body_one_byte_over_the_limit_raises(small_limit):
    body = _json_body_of_size(LIMIT + 1)

    async def chunked() -> AsyncIterator[bytes]:
        yield body

    client = _Client(_http(lambda r: httpx2.Response(200, content=chunked())), "u")

    with pytest.raises(ResponseTooLarge) as exc_info:
        await client._make_request("GET", "/ocs/v2.php/x")
    assert exc_info.value.received == LIMIT + 1


async def test_declared_content_length_over_limit_raises_before_any_chunk(
    small_limit,
):
    stream = _CountingStream(chunks=10)

    def handler(request: httpx2.Request) -> httpx2.Response:
        return httpx2.Response(
            200, stream=stream, headers={"Content-Length": str(10 * CHUNK)}
        )

    client = _Client(_http(handler), "u")
    with pytest.raises(ResponseTooLarge) as exc_info:
        await client._make_request("GET", "/ocs/v2.php/x")

    assert exc_info.value.declared == 10 * CHUNK
    assert exc_info.value.received == 0
    assert "Content-Length" in str(exc_info.value)
    assert stream.yielded == 0
    assert stream.closed


async def test_per_call_override_lifts_the_limit(small_limit):
    body = b"f" * (LIMIT * 4)
    client = _Client(_http(lambda r: httpx2.Response(200, content=body)), "u")

    response = await client._make_request(
        "GET", "/ocs/v2.php/x", max_response_bytes=None
    )
    assert response.content == body

    with pytest.raises(ResponseTooLarge):
        await client._make_request("GET", "/ocs/v2.php/x", max_response_bytes=10)


# --- opt-outs ----------------------------------------------------------------


async def test_read_file_returns_a_body_larger_than_the_limit(small_limit):
    body = b"g" * (LIMIT * 8)

    async def chunked() -> AsyncIterator[bytes]:
        yield body

    client = _resolved(
        WebDAVClient(_http(lambda r: httpx2.Response(200, content=chunked())), "u")
    )

    content, _content_type, _etag = await client.read_file("big.bin")

    assert content == body


def _news_handler(items: list[dict]) -> Callable[[httpx2.Request], httpx2.Response]:
    def handler(request: httpx2.Request) -> httpx2.Response:
        return httpx2.Response(200, json={"items": items})

    return handler


async def test_get_all_news_items_is_not_limited(small_limit):
    items = [{"id": n, "body": "h" * LIMIT} for n in range(3)]
    client = NewsClient(_http(_news_handler(items)), "u")

    assert await client.get_items(batch_size=-1) == items


async def test_get_news_items_with_a_batch_size_is_still_limited(small_limit):
    items = [{"id": n, "body": "h" * LIMIT} for n in range(3)]
    client = NewsClient(_http(_news_handler(items)), "u")

    with pytest.raises(ResponseTooLarge):
        await client.get_items(batch_size=50)


async def test_list_contacts_is_not_limited(small_limit):
    vcard = "BEGIN:VCARD\nVERSION:3.0\nUID:c1\nFN:Example Person\nEND:VCARD"
    body = (
        '<?xml version="1.0"?>'
        '<d:multistatus xmlns:d="DAV:" xmlns:card="urn:ietf:params:xml:ns:carddav">'
        "<d:response><d:href>/remote.php/dav/addressbooks/users/u/ab/c1.vcf</d:href>"
        '<d:propstat><d:prop><d:getetag>"e1"</d:getetag>'
        f"<card:address-data>{vcard}</card:address-data>"
        "</d:prop><d:status>HTTP/1.1 200 OK</d:status></d:propstat></d:response>"
        f"<!-- {'p' * LIMIT * 4} --></d:multistatus>"
    ).encode()
    client = _resolved(
        ContactsClient(_http(lambda r: httpx2.Response(207, content=body)), "u")
    )

    contacts = await client.list_contacts(addressbook="ab")

    assert len(contacts) == 1


# --- no partial listings -----------------------------------------------------


async def test_list_directory_raises_instead_of_returning_a_list(small_limit):
    body = _multistatus(
        [("/remote.php/dav/files/u/dir/", 1), ("/remote.php/dav/files/u/dir/a", 2)],
        padding=LIMIT * 2,
    )
    client = _resolved(
        WebDAVClient(_http(lambda r: httpx2.Response(207, content=body)), "u")
    )

    with pytest.raises(ResponseTooLarge):
        await client.list_directory("dir")


async def test_search_files_all_raises_on_an_oversized_later_page(small_limit, mocker):
    first_page = _multistatus(
        [("/remote.php/dav/files/u/a", 1), ("/remote.php/dav/files/u/b", 2)]
    )
    assert len(first_page) <= LIMIT
    oversized_page = _multistatus(
        [("/remote.php/dav/files/u/c", 3), ("/remote.php/dav/files/u/d", 4)],
        padding=LIMIT * 2,
    )
    pages = iter([first_page, oversized_page])

    def handler(request: httpx2.Request) -> httpx2.Response:
        return httpx2.Response(207, content=next(pages))

    client = _resolved(WebDAVClient(_http(handler), "u"))
    fallback = mocker.patch.object(client, "_single_fetch_fallback")

    with pytest.raises(ResponseTooLarge):
        await client.search_files_all(page_size=2)

    fallback.assert_not_called()


# --- retry, errors, metrics and logging --------------------------------------


@pytest.mark.parametrize("status", [200, 503])
async def test_response_too_large_is_sent_once(small_limit, no_sleep, status):
    sends = 0

    def handler(request: httpx2.Request) -> httpx2.Response:
        nonlocal sends
        sends += 1
        return httpx2.Response(status, content=b"i" * (LIMIT * 2))

    client = _Client(_http(handler), "u")
    with pytest.raises(ResponseTooLarge):
        await client._make_request("GET", "/ocs/v2.php/x")

    assert sends == 1
    no_sleep.assert_not_called()


def test_response_too_large_is_not_an_httpx2_error():
    assert not issubclass(ResponseTooLarge, httpx2.HTTPError)


async def test_dav_error_body_is_still_read_and_enriched(small_limit):
    body = (
        b'<?xml version="1.0" encoding="utf-8"?>'
        b'<d:error xmlns:d="DAV:" xmlns:s="http://sabredav.org/ns">'
        b"<s:exception>Sabre\\DAV\\Exception\\InsufficientStorage</s:exception>"
        b"<s:message>Example quota reached</s:message></d:error>"
    )
    client = _Client(_http(lambda r: httpx2.Response(507, content=body)), "u")

    with pytest.raises(DavInsufficientStorage) as exc_info:
        await client._make_request("PUT", "/remote.php/dav/files/u/a", content=b"x")

    assert exc_info.value.dav_message == "Example quota reached"
    assert exc_info.value.dav_exception.endswith("InsufficientStorage")
    assert exc_info.value.response.text == body.decode()


async def test_oversized_error_body_chains_the_status_error(small_limit):
    client = _Client(
        _http(lambda r: httpx2.Response(507, content=b"j" * (LIMIT * 2))), "u"
    )

    with pytest.raises(ResponseTooLarge) as exc_info:
        await client._make_request("PUT", "/remote.php/dav/files/u/a", content=b"x")

    cause = exc_info.value.__cause__
    assert isinstance(cause, httpx2.HTTPStatusError)
    assert cause.response.status_code == 507


async def test_aborted_request_is_metered_once_with_its_status(small_limit, mocker):
    on_api_call = mocker.patch.object(base_module.instrumentation.hooks, "on_api_call")
    client = _Client(
        _http(lambda r: httpx2.Response(200, stream=_CountingStream(chunks=20))), "u"
    )

    with pytest.raises(ResponseTooLarge):
        await client._make_request("GET", "/ocs/v2.php/x")

    on_api_call.assert_called_once()
    assert on_api_call.call_args.kwargs["status_code"] == 200
    assert on_api_call.call_args.kwargs["app"] == "test"


async def test_debug_log_hook_does_not_read_an_oversized_body_first(
    small_limit, caplog
):
    stream = _CountingStream(chunks=100)
    http = _http(
        lambda r: httpx2.Response(200, stream=stream),
        event_hooks={"response": [log_response]},
    )
    client = _Client(http, "u")

    with caplog.at_level(logging.DEBUG, logger="nextcloud_client"):
        with pytest.raises(ResponseTooLarge):
            await client._make_request("GET", "/ocs/v2.php/x")

    assert stream.yielded == LIMIT // CHUNK + 1
    assert "aborted" in caplog.text


async def test_debug_log_shows_the_size_not_the_body(small_limit, caplog):
    http = _http(
        lambda r: httpx2.Response(200, content=b"small body"),
        event_hooks={"response": [log_response]},
    )
    client = _Client(http, "u")

    with caplog.at_level(logging.DEBUG, logger="nextcloud_client"):
        await client._make_request("GET", "/ocs/v2.php/x")

    assert "Response [200] body_bytes=10" in caplog.text
    assert "small body" not in caplog.text


def test_limit_and_error_are_exported():
    assert EXPORTED_LIMIT == MAX_BUFFERED_RESPONSE_BYTES == 64 * 1024 * 1024
    assert ExportedResponseTooLarge is ResponseTooLarge
