"""Unit tests for ``WebDAVClient.get_quota`` (Deck card #2278)."""

import xml.etree.ElementTree as ET
from unittest.mock import AsyncMock, Mock

import pytest
from httpx2 import HTTPStatusError, Response
from nextcloud_client.webdav import WebDAVClient

pytestmark = pytest.mark.unit


def _multistatus(propstats: str) -> bytes:
    return (
        '<?xml version="1.0"?>'
        '<d:multistatus xmlns:d="DAV:">'
        "<d:response><d:href>/remote.php/dav/files/testuser/</d:href>"
        f"{propstats}</d:response></d:multistatus>"
    ).encode()


_OK = "<d:status>HTTP/1.1 200 OK</d:status>"


def _client(content: bytes) -> tuple[WebDAVClient, AsyncMock]:
    client = WebDAVClient(AsyncMock(), "testuser")
    client._ensure_principal_id = AsyncMock()  # type: ignore[method-assign]
    resp = Mock()
    resp.content = content
    resp.raise_for_status = Mock()
    request = AsyncMock(return_value=resp)
    client._make_request = request  # type: ignore[method-assign]
    return client, request


_BOTH = _multistatus(
    "<d:propstat><d:prop>"
    "<d:quota-used-bytes>1610612736</d:quota-used-bytes>"
    "<d:quota-available-bytes>-3</d:quota-available-bytes>"
    f"</d:prop>{_OK}</d:propstat>"
)


@pytest.mark.parametrize(
    ("path", "expected_suffix"),
    [
        ("", "/remote.php/dav/files/testuser/"),
        ("Projects/Reports", "/remote.php/dav/files/testuser/Projects/Reports"),
    ],
)
async def test_sends_depth0_propfind_for_both_quota_props(path, expected_suffix):
    client, request = _client(_BOTH)

    await client.get_quota(path)

    request.assert_awaited_once()
    method, url = request.await_args.args
    assert method == "PROPFIND"
    assert url.rstrip("/") == expected_suffix.rstrip("/")
    kwargs = request.await_args.kwargs
    assert kwargs["headers"]["Depth"] == "0"
    body = ET.fromstring(kwargs["content"])
    requested = {child.tag for child in body.find("{DAV:}prop")}
    assert requested == {"{DAV:}quota-used-bytes", "{DAV:}quota-available-bytes"}


async def test_parses_raw_values_including_negative_sentinel():
    client, _ = _client(_BOTH)

    assert await client.get_quota() == {
        "used_bytes": 1610612736,
        "available_bytes": -3,
    }


async def test_property_in_non_200_propstat_is_none():
    content = _multistatus(
        "<d:propstat><d:prop><d:quota-used-bytes>42</d:quota-used-bytes>"
        f"</d:prop>{_OK}</d:propstat>"
        "<d:propstat><d:prop><d:quota-available-bytes/></d:prop>"
        "<d:status>HTTP/1.1 404 Not Found</d:status></d:propstat>"
    )
    client, _ = _client(content)

    assert await client.get_quota("Projects") == {
        "used_bytes": 42,
        "available_bytes": None,
    }


async def test_absent_properties_are_none():
    client, _ = _client(
        _multistatus(f"<d:propstat><d:prop></d:prop>{_OK}</d:propstat>")
    )

    assert await client.get_quota() == {"used_bytes": None, "available_bytes": None}


async def test_http_error_propagates():
    client = WebDAVClient(AsyncMock(), "testuser")
    client._ensure_principal_id = AsyncMock()  # type: ignore[method-assign]
    resp404 = Mock(spec=Response)
    resp404.status_code = 404
    error = HTTPStatusError("not found", request=Mock(), response=resp404)
    resp = Mock()
    resp.raise_for_status = Mock(side_effect=error)
    client._make_request = AsyncMock(return_value=resp)  # type: ignore[method-assign]

    with pytest.raises(HTTPStatusError):
        await client.get_quota("missing")
