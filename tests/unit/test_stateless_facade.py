"""The stateless OAuth facade (ADR-045): routes, upstreams and verifier.

Nextcloud is a ``MockTransport`` fake that behaves the way phase 0 measured
against Nextcloud 33: Login Flow v2 polls 404 until granted, then once 200;
the oauth2 app rotates refresh tokens; OCS ``cloud/user`` answers 401 for a
revoked credential.
"""

import base64
import hashlib
import html
import json
import re
import secrets
import time
from types import SimpleNamespace
from typing import Any, cast
from urllib.parse import parse_qs, urlsplit

import httpx2
import pytest
from cryptography.fernet import Fernet
from starlette.applications import Starlette
from starlette.testclient import TestClient

from nextcloud_mcp_server.api import passwords
from nextcloud_mcp_server.auth import client_registry as registry_mod
from nextcloud_mcp_server.auth import login_flow, sealed_tokens, stateless_upstreams
from nextcloud_mcp_server.auth.sealed_tokens import (
    TYP_ACCESS,
    TYP_LOGIN_FLOW,
    TYP_REFRESH,
    TYP_STATE,
)
from nextcloud_mcp_server.auth.stateless_routes import (
    StatelessFacade,
    install_facade,
    stateless_routes,
)
from nextcloud_mcp_server.auth.stateless_upstreams import LOGIN_FLOW_POLL_TTL
from nextcloud_mcp_server.config import Settings, _reload_config

pytestmark = pytest.mark.unit

NC = "http://nc.test"
MCP = "https://mcp.example.test"
CLIENT_ID = "test-client"
REDIRECT = "http://127.0.0.1:33418/callback"
KEY = Fernet.generate_key().decode()


class FakeNextcloud:
    """Just enough Nextcloud for both upstreams."""

    def __init__(self):
        self.login_name = "alice@example.org"
        self.uid = "alice"
        self.granted = False
        self.app_passwords: set[str] = set()
        self.access_tokens: set[str] = set()
        self.refresh_tokens: set[str] = set()
        self.codes: set[str] = set()
        self.server = NC
        self.ocs_status: int | None = None
        self.poll_status: int | None = None
        self.token_status: int | None = None
        self.revoke_status: int | None = None
        self.revoke_unreachable = False
        self.calls: list[str] = []

    def grant(self):
        self.granted = True

    def _issue_oauth(self) -> dict:
        access, refresh = secrets.token_hex(36), secrets.token_hex(64)
        self.access_tokens.add(access)
        self.refresh_tokens.add(refresh)
        return {
            "access_token": access,
            "token_type": "Bearer",
            "expires_in": 3600,
            "refresh_token": refresh,
            "user_id": self.uid,
        }

    def handler(self, request: httpx2.Request) -> httpx2.Response:
        path = request.url.path
        self.calls.append(f"{request.method} {path}")
        auth = request.headers.get("authorization", "")
        if path == "/index.php/login/v2" and request.method == "POST":
            return httpx2.Response(
                200,
                json={
                    "poll": {"token": "poll-tok", "endpoint": f"{NC}/login/v2/poll"},
                    "login": f"{NC}/login/v2/flow/abc",
                },
            )
        if path == "/login/v2/poll":
            if self.poll_status is not None:
                return httpx2.Response(self.poll_status)
            if not self.granted:
                return httpx2.Response(404, json=[])
            self.granted = False  # Nextcloud hands the result out once
            password = secrets.token_urlsafe(48)
            self.app_passwords.add(password)
            return httpx2.Response(
                200,
                json={
                    "server": self.server,
                    "loginName": self.login_name,
                    "appPassword": password,
                },
            )
        if path == "/ocs/v2.php/cloud/user":
            if self.ocs_status is not None:
                return httpx2.Response(self.ocs_status)
            if self._authenticated(auth):
                return httpx2.Response(
                    200,
                    json={"ocs": {"meta": {"status": "ok"}, "data": {"id": self.uid}}},
                )
            return httpx2.Response(401)
        if path == "/ocs/v2.php/core/apppassword" and request.method == "DELETE":
            if self.revoke_unreachable:
                raise httpx2.ConnectError("connection refused", request=request)
            if self.revoke_status is not None:
                return httpx2.Response(self.revoke_status)
            if not self._authenticated(auth):
                return httpx2.Response(401)
            if auth.startswith("Bearer "):
                self.access_tokens.discard(auth[7:])
                self.refresh_tokens.clear()
            else:
                _, password = base64.b64decode(auth[6:]).decode().split(":", 1)
                self.app_passwords.discard(password)
            return httpx2.Response(200, json={"ocs": {"data": []}})
        if path == "/index.php/apps/oauth2/api/v1/token":
            if self.token_status is not None:
                return httpx2.Response(self.token_status)
            form = parse_qs(request.content.decode())
            grant_type = form["grant_type"][0]
            if grant_type == "authorization_code":
                code = form["code"][0]
                if code not in self.codes:
                    return httpx2.Response(400, json={"error": "invalid_request"})
                self.codes.discard(code)
                return httpx2.Response(200, json=self._issue_oauth())
            refresh = form["refresh_token"][0]
            if refresh not in self.refresh_tokens:
                return httpx2.Response(400, json={"error": "invalid_request"})
            # Rotation: the old refresh token and every access token die.
            self.refresh_tokens.discard(refresh)
            self.access_tokens.clear()
            return httpx2.Response(200, json=self._issue_oauth())
        return httpx2.Response(404)

    def _authenticated(self, auth: str) -> bool:
        if auth.startswith("Bearer "):
            return auth[7:] in self.access_tokens
        if auth.startswith("Basic "):
            user, _, password = base64.b64decode(auth[6:]).decode().partition(":")
            return (
                user in (self.login_name, self.uid) and password in self.app_passwords
            )
        return False


@pytest.fixture
def nextcloud(monkeypatch) -> FakeNextcloud:
    fake = FakeNextcloud()

    def client(**kwargs):
        kwargs.pop("verify", None)
        kwargs.pop("timeout", None)
        return httpx2.AsyncClient(transport=httpx2.MockTransport(fake.handler))

    for module in (passwords, login_flow, stateless_upstreams):
        monkeypatch.setattr(module, "nextcloud_httpx_client", client)
    return fake


def _settings(**overrides) -> Settings:
    values: dict[str, Any] = {
        "nextcloud_host": NC,
        "nextcloud_mcp_server_url": MCP,
        "token_encryption_key": KEY,
        "deployment_mode": "login_flow_stateless",
        **overrides,
    }
    return Settings(**values)


def _make_app(monkeypatch, **overrides) -> tuple[TestClient, StatelessFacade]:
    monkeypatch.setenv("ALLOWED_MCP_CLIENTS", CLIENT_ID)
    monkeypatch.setenv("NEXTCLOUD_MCP_SERVER_URL", MCP)
    _reload_config()
    registry_mod._registry = None
    facade = StatelessFacade(_settings(**overrides), supported_scopes=["notes.read"])
    install_facade(facade)
    app = Starlette(routes=stateless_routes())
    app.state.oauth_context = {"config": {"mcp_server_url": MCP}}
    return TestClient(app, follow_redirects=False), facade


@pytest.fixture
def lf2(monkeypatch, nextcloud):
    client, facade = _make_app(monkeypatch, stateless_upstream="login_flow_v2")
    yield SimpleNamespace(client=client, facade=facade, nc=nextcloud)
    install_facade(None)
    registry_mod._registry = None


@pytest.fixture
def ncoauth(monkeypatch, nextcloud):
    client, facade = _make_app(
        monkeypatch,
        stateless_upstream="nc_oauth2",
        nc_oauth2_client_id="nc-client",
        nc_oauth2_client_secret="nc-secret",
    )
    yield SimpleNamespace(client=client, facade=facade, nc=nextcloud)
    install_facade(None)
    registry_mod._registry = None


def _pkce() -> tuple[str, str]:
    verifier = secrets.token_urlsafe(48)
    challenge = (
        base64.urlsafe_b64encode(hashlib.sha256(verifier.encode()).digest())
        .decode()
        .rstrip("=")
    )
    return verifier, challenge


def _authorize_params(challenge: str, **overrides) -> dict:
    return {
        "response_type": "code",
        "client_id": CLIENT_ID,
        "redirect_uri": REDIRECT,
        "state": "client-state",
        "code_challenge": challenge,
        "code_challenge_method": "S256",
        **overrides,
    }


def _poll_handle(html: str) -> str:
    match = re.search(r'data-handle="([^"]+)"', html)
    assert match, "connect page carries no poll handle"
    return match.group(1)


def _lf2_code(env, challenge: str) -> str:
    """Run authorize → grant → poll; return the authorization code."""
    page = env.client.get("/oauth/authorize", params=_authorize_params(challenge))
    assert page.status_code == 200
    handle = _poll_handle(page.text)
    env.nc.grant()
    result = env.client.post("/oauth/lf2/poll", data={"s": handle}).json()
    query = parse_qs(urlsplit(result["redirect"]).query)
    assert query["state"] == ["client-state"]
    assert query["iss"] == [MCP]
    return query["code"][0]


def _token(env, code: str, verifier: str, **overrides):
    return env.client.post(
        "/oauth/token",
        data={
            "grant_type": "authorization_code",
            "code": code,
            "redirect_uri": REDIRECT,
            "client_id": CLIENT_ID,
            "code_verifier": verifier,
            **overrides,
        },
    )


# ── /oauth/authorize ──────────────────────────────────────────────────────


@pytest.mark.parametrize(
    ("overrides", "status", "error"),
    [
        ({"client_id": "unknown"}, 401, "unauthorized_client"),
        ({"redirect_uri": "https://evil.example.test/cb"}, 401, "unauthorized_client"),
        ({"code_challenge": ""}, 400, "invalid_request"),
        ({"code_challenge_method": "plain"}, 400, "invalid_request"),
        ({"response_type": "token"}, 400, "unsupported_response_type"),
    ],
)
def test_authorize_rejects_bad_requests_without_redirecting(
    lf2, overrides, status, error
):
    _, challenge = _pkce()

    response = lf2.client.get(
        "/oauth/authorize", params=_authorize_params(challenge, **overrides)
    )

    assert response.status_code == status
    assert response.json()["error"] == error
    assert "location" not in response.headers


def test_authorize_invalid_resource_goes_back_to_the_client(lf2):
    _, challenge = _pkce()

    response = lf2.client.get(
        "/oauth/authorize",
        params=_authorize_params(challenge, resource="https://other.example.test/mcp"),
    )

    assert response.status_code == 302
    location = response.headers["location"]
    assert location.startswith(REDIRECT)
    assert parse_qs(urlsplit(location).query)["error"] == ["invalid_target"]


def test_authorize_serves_the_connect_page(lf2):
    _, challenge = _pkce()

    response = lf2.client.get("/oauth/authorize", params=_authorize_params(challenge))

    assert response.status_code == 200
    assert f"{NC}/login/v2/flow/abc" in response.text
    assert "<script>" not in response.text  # no inline script (CSP)
    assert "script-src 'self'" in response.headers["content-security-policy"]
    assert response.headers["cache-control"] == "no-store"
    # The handle is sealed: no poll token in clear text.
    assert "poll-tok" not in response.text


def test_connect_page_names_the_client_and_where_it_returns(lf2):
    """Nextcloud's grant page names only this server, so ours names the MCP
    client and the host the result goes to (escaped)."""
    _, challenge = _pkce()

    response = lf2.client.get("/oauth/authorize", params=_authorize_params(challenge))

    assert f'<strong id="client-id">{CLIENT_ID}</strong>' in response.text
    assert '<strong id="redirect-host">127.0.0.1</strong>' in response.text


def test_connect_script_is_served(lf2):
    response = lf2.client.get("/oauth/static/stateless_connect.js")

    assert response.status_code == 200
    assert "/oauth/lf2/poll" in response.text


# ── Login Flow v2 poll ────────────────────────────────────────────────────


def test_poll_pending_then_redirect(lf2):
    _, challenge = _pkce()
    page = lf2.client.get("/oauth/authorize", params=_authorize_params(challenge))
    handle = _poll_handle(page.text)

    assert lf2.client.post("/oauth/lf2/poll", data={"s": handle}).json() == {
        "pending": True
    }
    lf2.nc.grant()
    result = lf2.client.post("/oauth/lf2/poll", data={"s": handle}).json()

    assert result["redirect"].startswith(f"{REDIRECT}?")


def test_poll_rejects_a_grant_for_another_server(lf2):
    _, challenge = _pkce()
    page = lf2.client.get("/oauth/authorize", params=_authorize_params(challenge))
    lf2.nc.server = "https://evil.example.test"
    lf2.nc.grant()

    response = lf2.client.post("/oauth/lf2/poll", data={"s": _poll_handle(page.text)})

    assert response.status_code == 400
    assert response.json()["error"] == "access_denied"


@pytest.mark.parametrize("status", [429, 500, 502, 503])
def test_poll_survives_a_nextcloud_hiccup(lf2, status):
    """429/5xx is transient: the connect page keeps polling, the login lives."""
    _, challenge = _pkce()
    page = lf2.client.get("/oauth/authorize", params=_authorize_params(challenge))
    handle = _poll_handle(page.text)
    lf2.nc.poll_status = status

    hiccup = lf2.client.post("/oauth/lf2/poll", data={"s": handle})
    lf2.nc.poll_status = None
    lf2.nc.grant()
    result = lf2.client.post("/oauth/lf2/poll", data={"s": handle}).json()

    assert hiccup.status_code == 503
    assert hiccup.json()["error"] == "temporarily_unavailable"
    assert result["redirect"].startswith(f"{REDIRECT}?")


def test_poll_does_not_strand_a_grant_nextcloud_cannot_confirm(lf2):
    """Nextcloud hands the app password out once. If checking it fails
    transiently, no later poll can recover it: end the login at once and
    delete the app password instead of polling a dead flow for 20 minutes."""
    _, challenge = _pkce()
    page = lf2.client.get("/oauth/authorize", params=_authorize_params(challenge))
    handle = _poll_handle(page.text)
    lf2.nc.grant()
    lf2.nc.ocs_status = 503

    response = lf2.client.post("/oauth/lf2/poll", data={"s": handle})

    assert response.status_code == 400
    assert response.json()["error"] == "access_denied"
    assert lf2.nc.app_passwords == set()


def test_poll_logs_an_app_password_it_could_not_delete(lf2, caplog):
    """If Nextcloud is down for the deletion too, the app password stays in
    the user's device list; that must be visible, not a silent warning."""
    _, challenge = _pkce()
    page = lf2.client.get("/oauth/authorize", params=_authorize_params(challenge))
    lf2.nc.grant()
    lf2.nc.ocs_status = 503
    lf2.nc.revoke_status = 503

    with caplog.at_level("ERROR"):
        response = lf2.client.post(
            "/oauth/lf2/poll", data={"s": _poll_handle(page.text)}
        )

    assert response.json()["error"] == "access_denied"
    assert len(lf2.nc.app_passwords) == 1
    assert "could not delete the unused app password" in caplog.text


def test_poll_ends_on_an_expired_flow(lf2):
    _, challenge = _pkce()
    page = lf2.client.get("/oauth/authorize", params=_authorize_params(challenge))
    lf2.nc.poll_status = 403

    response = lf2.client.post("/oauth/lf2/poll", data={"s": _poll_handle(page.text)})

    assert response.status_code == 400
    assert response.json()["error"] == "access_denied"


def test_login_window_is_the_flow_lifetime(lf2, monkeypatch):
    """The sealed request inside the poll handle lives as long as the handle,
    so a login is not cut off after 10 of Nextcloud's 20 minutes."""
    _, challenge = _pkce()
    page = lf2.client.get("/oauth/authorize", params=_authorize_params(challenge))
    handle = _poll_handle(page.text)
    flow = lf2.facade.sealer.unseal(handle, typ=TYP_LOGIN_FLOW)
    state = lf2.facade.sealer.unseal(flow["state"], typ=TYP_STATE)

    assert flow["exp"] - flow["iat"] == LOGIN_FLOW_POLL_TTL
    assert state["exp"] - state["iat"] == LOGIN_FLOW_POLL_TTL

    # Fifteen minutes in, the user grants access: still accepted.
    later = time.time() + 15 * 60
    monkeypatch.setattr(sealed_tokens.time, "time", lambda: later)
    lf2.nc.grant()
    result = lf2.client.post("/oauth/lf2/poll", data={"s": handle}).json()

    assert result["redirect"].startswith(f"{REDIRECT}?")


def test_poll_rejects_a_forged_handle(lf2):
    response = lf2.client.post("/oauth/lf2/poll", data={"s": "forged"})

    assert response.status_code == 400
    assert "redirect" not in response.json()


def test_poll_rejects_a_state_token_as_handle(lf2):
    state = lf2.facade.seal_state(CLIENT_ID, REDIRECT, "c", "s", [])

    response = lf2.client.post("/oauth/lf2/poll", data={"s": state})

    assert response.status_code == 400


# ── /oauth/token: authorization_code ─────────────────────────────────────


def test_full_login_flow_issues_tokens(lf2):
    verifier, challenge = _pkce()
    code = _lf2_code(lf2, challenge)

    response = _token(lf2, code, verifier)

    assert response.status_code == 200
    body = response.json()
    assert body["token_type"] == "Bearer"
    assert body["expires_in"] == 3600
    assert body["scope"] == "notes.read"
    assert response.headers["cache-control"] == "no-store"
    at = lf2.facade.sealer.unseal(
        body["access_token"], typ=TYP_ACCESS, aud=f"{MCP}/mcp"
    )
    assert at["sub"] == "alice"
    assert at["login"] == "alice@example.org"
    assert at["scheme"] == "basic"
    assert at["cid"] == CLIENT_ID
    rt = lf2.facade.sealer.unseal(body["refresh_token"], typ=TYP_REFRESH)
    assert rt["cred"] == at["cred"]
    assert "nrt" not in rt


def test_wrong_verifier_is_rejected(lf2):
    _, challenge = _pkce()
    code = _lf2_code(lf2, challenge)

    response = _token(lf2, code, "wrong-verifier-" + "x" * 40)

    assert response.status_code == 400
    assert response.json()["error"] == "invalid_grant"


def test_code_is_single_use(lf2):
    verifier, challenge = _pkce()
    code = _lf2_code(lf2, challenge)

    assert _token(lf2, code, verifier).status_code == 200
    replay = _token(lf2, code, verifier)

    assert replay.status_code == 400
    assert replay.json()["error"] == "invalid_grant"


def test_code_of_another_client_is_rejected(lf2):
    verifier, challenge = _pkce()
    code = _lf2_code(lf2, challenge)

    response = _token(lf2, code, verifier, client_id="other-client")

    assert response.status_code == 400
    assert response.json()["error"] == "invalid_grant"


def test_code_with_another_redirect_uri_is_rejected(lf2):
    verifier, challenge = _pkce()
    code = _lf2_code(lf2, challenge)

    response = _token(lf2, code, verifier, redirect_uri="http://127.0.0.1:1/cb")

    assert response.status_code == 400
    assert response.json()["error"] == "invalid_grant"


def test_failed_pkce_does_not_burn_the_code(lf2):
    """Checks run before the code is consumed, so a client that mistyped
    nothing is not locked out by someone else's failed attempt."""
    verifier, challenge = _pkce()
    code = _lf2_code(lf2, challenge)

    assert _token(lf2, code, "x" * 50).status_code == 400
    assert _token(lf2, code, verifier).status_code == 200


def test_access_token_is_not_a_code(lf2):
    verifier, challenge = _pkce()
    body = _token(lf2, _lf2_code(lf2, challenge), verifier).json()

    response = _token(lf2, body["access_token"], verifier)

    assert response.status_code == 400
    assert response.json()["error"] == "invalid_grant"


def test_unsupported_grant_type(lf2):
    response = lf2.client.post("/oauth/token", data={"grant_type": "password"})

    assert response.json()["error"] == "unsupported_grant_type"


# ── /oauth/token: refresh_token ──────────────────────────────────────────


def _refresh(env, refresh_token: str, client_id: str = CLIENT_ID):
    return env.client.post(
        "/oauth/token",
        data={
            "grant_type": "refresh_token",
            "refresh_token": refresh_token,
            "client_id": client_id,
        },
    )


def test_refresh_issues_a_new_pair(lf2):
    verifier, challenge = _pkce()
    first = _token(lf2, _lf2_code(lf2, challenge), verifier).json()

    response = _refresh(lf2, first["refresh_token"])

    assert response.status_code == 200
    second = response.json()
    assert second["access_token"] != first["access_token"]
    assert second["refresh_token"] != first["refresh_token"]


def test_refresh_of_another_client_is_rejected(lf2):
    verifier, challenge = _pkce()
    tokens = _token(lf2, _lf2_code(lf2, challenge), verifier).json()

    response = _refresh(lf2, tokens["refresh_token"], client_id="other-client")

    assert response.status_code == 400
    assert response.json()["error"] == "invalid_grant"


def test_refresh_after_revocation_in_nextcloud_is_invalid_grant(lf2):
    verifier, challenge = _pkce()
    tokens = _token(lf2, _lf2_code(lf2, challenge), verifier).json()
    lf2.nc.app_passwords.clear()

    response = _refresh(lf2, tokens["refresh_token"])

    assert response.status_code == 400
    assert response.json()["error"] == "invalid_grant"


@pytest.mark.parametrize("status", [401, 403])
def test_refresh_of_a_refused_credential_is_invalid_grant(lf2, status):
    """403 is a refusal too (a disabled account), not an outage: the client
    must drop its tokens rather than retry for 30 days."""
    verifier, challenge = _pkce()
    tokens = _token(lf2, _lf2_code(lf2, challenge), verifier).json()
    lf2.nc.ocs_status = status

    response = _refresh(lf2, tokens["refresh_token"])

    assert response.status_code == 400
    assert response.json()["error"] == "invalid_grant"


def test_refresh_remembers_a_refused_credential(lf2):
    """A client retrying a dead refresh token must not cost a failed login at
    Nextcloud per attempt (brute-force throttle, per IP of this server)."""
    verifier, challenge = _pkce()
    tokens = _token(lf2, _lf2_code(lf2, challenge), verifier).json()
    lf2.nc.app_passwords.clear()

    first = _refresh(lf2, tokens["refresh_token"])
    checks = lf2.nc.calls.count("GET /ocs/v2.php/cloud/user")
    second = _refresh(lf2, tokens["refresh_token"])

    assert first.json()["error"] == second.json()["error"] == "invalid_grant"
    assert lf2.nc.calls.count("GET /ocs/v2.php/cloud/user") == checks


def test_refresh_during_nextcloud_outage_keeps_the_grant(lf2):
    """5xx is temporarily_unavailable: MCP clients drop tokens on invalid_grant."""
    verifier, challenge = _pkce()
    tokens = _token(lf2, _lf2_code(lf2, challenge), verifier).json()
    lf2.nc.ocs_status = 503

    response = _refresh(lf2, tokens["refresh_token"])

    assert response.status_code == 503
    assert response.json()["error"] == "temporarily_unavailable"


def test_access_token_is_not_a_refresh_token(lf2):
    verifier, challenge = _pkce()
    tokens = _token(lf2, _lf2_code(lf2, challenge), verifier).json()

    response = _refresh(lf2, tokens["access_token"])

    assert response.json()["error"] == "invalid_grant"


# ── verifier ─────────────────────────────────────────────────────────────


async def test_verifier_accepts_a_valid_token(lf2):
    verifier, challenge = _pkce()
    tokens = _token(lf2, _lf2_code(lf2, challenge), verifier).json()

    access = await lf2.facade.verifier.verify_token(tokens["access_token"])

    assert access is not None
    assert access.resource == "alice"
    assert access.client_id == CLIENT_ID
    assert access.scopes == ["notes.read"]
    # The SDK's session-owner principal is (client_id, iss, subject): two
    # users of one MCP client must not be the same principal.
    assert access.subject == "alice"
    assert access.claims == {"iss": MCP}


async def test_verifier_rejects_a_revoked_credential(lf2):
    verifier, challenge = _pkce()
    tokens = _token(lf2, _lf2_code(lf2, challenge), verifier).json()
    lf2.nc.app_passwords.clear()

    assert await lf2.facade.verifier.verify_token(tokens["access_token"]) is None


async def test_verifier_caches_a_valid_credential(lf2):
    verifier, challenge = _pkce()
    tokens = _token(lf2, _lf2_code(lf2, challenge), verifier).json()
    lf2.nc.calls.clear()

    await lf2.facade.verifier.verify_token(tokens["access_token"])
    await lf2.facade.verifier.verify_token(tokens["access_token"])

    assert lf2.nc.calls.count("GET /ocs/v2.php/cloud/user") == 1


async def test_verifier_remembers_a_rejection_briefly(lf2):
    """A client retrying a revoked token must not turn into one failed login
    at Nextcloud per request (Nextcloud's brute-force throttle is per IP)."""
    verifier, challenge = _pkce()
    tokens = _token(lf2, _lf2_code(lf2, challenge), verifier).json()
    lf2.nc.app_passwords.clear()
    lf2.nc.calls.clear()

    for _ in range(5):
        assert await lf2.facade.verifier.verify_token(tokens["access_token"]) is None

    assert lf2.nc.calls.count("GET /ocs/v2.php/cloud/user") == 1


async def test_verifier_rechecks_after_the_rejection_expires(lf2):
    verifier, challenge = _pkce()
    tokens = _token(lf2, _lf2_code(lf2, challenge), verifier).json()
    password = next(iter(lf2.nc.app_passwords))
    lf2.nc.app_passwords.clear()
    assert await lf2.facade.verifier.verify_token(tokens["access_token"]) is None
    lf2.nc.app_passwords.add(password)
    cache = lf2.facade.credential_cache
    cache.rejected = dict.fromkeys(cache.rejected, 0.0)

    assert await lf2.facade.verifier.verify_token(tokens["access_token"]) is not None


async def test_verifier_does_not_remember_an_outage(lf2):
    verifier, challenge = _pkce()
    tokens = _token(lf2, _lf2_code(lf2, challenge), verifier).json()
    lf2.nc.ocs_status = 503
    assert await lf2.facade.verifier.verify_token(tokens["access_token"]) is None
    lf2.nc.ocs_status = None

    assert await lf2.facade.verifier.verify_token(tokens["access_token"]) is not None


async def test_verifier_cache_expires(lf2):
    verifier, challenge = _pkce()
    tokens = _token(lf2, _lf2_code(lf2, challenge), verifier).json()
    await lf2.facade.verifier.verify_token(tokens["access_token"])
    lf2.nc.app_passwords.clear()
    cache = lf2.facade.credential_cache
    cache.entries = dict.fromkeys(cache.entries, 0.0)

    assert await lf2.facade.verifier.verify_token(tokens["access_token"]) is None


async def test_verifier_fails_closed_when_nextcloud_is_down(lf2):
    verifier, challenge = _pkce()
    tokens = _token(lf2, _lf2_code(lf2, challenge), verifier).json()
    lf2.nc.ocs_status = 503

    assert await lf2.facade.verifier.verify_token(tokens["access_token"]) is None


async def test_verifier_rejects_a_credential_of_another_user(lf2):
    """As refresh does: the credential must still authenticate as ``sub``."""
    verifier, challenge = _pkce()
    tokens = _token(lf2, _lf2_code(lf2, challenge), verifier).json()
    lf2.nc.uid = "mallory"

    assert await lf2.facade.verifier.verify_token(tokens["access_token"]) is None


async def test_verifier_rejects_a_refresh_token(lf2):
    verifier, challenge = _pkce()
    tokens = _token(lf2, _lf2_code(lf2, challenge), verifier).json()

    assert await lf2.facade.verifier.verify_token(tokens["refresh_token"]) is None


async def test_verifier_rejects_another_audience(lf2, monkeypatch):
    verifier, challenge = _pkce()
    tokens = _token(lf2, _lf2_code(lf2, challenge), verifier).json()
    lf2.facade.audience = "https://other.example.test/mcp"

    assert await lf2.facade.verifier.verify_token(tokens["access_token"]) is None


def test_code_and_refresh_token_of_another_deployment_are_rejected(lf2):
    """Two deployments sharing a key must not redeem each other's grants."""
    verifier, challenge = _pkce()
    code = _lf2_code(lf2, challenge)
    refresh_token = _token(lf2, _lf2_code(lf2, challenge), verifier).json()[
        "refresh_token"
    ]
    lf2.facade.audience = "https://other.example.test/mcp"

    assert _token(lf2, code, verifier).json()["error"] == "invalid_grant"
    assert _refresh(lf2, refresh_token).json()["error"] == "invalid_grant"


# ── /oauth/revoke ────────────────────────────────────────────────────────


def test_revoke_deletes_the_app_password(lf2):
    verifier, challenge = _pkce()
    tokens = _token(lf2, _lf2_code(lf2, challenge), verifier).json()

    response = lf2.client.post(
        "/oauth/revoke", data={"token": tokens["access_token"], "client_id": CLIENT_ID}
    )

    assert response.status_code == 200
    assert lf2.nc.app_passwords == set()


async def test_revoke_takes_effect_at_once_on_this_replica(lf2):
    """The verifier cache must not keep a token alive that this server revoked."""
    verifier, challenge = _pkce()
    tokens = _token(lf2, _lf2_code(lf2, challenge), verifier).json()
    assert await lf2.facade.verifier.verify_token(tokens["access_token"]) is not None

    lf2.client.post(
        "/oauth/revoke", data={"token": tokens["access_token"], "client_id": CLIENT_ID}
    )

    assert await lf2.facade.verifier.verify_token(tokens["access_token"]) is None


@pytest.mark.parametrize("failure", [429, 500, 503, "unreachable"])
@pytest.mark.parametrize("which", ["access_token", "refresh_token"])
def test_revoke_is_503_when_nextcloud_does_not_confirm(lf2, failure, which):
    """RFC 7009 §2.2.1: a revocation that did not happen is not a 200. The
    app password never expires, so a false success leaves it working."""
    verifier, challenge = _pkce()
    tokens = _token(lf2, _lf2_code(lf2, challenge), verifier).json()
    if failure == "unreachable":
        lf2.nc.revoke_unreachable = True
    else:
        lf2.nc.revoke_status = failure

    response = lf2.client.post(
        "/oauth/revoke", data={"token": tokens[which], "client_id": CLIENT_ID}
    )

    assert response.status_code == 503
    assert response.json()["error"] == "temporarily_unavailable"
    assert len(lf2.nc.app_passwords) == 1


def test_revoke_of_an_already_dead_credential_is_200(lf2):
    verifier, challenge = _pkce()
    tokens = _token(lf2, _lf2_code(lf2, challenge), verifier).json()
    lf2.nc.app_passwords.clear()  # deleted in Nextcloud: DELETE answers 401

    response = lf2.client.post(
        "/oauth/revoke", data={"token": tokens["access_token"], "client_id": CLIENT_ID}
    )

    assert response.status_code == 200


def test_revoke_unknown_token_is_200(lf2):
    response = lf2.client.post("/oauth/revoke", data={"token": "garbage"})

    assert response.status_code == 200


def test_revoke_ignores_a_token_of_another_client(lf2):
    verifier, challenge = _pkce()
    tokens = _token(lf2, _lf2_code(lf2, challenge), verifier).json()

    lf2.client.post(
        "/oauth/revoke", data={"token": tokens["access_token"], "client_id": "other"}
    )

    assert lf2.nc.app_passwords != set()


def test_revoke_ignores_a_token_of_another_upstream(lf2):
    verifier, challenge = _pkce()
    tokens = _token(lf2, _lf2_code(lf2, challenge), verifier).json()
    payload = lf2.facade.sealer.unseal(
        tokens["access_token"], typ=TYP_ACCESS, aud=f"{MCP}/mcp"
    )
    foreign = lf2.facade.sealer.seal(
        {**payload, "up": "nc_oauth2"}, ttl=payload["exp"] - payload["iat"]
    )

    response = lf2.client.post(
        "/oauth/revoke", data={"token": foreign, "client_id": CLIENT_ID}
    )

    assert response.status_code == 200
    assert lf2.nc.app_passwords != set()


# ── scopes ───────────────────────────────────────────────────────────────


@pytest.fixture
def scoped(monkeypatch, nextcloud):
    client, facade = _make_app(monkeypatch, stateless_upstream="login_flow_v2")
    facade.supported_scopes = ["notes.read", "notes.write", "files.read"]
    yield SimpleNamespace(client=client, facade=facade, nc=nextcloud)
    install_facade(None)
    registry_mod._registry = None


def _scoped_code(env, challenge: str, scope: str) -> str:
    page = env.client.get(
        "/oauth/authorize", params=_authorize_params(challenge, scope=scope)
    )
    assert page.status_code == 200, page.text
    env.nc.grant()
    result = env.client.post(
        "/oauth/lf2/poll", data={"s": _poll_handle(page.text)}
    ).json()
    return parse_qs(urlsplit(result["redirect"]).query)["code"][0]


async def test_requested_scopes_are_sealed_into_the_tokens(scoped):
    verifier, challenge = _pkce()
    code = _scoped_code(scoped, challenge, "notes.read openid unknown.scope")

    body = _token(scoped, code, verifier).json()
    access = await scoped.facade.verifier.verify_token(body["access_token"])
    refreshed = _refresh(scoped, body["refresh_token"]).json()

    assert body["scope"] == "notes.read"
    assert access is not None
    assert access.scopes == ["notes.read"]
    # A refresh keeps the grant; it cannot widen it.
    assert refreshed["scope"] == "notes.read"


def test_no_scope_parameter_grants_every_scope(scoped):
    verifier, challenge = _pkce()
    code = _lf2_code(scoped, challenge)

    body = _token(scoped, code, verifier).json()

    assert body["scope"].split() == ["notes.read", "notes.write", "files.read"]


def test_only_unknown_scopes_is_invalid_scope(scoped):
    _, challenge = _pkce()

    response = scoped.client.get(
        "/oauth/authorize", params=_authorize_params(challenge, scope="unknown")
    )

    assert response.status_code == 302
    query = parse_qs(urlsplit(response.headers["location"]).query)
    assert query["error"] == ["invalid_scope"]
    assert query["state"] == ["client-state"]


# ── rate limits ──────────────────────────────────────────────────────────


@pytest.fixture
def limited(monkeypatch, nextcloud):
    client, facade = _make_app(
        monkeypatch,
        stateless_upstream="login_flow_v2",
        stateless_authorize_rate_limit=2,
        stateless_poll_rate_limit=2,
        stateless_token_rate_limit=2,
    )
    yield SimpleNamespace(client=client, facade=facade, nc=nextcloud)
    install_facade(None)
    registry_mod._registry = None


def test_authorize_is_rate_limited(limited):
    _, challenge = _pkce()
    params = _authorize_params(challenge)

    statuses = [
        limited.client.get("/oauth/authorize", params=params).status_code
        for _ in range(3)
    ]

    assert statuses == [200, 200, 429]
    # A limited request never reaches Nextcloud.
    assert limited.nc.calls.count("POST /index.php/login/v2") == 2


def test_poll_is_rate_limited(limited):
    _, challenge = _pkce()
    page = limited.client.get("/oauth/authorize", params=_authorize_params(challenge))
    handle = _poll_handle(page.text)

    statuses = [
        limited.client.post("/oauth/lf2/poll", data={"s": handle}).status_code
        for _ in range(3)
    ]

    assert statuses == [200, 200, 429]


def test_token_is_rate_limited(limited):
    responses = [
        limited.client.post("/oauth/token", data={"grant_type": "password"})
        for _ in range(3)
    ]

    assert [r.status_code for r in responses] == [400, 400, 429]
    assert responses[2].headers["Retry-After"] == "60"


def test_rate_limits_default_to_the_documented_values():
    settings = _settings()

    assert settings.stateless_authorize_rate_limit == 30
    assert settings.stateless_poll_rate_limit == 120
    assert settings.stateless_token_rate_limit == 30


# ── metadata ─────────────────────────────────────────────────────────────


def test_as_metadata(lf2):
    metadata = lf2.client.get("/.well-known/oauth-authorization-server").json()

    assert metadata["issuer"] == MCP
    assert metadata["revocation_endpoint"] == f"{MCP}/oauth/revoke"
    assert metadata["code_challenge_methods_supported"] == ["S256"]
    assert set(metadata["grant_types_supported"]) == {
        "authorization_code",
        "refresh_token",
    }
    assert "registration_endpoint" not in metadata


# ── nc_oauth2 upstream ───────────────────────────────────────────────────


def _nc_authorize(env, challenge: str, **overrides) -> str:
    """authorize → Nextcloud; return the sealed state Nextcloud got."""
    response = env.client.get(
        "/oauth/authorize", params=_authorize_params(challenge, **overrides)
    )
    assert response.status_code == 302
    location = urlsplit(response.headers["location"])
    assert location.path == "/index.php/apps/oauth2/authorize"
    query = parse_qs(location.query)
    assert query["client_id"] == ["nc-client"]
    assert "redirect_uri" not in query  # Nextcloud ignores it anyway (phase 0)
    return query["state"][0]


def _return_url(response) -> str:
    """The MCP-client URL a callback's return page navigates to.

    Not a 302: Nextcloud's ``form-action`` CSP would block that hop (ADR-045).
    """
    assert response.status_code == 200
    assert "location" not in response.headers
    assert "form-action 'none'" in response.headers["content-security-policy"]
    assert response.headers["referrer-policy"] == "no-referrer"
    assert response.headers["cache-control"] == "no-store"
    match = re.search(r'http-equiv="refresh" content="0;url=([^"]+)"', response.text)
    assert match is not None
    return html.unescape(match.group(1))


def _nc_code(env, challenge: str) -> str:
    state = _nc_authorize(env, challenge)
    env.nc.codes.add("nc-code")
    response = env.client.get(
        "/oauth/callback", params={"code": "nc-code", "state": state}
    )
    query = parse_qs(urlsplit(_return_url(response)).query)
    assert query["state"] == ["client-state"]
    return query["code"][0]


def test_nc_oauth2_full_flow_uses_bearer(ncoauth):
    verifier, challenge = _pkce()

    body = _token(ncoauth, _nc_code(ncoauth, challenge), verifier).json()

    at = ncoauth.facade.sealer.unseal(
        body["access_token"], typ=TYP_ACCESS, aud=f"{MCP}/mcp"
    )
    assert at["scheme"] == "bearer"
    assert at["sub"] == "alice"
    assert at["cred"] in ncoauth.nc.access_tokens
    # The access token dies before the Nextcloud token inside it.
    assert body["expires_in"] <= 3600 - 60
    rt = ncoauth.facade.sealer.unseal(body["refresh_token"], typ=TYP_REFRESH)
    assert rt["nrt"] in ncoauth.nc.refresh_tokens
    assert "cred" not in rt


def test_nc_oauth2_refresh_rotates(ncoauth):
    verifier, challenge = _pkce()
    first = _token(ncoauth, _nc_code(ncoauth, challenge), verifier).json()
    first_nrt = ncoauth.facade.sealer.unseal(first["refresh_token"], typ=TYP_REFRESH)[
        "nrt"
    ]

    second = _refresh(ncoauth, first["refresh_token"]).json()

    second_nrt = ncoauth.facade.sealer.unseal(second["refresh_token"], typ=TYP_REFRESH)[
        "nrt"
    ]
    assert second_nrt != first_nrt
    assert second_nrt in ncoauth.nc.refresh_tokens
    # The old refresh token is dead in Nextcloud, so replaying ours fails.
    replay = _refresh(ncoauth, first["refresh_token"])
    assert replay.status_code == 400
    assert replay.json()["error"] == "invalid_grant"


def test_nc_oauth2_refresh_outage_is_temporarily_unavailable(ncoauth):
    verifier, challenge = _pkce()
    tokens = _token(ncoauth, _nc_code(ncoauth, challenge), verifier).json()
    ncoauth.nc.token_status = 502

    response = _refresh(ncoauth, tokens["refresh_token"])

    assert response.status_code == 503
    assert response.json()["error"] == "temporarily_unavailable"


def test_nc_oauth2_callback_passes_nextcloud_errors_to_the_client(ncoauth):
    _, challenge = _pkce()
    state = _nc_authorize(ncoauth, challenge)

    response = ncoauth.client.get(
        "/oauth/callback", params={"error": "access_denied", "state": state}
    )

    location = _return_url(response)
    assert location.startswith(REDIRECT)
    query = parse_qs(urlsplit(location).query)
    assert query["error"] == ["access_denied"]
    assert query["state"] == ["client-state"]


def test_nc_oauth2_return_page_escapes_the_client_state(ncoauth):
    """The client's ``state`` is echoed into HTML: it must not break out."""
    _, challenge = _pkce()
    state = _nc_authorize(ncoauth, challenge, state='"><script>x()</script>')
    ncoauth.nc.codes.add("nc-code")

    response = ncoauth.client.get(
        "/oauth/callback", params={"code": "nc-code", "state": state}
    )

    assert "<script>" not in response.text
    query = parse_qs(urlsplit(_return_url(response)).query)
    assert query["state"] == ['"><script>x()</script>']


def test_nc_oauth2_callback_with_forged_state_does_not_redirect(ncoauth):
    response = ncoauth.client.get(
        "/oauth/callback", params={"code": "x", "state": "forged"}
    )

    assert response.status_code == 400
    assert "location" not in response.headers


def test_nc_oauth2_callback_rejects_a_used_code(ncoauth):
    _, challenge = _pkce()
    state = _nc_authorize(ncoauth, challenge)

    response = ncoauth.client.get(
        "/oauth/callback", params={"code": "never-issued", "state": state}
    )

    query = parse_qs(urlsplit(_return_url(response)).query)
    assert query["error"] == ["access_denied"]


async def test_nc_oauth2_verifier_uses_bearer(ncoauth):
    verifier, challenge = _pkce()
    tokens = _token(ncoauth, _nc_code(ncoauth, challenge), verifier).json()

    assert await ncoauth.facade.verifier.verify_token(tokens["access_token"])
    ncoauth.nc.access_tokens.clear()
    cache = ncoauth.facade.credential_cache
    cache.entries = dict.fromkeys(cache.entries, 0.0)
    assert await ncoauth.facade.verifier.verify_token(tokens["access_token"]) is None


def test_nc_oauth2_revoke_kills_the_refresh_chain(ncoauth):
    verifier, challenge = _pkce()
    tokens = _token(ncoauth, _nc_code(ncoauth, challenge), verifier).json()

    ncoauth.client.post(
        "/oauth/revoke", data={"token": tokens["refresh_token"], "client_id": CLIENT_ID}
    )

    assert ncoauth.nc.refresh_tokens == set()
    assert ncoauth.nc.access_tokens == set()


@pytest.mark.parametrize("failure", [429, 502, "unreachable"])
@pytest.mark.parametrize("which", ["access_token", "refresh_token"])
def test_nc_oauth2_revoke_is_503_when_nextcloud_does_not_confirm(
    ncoauth, failure, which
):
    verifier, challenge = _pkce()
    tokens = _token(ncoauth, _nc_code(ncoauth, challenge), verifier).json()
    if failure == "unreachable":
        ncoauth.nc.revoke_unreachable = True
    elif which == "refresh_token":
        # Revoking by refresh token first redeems it at the token endpoint.
        ncoauth.nc.token_status = failure
    else:
        ncoauth.nc.revoke_status = failure

    response = ncoauth.client.post(
        "/oauth/revoke", data={"token": tokens[which], "client_id": CLIENT_ID}
    )

    assert response.status_code == 503
    assert response.json()["error"] == "temporarily_unavailable"


def test_nc_oauth2_revoke_of_a_dead_refresh_token_is_200(ncoauth):
    verifier, challenge = _pkce()
    tokens = _token(ncoauth, _nc_code(ncoauth, challenge), verifier).json()
    ncoauth.nc.refresh_tokens.clear()

    response = ncoauth.client.post(
        "/oauth/revoke", data={"token": tokens["refresh_token"], "client_id": CLIENT_ID}
    )

    assert response.status_code == 200


async def test_nc_oauth2_revoke_by_refresh_token_ends_the_cached_access_token(
    ncoauth,
):
    """The refresh token names no access token, but the one in use may sit in
    the verifier cache: it must stop working here at once, not after 60 s."""
    verifier, challenge = _pkce()
    tokens = _token(ncoauth, _nc_code(ncoauth, challenge), verifier).json()
    assert await ncoauth.facade.verifier.verify_token(tokens["access_token"])

    response = ncoauth.client.post(
        "/oauth/revoke", data={"token": tokens["refresh_token"], "client_id": CLIENT_ID}
    )

    assert response.status_code == 200
    assert await ncoauth.facade.verifier.verify_token(tokens["access_token"]) is None


def test_lf2_poll_is_404_under_nc_oauth2(ncoauth):
    response = ncoauth.client.post("/oauth/lf2/poll", data={"s": "x"})

    assert response.status_code == 404


def test_state_is_sealed(ncoauth):
    _, challenge = _pkce()
    state = _nc_authorize(ncoauth, challenge)

    payload = ncoauth.facade.sealer.unseal(state, typ=TYP_STATE)

    assert payload["redirect_uri"] == REDIRECT
    assert payload["code_challenge"] == challenge
    assert json.dumps(payload)  # plain JSON, no surprises


# ── context.get_client ───────────────────────────────────────────────────


def _as_request_token(token: str, facade: StatelessFacade):
    from mcp.server.auth.middleware.auth_context import (  # noqa: PLC0415
        auth_context_var,
    )
    from mcp.server.auth.middleware.bearer_auth import (  # noqa: PLC0415
        AuthenticatedUser,
    )
    from mcp.server.auth.provider import AccessToken  # noqa: PLC0415

    access = AccessToken(token=token, client_id=CLIENT_ID, scopes=[], resource="x")
    return auth_context_var.set(AuthenticatedUser(access))


@pytest.mark.parametrize("upstream", ["lf2", "ncoauth"])
async def test_get_client_builds_from_the_sealed_token(request, monkeypatch, upstream):
    from mcp.server.auth.middleware.auth_context import (  # noqa: PLC0415
        auth_context_var,
    )

    from nextcloud_mcp_server import context  # noqa: PLC0415

    env = request.getfixturevalue(upstream)
    verifier, challenge = _pkce()
    code = _lf2_code(env, challenge) if upstream == "lf2" else _nc_code(env, challenge)
    tokens = _token(env, code, verifier).json()
    monkeypatch.setattr(
        context,
        "get_settings",
        lambda: SimpleNamespace(
            enable_multi_user_basic_auth=False, enable_login_flow_stateless=True
        ),
    )
    import nextcloud_client  # noqa: PLC0415

    calendar_kwargs: dict = {}

    def fake_calendar(*args, **kwargs):
        calendar_kwargs.update(kwargs)
        return SimpleNamespace()

    monkeypatch.setattr(nextcloud_client, "CalendarClient", fake_calendar)
    reset = _as_request_token(tokens["access_token"], env.facade)
    try:
        client = await context.get_client(cast(Any, SimpleNamespace()))
    finally:
        auth_context_var.reset(reset)

    assert client.username == "alice"
    auth = client._client.auth
    if upstream == "lf2":
        assert isinstance(auth, httpx2.BasicAuth)
        assert calendar_kwargs["auth_username"] == "alice@example.org"
        assert calendar_kwargs["password"] is not None
        assert calendar_kwargs["token"] is None
    else:
        # Bearer everywhere, CalDAV included: a Nextcloud OAuth2 token is
        # refused as a Basic password by DAV (ADR-045, phase 0).
        assert not isinstance(auth, httpx2.BasicAuth)
        assert calendar_kwargs["password"] is None
        assert calendar_kwargs["token"] in env.nc.access_tokens
    await client._client.aclose()


async def test_get_client_refuses_without_a_token(lf2, monkeypatch):
    from nextcloud_mcp_server import context  # noqa: PLC0415

    monkeypatch.setattr(
        context,
        "get_settings",
        lambda: SimpleNamespace(
            enable_multi_user_basic_auth=False, enable_login_flow_stateless=True
        ),
    )

    with pytest.raises(ValueError, match="sealed access token"):
        await context.get_client(cast(Any, SimpleNamespace()))
