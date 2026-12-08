"""Unit tests for the 5xx and transport retry policy in the shared transport.

Every buffered request goes through ``BaseNextcloudClient._make_request``, so
these drive it through an ``httpx2.MockTransport`` and count what reaches the
"server". Sleeps and the deadline clock are patched, so no real time passes.
"""

from __future__ import annotations

import httpx2
import pytest
from nextcloud_client import base
from nextcloud_client.base import (
    SERVER_ERROR_MAX_ATTEMPTS,
    SERVER_ERROR_RETRY_DEADLINE_SECONDS,
    BaseNextcloudClient,
    RetriesExhaustedHTTPError,
    RetriesExhaustedTransportError,
)

pytestmark = pytest.mark.unit

PATH = "/apps/example/api/items"
RESOLVED = "/index.php/apps/example/api/items"


class _Client(BaseNextcloudClient):
    app_name = "example"


class _Server:
    """Answers each request with the next scripted status or exception."""

    def __init__(self, script: list[int | Exception], *, default: int = 200):
        self.script = list(script)
        self.default = default
        self.requests: list[httpx2.Request] = []

    def __call__(self, request: httpx2.Request) -> httpx2.Response:
        self.requests.append(request)
        step = self.script.pop(0) if self.script else self.default
        if isinstance(step, Exception):
            raise step
        return httpx2.Response(step, json={"ok": True})


@pytest.fixture
def no_sleep(mocker):
    return mocker.patch("nextcloud_client.base.anyio.sleep")


@pytest.fixture
def retry_hook(mocker):
    return mocker.patch.object(base.instrumentation.hooks, "on_api_retry")


async def _request(server: _Server, method: str, **kwargs) -> httpx2.Response:
    transport = httpx2.MockTransport(server)
    async with httpx2.AsyncClient(
        transport=transport, base_url="https://nc.example"
    ) as http:
        return await _Client(http, "alice")._make_request(method, PATH, **kwargs)


async def test_post_is_retried_on_503_until_it_succeeds(no_sleep, retry_hook):
    """503 means the app never ran (maintenance mode), so even a POST is safe."""
    server = _Server([503, 503, 200])

    response = await _request(server, "POST", json={"title": "x"})

    assert response.status_code == 200
    assert len(server.requests) == 3
    assert no_sleep.call_count == 2
    assert [c.kwargs["reason"] for c in retry_hook.call_args_list] == ["5xx", "5xx"]


async def test_403_is_sent_once_without_sleeping(no_sleep):
    server = _Server([403])

    with pytest.raises(httpx2.HTTPStatusError) as excinfo:
        await _request(server, "GET")

    assert excinfo.value.response.status_code == 403
    assert not isinstance(excinfo.value, RetriesExhaustedHTTPError)
    assert len(server.requests) == 1
    no_sleep.assert_not_called()


async def test_persistent_502_on_get_raises_retries_exhausted(no_sleep):
    server = _Server([], default=502)

    with pytest.raises(httpx2.HTTPStatusError) as excinfo:
        await _request(server, "GET")

    error = excinfo.value
    assert isinstance(error, RetriesExhaustedHTTPError)
    assert len(server.requests) == SERVER_ERROR_MAX_ATTEMPTS
    assert error.attempts == SERVER_ERROR_MAX_ATTEMPTS
    assert error.operation == f"GET {RESOLVED}"
    assert error.response.status_code == 502
    assert error.__cause__ is error.last_error
    message = str(error)
    assert f"GET {RESOLVED}" in message
    assert "502" in message
    assert f"{SERVER_ERROR_MAX_ATTEMPTS} attempt" in message
    # Waits never exceed the per-wait cap.
    assert all(
        c.args[0] <= base.SERVER_ERROR_MAX_BACKOFF_SECONDS
        for c in no_sleep.call_args_list
    )


async def test_persistent_connect_error_raises_retries_exhausted(no_sleep, retry_hook):
    server = _Server([], default=200)
    server.script = [httpx2.ConnectError("connection refused")] * 10

    with pytest.raises(httpx2.RequestError) as excinfo:
        await _request(server, "GET")

    error = excinfo.value
    assert isinstance(error, RetriesExhaustedTransportError)
    assert isinstance(error, httpx2.TransportError)
    assert isinstance(error.last_error, httpx2.ConnectError)
    assert error.attempts == SERVER_ERROR_MAX_ATTEMPTS
    message = str(error)
    assert f"GET {RESOLVED}" in message
    assert "ConnectError" in message and "connection refused" in message
    assert f"{SERVER_ERROR_MAX_ATTEMPTS} attempt" in message
    assert {c.kwargs["reason"] for c in retry_hook.call_args_list} == {"transport"}


async def test_single_connect_error_is_retried(no_sleep):
    server = _Server([httpx2.ConnectError("refused"), 200])

    response = await _request(server, "GET")

    assert response.status_code == 200
    assert len(server.requests) == 2


@pytest.mark.parametrize(
    "failure",
    [500, 502, 504, httpx2.ReadTimeout("slow"), httpx2.RemoteProtocolError("eof")],
    ids=["500", "502", "504", "read-timeout", "protocol-error"],
)
async def test_ambiguous_post_failure_is_not_resent(no_sleep, failure):
    """The POST may have landed, so re-sending it could duplicate the write."""
    server = _Server([failure])

    with pytest.raises((httpx2.HTTPStatusError, httpx2.TransportError)) as excinfo:
        await _request(server, "POST", json={"title": "x"})

    assert not isinstance(
        excinfo.value, (RetriesExhaustedHTTPError, RetriesExhaustedTransportError)
    )
    if isinstance(failure, Exception):
        assert excinfo.value is failure
    else:
        assert excinfo.value.response.status_code == failure
    assert len(server.requests) == 1
    no_sleep.assert_not_called()


async def test_post_is_retried_after_a_connect_error(no_sleep):
    """Nothing was sent, so a POST may be re-sent."""
    server = _Server([httpx2.ConnectError("refused"), 201])

    response = await _request(server, "POST", json={"title": "x"})

    assert response.status_code == 201
    assert len(server.requests) == 2


async def test_idempotent_override_allows_resending_a_post(no_sleep):
    server = _Server([500, 200])

    response = await _request(server, "POST", idempotent=True)

    assert response.status_code == 200
    assert len(server.requests) == 2


async def test_wall_clock_cap_stops_before_a_sleep_that_would_pass_it(mocker):
    """Each request "takes" 14.5s; the second wait would end past the cap."""
    now = [0.0]
    mocker.patch("nextcloud_client.base._monotonic", lambda: now[0])

    async def fake_sleep(delay: float) -> None:
        now[0] += delay

    sleep = mocker.patch("nextcloud_client.base.anyio.sleep", side_effect=fake_sleep)

    calls: list[float] = []

    def slow_502(request: httpx2.Request) -> httpx2.Response:
        calls.append(now[0])
        now[0] += SERVER_ERROR_RETRY_DEADLINE_SECONDS / 2 - 0.5
        return httpx2.Response(502)

    transport = httpx2.MockTransport(slow_502)
    async with httpx2.AsyncClient(
        transport=transport, base_url="https://nc.example"
    ) as http:
        with pytest.raises(RetriesExhaustedHTTPError) as excinfo:
            await _Client(http, "alice")._make_request("GET", PATH)

    assert len(calls) == 2
    assert sleep.call_count == 1
    assert excinfo.value.attempts == 2
    assert now[0] <= SERVER_ERROR_RETRY_DEADLINE_SECONDS


async def test_each_attempt_is_reported_to_on_api_call(no_sleep, mocker):
    on_call = mocker.patch.object(base.instrumentation.hooks, "on_api_call")
    server = _Server([503, 200])

    await _request(server, "GET")

    assert [c.kwargs["status_code"] for c in on_call.call_args_list] == [503, 200]


async def test_exhausted_error_keeps_the_dav_explanation(no_sleep):
    """A DAV body's s:exception/s:message survives into the exhausted error."""
    body = (
        b'<?xml version="1.0" encoding="utf-8"?>'
        b'<d:error xmlns:d="DAV:" xmlns:s="http://sabredav.org/ns">'
        b"<s:exception>Sabre\\DAV\\Exception\\ServiceUnavailable</s:exception>"
        b"<s:message>Example backend is unavailable</s:message>"
        b"</d:error>"
    )

    def handler(request: httpx2.Request) -> httpx2.Response:
        return httpx2.Response(
            503, content=body, headers={"Content-Type": "application/xml"}
        )

    transport = httpx2.MockTransport(handler)
    async with httpx2.AsyncClient(
        transport=transport, base_url="https://nc.example"
    ) as http:
        with pytest.raises(RetriesExhaustedHTTPError) as excinfo:
            await _Client(http, "alice")._make_request(
                "PROPFIND", "/remote.php/dav/files/alice/"
            )

    assert "Example backend is unavailable" in str(excinfo.value)
    assert type(excinfo.value.last_error).__name__ in str(excinfo.value)
