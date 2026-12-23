"""The response event hook must never consume a streamed body.

httpx2 runs response event hooks BEFORE the body is fetched. ``log_response``
called ``response.aread()`` unconditionally, which meant:

* every response in the app was buffered and stringified regardless of log
  level, purely to serve a DEBUG line nobody saw; and
* a streamed download was fully materialised by the hook before the caller's
  ``aiter_bytes()`` loop ran -- so ``stream_to_file`` was not, in production,
  streaming at all. A 1 GB ingest download cost ~3.6x the file size resident and
  OOMKilled the fast-tier workers.

The load-bearing property here is *not* what gets logged, it is that a streamed
response reaches the caller unconsumed. These tests pin that directly, with the
real hook attached to a real client, because every prior local reproduction
built its own hook-free client and therefore proved nothing about production.
"""

from __future__ import annotations

import logging

import httpx2
import pytest
from nextcloud_client import log_response
from nextcloud_client.base import STREAMING_REQUEST_EXTENSION

pytestmark = pytest.mark.unit

HOOK_LOGGER = "nextcloud_client"


class _AsyncStream(httpx2.AsyncByteStream):
    """A not-yet-read response body.

    ``httpx2.Response(content=...)`` is consumed the moment it is constructed, so
    it cannot show whether the hook read anything. A stream-backed response
    starts with ``is_stream_consumed`` False, which is what makes the assertion
    meaningful -- and it is also what an over-the-wire response actually is.
    """

    def __init__(self, body: bytes) -> None:
        self._body = body

    async def __aiter__(self):
        yield self._body


def _response(*, streaming: bool, body: bytes = b"payload") -> httpx2.Response:
    extensions = {STREAMING_REQUEST_EXTENSION: True} if streaming else {}
    request = httpx2.Request("GET", "https://nc/f.pdf", extensions=extensions)
    return httpx2.Response(200, stream=_AsyncStream(body), request=request)


async def test_streamed_response_is_left_unconsumed(caplog):
    """The hook must not read a body the caller marked as streaming."""
    response = _response(streaming=True)
    caplog.set_level(logging.DEBUG, logger=HOOK_LOGGER)

    await log_response(response)

    assert not response.is_stream_consumed
    assert "Response [200]" in caplog.text


async def test_non_streamed_response_is_logged_without_its_body(caplog):
    """An ordinary response is logged by status only, and its body is not read."""
    response = _response(streaming=False, body=b"hello")
    caplog.set_level(logging.DEBUG, logger=HOOK_LOGGER)

    await log_response(response)

    assert not response.is_stream_consumed
    assert "Response [200]" in caplog.text
    assert "hello" not in caplog.text


async def test_no_read_when_debug_is_disabled(caplog):
    """With DEBUG off the hook must not touch the body at all.

    This is the half of the bug that made it expensive at INFO in production:
    the read was unconditional while only the logging was gated.
    """
    response = _response(streaming=False, body=b"hello")
    caplog.set_level(logging.INFO, logger=HOOK_LOGGER)

    await log_response(response)

    assert not response.is_stream_consumed
    assert "hello" not in caplog.text


async def test_stream_survives_the_real_hook_end_to_end(tmp_path):
    """A streamed download through a client carrying the REAL hooks.

    This is the test that would have caught the production bug. Asserting on
    ``log_response`` in isolation is not enough -- the failure only appears once
    the hook is attached to the client and something tries to iterate the body.
    """
    body = b"x" * (512 * 1024)

    def handler(request: httpx2.Request) -> httpx2.Response:
        # stream=, not content=: a Response built with content= is consumed on
        # construction, so it would look "buffered" no matter what the hook did
        # and the test could never fail.
        return httpx2.Response(200, stream=_AsyncStream(body))

    transport = httpx2.MockTransport(handler)
    http = httpx2.AsyncClient(
        transport=transport,
        base_url="https://nc",
        event_hooks={"response": [log_response]},
    )

    received = 0
    request = http.build_request(
        "GET", "/f.pdf", extensions={STREAMING_REQUEST_EXTENSION: True}
    )
    response = await http.send(request, stream=True)
    try:
        # THE assertion. Counting bytes afterwards proves nothing: once httpx2
        # has buffered a body it replays it from response.content, so the byte
        # count matches whether or not the hook ate the stream. Only the
        # unconsumed state distinguishes streaming from buffering, and it is
        # what bounds memory.
        assert not response.is_stream_consumed

        async for chunk in response.aiter_bytes():
            received += len(chunk)
    finally:
        await response.aclose()
        await http.aclose()

    assert received == len(body)


async def test_unmarked_stream_is_not_consumed_either(caplog):
    """The hook reads no body at all now, marker or not (Deck card #2362).

    It used to need ``STREAMING_REQUEST_EXTENSION`` to skip a streamed body;
    since it logs status and size only, an unmarked stream is left alone too.
    """
    body = b"y" * 4096

    transport = httpx2.MockTransport(
        lambda r: httpx2.Response(200, stream=_AsyncStream(body))
    )
    http = httpx2.AsyncClient(
        transport=transport,
        base_url="https://nc",
        event_hooks={"response": [log_response]},
    )

    # caplog.set_level, not Logger.setLevel: the latter is a global mutation
    # that outlives the test.
    caplog.set_level(logging.DEBUG, logger=HOOK_LOGGER)
    request = http.build_request("GET", "/f.pdf")  # deliberately unmarked
    response = await http.send(request, stream=True)
    try:
        assert not response.is_stream_consumed
    finally:
        await response.aclose()
        await http.aclose()
