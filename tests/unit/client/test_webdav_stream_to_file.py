"""Unit tests for the streaming WebDAV download.

``stream_to_file`` exists so peak memory stops scaling with document size --
``read_file`` buffers the whole body, which is how a 531 MB PDF OOMKilled an
ingest worker mid-download.

The load-bearing property beyond "it writes the file" is that it keeps the two
guards ``_read_complete_body`` already had: the #965 short-read check and the
#1099 content-encoding carve-out. Both paths now share
``_verify_content_length``, and these tests pin that they agree.
"""

from __future__ import annotations

import gzip

import httpx2
import pytest
from nextcloud_client.webdav import (
    OversizeDownload,
    UnexpectedContentType,
    WebDAVClient,
    _read_complete_body,
    _verify_content_length,
)

pytestmark = pytest.mark.unit


def _response(body: bytes, headers: dict[str, str] | None = None) -> httpx2.Response:
    return httpx2.Response(
        200,
        content=body,
        headers=headers or {},
        request=httpx2.Request("GET", "https://nc/remote.php/dav/files/u/f.pdf"),
    )


def _client_over(http: httpx2.AsyncClient) -> WebDAVClient:
    """A WebDAVClient over a caller-supplied transport, principal pre-resolved."""
    client = WebDAVClient(http, "u")
    client._principal_id = "u"
    client._principal_discovered = True
    return client


def _client(body: bytes, headers: dict[str, str] | None = None) -> WebDAVClient:
    """A WebDAVClient whose transport streams ``body`` back in small chunks."""

    def handler(request: httpx2.Request) -> httpx2.Response:
        return httpx2.Response(200, content=body, headers=headers or {})

    transport = httpx2.MockTransport(handler)
    http = httpx2.AsyncClient(transport=transport, base_url="https://nc")
    client = WebDAVClient(http, "u")
    # Principal discovery talks to the server; the transport above answers every
    # request identically, so short-circuit it.
    client._principal_id = "u"
    client._principal_discovered = True
    return client


# --- the shared guard: streaming and buffered paths must agree ----------------


@pytest.mark.parametrize(
    ("body", "headers", "raises"),
    [
        (b"12345", {"content-length": "5"}, False),
        (b"123", {"content-length": "5"}, True),  # #965 short read
        (b"123", {"content-length": "5", "content-encoding": "identity"}, True),
        (b"123", {}, False),  # no header (chunked)
        (b"123", {"content-length": "not-a-number"}, False),  # malformed
        (b"123", {"content-length": "-1"}, False),  # degenerate
    ],
)
def test_content_length_guard_matches_buffered_path(body, headers, raises):
    """One implementation, so the two download paths cannot drift apart."""
    buffered = _response(body, headers)
    streamed = _response(body, headers)
    received = len(body)

    if raises:
        with pytest.raises(httpx2.RemoteProtocolError):
            _read_complete_body(buffered, "f.pdf")
        with pytest.raises(httpx2.RemoteProtocolError):
            _verify_content_length(streamed, received, "f.pdf")
    else:
        assert _read_complete_body(buffered, "f.pdf") == body
        # Must not raise for the streaming path either.
        _verify_content_length(streamed, received, "f.pdf")


def test_compressed_response_is_exempt_on_both_paths():
    """#1099: Content-Length is the compressed size, so it cannot be compared.

    Uses genuinely gzipped content because httpx2 decodes the body transparently,
    so a fake content-encoding header would fail in the decoder rather than
    exercising the carve-out.
    """
    raw = b"decompressed body that is much longer than the compressed form"
    packed = gzip.compress(raw)
    headers = {"content-length": str(len(packed)), "content-encoding": "gzip"}

    # Buffered path: returns the decompressed body without raising, even though
    # len(raw) != the declared (compressed) length.
    assert _read_complete_body(_response(packed, headers), "f.pdf") == raw
    # Streaming path: same exemption, checked against bytes written.
    _verify_content_length(_response(packed, headers), len(raw), "f.pdf")


# --- streaming behaviour ------------------------------------------------------


async def test_streams_body_to_disk(tmp_path):
    body = b"%PDF-1.7" + b"x" * 500
    dest = tmp_path / "out.pdf"

    written, content_type, etag = await _client(
        body,
        {
            "content-length": str(len(body)),
            "content-type": "application/pdf",
            "etag": '"abc123"',
        },
    ).stream_to_file("/f.pdf", dest)

    assert written == len(body)
    assert content_type == "application/pdf"
    assert dest.read_bytes() == body
    # Same triple read_file returns, quotes stripped: a caller that streams a
    # document can still hand the etag back as an If-Match precondition.
    assert etag == "abc123"


async def test_streamed_etag_is_none_when_absent(tmp_path):
    body = b"%PDF-1.7"
    dest = tmp_path / "out.pdf"

    _, _, etag = await _client(body, {"content-length": str(len(body))}).stream_to_file(
        "/f.pdf", dest
    )

    assert etag is None


async def test_short_read_raises_and_removes_partial_file(tmp_path):
    """#965: a truncated download must not be left on disk to parse as valid."""
    dest = tmp_path / "out.pdf"

    client = _client(b"short", {"content-length": "9999"})

    with pytest.raises(httpx2.RemoteProtocolError):
        await client.stream_to_file("/f.pdf", dest)

    assert not dest.exists()


async def test_streaming_compressed_response_skips_the_length_check(tmp_path):
    """#1099 end-to-end: a gzipped file must not trip the short-read guard."""
    raw = b"decompressed body, longer than the declared compressed length"
    packed = gzip.compress(raw)
    dest = tmp_path / "out.pdf"

    written, _, _ = await _client(
        packed, {"content-length": str(len(packed)), "content-encoding": "gzip"}
    ).stream_to_file("/f.pdf", dest)

    # httpx2 decodes transparently, so what lands on disk is the real document.
    assert dest.read_bytes() == raw
    assert written == len(raw)


async def test_max_bytes_aborts_and_removes_the_file(tmp_path):
    body = b"x" * 5000
    dest = tmp_path / "out.pdf"

    client = _client(body, {"content-length": str(len(body))})

    with pytest.raises(OversizeDownload):
        await client.stream_to_file("/f.pdf", dest, max_bytes=100)

    assert not dest.exists()


async def test_max_bytes_fires_even_when_content_length_lies_small(tmp_path):
    """The reason max_bytes exists: the advertised size cannot be trusted.

    The pre-flight gate can only act on what the server claimed at scan time, so
    a server understating the length would otherwise walk straight past it.
    """
    body = b"x" * 5000
    dest = tmp_path / "out.pdf"

    client = _client(body, {"content-length": "10"})

    with pytest.raises(OversizeDownload):
        await client.stream_to_file("/f.pdf", dest, max_bytes=100)

    assert not dest.exists()


@pytest.mark.parametrize(
    "content_type", ["application/x-board", "Application/X-Board; charset=utf-8"]
)
async def test_expected_type_allows_the_type_with_parameters(tmp_path, content_type):
    """Case and parameters of the media type do not matter."""
    dest = tmp_path / "out.bin"
    client = _client(b"board", {"content-type": content_type})
    await client.stream_to_file("f", dest, expected_type="application/x-board")
    assert dest.read_bytes() == b"board"


@pytest.mark.parametrize("headers", [{"content-type": "application/pdf"}, {}])
async def test_unexpected_type_is_refused_before_the_body_is_read(tmp_path, headers):
    """No byte of another kind of file is downloaded, however large it is."""
    chunks_read = 0

    async def body():
        nonlocal chunks_read
        for _ in range(100):
            chunks_read += 1
            yield b"x" * 1024

    def handler(request: httpx2.Request) -> httpx2.Response:
        return httpx2.Response(200, content=body(), headers=headers)

    transport = httpx2.MockTransport(handler)
    client = _client_over(
        httpx2.AsyncClient(transport=transport, base_url="https://nc")
    )
    dest = tmp_path / "out.bin"
    with pytest.raises(UnexpectedContentType):
        await client.stream_to_file(
            "f", dest, max_bytes=10, expected_type="application/x-board"
        )
    assert chunks_read == 0
    assert not dest.exists()


async def test_exactly_at_the_limit_is_allowed(tmp_path):
    body = b"x" * 100
    dest = tmp_path / "out.pdf"

    written, _, _ = await _client(body, {"content-length": "100"}).stream_to_file(
        "/f.pdf", dest, max_bytes=100
    )

    assert written == 100


def test_make_request_still_carries_the_429_retry():
    """Guard: adding _stream_request must not steal _make_request's decorator.

    While introducing the streaming path, the new method was briefly inserted
    between ``@retry_on_429`` and ``_make_request``, silently moving the retry
    onto the wrong function. Nothing else in the suite would have caught that.
    """
    from nextcloud_client.base import BaseNextcloudClient

    # functools.wraps preserves __name__, so the wrapper is only detectable by
    # the closure the decorator builds around the original function.
    assert BaseNextcloudClient._make_request.__wrapped__ is not None
    assert not hasattr(BaseNextcloudClient._stream_request, "__wrapped__") or (
        BaseNextcloudClient._stream_request.__wrapped__.__name__ == "_stream_request"
    )


async def test_stream_retries_on_429_then_succeeds(tmp_path, mocker):
    """_stream_request's manual retry loop must actually retry and succeed.

    retry_on_429 cannot decorate a streaming call (a partly-consumed stream is
    not replayable), so _stream_request retries the connect+status phase itself.
    The existing decorator guard only pins that _make_request kept its decorator;
    nothing drove a 429-then-200 sequence through stream_to_file until now.
    """
    body = b"%PDF-1.7 recovered"
    calls: list[int] = []

    def handler(request: httpx2.Request) -> httpx2.Response:
        calls.append(1)
        if len(calls) == 1:
            return httpx2.Response(429, content=b"slow down")
        return httpx2.Response(
            200, content=body, headers={"content-length": str(len(body))}
        )

    http = httpx2.AsyncClient(
        transport=httpx2.MockTransport(handler), base_url="https://nc"
    )
    client = _client_over(http)
    # Don't actually wait out the backoff.
    mocker.patch("nextcloud_client.base.anyio.sleep", new=mocker.AsyncMock())
    dest = tmp_path / "out.pdf"

    written, _, _ = await client.stream_to_file("/f.pdf", dest)

    assert len(calls) == 2, "should have retried once after the 429"
    assert written == len(body)
    assert dest.read_bytes() == body


async def test_stream_gives_up_after_repeated_429(tmp_path, mocker):
    def handler(request: httpx2.Request) -> httpx2.Response:
        return httpx2.Response(429, content=b"slow down")

    http = httpx2.AsyncClient(
        transport=httpx2.MockTransport(handler), base_url="https://nc"
    )
    client = _client_over(http)
    mocker.patch("nextcloud_client.base.anyio.sleep", new=mocker.AsyncMock())
    dest = tmp_path / "out.pdf"

    with pytest.raises(httpx2.HTTPStatusError):
        await client.stream_to_file("/f.pdf", dest)

    assert not dest.exists()


# --- get_note_attachment(max_bytes=...): capped in-memory read ---------------


async def _chunks(body: bytes, size: int = 4):
    for i in range(0, len(body), size):
        yield body[i : i + size]


def _attachment_client(response: httpx2.Response, seen: list[str]) -> WebDAVClient:
    def handler(request: httpx2.Request) -> httpx2.Response:
        seen.append(request.url.path)
        return response

    http = httpx2.AsyncClient(
        transport=httpx2.MockTransport(handler), base_url="https://nc"
    )
    return _client_over(http)


async def test_note_attachment_under_the_cap_returns_exact_bytes():
    body = bytes(range(256))
    seen: list[str] = []
    client = _attachment_client(
        httpx2.Response(
            200,
            content=_chunks(body),
            headers={"content-type": "application/octet-stream"},
        ),
        seen,
    )

    content, mime_type = await client.get_note_attachment(7, "a.bin", max_bytes=256)

    assert (content, mime_type) == (body, "application/octet-stream")
    assert seen == ["/remote.php/dav/files/u/Notes/.attachments.7/a.bin"]


async def test_note_attachment_cap_refuses_an_advertised_oversize():
    """A Content-Length over the cap is refused before the body is read."""
    client = _attachment_client(
        httpx2.Response(200, content=b"x" * 11, headers={"content-length": "11"}),
        [],
    )

    with pytest.raises(OversizeDownload, match="11 bytes") as exc:
        await client.get_note_attachment(7, "a.bin", max_bytes=10)
    assert exc.value.size == 11


async def test_note_attachment_cap_holds_without_content_length():
    """A chunked body (no Content-Length) is cut off once it passes the cap."""
    client = _attachment_client(
        httpx2.Response(200, content=_chunks(b"x" * 64)),
        [],
    )

    with pytest.raises(OversizeDownload, match="exceeded 10 bytes"):
        await client.get_note_attachment(7, "a.bin", max_bytes=10)


async def test_note_attachment_cap_keeps_the_short_read_guard():
    client = _attachment_client(
        httpx2.Response(200, content=b"abc", headers={"content-length": "5"}),
        [],
    )

    with pytest.raises(httpx2.RemoteProtocolError, match="Truncated download"):
        await client.get_note_attachment(7, "a.bin", max_bytes=10)


async def test_note_attachment_cap_keeps_http_errors():
    client = _attachment_client(httpx2.Response(404), [])

    with pytest.raises(httpx2.HTTPStatusError):
        await client.get_note_attachment(7, "a.bin", max_bytes=10)


# --- read_file_capped: the capped buffered read behind nc://Files reads -------


@pytest.mark.parametrize(
    ("headers", "expected_etag"), [({"etag": '"abc123"'}, "abc123"), ({}, None)]
)
async def test_read_file_capped_returns_the_get_etag(headers, expected_etag):
    """The etag of the GET itself, so a caller can spot a file that changed
    after its PROPFIND."""
    seen: list[str] = []
    client = _attachment_client(
        httpx2.Response(200, content=b"zip", headers=headers), seen
    )

    result = await client.read_file_capped("d/a.zip", 256)

    assert result == (b"zip", "application/octet-stream", expected_etag)
    assert seen == ["/remote.php/dav/files/u/d/a.zip"]


async def test_read_file_capped_aborts_a_body_larger_than_its_listed_size():
    """A file listed small that streams more than the cap is cut off mid-body.

    The PROPFIND size can be stale or wrong and the GET may carry no
    Content-Length, so only the bytes that arrive can enforce the cap. The
    transfer stops at the first chunk over it, not after the whole body.
    """
    chunk = b"x" * 1024
    chunks_read = 0

    async def body():
        nonlocal chunks_read
        for _ in range(100):
            chunks_read += 1
            yield chunk

    client = _attachment_client(httpx2.Response(200, content=body()), [])

    with pytest.raises(OversizeDownload, match="exceeded 4096 bytes") as exc:
        await client.read_file_capped("listed-small.zip", 4096)

    assert chunks_read == 5
    assert exc.value.size == 5 * 1024
