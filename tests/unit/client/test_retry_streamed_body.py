"""A streamed request body is sent once, never retried (GH #1681).

An async generator passed as ``content`` is used up by the first attempt. A
retry would send an empty body and could report success, which on a WebDAV PUT
overwrites the file with 0 bytes.
"""

from __future__ import annotations

from collections.abc import AsyncIterator

import pytest
from httpx2 import HTTPStatusError, Request, Response
from nextcloud_client.base import retry_on_429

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
