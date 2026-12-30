"""Startup while OIDC discovery fails: foreground burst, then background setup.

Deck card #2451: a pod started while Nextcloud answered 503 used to exit after
``OIDC_DISCOVERY_MAX_ATTEMPTS`` and crashloop. Now the server starts, the
routes that need OAuth answer 503 with ``Retry-After: 30``, and a background
task completes setup once discovery succeeds, in the same app instance.

The app tests build the real ``get_app()`` and run its lifespan through
Starlette's TestClient; discovery goes through an ``httpx2.MockTransport``
whose answer each test switches, and the token verifier is a stand-in, so no
test dials a network.
"""

from __future__ import annotations

import logging
import time
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from typing import Any
from unittest.mock import patch

import anyio
import httpx2
import pytest
from cryptography.fernet import Fernet
from mcp.server.auth.provider import AccessToken
from prometheus_client import REGISTRY
from starlette.testclient import TestClient

import nextcloud_mcp_server.app as app_module
from nextcloud_mcp_server.auth import oidc_setup as oidc_setup_module
from nextcloud_mcp_server.auth.oidc_setup import (
    OidcSetup,
    path_needs_setup,
    run_oidc_setup_attempts,
)
from nextcloud_mcp_server.config import _reload_config

pytestmark = pytest.mark.unit

HOST = "http://nextcloud.invalid"
DISCOVERY_URL = f"{HOST}/.well-known/openid-configuration"
GOOD_TOKEN = "good-token"
DISCOVERY_DOC = {
    "issuer": HOST,
    "userinfo_endpoint": f"{HOST}/apps/oidc/userinfo",
    "jwks_uri": f"{HOST}/apps/oidc/jwks",
    "code_challenge_methods_supported": ["S256"],
}
INITIALIZE = {
    "jsonrpc": "2.0",
    "id": 1,
    "method": "initialize",
    "params": {
        "protocolVersion": "2025-06-18",
        "capabilities": {},
        "clientInfo": {"name": "unit-test", "version": "1.0"},
    },
}
MCP_HEADERS = {"accept": "application/json, text/event-stream"}


class FakeVerifier:
    """Stands in for UnifiedTokenVerifier: accepts GOOD_TOKEN only."""

    instances: list[FakeVerifier] = []

    def __init__(self, settings: Any) -> None:
        self.management_calls: list[str] = []
        FakeVerifier.instances.append(self)

    @staticmethod
    def _token(token: str) -> AccessToken | None:
        if token != GOOD_TOKEN:
            return None
        return AccessToken(
            token=token,
            client_id="unit-client",
            scopes=[],
            expires_at=int(time.time()) + 3600,
        )

    async def verify_token(self, token: str) -> AccessToken | None:
        return self._token(token)

    async def verify_token_for_management_api(self, token: str) -> Any:
        self.management_calls.append(token)
        return None  # the route then answers 401: authenticated by the verifier


class Discovery:
    """The mocked discovery endpoint; ``status`` decides what it answers."""

    def __init__(self, status: int = 503) -> None:
        self.status = status
        self.requests = 0

    def handler(self, request: httpx2.Request) -> httpx2.Response:
        if request.url.path != "/.well-known/openid-configuration":
            # Readiness probes and anything else: an unreachable Nextcloud.
            return httpx2.Response(503)
        self.requests += 1
        if self.status == 200:
            return httpx2.Response(200, json=DISCOVERY_DOC)
        return httpx2.Response(self.status, text="unavailable")

    def patch_client(self):
        transport = httpx2.MockTransport(self.handler)

        def fake_client(**kwargs):
            kwargs["transport"] = transport
            return httpx2.AsyncClient(**kwargs)

        return patch.object(app_module, "nextcloud_httpx_client", fake_client)


def gauge(state: str) -> float | None:
    return REGISTRY.get_sample_value("mcp_oidc_discovery_state", {"state": state})


def wait_for(predicate: Callable[[], bool], timeout: float = 20.0) -> None:
    """Poll ``predicate`` while the TestClient's loop runs the background task."""
    deadline = time.monotonic() + timeout
    while not predicate():
        if time.monotonic() > deadline:
            raise AssertionError("condition not reached in time")
        time.sleep(0.02)


def oidc_check(client: TestClient) -> str:
    response = client.get("/health/ready")
    assert response.status_code == 200
    return response.json()["checks"]["oidc_discovery"]


def assert_pending_503(response) -> None:
    assert response.status_code == 503, response.text
    assert response.headers["retry-after"] == "30"
    assert response.json()["error"] == "oidc_setup_pending"


def mcp_request(client: TestClient, token: str = GOOD_TOKEN):
    return client.post(
        "/mcp",
        json=INITIALIZE,
        headers={**MCP_HEADERS, "authorization": f"Bearer {token}"},
    )


@pytest.fixture
def env(monkeypatch, tmp_path):
    """Set env vars, then restore both os.environ and the dynaconf cache."""

    def _set(**values: str) -> None:
        monkeypatch.delenv("MCP_DEPLOYMENT_MODE", raising=False)
        base = {
            "NEXTCLOUD_HOST": HOST,
            "NEXTCLOUD_OIDC_CLIENT_ID": "unit-client",
            "NEXTCLOUD_OIDC_CLIENT_SECRET": "unit-secret",
            "NEXTCLOUD_MCP_SERVER_URL": "http://localhost:8000",
            "NEXTCLOUD_RESOURCE_URI": HOST,
            "TOKEN_STORAGE_DB": str(tmp_path / "tokens.db"),
            "METRICS_ENABLED": "false",
            "OIDC_DISCOVERY_MAX_ATTEMPTS": "2",
            "OIDC_DISCOVERY_BACKOFF_BASE": "0.01",
            "OIDC_DISCOVERY_BACKOFF_MAX": "0.02",
        }
        for key, value in {**base, **values}.items():
            monkeypatch.setenv(key, value)
        _reload_config()

    yield _set
    monkeypatch.undo()
    _reload_config()


class FakeStorage:
    """Token storage stand-in: every method is an awaitable returning ``[]``.

    The real SQLite storage opens aiosqlite connections on the TestClient's
    event loop, and closing them after that loop has stopped stalls teardown.
    """

    def __getattr__(self, name: str):
        async def method(*args, **kwargs):
            return []

        return method


@pytest.fixture
def fake_verifier(monkeypatch):
    FakeVerifier.instances.clear()
    monkeypatch.setattr(app_module, "UnifiedTokenVerifier", FakeVerifier)

    async def shared_storage():
        return FakeStorage()

    monkeypatch.setattr(app_module, "get_shared_storage", shared_storage)
    monkeypatch.setattr(
        app_module.RefreshTokenStorage, "from_env", staticmethod(FakeStorage)
    )
    return FakeVerifier


@contextmanager
def running_app(discovery: Discovery) -> Iterator[TestClient]:
    """Build the app (foreground burst included) and run its lifespan."""
    with discovery.patch_client():
        app = app_module.get_app()
        with TestClient(app, raise_server_exceptions=False) as client:
            yield client


# --- LOGIN_FLOW -------------------------------------------------------------


def test_login_flow_starts_while_discovery_fails_then_completes(env, fake_verifier):
    """AC-1, AC-2, AC-4, AC-16: 503 while pending, served after, same app."""
    env()
    discovery = Discovery(status=503)
    with running_app(discovery) as client:
        # The foreground burst (2 attempts) failed, yet the server serves.
        assert discovery.requests >= 2
        assert client.get("/health/live").status_code == 200
        check = oidc_check(client)
        assert check.startswith("pending: ")
        assert f"HTTP 503 from {DISCOVERY_URL}" in check
        assert gauge("pending") == 1
        assert gauge("ok") == 0
        assert_pending_503(mcp_request(client))

        discovery.status = 200
        wait_for(lambda: oidc_check(client) == "ok")

        assert gauge("ok") == 1
        assert gauge("pending") == 0
        response = mcp_request(client)
        assert response.status_code == 200, response.text
        assert "serverInfo" in response.text
        # An unknown token is refused by the completed verifier, not by 503.
        assert mcp_request(client, token="other").status_code == 401


def test_login_flow_4xx_in_foreground_burst_is_fatal(env, fake_verifier):
    """AC-3: a 4xx before the hand-off is a configuration error."""
    env()
    discovery = Discovery(status=404)
    with discovery.patch_client():
        with pytest.raises(httpx2.HTTPStatusError):
            app_module.get_app()
    assert discovery.requests == 1  # no retry of a 4xx


def test_login_flow_4xx_after_hand_off_is_reported_and_retried(
    env, fake_verifier, caplog
):
    """AC-13: 503 in the burst, 404 in the background, then 200."""
    env()
    discovery = Discovery(status=503)
    with running_app(discovery) as client:
        with caplog.at_level(logging.ERROR, logger=oidc_setup_module.__name__):
            discovery.status = 404
            wait_for(lambda: oidc_check(client).startswith("error: "))
            requests_at_error = discovery.requests
            # Still retrying: the loop does not stop at a 4xx.
            wait_for(lambda: discovery.requests >= requests_at_error + 2)

        assert f"HTTP 404 from {DISCOVERY_URL}" in oidc_check(client)
        assert gauge("error") == 1
        assert gauge("pending") == 0
        errors = [r for r in caplog.records if r.levelno == logging.ERROR]
        assert any(
            "HTTP 404" in r.getMessage() and DISCOVERY_URL in r.getMessage()
            for r in errors
        )
        assert_pending_503(mcp_request(client))

        discovery.status = 200
        wait_for(lambda: oidc_check(client) == "ok")
        assert gauge("ok") == 1
        assert mcp_request(client).status_code == 200


def test_login_flow_healthy_start_has_no_pending_window(
    env, fake_verifier, monkeypatch
):
    """AC-14: discovery answers at once, so setup completes before serving."""
    env()
    background_runs: list[object] = []

    async def spy(*args, **kwargs):
        background_runs.append(args)

    monkeypatch.setattr(app_module, "run_oidc_setup_in_background", spy)
    discovery = Discovery(status=200)
    with running_app(discovery) as client:
        response = mcp_request(client)
        assert response.status_code == 200, response.text
        assert oidc_check(client) == "ok"
    assert discovery.requests == 1
    assert background_runs == []


@pytest.mark.parametrize("public_issuer", [None, "https://cloud.example.org"])
def test_pending_oauth_and_api_routes_answer_503(env, fake_verifier, public_issuer):
    """AC-8, AC-15: OAuth, metadata and bearer API routes; not the public ones."""
    if public_issuer:
        env(NEXTCLOUD_PUBLIC_ISSUER_URL=public_issuer)
    else:
        env()
    with running_app(Discovery(status=503)) as client:
        for path in (
            "/.well-known/oauth-authorization-server",
            "/.well-known/oauth-protected-resource",
            "/.well-known/oauth-protected-resource/mcp",
            "/oauth/authorize",
            "/api/v1/scopes",
            "/api/v1/users/someone/session",
        ):
            assert_pending_503(
                client.get(
                    path,
                    headers={"authorization": f"Bearer {GOOD_TOKEN}"},
                    follow_redirects=False,
                )
            )
        # Routes without auth keep being served.
        assert client.get("/api/v1/status").status_code == 200
        assert client.get("/health/ready").status_code == 200


def test_shutdown_cancels_retrying_setup_without_waiting_out_backoff(
    env, fake_verifier, monkeypatch
):
    """AC-11: lifespan exit does not wait for the 60 s backoff."""
    env(
        OIDC_DISCOVERY_MAX_ATTEMPTS="1",
        OIDC_DISCOVERY_BACKOFF_BASE="60",
        OIDC_DISCOVERY_BACKOFF_MAX="60",
    )
    # Full jitter at its ceiling: every backoff sleeps the whole 60 s.
    monkeypatch.setattr(oidc_setup_module.random, "uniform", lambda _a, b: b)
    discovery = Discovery(status=503)
    with discovery.patch_client():
        app = app_module.get_app()
        started = time.monotonic()
        with TestClient(app, raise_server_exceptions=False) as client:
            assert oidc_check(client).startswith("pending: ")
        elapsed = time.monotonic() - started
    assert elapsed < 15
    assert discovery.requests == 1  # the background attempt never came


def test_shutdown_cancels_the_bruteforce_allowlist_loop(
    env, fake_verifier, monkeypatch
):
    """Deck #2853 AC-5: the lifespan cancels the scope the loop hands back."""
    env()
    scopes: list[anyio.CancelScope] = []

    async def fake_loop(host, interval, *, task_status=anyio.TASK_STATUS_IGNORED):
        with anyio.CancelScope() as scope:
            scopes.append(scope)
            task_status.started(scope)
            await anyio.sleep_forever()

    monkeypatch.setattr(app_module, "bruteforce_allowlist_loop", fake_loop)
    started = time.monotonic()
    with running_app(Discovery(status=200)) as client:
        assert client.get("/health/live").status_code == 200
        assert len(scopes) == 1
        assert not scopes[0].cancel_called
    assert scopes[0].cancel_called
    assert time.monotonic() - started < 15


# --- MULTI_USER_BASIC hybrid ------------------------------------------------


@pytest.fixture
def hybrid_env(env, monkeypatch, fake_verifier):
    """Hybrid mode with the vector-sync machinery replaced by no-ops."""
    env(
        MCP_DEPLOYMENT_MODE="multi_user_basic",
        VECTOR_SYNC_ENABLED="true",
        ENABLE_BACKGROUND_OPERATIONS="true",
        VECTOR_SYNC_ORPHAN_SWEEP_ENABLED="false",
        VECTOR_DENSITY_SNAPSHOT_ENABLED="false",
        TOKEN_ENCRYPTION_KEY=Fernet.generate_key().decode(),
    )
    from nextcloud_mcp_server.vector import (  # noqa: PLC0415
        metrics_publisher,
        oauth_sync,
        queue,
    )

    async def nothing(*args, **kwargs) -> None:
        return None

    async def started_task(*args, task_status=anyio.TASK_STATUS_IGNORED, **kwargs):
        task_status.started()

    class Transport:
        producer = None
        send_stream = None
        receive_stream = None
        active_consumer_count = 0
        backend_name = "unit"

        async def run_consumers(self, *args) -> None:
            return None

        async def aclose(self) -> None:
            return None

    async def build_transport(settings):
        return Transport()

    async def valid_credentials(*args, **kwargs):
        return None, None

    monkeypatch.setattr(app_module, "_init_qdrant_collection_with_retry", nothing)
    monkeypatch.setattr(app_module, "_load_bm25_model", nothing)
    monkeypatch.setattr(queue, "build_transport", build_transport)
    for name in ("user_manager_task", "credential_cleanup_task"):
        monkeypatch.setattr(oauth_sync, name, started_task)
    monkeypatch.setattr(metrics_publisher, "vector_sync_metrics_task", started_task)
    monkeypatch.setattr(app_module, "validate_client_credentials", valid_credentials)


def _basic_mcp_request(client: TestClient):
    # "user:pass", base64-encoded.
    return client.post(
        "/mcp",
        json=INITIALIZE,
        headers={**MCP_HEADERS, "authorization": "Basic dXNlcjpwYXNz"},
    )


def _management_request(client: TestClient):
    return client.get(
        "/api/v1/users/someone/session",
        headers={"authorization": f"Bearer {GOOD_TOKEN}"},
    )


def test_hybrid_management_api_becomes_available_without_restart(hybrid_env):
    """AC-9: the verifier, None until a restart before, arrives in place."""
    discovery = Discovery(status=503)
    with running_app(discovery) as client:
        assert oidc_check(client).startswith("pending: ")
        assert_pending_503(_management_request(client))
        assert FakeVerifier.instances == []

        discovery.status = 200
        wait_for(lambda: oidc_check(client) == "ok")

        response = _management_request(client)
        assert response.status_code != 503
        assert FakeVerifier.instances[-1].management_calls == [GOOD_TOKEN]


def test_hybrid_4xx_is_not_fatal_and_basic_auth_mcp_is_served(hybrid_env):
    """AC-17: a 4xx in the foreground burst is reported, not fatal."""
    discovery = Discovery(status=404)
    with running_app(discovery) as client:
        check = oidc_check(client)
        assert check.startswith("error: ")
        assert "HTTP 404" in check
        assert gauge("error") == 1
        assert_pending_503(_management_request(client))
        response = _basic_mcp_request(client)
        assert response.status_code == 200, response.text
        assert "serverInfo" in response.text


# --- The retry loop itself --------------------------------------------------


def _failing(times: int, exc: Exception) -> tuple[Callable, dict]:
    calls = {"n": 0}

    async def attempt() -> str:
        calls["n"] += 1
        if calls["n"] <= times:
            raise exc
        return "done"

    return attempt, calls


def _status_error(status: int) -> httpx2.HTTPStatusError:
    request = httpx2.Request("GET", DISCOVERY_URL)
    return httpx2.HTTPStatusError(
        "boom", request=request, response=httpx2.Response(status, request=request)
    )


async def test_one_warning_per_failed_attempt_and_one_info_on_success(caplog):
    """AC-10."""
    setup = OidcSetup(DISCOVERY_URL)
    attempt, _ = _failing(3, _status_error(503))
    with caplog.at_level(logging.INFO, logger=oidc_setup_module.__name__):
        result = await run_oidc_setup_attempts(
            setup,
            attempt,
            backoff_base=0,
            backoff_max=0,
            max_attempts=None,
            fatal_errors=False,
        )
    assert result == "done"
    records = [r for r in caplog.records if r.name == oidc_setup_module.__name__]
    warnings = [r for r in records if r.levelno == logging.WARNING]
    infos = [r for r in records if r.levelno == logging.INFO]
    assert len(warnings) == 3
    assert all("retrying in" in r.getMessage() for r in warnings)
    assert all("HTTP 503" in r.getMessage() for r in warnings)
    assert len(infos) == 1
    assert "after 4 attempts" in infos[0].getMessage()
    assert setup.ready


async def test_burst_hands_off_after_max_attempts():
    setup = OidcSetup(DISCOVERY_URL)
    attempt, calls = _failing(10, httpx2.ConnectError("down"))
    result = await run_oidc_setup_attempts(
        setup,
        attempt,
        backoff_base=0,
        backoff_max=0,
        max_attempts=3,
        fatal_errors=True,
    )
    assert result is None
    assert calls["n"] == 3
    assert setup.state == "pending"
    assert "ConnectError" in setup.readiness_detail()


async def test_burst_raises_config_error_when_fatal():
    setup = OidcSetup(DISCOVERY_URL)
    attempt, _ = _failing(1, KeyError("issuer"))
    with pytest.raises(KeyError):
        await run_oidc_setup_attempts(
            setup,
            attempt,
            backoff_base=0,
            backoff_max=0,
            max_attempts=3,
            fatal_errors=True,
        )


async def test_background_retries_config_error_then_succeeds():
    setup = OidcSetup(DISCOVERY_URL)
    attempt, calls = _failing(2, KeyError("issuer"))
    await run_oidc_setup_attempts(
        setup,
        attempt,
        backoff_base=0,
        backoff_max=0,
        max_attempts=None,
        fatal_errors=False,
    )
    assert calls["n"] == 3
    assert setup.ready


@pytest.mark.parametrize(
    ("path", "guard_mcp", "expected"),
    [
        ("/mcp", True, True),
        ("/mcp", False, False),
        ("/app/", True, False),
        ("/oauth/token", False, True),
        ("/.well-known/oauth-protected-resource/mcp", False, True),
        ("/api/v1/scopes", False, True),
        ("/api/v1/status", True, False),
        ("/api/v1/vector-sync/status", True, False),
        ("/health/ready", True, False),
        ("/mcpx", True, False),
    ],
)
def test_path_needs_setup(path, guard_mcp, expected):
    assert path_needs_setup(path, guard_mcp=guard_mcp) is expected
