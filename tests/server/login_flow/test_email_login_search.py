"""End-to-end: a user who logs in with their email finds their own documents.

Reported on #1326 (Nextcloud's ``oidc`` app as the IdP, login-flow mode): the
user completed Login Flow v2 by typing their email, so the stored app
password's loginName is the email. Tools built the Nextcloud client with that
loginName as ``client.username``, which semantic search filters on, while the
indexer stores documents under the UID. Search returned nothing, without an
error. The loginName is now only the credential; the identity is the UID.
"""

import json
import uuid
from collections.abc import AsyncGenerator
from typing import Any

import anyio
import pytest
from mcp import ClientSession

from tests.integration._search_helpers import document_is_searchable
from tests.server.login_flow.conftest import (
    _get_login_flow_token_for_user,
    _provision_login_flow_mcp_client,
)

pytestmark = [pytest.mark.integration, pytest.mark.login_flow]

# Below pytest-timeout's 180s, which also covers the OAuth and Login Flow setup.
INDEX_TIMEOUT_SECONDS = 120
POLL_INTERVAL_SECONDS = 3


def _tool_json(result) -> dict:
    assert result.is_error is False, result.content
    return json.loads(result.content[0].text)


@pytest.fixture
async def email_login_user(anyio_backend, nc_client) -> AsyncGenerator[dict, Any]:
    """A fresh account, so no earlier test has provisioned it under its UID."""
    uid = f"emaillogin_{uuid.uuid4().hex[:8]}"
    user = {
        "uid": uid,
        "email": f"{uid}@example.com",
        "password": f"EmailLogin-{uuid.uuid4().hex}!",  # NOSONAR(S2068) - throwaway
    }
    await nc_client.users.create_user(
        uid, password=user["password"], email=user["email"]
    )
    try:
        yield user
    finally:
        await nc_client.users.delete_user(uid)


@pytest.fixture
async def email_login_session(
    anyio_backend,
    browser,
    login_flow_oauth_client_credentials,
    oauth_callback_server,
    email_login_user: dict,
) -> AsyncGenerator[ClientSession, Any]:
    """OAuth as the UID (Nextcloud is the IdP), Login Flow v2 typed as the email."""
    auth_states, _ = oauth_callback_server
    token = await _get_login_flow_token_for_user(
        browser,
        login_flow_oauth_client_credentials,
        auth_states,
        email_login_user["uid"],
        email_login_user["password"],
    )
    async for session in _provision_login_flow_mcp_client(
        token=token,
        browser=browser,
        username=email_login_user["email"],
        password=email_login_user["password"],
    ):
        yield session


async def test_email_login_finds_own_documents(email_login_session, email_login_user):
    status = _tool_json(await email_login_session.call_tool("nc_auth_check_status", {}))
    # The identity shape the test needs: credential (loginName) != UID.
    assert status.get("username") == email_login_user["email"], status

    term = f"quorvex{uuid.uuid4().hex[:12]}"
    note = _tool_json(
        await email_login_session.call_tool(
            "nc_notes_create_note",
            {"title": f"Invoice {term}", "content": f"About {term}.", "category": ""},
        )
    )

    with anyio.move_on_after(INDEX_TIMEOUT_SECONDS) as scope:
        while not await document_is_searchable(
            email_login_session, term, note_id=note["id"]
        ):
            await anyio.sleep(POLL_INTERVAL_SECONDS)
    if scope.cancelled_caught:
        pytest.fail(
            f"The user's own note was not found by semantic search within "
            f"{INDEX_TIMEOUT_SECONDS}s. Search is keyed on the wrong identity "
            "if the server logs it as user=<email>."
        )
