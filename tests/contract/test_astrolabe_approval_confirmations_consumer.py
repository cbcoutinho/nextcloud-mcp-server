"""Consumer contract: nextcloud-mcp-server -> astrolabe confirmation consume API.

Before a ``person=True`` tool runs (ADR-047), the MCP server consumes the
confirmation Astrolabe's host page recorded when the person accepted its dialog:
:meth:`AstrolabeClient.consume_approval_confirmation` calls the admin-only
``POST /apps/astrolabe/api/v1/approvals/confirmations/consume`` (contract C3)
with its client-credentials token.

This pact pins the request and the two answers the consumer branches on:

- a recorded confirmation -> ``200 {"confirmed": true, "confirmed_at": <int>}``
- none (unknown, used, expired, another user or tool) -> ``404 {"confirmed": false}``

The OAuth token fetch is stubbed so only the consume call hits the mock server.
The values are invented. See ADR-029 and ADR-047.
"""

import pytest
from pact import match

from nextcloud_mcp_server.auth.astrolabe_client import AstrolabeClient

pytestmark = pytest.mark.contract

_BEARER = match.regex("Bearer test-token", regex=r"Bearer .+")
_PATH = "/apps/astrolabe/api/v1/approvals/confirmations/consume"
# The C1 key: the lowercase hex SHA-256 of an (invented) approval token.
_HASH = "3f1c" * 16
_BODY = {"user_id": "alice", "tool": "example_apply_greeting", "token_hash": _HASH}


def _client(srv, mocker) -> AstrolabeClient:
    client = AstrolabeClient(
        nextcloud_host=str(srv.url), client_id="mcp", client_secret="secret"
    )
    mocker.patch.object(client, "get_access_token", return_value="test-token")
    return client


async def test_a_recorded_confirmation_is_consumed(consumer_pact, mocker):
    (
        consumer_pact.upon_receiving("a consume of a recorded person confirmation")
        .given("a confirmation exists for user, tool and hash")
        .with_request("POST", _PATH)
        .with_header("Authorization", _BEARER)
        # Every Nextcloud-bound client sends it; Nextcloud fails the CSRF
        # check on this (non-OCS, admin) route without it.
        .with_header("OCS-APIRequest", "true")
        .with_body(_BODY, content_type="application/json")
        .will_respond_with(200)
        .with_body(
            {"confirmed": True, "confirmed_at": match.integer(1717000000)},
            content_type="application/json",
        )
    )

    with consumer_pact.serve() as srv:
        confirmed_at = await _client(srv, mocker).consume_approval_confirmation(
            "alice", "example_apply_greeting", _HASH
        )

    assert confirmed_at == 1717000000


async def test_no_confirmation_is_none(consumer_pact, mocker):
    (
        consumer_pact.upon_receiving("a consume with no person confirmation recorded")
        .given("no confirmation")
        .with_request("POST", _PATH)
        .with_header("Authorization", _BEARER)
        .with_header("OCS-APIRequest", "true")
        .with_body(_BODY, content_type="application/json")
        .will_respond_with(404)
        .with_body({"confirmed": False}, content_type="application/json")
    )

    with consumer_pact.serve() as srv:
        confirmed_at = await _client(srv, mocker).consume_approval_confirmation(
            "alice", "example_apply_greeting", _HASH
        )

    assert confirmed_at is None
