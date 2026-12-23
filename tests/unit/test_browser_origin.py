"""Browser access to /mcp: Origin check and CORS defaults.

In single-user BasicAuth mode /mcp has no client authentication, so a web page
that can make the browser call it can use every tool. The default must refuse
any request carrying an Origin, and CORS must not hand out credentials to any
origin. Clients that send no Origin (CLI, server-side) are unaffected.
"""

import pytest
from starlette.testclient import TestClient

from nextcloud_mcp_server.app import _origin_allowed, get_app
from nextcloud_mcp_server.config import _reload_config

pytestmark = pytest.mark.unit

INITIALIZE = {
    "jsonrpc": "2.0",
    "id": 1,
    "method": "initialize",
    "params": {
        "protocolVersion": "2025-06-18",
        "capabilities": {},
        "clientInfo": {"name": "x", "version": "0"},
    },
}
INSPECTOR = "http://localhost:6274"


@pytest.fixture
def client(monkeypatch):
    def build(**env: str) -> TestClient:
        monkeypatch.setenv("NEXTCLOUD_HOST", "http://nextcloud.invalid")
        monkeypatch.setenv("NEXTCLOUD_USERNAME", "user")
        monkeypatch.setenv("NEXTCLOUD_PASSWORD", "pass")
        for key in ("CORS_ALLOW_ORIGINS", "MCP_ALLOWED_ORIGINS"):
            monkeypatch.delenv(key, raising=False)
        for key, value in env.items():
            monkeypatch.setenv(key, value)
        _reload_config()
        # No `with`: skip the lifespan, which would dial Nextcloud.
        return TestClient(get_app(), raise_server_exceptions=False)

    yield build
    monkeypatch.undo()
    _reload_config()


def _post(client: TestClient, origin: str | None):
    headers = {"accept": "application/json, text/event-stream"}
    if origin:
        headers["origin"] = origin
    return client.post("/mcp", json=INITIALIZE, headers=headers)


def _preflight(client: TestClient, origin: str):
    return client.options(
        "/mcp",
        headers={
            "origin": origin,
            "access-control-request-method": "POST",
            "access-control-request-headers": "content-type, mcp-session-id",
        },
    )


@pytest.mark.parametrize("origin", ["null", "https://evil.example", INSPECTOR])
def test_default_refuses_any_browser_origin(client, origin):
    c = client()
    assert _post(c, origin).status_code == 403
    assert "access-control-allow-origin" not in _preflight(c, origin).headers


def test_default_lets_clients_without_origin_through(client):
    """The lifespan is skipped, so the MCP layer may fail; only the gate is under test."""
    assert _post(client(), None).status_code != 403


@pytest.mark.parametrize("setting", ["CORS_ALLOW_ORIGINS", "MCP_ALLOWED_ORIGINS"])
def test_listed_origin_is_allowed(client, setting):
    c = client(**{setting: INSPECTOR})
    assert _post(c, INSPECTOR).status_code != 403
    assert _post(c, "https://evil.example").status_code == 403


def test_listed_cors_origin_gets_credentials_and_only_needed_headers(client):
    response = _preflight(client(CORS_ALLOW_ORIGINS=INSPECTOR), INSPECTOR)
    assert response.headers["access-control-allow-origin"] == INSPECTOR
    assert response.headers["access-control-allow-credentials"] == "true"

    exposed = _post(client(CORS_ALLOW_ORIGINS=INSPECTOR), INSPECTOR).headers.get(
        "access-control-expose-headers", ""
    )
    assert "*" not in exposed


def test_wildcard_cors_never_carries_credentials(client):
    response = _preflight(client(CORS_ALLOW_ORIGINS="*"), "https://evil.example")
    assert "access-control-allow-credentials" not in response.headers


@pytest.mark.parametrize(
    ("origin", "allowed", "expected"),
    [
        (INSPECTOR, [INSPECTOR], True),
        ("http://localhost:5173", ["http://localhost:*"], True),
        ("http://localhost.evil.example", ["http://localhost:*"], False),
        ("http://localhost:6274", ["https://localhost:*"], False),
        ("https://evil.example", ["*"], True),
        ("https://evil.example", [], False),
        ("null", [INSPECTOR], False),
    ],
)
def test_origin_allowed(origin, allowed, expected):
    assert _origin_allowed(origin, allowed) is expected
