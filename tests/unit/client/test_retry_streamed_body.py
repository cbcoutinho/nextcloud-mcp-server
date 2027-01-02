"""A one-shot request body is sent once, never retried (GH #1681).

An async generator passed as ``content`` or deprecated ``data``, a generator
passed as ``files``, or a non-seekable file object inside ``files`` is used up
by the first attempt. A retry would send an empty or truncated body and could
report success, which on a WebDAV PUT overwrites the file with 0 bytes.
"""

from __future__ import annotations

import io
from collections.abc import AsyncIterator, Iterator

import httpx2
import pytest
from httpx2 import HTTPStatusError, Request, Response
from nextcloud_client.base import BaseNextcloudClient, retry_on_429

pytestmark = pytest.mark.unit


@pytest.fixture
def no_sleep(mocker):
    """Keep the backoffs from actually elapsing."""
    return mocker.patch("nextcloud_client.base.anyio.sleep")


def _status_error(status: int) -> HTTPStatusError:
    request = Request("PUT", "https://nc.example.com/remote.php/dav/files/u/a.txt")
    return HTTPStatusError(
        str(status), request=request, response=Response(status, request=request)
    )


async def _chunks() -> AsyncIterator[bytes]:
    yield b"hello "
    yield b"world"


class _NonSeekableFile(io.RawIOBase):
    """A readable binary stream that cannot be rewound."""

    def __init__(self, data: bytes) -> None:
        self._buf = io.BytesIO(data)

    def readable(self) -> bool:
        return True

    def seekable(self) -> bool:
        return False

    def read(self, size: int = -1) -> bytes:
        return self._buf.read(size)


class _DummyClient(BaseNextcloudClient):
    app_name = "test"


def _put_failing_first(status: int, sent_bodies: list[bytes]):
    """A PUT that reads its whole body, failing the first attempt with `status`."""

    async def put(self, method: str, url: str, *, content) -> str:
        if isinstance(content, bytes):
            body = content
        else:
            body = b"".join([chunk async for chunk in content])
        sent_bodies.append(body)
        if len(sent_bodies) == 1:
            raise _status_error(status)
        return "ok"

    return retry_on_429(put)


def _client_429_then_204(seen_bodies: list[bytes]) -> _DummyClient:
    """A client whose transport returns 429 first, then 204."""

    async def handler(request: httpx2.Request) -> httpx2.Response:
        seen_bodies.append(await request.aread())
        status = 429 if len(seen_bodies) == 1 else 204
        return httpx2.Response(status)

    http = httpx2.AsyncClient(
        transport=httpx2.MockTransport(handler), base_url="https://nc.example.com"
    )
    return _DummyClient(http, "u")


def _file_tuples(data: bytes) -> Iterator[tuple[str, tuple[str, bytes]]]:
    yield ("file", ("a.txt", data))


@pytest.mark.parametrize("status", [429, 423, 503])
async def test_streamed_body_is_not_retried(no_sleep, status):
    sent_bodies: list[bytes] = []
    put = _put_failing_first(status, sent_bodies)

    with pytest.raises(HTTPStatusError) as exc_info:
        await put(None, "PUT", "/remote.php/dav/files/u/a.txt", content=_chunks())

    assert exc_info.value.response.status_code == status
    assert sent_bodies == [b"hello world"]
    no_sleep.assert_not_called()


@pytest.mark.parametrize("status", [429, 423, 503])
async def test_bytes_body_is_still_retried(no_sleep, status):
    sent_bodies: list[bytes] = []
    put = _put_failing_first(status, sent_bodies)

    result = await put(
        None, "PUT", "/remote.php/dav/files/u/a.txt", content=b"hello world"
    )

    assert result == "ok"
    assert sent_bodies == [b"hello world", b"hello world"]


@pytest.mark.parametrize("status", [429, 423, 503])
async def test_data_async_generator_is_not_retried(no_sleep, status):
    seen_bodies: list[bytes] = []

    async def handler(request: httpx2.Request) -> httpx2.Response:
        seen_bodies.append(await request.aread())
        return httpx2.Response(status if len(seen_bodies) == 1 else 204)

    http = httpx2.AsyncClient(
        transport=httpx2.MockTransport(handler), base_url="https://nc.example.com"
    )
    client = _DummyClient(http, "u")

    async def one_shot() -> AsyncIterator[bytes]:
        yield b"one-shot"

    with pytest.raises(HTTPStatusError) as exc_info:
        await client._make_request(
            "PUT", "/remote.php/dav/files/u/a.txt", data=one_shot()
        )

    assert exc_info.value.response.status_code == status
    assert seen_bodies == [b"one-shot"]
    no_sleep.assert_not_called()


async def test_data_mapping_and_bytes_are_still_retried(no_sleep):
    seen_bodies: list[bytes] = []
    client = _client_429_then_204(seen_bodies)

    resp = await client._make_request("POST", "/ocs/endpoint", data={"k": "v"})
    assert resp.status_code == 204
    assert seen_bodies == [b"k=v", b"k=v"]

    seen_bodies.clear()
    resp = await client._make_request(
        "PUT", "/remote.php/dav/files/u/a.txt", data=b"ok"
    )
    assert resp.status_code == 204
    assert seen_bodies == [b"ok", b"ok"]


@pytest.mark.parametrize("status", [429, 423, 503])
async def test_files_generator_is_not_retried(no_sleep, status):
    seen_bodies: list[bytes] = []

    async def handler(request: httpx2.Request) -> httpx2.Response:
        seen_bodies.append(await request.aread())
        return httpx2.Response(status if len(seen_bodies) == 1 else 204)

    http = httpx2.AsyncClient(
        transport=httpx2.MockTransport(handler), base_url="https://nc.example.com"
    )
    client = _DummyClient(http, "u")

    with pytest.raises(HTTPStatusError) as exc_info:
        await client._make_request(
            "POST",
            "/upload",
            files=_file_tuples(b"one-shot"),
        )

    assert exc_info.value.response.status_code == status
    assert len(seen_bodies) == 1
    assert b"one-shot" in seen_bodies[0]
    no_sleep.assert_not_called()


@pytest.mark.parametrize(
    "files_factory",
    [
        lambda: {"file": ("a.txt", _NonSeekableFile(b"one-shot"))},
        lambda: {"file": _NonSeekableFile(b"one-shot")},
        lambda: [("file", ("a.txt", _NonSeekableFile(b"one-shot")))],
    ],
)
async def test_files_non_seekable_is_not_retried(no_sleep, files_factory):
    seen_bodies: list[bytes] = []
    client = _client_429_then_204(seen_bodies)

    with pytest.raises(HTTPStatusError) as exc_info:
        await client._make_request("POST", "/upload", files=files_factory())

    assert exc_info.value.response.status_code == 429
    assert len(seen_bodies) == 1
    assert b"one-shot" in seen_bodies[0]
    no_sleep.assert_not_called()


@pytest.mark.parametrize(
    ("files_factory", "expected"),
    [
        (lambda: {"file": ("a.txt", io.BytesIO(b"rewindable"))}, b"rewindable"),
        (lambda: {"file": ("a.txt", b"bytes-body")}, b"bytes-body"),
        (lambda: [("file", ("a.txt", io.BytesIO(b"rewindable")))], b"rewindable"),
    ],
)
async def test_files_replayable_is_still_retried(no_sleep, files_factory, expected):
    seen_bodies: list[bytes] = []
    client = _client_429_then_204(seen_bodies)

    resp = await client._make_request("POST", "/upload", files=files_factory())

    assert resp.status_code == 204
    assert len(seen_bodies) == 2
    assert expected in seen_bodies[0]
    assert expected in seen_bodies[1]


async def test_stream_request_does_not_retry_non_replayable_body(no_sleep):
    seen_bodies: list[bytes] = []
    client = _client_429_then_204(seen_bodies)

    async def one_shot() -> AsyncIterator[bytes]:
        yield b"one-shot"

    with pytest.raises(HTTPStatusError) as exc_info:
        async with client._stream_request(
            "PUT", "/remote.php/dav/files/u/a.txt", content=one_shot()
        ):
            pass

    assert exc_info.value.response.status_code == 429
    assert seen_bodies == [b"one-shot"]
    no_sleep.assert_not_called()


async def test_stream_request_still_retries_get_on_429(no_sleep):
    seen_bodies: list[bytes] = []
    client = _client_429_then_204(seen_bodies)

    async with client._stream_request("GET", "/remote.php/dav/files/u/a.txt") as resp:
        assert resp.status_code == 204

    assert len(seen_bodies) == 2
