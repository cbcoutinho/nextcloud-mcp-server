"""The client's DEBUG event hooks log method, status, sizes and header names only.

A WebDAV URL holds the user and the path, a MOVE/COPY ``Destination`` header
holds the target path, and a PROPFIND answer lists file names (Deck card #2362).
"""

from __future__ import annotations

import logging

import httpx2
import pytest
from nextcloud_client import log_request, log_response

from tests.unit._leak_patterns import assert_no_leak

pytestmark = pytest.mark.unit

USER = "invented-user-7"
FOLDER = "Invented Folder"
FILE = "Quarterly report - long title.pdf"
BASE = f"https://cloud.example.test/remote.php/dav/files/{USER}"
TEMPLATE = "https://cloud.example.test/remote.php/dav/files/{user}/{path}"
PROPFIND_BODY = (
    f"<d:multistatus><d:response><d:href>/remote.php/dav/files/{USER}/{FOLDER}/"
    f"{FILE}</d:href></d:response></d:multistatus>"
).encode()


REQUEST_BODY = b"<d:propfind><d:prop><d:displayname/></d:prop></d:propfind>"


class _Stream(httpx2.AsyncByteStream):
    def __init__(self, body: bytes) -> None:
        self._body = body

    async def __aiter__(self):
        yield self._body


def _records_text(caplog) -> str:
    return "\n".join(
        f"{r.getMessage()} {sorted(vars(r).items())!r}" for r in caplog.records
    )


async def _propfind_through_hooks(caplog) -> httpx2.Response:
    async def handler(request: httpx2.Request) -> httpx2.Response:
        return httpx2.Response(
            207,
            headers={"Content-Length": str(len(PROPFIND_BODY))},
            content=PROPFIND_BODY,
        )

    caplog.set_level(logging.DEBUG, logger="nextcloud_client")
    async with httpx2.AsyncClient(
        transport=httpx2.MockTransport(handler),
        event_hooks={"request": [log_request], "response": [log_response]},
    ) as client:
        return await client.request(
            "PROPFIND",
            f"{BASE}/{FOLDER}/?sig=secret-query",
            content=REQUEST_BODY,
            headers={"Depth": "1"},
        )


async def test_propfind_logs_method_status_sizes_and_template(caplog):
    await _propfind_through_hooks(caplog)

    text = _records_text(caplog)
    assert "PROPFIND" in text
    assert "[207]" in text
    assert TEMPLATE in text
    assert f"body_bytes={len(REQUEST_BODY)}" in text
    assert f"content_length={len(PROPFIND_BODY)}" in text
    assert "'depth'" in text
    assert_no_leak(text, USER, FOLDER, FILE, "Quarterly", "secret-query", "multistatus")


async def test_move_destination_header_value_is_not_logged(caplog):
    caplog.set_level(logging.DEBUG, logger="nextcloud_client")
    request = httpx2.Request(
        "MOVE",
        f"{BASE}/{FOLDER}/{FILE}",
        headers={"Destination": f"{BASE}/Invented Archive/{FILE}", "Overwrite": "F"},
    )
    await log_request(request)

    text = _records_text(caplog)
    assert "MOVE" in text
    assert "'destination'" in text
    assert "body_bytes=0" in text
    assert_no_leak(text, USER, FOLDER, FILE, "Invented Archive")


async def test_log_response_does_not_read_the_body(caplog):
    caplog.set_level(logging.DEBUG, logger="nextcloud_client")
    request = httpx2.Request("PROPFIND", f"{BASE}/{FOLDER}/")
    response = httpx2.Response(207, stream=_Stream(PROPFIND_BODY), request=request)

    await log_response(response)

    assert not response.is_stream_consumed
    text = _records_text(caplog)
    assert "content_length=unknown" in text
    assert_no_leak(text, USER, FOLDER, FILE)
