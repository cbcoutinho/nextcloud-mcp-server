"""End-to-end tests for the stateless OAuth facade (ADR-045, GH #2112).

Runs against two compose services, both ``MCP_DEPLOYMENT_MODE=
login_flow_stateless`` with a read-only root filesystem and no volume:

- ``mcp-stateless`` (port 8006): upstream ``login_flow_v2``
- ``mcp-stateless-oauth2`` (port 8007): upstream ``nc_oauth2``; its Nextcloud
  OAuth2 client comes from
  ``app-hooks/before-starting/28-create-stateless-oauth2-client.sh``

    docker compose --profile stateless up --build -d
    uv run pytest -m stateless -v

The flow is the one a real MCP client drives: discovery → ``/oauth/authorize``
→ the upstream's browser leg in Nextcloud (Playwright) → the code back on a
loopback redirect → ``/oauth/token`` → MCP tool calls with the sealed access
token → refresh → ``/oauth/revoke``. Revoking the credential in Nextcloud must
end access within the verifier cache window, without any server-side state.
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
from dataclasses import dataclass
from urllib.parse import parse_qs, urlencode, urlsplit

import anyio
import httpx2
import pytest
from mcp import ClientSession
from playwright.async_api import TimeoutError as PlaywrightTimeoutError

from tests.conftest import create_mcp_client_session
from tests.server.login_flow.conftest import _complete_login_flow_v2

logger = logging.getLogger(__name__)
pytestmark = [pytest.mark.integration, pytest.mark.stateless]

CLIENT_ID = "stateless-it"  # ALLOWED_MCP_CLIENTS of both services
# Never served: the browser's navigation to it is intercepted.
REDIRECT_URI = "http://127.0.0.1:33418/callback"
# The Login Flow v2 app password is named after this (Settings → Security).
APP_PASSWORD_NAME = "Nextcloud MCP Server"
# Verifier cache TTL plus Nextcloud's own 10 s token cache and slack.
REVOCATION_DEADLINE = 60 + 10 + 15

# Overridable to run the lane against another stack (e.g. podman exec ...).
_OCC = os.getenv(
    "STATELESS_OCC", "docker compose exec -T app php /var/www/html/occ"
).split()


@dataclass(frozen=True)
class Facade:
    upstream: str
    base_url: str

    @property
    def mcp_url(self) -> str:
        return f"{self.base_url}/mcp"


LOGIN_FLOW_V2 = Facade(
    "login_flow_v2", os.getenv("STATELESS_MCP_BASE_URL", "http://localhost:8006")
)
NC_OAUTH2 = Facade(
    "nc_oauth2", os.getenv("STATELESS_OAUTH2_MCP_BASE_URL", "http://localhost:8007")
)


def _pkce() -> tuple[str, str]:
    verifier = secrets.token_urlsafe(48)
    digest = hashlib.sha256(verifier.encode()).digest()
    return verifier, base64.urlsafe_b64encode(digest).decode().rstrip("=")


async def _grant_nc_oauth2(page) -> None:
    """Nextcloud's OAuth2 authorize page: log in, then grant access."""
    username = os.getenv("NEXTCLOUD_USERNAME", "admin")
    password = os.getenv("NEXTCLOUD_PASSWORD", "admin")
    await page.get_by_role("button", name="Log in", exact=True).click()
    await page.wait_for_load_state("networkidle")
    user_field = page.locator('input[name="user"]')
    if await user_field.count():
        await user_field.fill(username)
        await page.locator('input[name="password"]').fill(password)
        await page.get_by_role("button", name="Log in", exact=True).click()
        await page.wait_for_load_state("networkidle")
    await page.get_by_role("button", name="Grant access").click()
    confirm = page.get_by_role("dialog").get_by_role("textbox", name="Password")
    try:
        await confirm.wait_for(timeout=5000)
    except PlaywrightTimeoutError:
        logger.info("No password confirmation dialog")
        return
    await confirm.fill(password)
    await page.get_by_role("dialog").get_by_role("button", name="Confirm").click()


async def _authorize_in_browser(
    browser, facade: Facade, challenge: str, state: str
) -> str:
    """Drive /oauth/authorize through the upstream; return the callback URL."""
    params = {
        "response_type": "code",
        "client_id": CLIENT_ID,
        "redirect_uri": REDIRECT_URI,
        "state": state,
        "code_challenge": challenge,
        "code_challenge_method": "S256",
        "resource": facade.mcp_url,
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
            f"{facade.base_url}/oauth/authorize?{urlencode(params)}",
            wait_until="networkidle",
        )
        if facade.upstream == "login_flow_v2":
            login_url = await page.locator("#connect").get_attribute("href")
            assert login_url, "connect page carries no Nextcloud login URL"
            # The page keeps polling /oauth/lf2/poll while the user grants
            # access in another window; that window is the shared helper.
            await _complete_login_flow_v2(browser, login_url)
        else:
            # A real redirect: Nextcloud's own authorize page, then back
            # through /oauth/callback and its return page to the client.
            await _grant_nc_oauth2(page)
        with anyio.fail_after(60):
            while "url" not in callback:
                await anyio.sleep(0.5)
    finally:
        await context.close()
    return callback["url"]


async def _token(
    http: httpx2.AsyncClient, facade: Facade, data: dict[str, str]
) -> httpx2.Response:
    return await http.post(
        f"{facade.base_url}/oauth/token", data={"client_id": CLIENT_ID, **data}
    )


async def _revoke(facade: Facade, token: str) -> None:
    async with httpx2.AsyncClient(timeout=30) as http:
        response = await http.post(
            f"{facade.base_url}/oauth/revoke",
            data={"token": token, "client_id": CLIENT_ID},
        )
    response.raise_for_status()


async def _connect(browser, facade: Facade) -> dict[str, str]:
    """A fresh token pair from the full authorization-code flow."""
    verifier, challenge = _pkce()
    state = secrets.token_urlsafe(16)

    callback_url = await _authorize_in_browser(browser, facade, challenge, state)

    query = parse_qs(urlsplit(callback_url).query)
    assert query["state"] == [state]
    assert query["iss"] == [facade.base_url]
    redeem = {
        "grant_type": "authorization_code",
        "code": query["code"][0],
        "redirect_uri": REDIRECT_URI,
        "code_verifier": verifier,
    }
    async with httpx2.AsyncClient(timeout=30) as http:
        response = await _token(http, facade, {**redeem, "resource": facade.mcp_url})
        assert response.status_code == 200, response.text
        # Single use: a replayed code is refused.
        replay = await _token(http, facade, redeem)
    assert replay.status_code == 400
    assert replay.json()["error"] == "invalid_grant"
    return response.json()


async def _ping_until_401(facade: Facade, access_token: str) -> int | None:
    headers = {
        "Authorization": f"Bearer {access_token}",
        "Accept": "application/json, text/event-stream",
    }
    ping = {"jsonrpc": "2.0", "id": 1, "method": "ping"}
    started = time.monotonic()
    status = None
    async with httpx2.AsyncClient(timeout=30) as http:
        while time.monotonic() - started < REVOCATION_DEADLINE:
            status = (
                await http.post(facade.mcp_url, json=ping, headers=headers)
            ).status_code
            if status == 401:
                break
            await anyio.sleep(5)
    return status


@pytest.fixture(
    scope="module", params=[LOGIN_FLOW_V2, NC_OAUTH2], ids=lambda f: f.upstream
)
def facade(request) -> Facade:
    return request.param


@pytest.fixture(scope="module")
async def stateless_tokens(anyio_backend, browser, facade) -> AsyncIterator[dict]:
    tokens = await _connect(browser, facade)
    yield tokens
    # Clean up the Nextcloud credential; also exercises /oauth/revoke with a
    # refresh token (the access token may have been rotated away by now).
    # Revoke answers 200 whatever happened (RFC 7009 §2.2), so check the
    # effect: the refresh token no longer works.
    await _revoke(facade, tokens["refresh_token"])
    async with httpx2.AsyncClient(timeout=30) as http:
        after = await _token(
            http,
            facade,
            {"grant_type": "refresh_token", "refresh_token": tokens["refresh_token"]},
        )
    assert after.status_code == 400, after.text
    assert after.json()["error"] == "invalid_grant"


@pytest.fixture
async def stateless_session(facade, stateless_tokens) -> AsyncIterator[ClientSession]:
    async with create_mcp_client_session(
        facade.mcp_url, token=stateless_tokens["access_token"], client_name="stateless"
    ) as session:
        yield session


async def test_discovery_points_at_the_facade(anyio_backend, facade):
    async with httpx2.AsyncClient(timeout=30) as http:
        unauthenticated = await http.post(facade.mcp_url, json={})
        prm = await http.get(
            f"{facade.base_url}/.well-known/oauth-protected-resource/mcp"
        )
        metadata = await http.get(
            f"{facade.base_url}/.well-known/oauth-authorization-server"
        )

    assert unauthenticated.status_code == 401
    assert prm.json()["authorization_servers"] == [facade.base_url]
    body = metadata.json()
    assert body["issuer"] == facade.base_url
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
        # CalDAV: Basic for an app password, Bearer for an OAuth2 token.
        calendars = await stateless_session.call_tool("nc_calendar_list_calendars", {})
        assert not calendars.is_error, calendars.content
        assert json.loads(calendars.content[0].text)["calendars"]
    finally:
        await stateless_session.call_tool("nc_notes_delete_note", {"note_id": note_id})


async def test_refresh_issues_a_working_access_token(facade, stateless_tokens):
    old_refresh_token = stateless_tokens["refresh_token"]
    async with httpx2.AsyncClient(timeout=30) as http:
        response = await _token(
            http,
            facade,
            {"grant_type": "refresh_token", "refresh_token": old_refresh_token},
        )
        assert response.status_code == 200, response.text
        if facade.upstream == "nc_oauth2":
            # Nextcloud rotates its refresh token: the old one is dead.
            again = await _token(
                http,
                facade,
                {"grant_type": "refresh_token", "refresh_token": old_refresh_token},
            )
            assert again.status_code == 400
            assert again.json()["error"] == "invalid_grant"
    # Later tests and the teardown use the current pair.
    stateless_tokens.update(response.json())

    async with create_mcp_client_session(
        facade.mcp_url, token=response.json()["access_token"], client_name="stateless"
    ) as session:
        result = await session.call_tool("nc_calendar_list_calendars", {})
        assert not result.is_error, result.content


async def test_revoke_ends_access(anyio_backend, browser, facade):
    """/oauth/revoke kills the credential in Nextcloud (ADR-045).

    Uses its own connection, so the other tests keep a working one whatever
    order they run in.
    """
    tokens = await _connect(browser, facade)

    await _revoke(facade, tokens["access_token"])  # always 200; check the effect

    status = await _ping_until_401(facade, tokens["access_token"])
    async with httpx2.AsyncClient(timeout=30) as http:
        refresh = await _token(
            http,
            facade,
            {"grant_type": "refresh_token", "refresh_token": tokens["refresh_token"]},
        )
    assert status == 401, f"still {status} after {REVOCATION_DEADLINE}s"
    assert refresh.status_code == 400
    assert refresh.json()["error"] == "invalid_grant"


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


async def test_deleting_the_app_password_in_nextcloud_ends_access(
    anyio_backend, browser
):
    """Revocation in Nextcloud, not through the facade, ends access within the
    cache window (ADR-045)."""
    username = os.getenv("NEXTCLOUD_USERNAME", "admin")
    tokens = await _connect(browser, LOGIN_FLOW_V2)

    _delete_newest_app_password(username)

    status = await _ping_until_401(LOGIN_FLOW_V2, tokens["access_token"])
    async with httpx2.AsyncClient(timeout=30) as http:
        refresh = await _token(
            http,
            LOGIN_FLOW_V2,
            {"grant_type": "refresh_token", "refresh_token": tokens["refresh_token"]},
        )
    assert status == 401, f"still {status} after {REVOCATION_DEADLINE}s"
    assert refresh.status_code == 400
    assert refresh.json()["error"] == "invalid_grant"
