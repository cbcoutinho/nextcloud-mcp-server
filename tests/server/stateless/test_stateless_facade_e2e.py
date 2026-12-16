"""End-to-end tests for the stateless OAuth facade (ADR-045, GH #2112).

Runs against the ``mcp-stateless`` compose service (port 8006,
``MCP_DEPLOYMENT_MODE=login_flow_stateless``, read-only root filesystem):

    docker compose --profile stateless up --build -d
    uv run pytest -m stateless -v

The flow is the one a real MCP client drives: discovery → ``/oauth/authorize``
→ the connect page → Login Flow v2 in Nextcloud (Playwright) → the code back
on a loopback redirect → ``/oauth/token`` → MCP tool calls with the sealed
access token. Deleting the app password in Nextcloud must then end access
within the verifier cache window (60 s), without any server-side state.
"""

import base64
import hashlib
import json
import logging
import os
import secrets
import subprocess
import time
from collections.abc import AsyncIterator
from urllib.parse import parse_qs, urlencode, urlsplit

import anyio
import httpx2
import pytest
from mcp import ClientSession

from tests.conftest import create_mcp_client_session
from tests.server.login_flow.conftest import _complete_login_flow_v2

logger = logging.getLogger(__name__)
pytestmark = [pytest.mark.integration, pytest.mark.stateless]

BASE_URL = os.getenv("STATELESS_MCP_BASE_URL", "http://localhost:8006")
MCP_URL = f"{BASE_URL}/mcp"
CLIENT_ID = "stateless-it"  # ALLOWED_MCP_CLIENTS of mcp-stateless
# Never served: the browser's navigation to it is intercepted.
REDIRECT_URI = "http://127.0.0.1:33418/callback"
# The facade names the app password after this (Settings → Security).
APP_PASSWORD_NAME = "Nextcloud MCP Server"
# Verifier cache TTL plus Nextcloud's own 10 s token cache and slack.
REVOCATION_DEADLINE = 60 + 10 + 15

# Overridable to run the lane against another stack (e.g. podman exec ...).
_OCC = os.getenv(
    "STATELESS_OCC", "docker compose exec -T app php /var/www/html/occ"
).split()


def _pkce() -> tuple[str, str]:
    verifier = secrets.token_urlsafe(48)
    digest = hashlib.sha256(verifier.encode()).digest()
    return verifier, base64.urlsafe_b64encode(digest).decode().rstrip("=")


async def _authorize_in_browser(browser, challenge: str, state: str) -> str:
    """Drive /oauth/authorize through Login Flow v2; return the callback URL."""
    params = {
        "response_type": "code",
        "client_id": CLIENT_ID,
        "redirect_uri": REDIRECT_URI,
        "state": state,
        "code_challenge": challenge,
        "code_challenge_method": "S256",
        "resource": MCP_URL,
    }
    context = await browser.new_context()
    callback: dict[str, str] = {}

    async def capture(route):
        callback["url"] = route.request.url
        await route.fulfill(status=200, body="done")

    await context.route("http://127.0.0.1:33418/**", capture)
    try:
        page = await context.new_page()
        await page.goto(
            f"{BASE_URL}/oauth/authorize?{urlencode(params)}",
            wait_until="networkidle",
        )
        connect = page.locator("#connect")
        login_url = await connect.get_attribute("href")
        assert login_url, "connect page carries no Nextcloud login URL"
        # The page keeps polling /oauth/lf2/poll while the user grants access
        # in another window; that window is the shared Login Flow v2 helper.
        await _complete_login_flow_v2(browser, login_url)
        with anyio.fail_after(60):
            while "url" not in callback:
                await anyio.sleep(0.5)
    finally:
        await context.close()
    return callback["url"]


async def _token(http: httpx2.AsyncClient, data: dict[str, str]) -> httpx2.Response:
    return await http.post(
        f"{BASE_URL}/oauth/token", data={"client_id": CLIENT_ID, **data}
    )


def _delete_newest_app_password(uid: str) -> None:
    """Delete ``uid``'s newest facade app password, as the user would in
    Settings → Security. Newest, so connections of other tests survive."""
    listed = subprocess.run(
        [*_OCC, "user:auth-tokens:list", uid, "--output=json"],
        check=True,
        capture_output=True,
        text=True,
    )
    ids = [
        token["id"]
        for token in json.loads(listed.stdout)
        if token.get("name") == APP_PASSWORD_NAME
    ]
    assert ids, f"no {APP_PASSWORD_NAME!r} app password for {uid}"
    subprocess.run(
        [*_OCC, "user:auth-tokens:delete", uid, str(max(ids))],
        check=True,
        capture_output=True,
    )


async def _connect(browser) -> dict[str, str]:
    """A fresh token pair from the full authorization-code flow."""
    verifier, challenge = _pkce()
    state = secrets.token_urlsafe(16)

    callback_url = await _authorize_in_browser(browser, challenge, state)

    query = parse_qs(urlsplit(callback_url).query)
    assert query["state"] == [state]
    assert query["iss"] == [BASE_URL]
    async with httpx2.AsyncClient(timeout=30) as http:
        response = await _token(
            http,
            {
                "grant_type": "authorization_code",
                "code": query["code"][0],
                "redirect_uri": REDIRECT_URI,
                "code_verifier": verifier,
                "resource": MCP_URL,
            },
        )
        assert response.status_code == 200, response.text
        tokens = response.json()
        # Single use: a replayed code is refused.
        replay = await _token(
            http,
            {
                "grant_type": "authorization_code",
                "code": query["code"][0],
                "redirect_uri": REDIRECT_URI,
                "code_verifier": verifier,
            },
        )
        assert replay.status_code == 400
        assert replay.json()["error"] == "invalid_grant"
    return tokens


@pytest.fixture(scope="module")
async def stateless_tokens(anyio_backend, browser) -> dict[str, str]:
    return await _connect(browser)


@pytest.fixture
async def stateless_session(stateless_tokens) -> AsyncIterator[ClientSession]:
    async with create_mcp_client_session(
        MCP_URL, token=stateless_tokens["access_token"], client_name="stateless"
    ) as session:
        yield session


async def test_discovery_points_at_the_facade(anyio_backend):
    async with httpx2.AsyncClient(timeout=30) as http:
        unauthenticated = await http.post(MCP_URL, json={})
        prm = await http.get(f"{BASE_URL}/.well-known/oauth-protected-resource/mcp")
        metadata = await http.get(f"{BASE_URL}/.well-known/oauth-authorization-server")

    assert unauthenticated.status_code == 401
    assert prm.json()["authorization_servers"] == [BASE_URL]
    body = metadata.json()
    assert body["issuer"] == BASE_URL
    assert body["code_challenge_methods_supported"] == ["S256"]
    assert "registration_endpoint" not in body


async def test_tools_work_with_the_sealed_token(stateless_session):
    tools = {tool.name for tool in (await stateless_session.list_tools()).tools}
    assert "nc_notes_create_note" in tools
    assert "nc_auth_provision_access" not in tools

    title = f"stateless-e2e-{secrets.token_hex(4)}"
    created = await stateless_session.call_tool(
        "nc_notes_create_note", {"title": title, "content": "hi", "category": ""}
    )
    assert not created.is_error, created.content
    note_id = json.loads(created.content[0].text)["id"]
    try:
        calendars = await stateless_session.call_tool("nc_calendar_list_calendars", {})
        assert not calendars.is_error, calendars.content
        assert json.loads(calendars.content[0].text)["calendars"]
    finally:
        await stateless_session.call_tool("nc_notes_delete_note", {"note_id": note_id})


async def test_refresh_issues_a_working_access_token(stateless_tokens):
    async with httpx2.AsyncClient(timeout=30) as http:
        response = await _token(
            http,
            {
                "grant_type": "refresh_token",
                "refresh_token": stateless_tokens["refresh_token"],
            },
        )
    assert response.status_code == 200, response.text

    async with create_mcp_client_session(
        MCP_URL, token=response.json()["access_token"], client_name="stateless"
    ) as session:
        result = await session.call_tool("nc_calendar_list_calendars", {})
        assert not result.is_error, result.content


async def test_deleting_the_app_password_ends_access(anyio_backend, browser):
    """Revocation in Nextcloud ends access within the cache window (ADR-045).

    Uses its own connection, so the other tests keep a working one whatever
    order they run in.
    """
    username = os.getenv("NEXTCLOUD_USERNAME", "admin")
    stateless_tokens = await _connect(browser)
    access_token = stateless_tokens["access_token"]
    headers = {
        "Authorization": f"Bearer {access_token}",
        "Accept": "application/json, text/event-stream",
    }
    ping = {"jsonrpc": "2.0", "id": 1, "method": "ping"}

    _delete_newest_app_password(username)

    started = time.monotonic()
    status = None
    async with httpx2.AsyncClient(timeout=30) as http:
        while time.monotonic() - started < REVOCATION_DEADLINE:
            status = (await http.post(MCP_URL, json=ping, headers=headers)).status_code
            if status == 401:
                break
            await anyio.sleep(5)
        refresh = await _token(
            http,
            {
                "grant_type": "refresh_token",
                "refresh_token": stateless_tokens["refresh_token"],
            },
        )
    assert status == 401, f"still {status} after {REVOCATION_DEADLINE}s"
    assert refresh.status_code == 400
    assert refresh.json()["error"] == "invalid_grant"
