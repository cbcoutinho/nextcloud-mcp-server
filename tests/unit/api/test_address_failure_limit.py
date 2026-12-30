"""One client must not be able to get this server blocked by Nextcloud.

Nextcloud blocks an address for every user after more than 10 failed logins in
30 minutes, and every credential check comes from this server's one address.
"""

import base64
from unittest.mock import AsyncMock, MagicMock

import anyio
import httpx2
import pytest
from starlette.requests import Request

from nextcloud_mcp_server import app as app_module
from nextcloud_mcp_server.api import passwords

pytestmark = pytest.mark.unit

NEXTCLOUD_THRESHOLD = 10
VALID = "aaaaa-bbbbb-ccccc-ddddd-eeeee"
OWNER = "192.0.2.10"
STRANGER = "198.51.100.7"


@pytest.fixture(autouse=True)
def nextcloud(mocker):
    """A Nextcloud that accepts only ``VALID``; yields its request mock."""
    passwords._rate_limit_attempts.clear()
    settings = MagicMock(nextcloud_host="http://nc")
    mocker.patch.object(passwords, "get_settings", return_value=settings)
    mocker.patch.object(app_module, "get_settings", return_value=settings)

    async def get(url, *, auth, params):
        await anyio.sleep(0)  # let parallel callers interleave
        return httpx2.Response(
            200 if auth[1] == VALID else 401,
            json={"ocs": {"meta": {"statuscode": 200}, "data": {"id": auth[0]}}},
        )

    client = AsyncMock()
    client.__aenter__.return_value = client
    client.get.side_effect = get
    mocker.patch.object(passwords, "nextcloud_httpx_client", return_value=client)
    yield client.get
    passwords._rate_limit_attempts.clear()


def _scope(address: str, user: str, password: str) -> dict:
    token = base64.b64encode(f"{user}:{password}".encode())
    return {
        "type": "http",
        "method": "GET",
        "client": (address, 50000),
        "headers": [(b"authorization", b"Basic " + token)],
    }


async def _api(address: str, user: str, password: str) -> int:
    async def receive():
        return {"type": "http.request", "body": b"", "more_body": False}

    request = Request(_scope(address, user, password), receive)
    _, _, error = await passwords._authenticate_request(request, user)
    return error.status_code if error else 200


async def _basic_auth_mode(address: str, user: str, password: str) -> int:
    status = 200

    async def send(message):
        nonlocal status
        status = message.get("status", status)

    middleware = app_module.BasicAuthMiddleware(AsyncMock())
    await middleware(_scope(address, user, password), AsyncMock(), send)
    return status


both_entry_points = pytest.mark.parametrize("login", [_api, _basic_auth_mode])


@both_entry_points
async def test_guesses_over_many_usernames_stop_before_nextcloud_blocks(
    login, nextcloud
):
    statuses = [await login(STRANGER, f"nobody{i}", "wrong") for i in range(20)]

    limit = passwords.ADDRESS_FAILURE_LIMIT
    assert statuses == [401] * limit + [429] * (20 - limit)
    assert nextcloud.call_count == limit <= NEXTCLOUD_THRESHOLD
    assert await login(OWNER, "alice", VALID) == 200


@both_entry_points
async def test_parallel_guesses_do_not_slip_past_the_limit(login, nextcloud):
    async with anyio.create_task_group() as tg:
        for i in range(50):
            tg.start_soon(login, STRANGER, f"nobody{i}", "wrong")

    assert nextcloud.call_count <= NEXTCLOUD_THRESHOLD


@both_entry_points
async def test_valid_logins_are_never_limited(login):
    """Astrolabe sends every user's requests from one address."""
    statuses = []

    async def one(i: int) -> None:
        statuses.append(await login(OWNER, f"user{i}", VALID))

    async with anyio.create_task_group() as tg:
        for i in range(50):
            tg.start_soon(one, i)

    assert statuses == [200] * 50
    assert not passwords._rate_limit_attempts


async def test_a_nextcloud_outage_does_not_use_up_the_limit(nextcloud):
    nextcloud.side_effect = httpx2.ConnectError("down")

    for i in range(passwords.ADDRESS_FAILURE_LIMIT + 1):
        assert await _basic_auth_mode(OWNER, f"user{i}", VALID) == 502


async def test_the_limit_lifts_after_the_window(mocker):
    clock = mocker.patch.object(passwords.time, "time", return_value=1_000_000.0)
    for i in range(passwords.ADDRESS_FAILURE_LIMIT):
        await _basic_auth_mode(OWNER, f"nobody{i}", "wrong")
    assert await _basic_auth_mode(OWNER, "alice", VALID) == 429

    clock.return_value += passwords.ADDRESS_FAILURE_WINDOW_SECONDS + 1
    assert await _basic_auth_mode(OWNER, "alice", VALID) == 200
