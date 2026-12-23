"""Unit tests for DAV error surfacing (``client/dav_errors.py``).

The point of the module under test is that a failed DAV request should carry
the explanation the server already sent, and that the three statuses callers
branch on become distinguishable types -- without breaking any handler that
catches plain ``HTTPStatusError``.
"""

import httpx2
import pytest
from hypothesis import example, given
from hypothesis import strategies as st
from nextcloud_client.base import BaseNextcloudClient
from nextcloud_client.dav_errors import (
    MAX_ERROR_BODY_BYTES,
    DavError,
    DavInsufficientStorage,
    DavLocked,
    DavPreconditionFailed,
    enrich_dav_error,
    parse_dav_error_body,
)

from tests._request_mock import route_send_to_request

pytestmark = pytest.mark.unit


def _dav_body(exception: str, message: str) -> bytes:
    return f"""<?xml version="1.0" encoding="utf-8"?>
<d:error xmlns:d="DAV:" xmlns:s="http://sabredav.org/ns">
  <s:exception>{exception}</s:exception>
  <s:message>{message}</s:message>
</d:error>""".encode()


def _error(status: int, content: bytes = b"") -> httpx2.HTTPStatusError:
    """Build the HTTPStatusError raise_for_status() would produce."""
    request = httpx2.Request(
        "PUT", "https://nc.example.com/remote.php/dav/files/u/a.txt"
    )
    response = httpx2.Response(status, content=content, request=request)
    return httpx2.HTTPStatusError(f"{status} error", request=request, response=response)


@pytest.mark.parametrize(
    ("status", "expected_type"),
    [
        (412, DavPreconditionFailed),
        (423, DavLocked),
        (507, DavInsufficientStorage),
    ],
)
def test_branchable_statuses_get_their_own_type(status, expected_type):
    """412/423/507 are the statuses callers branch on, so each gets a type."""
    enriched = enrich_dav_error(_error(status))

    assert isinstance(enriched, expected_type)
    # Still catchable by every handler that predates this module.
    assert isinstance(enriched, httpx2.HTTPStatusError)
    assert enriched.response.status_code == status


def test_server_explanation_is_attached_to_the_message():
    """The s:exception/s:message pair reaches both the message and the attrs."""
    body = _dav_body("Sabre\\DAV\\Exception\\Locked", "File is currently write locked")

    enriched = enrich_dav_error(_error(423, body))

    assert enriched.dav_exception == "Sabre\\DAV\\Exception\\Locked"
    assert enriched.dav_message == "File is currently write locked"
    assert "File is currently write locked" in str(enriched)


def test_dav_detail_is_surfaced_for_unmapped_statuses_too():
    """A 500 has no dedicated type but still carries its explanation.

    This is the empty-<d:where> case: the server said ``TypeError`` in a body
    that used to be discarded, leaving only "HTTP 500" to debug from.
    """
    body = _dav_body("TypeError", "A type error occurred.")

    enriched = enrich_dav_error(_error(500, body))

    assert type(enriched) is DavError
    assert enriched.dav_exception == "TypeError"
    assert "A type error occurred." in str(enriched)


def test_non_dav_error_is_returned_untouched():
    """An OCS/JSON failure is not a DAV error and must pass through unchanged."""
    original = _error(400, b'{"ocs":{"meta":{"statuscode":400}}}')

    assert enrich_dav_error(original) is original


#: Bytes that look enough like XML to get past the first character.
_xmlish = st.lists(
    st.sampled_from(
        [
            b'<?xml version="1.0"?>',
            b'<?xml version="1.0" encoding="',
            b"utf-8",
            b"utf-16",
            b"nope",
            b'"?>',
            b'<d:error xmlns:d="DAV:" xmlns:s="http://sabredav.org/ns">',
            b"</d:error>",
            b"<s:exception>",
            b"</s:exception>",
            b"<s:message>",
            b"</s:message>",
            b"<!DOCTYPE a [<!ENTITY e 'x'>]>",
            b"&e;",
            b"\xff",
            b"\x00",
            b"text",
        ]
    )
).map(b"".join)


@given(_xmlish | st.binary())
@example(b"<d:error><s:exception>unclosed")  # truncated
@example(b'<?xml version="1.0" encoding="nope"?><a/>')  # raised LookupError
def test_any_body_parses_without_raising(body):
    """This runs while another error is already propagating, so whatever the
    body is it yields text-or-None, never an exception of its own."""
    exception, message = parse_dav_error_body(_error(500, body).response)

    assert exception is None or isinstance(exception, str)
    assert message is None or isinstance(message, str)


def test_oversized_body_is_not_parsed():
    """Bodies too large to be a DAV error document are skipped, not parsed."""
    oversized = b"<d:error>" + b"x" * (MAX_ERROR_BODY_BYTES + 1)

    assert parse_dav_error_body(_error(500, oversized).response) == (None, None)


def test_non_bytes_body_yields_no_detail(mocker):
    """A response whose body is not bytes must degrade, never raise.

    Regression: the first cut called ``len(body)`` unguarded, so a mocked
    response (``.content`` returning a ``Mock``) raised ``TypeError`` *from
    inside the error handler*, replacing the caller's real failure with a
    nonsense one. Anything raised here masks the error being reported.
    """
    response = mocker.Mock()
    response.content = mocker.Mock()

    assert parse_dav_error_body(response) == (None, None)


def test_unread_streaming_response_yields_no_detail():
    """A streaming response raises before the body is read -- degrade quietly.

    ``_stream_request`` calls ``raise_for_status()`` inside the stream context,
    so the body is not available. Reading it there is not worth a second
    network-facing read on an already-failing download.
    """
    request = httpx2.Request(
        "GET", "https://nc.example.com/remote.php/dav/files/u/a.bin"
    )
    response = httpx2.Response(
        507, request=request, stream=httpx2.ByteStream(_dav_body("Quota", "full"))
    )

    # Precondition: this is genuinely an unread stream.
    with pytest.raises(httpx2.ResponseNotRead):
        _ = response.content

    assert parse_dav_error_body(response) == (None, None)


class _Client(BaseNextcloudClient):
    """Minimal concrete client -- BaseNextcloudClient is abstract."""

    app_name = "test"


async def test_make_request_raises_the_enriched_type(mocker):
    """The wiring, not the building block: a DAV failure through _make_request.

    The unit tests above prove the parser works in isolation. This is the line
    that decides whether callers ever see it.
    """
    request = httpx2.Request("PUT", "https://nc.example.com/remote.php/dav/files/u/a")
    response = httpx2.Response(
        423,
        content=_dav_body("Sabre\\DAV\\Exception\\Locked", "File is write locked"),
        request=request,
    )
    http_client = route_send_to_request(mocker.AsyncMock(spec=httpx2.AsyncClient))
    http_client.request = mocker.AsyncMock(return_value=response)

    client = _Client(http_client, "alice")

    with pytest.raises(DavLocked) as exc_info:
        await client._make_request("PUT", "/remote.php/dav/files/u/a")

    assert exc_info.value.dav_message == "File is write locked"


async def test_make_request_leaves_a_non_dav_failure_unwrapped(mocker):
    """A non-DAV failure keeps its identity, and does not become its own cause.

    ``enrich_dav_error`` returns the same object here, so re-raising it with
    ``from`` would set ``__cause__`` to the exception itself.
    """
    request = httpx2.Request("GET", "https://nc.example.com/ocs/v2.php/x")
    response = httpx2.Response(
        400, content=b'{"ocs":{"meta":{"statuscode":400}}}', request=request
    )
    http_client = route_send_to_request(mocker.AsyncMock(spec=httpx2.AsyncClient))
    http_client.request = mocker.AsyncMock(return_value=response)

    client = _Client(http_client, "alice")

    with pytest.raises(httpx2.HTTPStatusError) as exc_info:
        await client._make_request("GET", "/ocs/v2.php/x")

    assert type(exc_info.value) is httpx2.HTTPStatusError
    assert exc_info.value.__cause__ is not exc_info.value


async def test_stream_request_raises_the_enriched_type(mocker):
    """The streaming path is wired too, not just the buffered one.

    ``_stream_request`` raises inside the stream context, so the body is unread
    and no detail can be attached -- but the status-based type still applies. A
    quota failure on a download should arrive as ``DavInsufficientStorage``, not
    a bare ``HTTPStatusError``.
    """
    request = httpx2.Request("GET", "https://nc.example.com/remote.php/dav/files/u/a")
    response = httpx2.Response(507, request=request, stream=httpx2.ByteStream(b""))

    http_client = route_send_to_request(mocker.AsyncMock(spec=httpx2.AsyncClient))
    http_client.stream = mocker.MagicMock()
    http_client.stream.return_value.__aenter__ = mocker.AsyncMock(return_value=response)
    http_client.stream.return_value.__aexit__ = mocker.AsyncMock(return_value=False)

    client = _Client(http_client, "alice")

    with pytest.raises(DavInsufficientStorage):
        async with client._stream_request("GET", "/remote.php/dav/files/u/a"):
            pass  # pragma: no cover - the enter itself raises
