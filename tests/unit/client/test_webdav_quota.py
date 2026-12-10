"""Client tests for ``WebDAVClient.get_quota``."""

import xml.etree.ElementTree as ET
from unittest.mock import AsyncMock

import httpx2
import pytest
from nextcloud_client.webdav import WebDAVClient

pytestmark = pytest.mark.unit


def _multistatus(ok: str, missing: str = "") -> bytes:
    missing_block = (
        f"<d:propstat><d:prop>{missing}</d:prop>"
        "<d:status>HTTP/1.1 404 Not Found</d:status></d:propstat>"
        if missing
        else ""
    )
    return (
        '<?xml version="1.0"?><d:multistatus xmlns:d="DAV:"><d:response>'
        "<d:href>/remote.php/dav/files/testuser/</d:href>"
        f"<d:propstat><d:prop>{ok}</d:prop>"
        "<d:status>HTTP/1.1 200 OK</d:status></d:propstat>"
        f"{missing_block}</d:response></d:multistatus>"
    ).encode()


def _client(mocker, content: bytes) -> tuple[WebDAVClient, AsyncMock]:
    client = WebDAVClient(AsyncMock(), "testuser")
    client._principal_discovered = True
    resp = mocker.Mock()
    resp.content = content
    resp.raise_for_status = mocker.Mock()
    make_request = AsyncMock(return_value=resp)
    mocker.patch.object(client, "_make_request", make_request)
    return client, make_request


BOTH = (
    "<d:quota-used-bytes>65839963</d:quota-used-bytes>"
    "<d:quota-available-bytes>-3</d:quota-available-bytes>"
)


@pytest.mark.parametrize(
    ("path", "expected_url"),
    [
        ("", "/remote.php/dav/files/testuser/"),
        ("Projects/Reports", "/remote.php/dav/files/testuser/Projects/Reports"),
    ],
)
async def test_sends_depth0_propfind_for_both_properties(mocker, path, expected_url):
    client, make_request = _client(mocker, _multistatus(BOTH))
    await client.get_quota(path)

    make_request.assert_awaited_once()
    args, kwargs = make_request.call_args
    assert args[0] == "PROPFIND"
    assert args[1].rstrip("/") == expected_url.rstrip("/")
    assert kwargs["headers"]["Depth"] == "0"
    body = ET.fromstring(kwargs["content"])
    requested = {child.tag for child in body.find("{DAV:}prop")}
    assert requested == {"{DAV:}quota-used-bytes", "{DAV:}quota-available-bytes"}


async def test_parses_canned_multistatus(mocker):
    client, _ = _client(mocker, _multistatus(BOTH))
    assert await client.get_quota() == {
        "used_bytes": 65839963,
        "available_bytes": -3,
    }


async def test_limited_value_is_returned_raw(mocker):
    client, _ = _client(
        mocker,
        _multistatus(
            "<d:quota-used-bytes>0</d:quota-used-bytes>"
            "<d:quota-available-bytes>1073741824</d:quota-available-bytes>"
        ),
    )
    assert await client.get_quota("Projects") == {
        "used_bytes": 0,
        "available_bytes": 1073741824,
    }


async def test_property_in_404_propstat_is_none(mocker):
    client, _ = _client(
        mocker,
        _multistatus(
            "<d:quota-used-bytes>42</d:quota-used-bytes>",
            missing="<d:quota-available-bytes/>",
        ),
    )
    assert await client.get_quota() == {"used_bytes": 42, "available_bytes": None}


async def test_absent_or_non_integer_property_is_none(mocker):
    client, _ = _client(
        mocker,
        _multistatus("<d:quota-available-bytes>lots</d:quota-available-bytes>"),
    )
    assert await client.get_quota() == {"used_bytes": None, "available_bytes": None}


async def test_http_error_propagates(mocker):
    request = httpx2.Request("PROPFIND", "http://app/remote.php/dav/files/testuser/x")
    error = httpx2.HTTPStatusError(
        "404", request=request, response=httpx2.Response(404, request=request)
    )
    client, make_request = _client(mocker, b"")
    make_request.return_value.raise_for_status.side_effect = error
    with pytest.raises(httpx2.HTTPStatusError):
        await client.get_quota("x")
