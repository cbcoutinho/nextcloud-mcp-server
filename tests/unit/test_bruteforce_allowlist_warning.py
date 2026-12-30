"""The startup check of Nextcloud's brute-force allowlist."""

import logging

import httpx2
import pytest

from nextcloud_mcp_server import capabilities

pytestmark = pytest.mark.unit


@pytest.mark.parametrize(
    ("response", "level", "text"),
    [
        ({"allow-listed": True, "delay": 0}, logging.INFO, "includes this server"),
        ({"allow-listed": False, "delay": 0}, logging.WARNING, "does not include"),
        (None, None, None),  # not reported: nothing to say
        (httpx2.ConnectError("down"), logging.WARNING, "Could not check"),
    ],
    ids=["allowlisted", "not-allowlisted", "not-reported", "unreachable"],
)
async def test_startup_reports_the_allowlist(mocker, caplog, response, level, text):
    def handler(request: httpx2.Request) -> httpx2.Response:
        assert "authorization" not in request.headers
        if isinstance(response, Exception):
            raise response
        caps = {} if response is None else {"bruteforce": response}
        return httpx2.Response(200, json={"ocs": {"data": {"capabilities": caps}}})

    mocker.patch.object(
        capabilities,
        "nextcloud_httpx_client",
        return_value=httpx2.AsyncClient(transport=httpx2.MockTransport(handler)),
    )
    caplog.set_level(logging.INFO, logger=capabilities.logger.name)

    await capabilities.warn_unless_allowlisted("http://nc/")

    records = [r for r in caplog.records if r.name == capabilities.logger.name]
    assert [r.levelno for r in records] == ([] if level is None else [level])
    if text:
        assert text in records[0].getMessage()
