"""``MCP_DEPLOYMENT_MODE=login_flow_stateless`` (ADR-045): configuration,
``get_app`` wiring, and that nothing touches the filesystem."""

import os
from typing import Any

import pytest
from cryptography.fernet import Fernet
from starlette.testclient import TestClient

from nextcloud_mcp_server.auth import client_registry as registry_mod
from nextcloud_mcp_server.auth import stateless_routes
from nextcloud_mcp_server.auth.storage import RefreshTokenStorage
from nextcloud_mcp_server.config import Settings, _reload_config
from nextcloud_mcp_server.config_validators import AuthMode, validate_configuration

pytestmark = pytest.mark.unit

KEY = Fernet.generate_key().decode()
MCP = "https://mcp.example.test"


def _settings(**overrides) -> Settings:
    values: dict[str, Any] = {
        "nextcloud_host": "http://nc.test",
        "nextcloud_mcp_server_url": MCP,
        "token_encryption_key": KEY,
        "deployment_mode": "login_flow_stateless",
        **overrides,
    }
    return Settings(**values)


@pytest.fixture
def clients(monkeypatch):
    monkeypatch.setenv("ALLOWED_MCP_CLIENTS", "claude-code")
    _reload_config()


def test_mode_is_detected_and_flag_derived(clients):
    settings = _settings()

    mode, errors = validate_configuration(settings)

    assert mode == AuthMode.LOGIN_FLOW_STATELESS
    assert errors == []
    assert settings.enable_login_flow_stateless is True
    assert settings.enable_login_flow is False
    assert settings.enable_multi_user_basic_auth is False


@pytest.mark.parametrize(
    "missing", ["nextcloud_host", "nextcloud_mcp_server_url", "token_encryption_key"]
)
def test_required(clients, missing):
    _, errors = validate_configuration(_settings(**{missing: None}))

    assert any(missing.upper() in err for err in errors)


@pytest.mark.parametrize(
    ("field", "value"),
    [
        ("nextcloud_username", "admin"),
        ("nextcloud_password", "secret"),
        ("token_storage_db", "/data/tokens.db"),
        ("vector_sync_enabled", True),
        ("enable_offline_access", True),
        ("webhook_secret", "s"),
        ("oidc_client_id", "c"),
        ("oidc_client_secret", "s"),
        ("oidc_discovery_url", "http://nc.test/.well-known/openid-configuration"),
    ],
)
def test_forbidden(clients, field, value):
    _, errors = validate_configuration(_settings(**{field: value}))

    assert any("Forbidden" in err and field.upper() in err for err in errors)


@pytest.mark.parametrize(
    ("env", "fragment"),
    [
        ({"DATABASE_URL": "postgresql://x"}, "DATABASE_URL"),
        ({"ENABLE_DCR": "true"}, "ENABLE_DCR"),
    ],
)
def test_forbidden_storage_switches(clients, monkeypatch, env, fragment):
    for key, value in env.items():
        monkeypatch.setenv(key, value)
    _reload_config()

    _, errors = validate_configuration(_settings())

    assert any(fragment in err for err in errors)


def test_requires_allowed_clients_or_cimd(monkeypatch):
    monkeypatch.delenv("ALLOWED_MCP_CLIENTS", raising=False)
    monkeypatch.delenv("CIMD_ALLOWED_HOSTS", raising=False)
    _reload_config()

    _, errors = validate_configuration(_settings())

    assert any("ALLOWED_MCP_CLIENTS" in err for err in errors)


def test_cimd_alone_is_enough(monkeypatch):
    monkeypatch.delenv("ALLOWED_MCP_CLIENTS", raising=False)
    monkeypatch.setenv("CIMD_ALLOWED_HOSTS", "claude.ai")
    _reload_config()

    _, errors = validate_configuration(_settings())

    assert errors == []


def test_invalid_encryption_key(clients):
    _, errors = validate_configuration(_settings(token_encryption_key="not-a-key"))

    assert any("Fernet" in err for err in errors)


def test_unknown_upstream(clients):
    _, errors = validate_configuration(_settings(stateless_upstream="ldap"))

    assert any("MCP_STATELESS_UPSTREAM" in err for err in errors)


def test_nc_oauth2_needs_client_credentials(clients):
    _, errors = validate_configuration(_settings(stateless_upstream="nc_oauth2"))

    assert any("NC_OAUTH2_CLIENT_ID" in err for err in errors)

    _, errors = validate_configuration(
        _settings(
            stateless_upstream="nc_oauth2",
            nc_oauth2_client_id="id",
            nc_oauth2_client_secret="secret",
        )
    )
    assert errors == []


def test_env_vars_reach_settings(monkeypatch):
    monkeypatch.setenv("MCP_DEPLOYMENT_MODE", "login_flow_stateless")
    monkeypatch.setenv("MCP_STATELESS_UPSTREAM", "nc_oauth2")
    monkeypatch.setenv("STATELESS_ACCESS_TOKEN_TTL", "600")
    monkeypatch.setenv("NC_OAUTH2_CLIENT_ID", "id")
    _reload_config()

    from nextcloud_mcp_server.config import get_settings  # noqa: PLC0415

    settings = get_settings()
    assert settings.stateless_upstream == "nc_oauth2"
    assert settings.stateless_access_token_ttl == 600
    assert settings.nc_oauth2_client_id == "id"
    assert settings.enable_login_flow_stateless is True


# ── get_app wiring ────────────────────────────────────────────────────────


@pytest.fixture
def stateless_env(monkeypatch, tmp_path):
    monkeypatch.setenv("MCP_DEPLOYMENT_MODE", "login_flow_stateless")
    monkeypatch.setenv("NEXTCLOUD_HOST", "http://nextcloud.invalid")
    monkeypatch.setenv("NEXTCLOUD_MCP_SERVER_URL", MCP)
    monkeypatch.setenv("TOKEN_ENCRYPTION_KEY", KEY)
    monkeypatch.setenv("ALLOWED_MCP_CLIENTS", "claude-code")
    for key in ("NEXTCLOUD_USERNAME", "NEXTCLOUD_PASSWORD", "TOKEN_STORAGE_DB"):
        monkeypatch.delenv(key, raising=False)
    _reload_config()
    registry_mod._registry = None
    yield
    stateless_routes.install_facade(None)
    registry_mod._registry = None


def test_get_app_mounts_the_facade_and_nothing_stateful(stateless_env):
    from nextcloud_mcp_server.app import get_app  # noqa: PLC0415

    app = get_app()
    # No `with`: skip the lifespan, which would dial Nextcloud.
    client = TestClient(app, raise_server_exceptions=False, follow_redirects=False)

    metadata = client.get("/.well-known/oauth-authorization-server").json()
    assert metadata["issuer"] == MCP
    assert metadata["revocation_endpoint"] == f"{MCP}/oauth/revoke"
    assert "registration_endpoint" not in metadata
    assert "notes.read" in metadata["scopes_supported"]

    prm = client.get("/.well-known/oauth-protected-resource/mcp").json()
    assert prm["resource"] == f"{MCP}/mcp"
    assert prm["authorization_servers"] == [MCP]

    # Storage-backed routes are not mounted.
    for path in ("/oauth/register", "/oauth/login", "/oauth/authorize-nextcloud"):
        assert client.post(path).status_code in (404, 405), path
    assert client.get("/app/").status_code == 404
    assert client.get("/api/v1/users/alice/session").status_code == 404

    # /mcp needs a sealed token.
    unauthenticated = client.post("/mcp", json={})
    assert unauthenticated.status_code == 401
    assert "resource_metadata" in unauthenticated.headers["www-authenticate"]
    forged = client.post("/mcp", json={}, headers={"Authorization": "Bearer forged"})
    assert forged.status_code == 401

    status = client.get("/api/v1/status").json()
    assert status["auth_mode"] == "login_flow_stateless"


def test_get_app_and_lifespan_write_nothing(stateless_env, monkeypatch, tmp_path):
    """Start the full lifespan in an empty, read-only working directory: the
    mode must not create a database or any other file."""
    from nextcloud_mcp_server.app import get_app  # noqa: PLC0415

    workdir = tmp_path / "ro"
    workdir.mkdir()
    monkeypatch.chdir(workdir)
    workdir.chmod(0o555)
    opened_for_write: list[str] = []
    real_open = open

    def guarded_open(file, mode="r", *args, **kwargs):
        if any(flag in mode for flag in "wax+"):
            opened_for_write.append(str(file))
        return real_open(file, mode, *args, **kwargs)

    monkeypatch.setattr("builtins.open", guarded_open)

    def no_storage(*args, **kwargs):
        raise AssertionError("stateless mode touched RefreshTokenStorage")

    monkeypatch.setattr(RefreshTokenStorage, "__init__", no_storage)
    monkeypatch.setattr(RefreshTokenStorage, "initialize", no_storage)
    try:
        app = get_app()
        with TestClient(app, raise_server_exceptions=True) as client:
            assert client.get("/health/live").json()["mode"] == "oauth"
    finally:
        workdir.chmod(0o755)

    assert os.listdir(workdir) == []
    assert not any(
        path.endswith((".db", ".sqlite", ".sqlite3")) for path in opened_for_write
    ), opened_for_write
