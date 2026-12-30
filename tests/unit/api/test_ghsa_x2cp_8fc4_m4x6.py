"""Regression tests for GHSA-x2cp-8fc4-m4x6.

The user-management API limited failed credentials per *username* only, and
checked that limit before the password. Anyone who knew a username could send
five wrong passwords and lock the account owner out for an hour. Failures are
now counted per client address and username.
"""

import base64
from unittest.mock import AsyncMock, MagicMock

import httpx2
import pytest
from starlette.applications import Starlette
from starlette.requests import Request
from starlette.responses import JSONResponse
from starlette.routing import Route
from starlette.testclient import TestClient
from uvicorn.middleware.proxy_headers import ProxyHeadersMiddleware

from nextcloud_mcp_server.api import passwords

pytestmark = pytest.mark.unit

VALID = "aaaaa-bbbbb-ccccc-ddddd-eeeee"
WRONG = "wrong-guess"
OWNER = "192.0.2.10"
STRANGER = "198.51.100.7"


async def _whoami(request: Request) -> JSONResponse:
    user_id, _, error = await passwords._authenticate_request(
        request, request.path_params["user_id"]
    )
    return error or JSONResponse({"user_id": user_id})


@pytest.fixture(autouse=True)
def nextcloud(mocker):
    """A Nextcloud that accepts only ``VALID``, and a clean limiter."""
    passwords._rate_limit_attempts.clear()
    mocker.patch.object(
        passwords, "get_settings", return_value=MagicMock(nextcloud_host="http://nc")
    )

    async def get(url, *, auth, params):
        ok = auth[1] == VALID
        return httpx2.Response(
            200 if ok else 401,
            json={"ocs": {"meta": {"statuscode": 200}, "data": {"id": auth[0]}}},
        )

    client = AsyncMock()
    client.__aenter__.return_value = client
    client.get.side_effect = get
    mocker.patch.object(passwords, "nextcloud_httpx_client", return_value=client)
    yield
    passwords._rate_limit_attempts.clear()


def _app():
    return Starlette(routes=[Route("/users/{user_id}", _whoami)])


def _status(address: str, password: str, *, app=None, headers=None) -> int:
    token = base64.b64encode(f"victim:{password}".encode()).decode()
    client = TestClient(app or _app(), client=(address, 50000))
    return client.get(
        "/users/victim", headers={"Authorization": f"Basic {token}", **(headers or {})}
    ).status_code


def _exhaust(address: str) -> None:
    for _ in range(passwords.RATE_LIMIT_MAX_ATTEMPTS):
        assert _status(address, WRONG) == 401


def test_stranger_cannot_lock_out_the_account_owner():
    _exhaust(STRANGER)

    assert _status(STRANGER, WRONG) == 429, "guessing must still be limited"
    assert _status(OWNER, VALID) == 200


@pytest.mark.parametrize(
    ("first", "second", "shared"),
    [
        # One caller can use any address in its /64.
        ("2001:db8:0:1::1", "2001:db8:0:1:ffff::2", True),
        ("2001:db8:0:1::1", "2001:db8:0:2::1", False),
        # IPv4-mapped addresses all sit in one /64 but are different callers.
        ("::ffff:192.0.2.1", "::ffff:192.0.2.2", False),
        ("::ffff:192.0.2.1", "192.0.2.1", True),
    ],
)
def test_which_addresses_share_a_limit(first, second, shared):
    _exhaust(first)

    assert _status(second, VALID) == (429 if shared else 200)


def test_forged_forwarded_for_does_not_evade_or_shift_the_limit():
    """Behind a trusted proxy, only the address the proxy appended counts."""
    app = ProxyHeadersMiddleware(_app(), trusted_hosts="10.244.0.0/16")

    def via_proxy(forwarded_for: str, password: str) -> int:
        return _status(
            "10.244.1.5",
            password,
            app=app,
            headers={"X-Forwarded-For": forwarded_for},
        )

    for i in range(passwords.RATE_LIMIT_MAX_ATTEMPTS):
        assert via_proxy(f"203.0.113.{i}, {STRANGER}", WRONG) == 401

    assert via_proxy(f"{OWNER}, {STRANGER}", WRONG) == 429
    assert via_proxy(OWNER, VALID) == 200


def test_expired_failures_are_forgotten(mocker):
    clock = mocker.patch.object(passwords.time, "time", return_value=1_000_000.0)
    mocker.patch.object(passwords, "_RATE_LIMIT_SWEEP_AT", 1)
    _exhaust(STRANGER)
    _exhaust("198.51.100.8")

    clock.return_value += passwords.RATE_LIMIT_WINDOW_SECONDS + 1
    assert _status("198.51.100.9", WRONG) == 401

    assert {address for address, _ in passwords._rate_limit_attempts} == {
        "198.51.100.9"
    }
    assert _status(STRANGER, VALID) == 200


def test_a_valid_credential_leaves_no_limiter_entry():
    assert _status(OWNER, VALID) == 200
    assert not passwords._rate_limit_attempts
