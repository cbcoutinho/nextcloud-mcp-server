"""End-to-end: indexed text is not served on the index's word (GHSA-46vf-qgrw-9845).

Against the live ``mcp-login-flow`` server and the real Nextcloud:

- bob reads alice's Deck card, alice unshares the board, and bob's next
  chunk-context request is refused although no scan has released them yet;
- a user with no app password gets a 428 from search, also right after revoking
  it while their bearer token is still valid.
"""

import os
import uuid

import anyio
import httpx2
import pytest
from httpx2 import BasicAuth
from nextcloud_client import NextcloudClient

from tests.integration._search_helpers import document_is_searchable

from .conftest import _auth_code_access_token

pytestmark = [pytest.mark.integration, pytest.mark.login_flow]

MCP = "http://localhost:8004"
INDEX_TIMEOUT_SECONDS = 240


@pytest.fixture
def mgmt_token(browser, login_flow_static_client_credentials, oauth_callback_server):
    """Get a user's bearer token for the management API."""
    client_id, client_secret, callback, token_url, auth_url = (
        login_flow_static_client_credentials
    )

    async def _token(username: str, password: str) -> str:
        return await _auth_code_access_token(
            browser,
            oauth_callback_server[0],
            client_id=client_id,
            client_secret=client_secret,
            callback_url=callback,
            token_endpoint=token_url,
            authorization_endpoint=auth_url,
            username=username,
            password=password,
        )

    return _token


async def _card_text(token: str, card_id: int) -> httpx2.Response:
    async with httpx2.AsyncClient(timeout=30.0) as http:
        return await http.get(
            f"{MCP}/api/v1/chunk-context",
            params={
                "doc_type": "deck_card",
                "doc_id": card_id,
                "start": 0,
                "end": 10,
                "chunk_index": 0,
            },
            headers={"Authorization": f"Bearer {token}"},
        )


async def test_unsharing_a_board_stops_its_cached_text(
    alice_login_flow_mcp_client,
    bob_login_flow_mcp_client,
    test_users_setup,
    mgmt_token,
):
    term = f"zorblat{uuid.uuid4().hex[:12]}"
    alice_password = test_users_setup["alice"]["password"]
    alice_token = await mgmt_token("alice", alice_password)
    bob_token = await mgmt_token("bob", test_users_setup["bob"]["password"])

    async with NextcloudClient(
        base_url=os.environ["NEXTCLOUD_HOST"],
        username="alice",
        auth=BasicAuth("alice", alice_password),
    ) as alice:
        board = await alice.deck.create_board(f"Revoked {term}", "0082c9")
        try:
            stack = await alice.deck.create_stack(board.id, "Backlog", 1)
            card = await alice.deck.create_card(
                board.id, stack.id, f"Card {term}", description=f"Secret {term}"
            )
            acl = await alice.deck.add_acl_rule(board.id, 0, "bob", False, False, False)
            # Through search, not chunk-context: only this proves the index names
            # bob as a reader. Chunk-context fetches an unindexed card live.
            with anyio.fail_after(INDEX_TIMEOUT_SECONDS):
                while not await document_is_searchable(bob_login_flow_mcp_client, term):
                    await anyio.sleep(3)
            before = await _card_text(bob_token, card.id)
            assert term in before.text

            await alice.deck.delete_acl_rule(board.id, acl.id)

            after = await _card_text(bob_token, card.id)
            assert after.status_code == 404, after.text
            assert term not in after.text
            # The text is still indexed: its owner gets it.
            assert term in (await _card_text(alice_token, card.id)).text
        finally:
            await alice.deck.delete_board(board.id)


async def test_search_needs_a_stored_app_password(nc_client, mgmt_token):
    """One token throughout: refused, allowed once provisioned, refused on revoke."""
    suffix = uuid.uuid4().hex[:8]
    username, password = f"unprovisioned_{suffix}", f"Unprov-{suffix}-Pass1!"
    await nc_client.users.create_user(userid=username, password=password)
    try:
        token = await mgmt_token(username, password)
        async with httpx2.AsyncClient(timeout=30.0) as http:

            async def assert_searches_answer(status: int) -> None:
                for path in ("/api/v1/search", "/api/v1/vector-viz/search"):
                    response = await http.post(
                        f"{MCP}{path}",
                        json={"query": "anything"},
                        headers={"Authorization": f"Bearer {token}"},
                    )
                    assert response.status_code == status, (path, response.text)
                    if status == 428:
                        assert response.json()["error"] == "Provisioning required"

            await assert_searches_answer(428)

            minted = await http.get(
                f"{os.environ['NEXTCLOUD_HOST']}/ocs/v2.php/core/getapppassword",
                params={"format": "json"},
                headers={"OCS-APIRequest": "true"},
                auth=(username, password),
            )
            app_password = minted.json()["ocs"]["data"]["apppassword"]
            stored = {
                "url": f"{MCP}/api/v1/users/{username}/app-password",
                "auth": (username, app_password),
            }
            (await http.post(**stored)).raise_for_status()
            await assert_searches_answer(200)

            (await http.delete(**stored)).raise_for_status()
            await assert_searches_answer(428)
    finally:
        await nc_client.users.delete_user(username)
