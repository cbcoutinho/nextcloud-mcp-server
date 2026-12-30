"""The repeated check of Nextcloud's brute-force allowlist (Deck card #2853)."""

import logging

import anyio
import httpx2
import pytest
from prometheus_client import REGISTRY

from nextcloud_mcp_server import capabilities
from nextcloud_mcp_server.config import _DEFAULTS, Settings

pytestmark = pytest.mark.unit

GAUGE = "mcp_nextcloud_bruteforce_allowlist_state"
STATES = ("allowlisted", "not_allowlisted", "unknown")


def _ok(bruteforce):
    caps = {} if bruteforce is None else {"bruteforce": bruteforce}
    return httpx2.Response(200, json={"ocs": {"data": {"capabilities": caps}}})


def _gauge() -> dict[str, float | None]:
    return {s: REGISTRY.get_sample_value(GAUGE, {"state": s}) for s in STATES}


def _records(caplog):
    return [r for r in caplog.records if r.name == capabilities.logger.name]


def _mock_nextcloud(mocker, answers):
    """Serve ``answers`` one per request (the last one repeats)."""
    requests: list[httpx2.Request] = []

    def handler(request: httpx2.Request) -> httpx2.Response:
        requests.append(request)
        answer = answers[min(len(requests), len(answers)) - 1]
        if isinstance(answer, Exception):
            raise answer
        return answer

    mocker.patch.object(
        capabilities,
        "nextcloud_httpx_client",
        side_effect=lambda **_: httpx2.AsyncClient(
            transport=httpx2.MockTransport(handler)
        ),
    )
    return requests


async def _run_rounds(mocker, rounds: int) -> None:
    """Run the loop for ``rounds`` rounds, with ``anyio.sleep`` mocked."""
    done = anyio.Event()
    sleeps = 0
    real_sleep = anyio.sleep

    async def fake_sleep(_seconds):
        nonlocal sleeps
        sleeps += 1
        if sleeps >= rounds:
            done.set()
            await real_sleep(3600)
        await real_sleep(0)

    mocker.patch.object(capabilities.anyio, "sleep", side_effect=fake_sleep)
    async with anyio.create_task_group() as tg:
        scope = await tg.start(capabilities.bruteforce_allowlist_loop, "http://nc/", 60)
        with anyio.fail_after(5):
            await done.wait()
        scope.cancel()


@pytest.mark.parametrize(
    ("answer", "expected"),
    [
        (_ok({"allow-listed": True, "delay": 0}), "allowlisted"),
        (_ok({"allow-listed": False, "delay": 0}), "not_allowlisted"),
        (httpx2.ConnectError("down"), "unknown"),
        (httpx2.ReadTimeout("slow"), "unknown"),
        (httpx2.Response(503, json={}), "unknown"),
        (httpx2.Response(200, content=b"<html>not json"), "unknown"),
        (_ok(None), "unknown"),
        (_ok({"delay": 0}), "unknown"),
        (_ok({"allow-listed": "true"}), "unknown"),
        (_ok({"allow-listed": 1}), "unknown"),
        (_ok({"allow-listed": None}), "unknown"),
    ],
    ids=[
        "allowlisted",
        "not-allowlisted",
        "connection-error",
        "timeout",
        "non-2xx",
        "unreadable-json",
        "no-bruteforce-block",
        "no-allow-listed-key",
        "string-value",
        "int-value",
        "null-value",
    ],
)
async def test_each_answer_sets_one_state(mocker, caplog, answer, expected):
    requests = _mock_nextcloud(mocker, [answer])
    caplog.set_level(logging.INFO, logger=capabilities.logger.name)

    await _run_rounds(mocker, 1)

    assert _gauge() == {s: (1.0 if s == expected else 0.0) for s in STATES}
    assert requests and all("authorization" not in r.headers for r in requests)
    assert str(requests[0].url) == "http://nc/ocs/v2.php/cloud/capabilities?format=json"
    records = _records(caplog)
    assert len(records) == 1
    level = logging.INFO if expected == "allowlisted" else logging.WARNING
    assert records[0].levelno == level
    assert records[0].exc_info is None
    if expected == "not_allowlisted":
        assert "Nextcloud brute-force protection" in records[0].getMessage()


async def test_rounds_repeat_and_log_only_on_a_change(mocker, caplog):
    yes = _ok({"allow-listed": True})
    no = _ok({"allow-listed": False})
    requests = _mock_nextcloud(mocker, [yes, yes, yes, no, no])
    caplog.set_level(logging.INFO, logger=capabilities.logger.name)

    await _run_rounds(mocker, 5)

    assert len(requests) == 5
    assert all("authorization" not in r.headers for r in requests)
    assert _gauge() == {"allowlisted": 0.0, "not_allowlisted": 1.0, "unknown": 0.0}
    assert [r.levelno for r in _records(caplog)] == [logging.INFO, logging.WARNING]


async def test_a_failing_round_counts_as_unknown_and_the_loop_goes_on(mocker, caplog):
    requests = _mock_nextcloud(mocker, [_ok({"allow-listed": True})])
    real = capabilities._capabilities_block
    calls = 0

    def flaky(payload):
        nonlocal calls
        calls += 1
        if calls == 2:
            raise RuntimeError("boom")
        return real(payload)

    mocker.patch.object(capabilities, "_capabilities_block", side_effect=flaky)
    seen: list[dict] = []
    original_set = capabilities.set_bruteforce_allowlist_state

    def record(state):
        original_set(state)
        seen.append(_gauge())

    mocker.patch.object(
        capabilities, "set_bruteforce_allowlist_state", side_effect=record
    )
    caplog.set_level(logging.INFO, logger=capabilities.logger.name)

    await _run_rounds(mocker, 3)

    assert len(requests) == 3
    assert seen[1] == {"allowlisted": 0.0, "not_allowlisted": 0.0, "unknown": 1.0}
    assert seen[2]["allowlisted"] == 1.0
    assert [r.levelno for r in _records(caplog)] == [
        logging.INFO,
        logging.WARNING,
        logging.INFO,
    ]


async def test_cancelling_the_scope_ends_the_loop_during_its_sleep(mocker):
    requests = _mock_nextcloud(mocker, [_ok({"allow-listed": True})])
    with anyio.fail_after(5):
        async with anyio.create_task_group() as tg:
            scope = await tg.start(
                capabilities.bruteforce_allowlist_loop, "http://nc/", 900
            )
            # Let the first round finish; the loop then sleeps for 900 s.
            while not requests:
                await anyio.sleep(0)
            await anyio.sleep(0.05)
            scope.cancel()
    assert scope.cancel_called
    assert len(requests) == 1


def test_interval_defaults_to_900():
    assert _DEFAULTS["nextcloud_bruteforce_check_interval"] == 900
    assert Settings().nextcloud_bruteforce_check_interval == 900


def test_a_short_interval_is_raised_to_60_with_one_warning(caplog):
    caplog.set_level(logging.INFO, logger=capabilities.logger.name)
    assert capabilities.bruteforce_check_interval(900) == 900
    assert _records(caplog) == []

    assert capabilities.bruteforce_check_interval(5) == 60
    records = _records(caplog)
    assert len(records) == 1
    assert records[0].levelno == logging.WARNING
    assert "NEXTCLOUD_BRUTEFORCE_CHECK_INTERVAL" in records[0].getMessage()
    assert "60" in records[0].getMessage()


async def test_the_loop_sleeps_the_raised_interval(mocker):
    _mock_nextcloud(mocker, [_ok({"allow-listed": True})])
    slept: list[float] = []
    done = anyio.Event()
    real_sleep = anyio.sleep

    async def fake_sleep(seconds):
        slept.append(seconds)
        done.set()
        await real_sleep(3600)

    mocker.patch.object(capabilities.anyio, "sleep", side_effect=fake_sleep)
    async with anyio.create_task_group() as tg:
        scope = await tg.start(capabilities.bruteforce_allowlist_loop, "http://nc/", 1)
        with anyio.fail_after(5):
            await done.wait()
        scope.cancel()
    assert slept == [60]
