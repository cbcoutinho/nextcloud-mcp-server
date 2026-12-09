"""
Unit tests for Management API status endpoint.

Tests the /api/v1/status endpoint focusing on:
- OIDC config availability in different auth modes
- Hybrid mode (multi_user_basic + enable_offline_access) returning OIDC config
- OAuth mode returning OIDC config
- Non-OAuth modes NOT returning OIDC config
"""

from unittest.mock import MagicMock, patch

import pytest
from starlette.applications import Starlette
from starlette.routing import Route
from starlette.testclient import TestClient

from nextcloud_mcp_server.api.management import get_server_status
from nextcloud_mcp_server.config_validators import AuthMode

pytestmark = pytest.mark.unit


def create_test_app():
    """Create a test Starlette app with the status endpoint."""
    return Starlette(
        routes=[
            Route("/api/v1/status", get_server_status, methods=["GET"]),
        ]
    )


def create_mock_settings(
    enable_multi_user_basic: bool = False,
    enable_offline_access: bool = False,
    oidc_discovery_url: str | None = None,
    oidc_issuer: str | None = None,
    vector_sync_enabled: bool = False,
    webhook_secret: str | None = None,
    nextcloud_url: str = "http://localhost",
    mcp_client_id: str | None = None,
    mcp_client_secret: str | None = None,
):
    """Create mock settings with specified auth configuration."""
    settings = MagicMock()
    settings.enable_multi_user_basic_auth = enable_multi_user_basic
    settings.enable_offline_access = enable_offline_access
    settings.oidc_discovery_url = oidc_discovery_url
    settings.oidc_issuer = oidc_issuer
    settings.vector_sync_enabled = vector_sync_enabled
    # Explicit so bool(settings.webhook_secret) is deterministic (a bare
    # MagicMock attribute is truthy, which would always report webhooks on).
    settings.webhook_secret = webhook_secret
    settings.nextcloud_url = nextcloud_url
    settings.mcp_client_id = mcp_client_id
    settings.mcp_client_secret = mcp_client_secret
    return settings


class TestStatusEndpointOidcConfig:
    """Tests for OIDC configuration in status endpoint."""

    def test_hybrid_mode_returns_oidc_config(self):
        """Test that hybrid mode (multi_user_basic + offline_access) returns OIDC config."""
        mock_settings = create_mock_settings(
            enable_multi_user_basic=True,
            enable_offline_access=True,
            oidc_discovery_url="http://keycloak/.well-known/openid-configuration",
            oidc_issuer="http://keycloak/realms/test",
        )

        # get_settings and detect_auth_mode are imported inside the function
        with (
            patch(
                "nextcloud_mcp_server.api.management.get_settings",
                return_value=mock_settings,
            ),
            patch(
                "nextcloud_mcp_server.api.management.detect_auth_mode",
                return_value=AuthMode.MULTI_USER_BASIC,
            ),
        ):
            app = create_test_app()
            client = TestClient(app)
            response = client.get("/api/v1/status")

            assert response.status_code == 200
            data = response.json()

            # Verify auth mode
            assert data["auth_mode"] == "multi_user_basic"
            assert data["supports_app_passwords"] is True

            # Verify OIDC config is present (key feature for hybrid mode)
            assert "oidc" in data
            assert (
                data["oidc"]["discovery_url"]
                == "http://keycloak/.well-known/openid-configuration"
            )
            assert data["oidc"]["issuer"] == "http://keycloak/realms/test"

    def test_hybrid_mode_without_oidc_settings_no_oidc_key(self):
        """Test that hybrid mode without OIDC settings doesn't include empty oidc key."""
        mock_settings = create_mock_settings(
            enable_multi_user_basic=True,
            enable_offline_access=True,
            oidc_discovery_url=None,
            oidc_issuer=None,
        )

        with (
            patch(
                "nextcloud_mcp_server.api.management.get_settings",
                return_value=mock_settings,
            ),
            patch(
                "nextcloud_mcp_server.api.management.detect_auth_mode",
                return_value=AuthMode.MULTI_USER_BASIC,
            ),
        ):
            app = create_test_app()
            client = TestClient(app)
            response = client.get("/api/v1/status")

            assert response.status_code == 200
            data = response.json()

            # OIDC key should NOT be present if no OIDC settings configured
            assert "oidc" not in data

    def test_multi_user_basic_without_offline_access_no_oidc(self):
        """Test that multi_user_basic WITHOUT offline_access doesn't return OIDC config."""
        mock_settings = create_mock_settings(
            enable_multi_user_basic=True,
            enable_offline_access=False,  # Key difference: no offline access
            oidc_discovery_url="http://keycloak/.well-known/openid-configuration",
            oidc_issuer="http://keycloak/realms/test",
        )

        with (
            patch(
                "nextcloud_mcp_server.api.management.get_settings",
                return_value=mock_settings,
            ),
            patch(
                "nextcloud_mcp_server.api.management.detect_auth_mode",
                return_value=AuthMode.MULTI_USER_BASIC,
            ),
        ):
            app = create_test_app()
            client = TestClient(app)
            response = client.get("/api/v1/status")

            assert response.status_code == 200
            data = response.json()

            # Verify auth mode
            assert data["auth_mode"] == "multi_user_basic"
            assert data["supports_app_passwords"] is False

            # OIDC config should NOT be present (not hybrid mode)
            assert "oidc" not in data

    def test_oauth_mode_returns_oidc_config(self):
        """Test that OAuth mode returns OIDC config."""
        mock_settings = create_mock_settings(
            enable_multi_user_basic=False,
            enable_offline_access=True,
            oidc_discovery_url="http://nextcloud/.well-known/openid-configuration",
            oidc_issuer="http://nextcloud",
        )

        with (
            patch(
                "nextcloud_mcp_server.api.management.get_settings",
                return_value=mock_settings,
            ),
            patch(
                "nextcloud_mcp_server.api.management.detect_auth_mode",
                return_value=AuthMode.LOGIN_FLOW,
            ),
        ):
            app = create_test_app()
            client = TestClient(app)
            response = client.get("/api/v1/status")

            assert response.status_code == 200
            data = response.json()

            # Verify auth mode
            assert data["auth_mode"] == "oauth"

            # Verify OIDC config is present
            assert "oidc" in data
            assert (
                data["oidc"]["discovery_url"]
                == "http://nextcloud/.well-known/openid-configuration"
            )

    def test_single_user_basic_no_oidc(self):
        """Test that single-user BasicAuth mode doesn't return OIDC config."""
        mock_settings = create_mock_settings(
            enable_multi_user_basic=False,
            enable_offline_access=False,
            oidc_discovery_url="http://keycloak/.well-known/openid-configuration",
            oidc_issuer="http://keycloak/realms/test",
        )

        with (
            patch(
                "nextcloud_mcp_server.api.management.get_settings",
                return_value=mock_settings,
            ),
            patch(
                "nextcloud_mcp_server.api.management.detect_auth_mode",
                return_value=AuthMode.SINGLE_USER_BASIC,
            ),
        ):
            app = create_test_app()
            client = TestClient(app)
            response = client.get("/api/v1/status")

            assert response.status_code == 200
            data = response.json()

            # Verify auth mode
            assert data["auth_mode"] == "basic"

            # OIDC config should NOT be present
            assert "oidc" not in data
            # supports_app_passwords should NOT be present (only for multi_user_basic)
            assert "supports_app_passwords" not in data

    def test_oidc_partial_config_only_discovery_url(self):
        """Test OIDC config with only discovery URL set."""
        mock_settings = create_mock_settings(
            enable_multi_user_basic=True,
            enable_offline_access=True,
            oidc_discovery_url="http://keycloak/.well-known/openid-configuration",
            oidc_issuer=None,  # Only discovery URL
        )

        with (
            patch(
                "nextcloud_mcp_server.api.management.get_settings",
                return_value=mock_settings,
            ),
            patch(
                "nextcloud_mcp_server.api.management.detect_auth_mode",
                return_value=AuthMode.MULTI_USER_BASIC,
            ),
        ):
            app = create_test_app()
            client = TestClient(app)
            response = client.get("/api/v1/status")

            assert response.status_code == 200
            data = response.json()

            assert "oidc" in data
            assert (
                data["oidc"]["discovery_url"]
                == "http://keycloak/.well-known/openid-configuration"
            )
            assert "issuer" not in data["oidc"]

    def test_oidc_partial_config_only_issuer(self):
        """Test OIDC config with only issuer set."""
        mock_settings = create_mock_settings(
            enable_multi_user_basic=True,
            enable_offline_access=True,
            oidc_discovery_url=None,  # Only issuer
            oidc_issuer="http://keycloak/realms/test",
        )

        with (
            patch(
                "nextcloud_mcp_server.api.management.get_settings",
                return_value=mock_settings,
            ),
            patch(
                "nextcloud_mcp_server.api.management.detect_auth_mode",
                return_value=AuthMode.MULTI_USER_BASIC,
            ),
        ):
            app = create_test_app()
            client = TestClient(app)
            response = client.get("/api/v1/status")

            assert response.status_code == 200
            data = response.json()

            assert "oidc" in data
            assert "discovery_url" not in data["oidc"]
            assert data["oidc"]["issuer"] == "http://keycloak/realms/test"


class TestStatusEndpointBasicResponse:
    """Tests for basic status endpoint response fields."""

    def test_status_includes_version(self):
        """Test that status endpoint includes version."""
        mock_settings = create_mock_settings()

        with (
            patch(
                "nextcloud_mcp_server.api.management.get_settings",
                return_value=mock_settings,
            ),
            patch(
                "nextcloud_mcp_server.api.management.detect_auth_mode",
                return_value=AuthMode.SINGLE_USER_BASIC,
            ),
        ):
            app = create_test_app()
            client = TestClient(app)
            response = client.get("/api/v1/status")

            assert response.status_code == 200
            data = response.json()

            assert "version" in data
            assert "uptime_seconds" in data
            assert "management_api_version" in data
            assert data["management_api_version"] == "1.0"

    def test_status_includes_vector_sync_enabled(self):
        """Test that status endpoint includes vector_sync_enabled."""
        mock_settings = create_mock_settings(vector_sync_enabled=True)

        with (
            patch(
                "nextcloud_mcp_server.api.management.get_settings",
                return_value=mock_settings,
            ),
            patch(
                "nextcloud_mcp_server.api.management.detect_auth_mode",
                return_value=AuthMode.SINGLE_USER_BASIC,
            ),
        ):
            app = create_test_app()
            client = TestClient(app)
            response = client.get("/api/v1/status")

            assert response.status_code == 200
            data = response.json()

            assert data["vector_sync_enabled"] is True

    def test_status_reports_webhooks_enabled_when_secret_set(self):
        """webhooks_enabled is True when WEBHOOK_SECRET is configured."""
        mock_settings = create_mock_settings(webhook_secret="supersecret")

        with (
            patch(
                "nextcloud_mcp_server.api.management.get_settings",
                return_value=mock_settings,
            ),
            patch(
                "nextcloud_mcp_server.api.management.detect_auth_mode",
                return_value=AuthMode.SINGLE_USER_BASIC,
            ),
        ):
            app = create_test_app()
            client = TestClient(app)
            response = client.get("/api/v1/status")

            assert response.status_code == 200
            assert response.json()["webhooks_enabled"] is True

    def test_status_reports_webhooks_disabled_when_secret_unset(self):
        """webhooks_enabled is False when WEBHOOK_SECRET is unset (default).

        Security (GHSA-8vh3-g2qg-2h2c): the receiver route is not mounted
        without a secret, so the Astrolabe UI can surface webhooks as off."""
        mock_settings = create_mock_settings(webhook_secret=None)

        with (
            patch(
                "nextcloud_mcp_server.api.management.get_settings",
                return_value=mock_settings,
            ),
            patch(
                "nextcloud_mcp_server.api.management.detect_auth_mode",
                return_value=AuthMode.SINGLE_USER_BASIC,
            ),
        ):
            app = create_test_app()
            client = TestClient(app)
            response = client.get("/api/v1/status")

            assert response.status_code == 200
            assert response.json()["webhooks_enabled"] is False


class TestSupportedSearchTypesHelper:
    """Pure helper: supported_search_types(settings).

    Per-document index mode replaced the old global keyword switch: the
    collection is always dense-capable, so when vector sync is on the server
    advertises all three algorithms; keyword-only documents simply contribute to
    ``bm25``/``hybrid`` via their sparse vector.
    """

    def test_vector_sync_disabled_is_empty(self):
        from nextcloud_mcp_server.api.management import supported_search_types

        s = create_mock_settings(vector_sync_enabled=False)
        assert supported_search_types(s) == []

    def test_vector_sync_enabled_advertises_all_three(self):
        from nextcloud_mcp_server.api.management import supported_search_types

        s = create_mock_settings(vector_sync_enabled=True)
        assert supported_search_types(s) == ["semantic", "bm25", "hybrid", "exact"]


class TestSelectSearchAlgorithm:
    """select_search_algorithm backs the search endpoints (ADR-030): an absent
    algorithm defaults gracefully across modes, an explicit supported algorithm
    passes through, and an explicit unsupported one raises UnsupportedSearchType
    (→ 422)."""

    def test_none_defaults_gracefully_in_hybrid(self):
        from nextcloud_mcp_server.api.management import select_search_algorithm

        s = create_mock_settings(vector_sync_enabled=True)
        # No explicit algorithm → historical "hybrid" default.
        assert select_search_algorithm(None, s) == "hybrid"

    def test_none_defaults_to_hybrid_when_vector_sync_off(self):
        from nextcloud_mcp_server.api.management import select_search_algorithm

        # supported_search_types == [] ⇒ preserve the prior "hybrid" default.
        s = create_mock_settings(vector_sync_enabled=False)
        assert select_search_algorithm(None, s) == "hybrid"

    def test_explicit_supported_passes_through(self):
        from nextcloud_mcp_server.api.management import select_search_algorithm

        s = create_mock_settings(vector_sync_enabled=True)
        for algo in ("semantic", "bm25", "hybrid"):
            assert select_search_algorithm(algo, s) == algo

    def test_explicit_algorithm_rejected_when_vector_sync_off(self):
        from nextcloud_mcp_server.api.management import (
            UnsupportedSearchType,
            select_search_algorithm,
        )

        # Vector sync off ⇒ supported is empty ⇒ every explicit algorithm is a
        # hard, self-correcting 422 (no Qdrant-backed search exists to serve).
        s = create_mock_settings(vector_sync_enabled=False)
        for algo in ("semantic", "bm25", "hybrid"):
            with pytest.raises(UnsupportedSearchType) as excinfo:
                select_search_algorithm(algo, s)
            # Error carries the request + advertised set for a self-correcting 422.
            assert excinfo.value.requested == algo
            assert excinfo.value.supported == []

    def test_explicit_unknown_algorithm_raises(self):
        from nextcloud_mcp_server.api.management import (
            UnsupportedSearchType,
            select_search_algorithm,
        )

        s = create_mock_settings(vector_sync_enabled=True)
        # Unknown values are a client bug — fail loud rather than coerce.
        with pytest.raises(UnsupportedSearchType):
            select_search_algorithm("nonsense", s)


class TestStatusEndpointSearchTypes:
    """The /api/v1/status response advertises supported_search_types so the
    astrolabe UI can gate its query-type picker (ADR-030)."""

    def _get_status(self, mock_settings):
        with (
            patch(
                "nextcloud_mcp_server.api.management.get_settings",
                return_value=mock_settings,
            ),
            patch(
                "nextcloud_mcp_server.api.management.detect_auth_mode",
                return_value=AuthMode.SINGLE_USER_BASIC,
            ),
        ):
            client = TestClient(create_test_app())
            response = client.get("/api/v1/status")
        assert response.status_code == 200
        return response.json()

    def test_vector_sync_on_advertises_all_three(self):
        data = self._get_status(create_mock_settings(vector_sync_enabled=True))
        assert data["supported_search_types"] == ["semantic", "bm25", "hybrid", "exact"]

    def test_vector_sync_off(self):
        data = self._get_status(create_mock_settings(vector_sync_enabled=False))
        assert data["supported_search_types"] == []


@pytest.mark.parametrize(
    "rerank_enabled,gateway_url,rerank_url,expected",
    [
        (True, "https://gw.example", None, True),
        (False, "https://gw.example", None, False),
        # Enabled with nowhere to send the request cannot actually serve a
        # rerank, so the capability must not be advertised — Settings.__post_init__
        # rejects this combination at startup, but the endpoint must not depend
        # on that.
        (True, "", None, False),
        # A direct rerank endpoint is a full deployment on its own; no gateway
        # is involved (discussion #1354).
        (True, "", "http://infinity:7997/rerank", True),
        (False, "", "http://infinity:7997/rerank", False),
    ],
)
def test_status_advertises_rerank_capability(
    rerank_enabled, gateway_url, rerank_url, expected
):
    """Clients gate their UI on this rather than sending `rerank: true` and
    handling the 422 — the same reason supported_search_types is advertised.

    Always present (never absent) so a client can distinguish "server says no"
    from "server too old to know about reranking".
    """
    settings = create_mock_settings(vector_sync_enabled=True)
    settings.search_rerank_enabled = rerank_enabled
    settings.embedding_gateway_url = gateway_url
    settings.search_rerank_url = rerank_url

    with (
        patch(
            "nextcloud_mcp_server.api.management.get_settings", return_value=settings
        ),
        patch(
            "nextcloud_mcp_server.api.management.detect_auth_mode",
            return_value=AuthMode.SINGLE_USER_BASIC,
        ),
    ):
        response = TestClient(create_test_app()).get("/api/v1/status")

    assert response.status_code == 200
    assert response.json()["rerank_available"] is expected


@pytest.mark.parametrize(
    "mode,offline_access,sar_enabled,vector_sync,gateway_url,expected",
    [
        (AuthMode.LOGIN_FLOW, False, True, True, "https://gw.example", True),
        (AuthMode.MULTI_USER_BASIC, True, True, True, "https://gw.example", True),
        # Opt-in: a deployment with everything SAR needs still does not serve it
        # unless SAR_ENABLED is set.
        (AuthMode.LOGIN_FLOW, False, False, True, "https://gw.example", False),
        # The route is authenticated: not served in single-user mode.
        (AuthMode.SINGLE_USER_BASIC, False, True, True, "https://gw.example", False),
        # Enabled without the gateway or the index fails startup instead
        # (test_redaction.py::test_sar_enabled_without_what_it_needs_fails).
    ],
)
def test_status_advertises_sar_export_capability(
    mode, offline_access, sar_enabled, vector_sync, gateway_url, expected
):
    """Astrolabe gates its SAR export UI on this (ADR-040). Always present."""
    from nextcloud_mcp_server.sar_plugin import SarSettings  # noqa: PLC0415

    settings = create_mock_settings(vector_sync_enabled=vector_sync)
    settings.embedding_gateway_url = gateway_url
    settings.enable_offline_access = offline_access

    with (
        patch(
            "nextcloud_mcp_server.api.management.get_settings", return_value=settings
        ),
        patch(
            "nextcloud_mcp_server.api.management.detect_auth_mode",
            return_value=mode,
        ),
        patch(
            "nextcloud_mcp_server.sar_plugin.sar_settings",
            return_value=SarSettings(sar_enabled=sar_enabled),
        ),
    ):
        response = TestClient(create_test_app()).get("/api/v1/status")

    assert response.status_code == 200
    assert response.json()["sar_available"] is expected


@pytest.mark.parametrize(
    ("mode", "offline_access", "available", "expected"),
    [
        (AuthMode.LOGIN_FLOW, False, True, True),
        (AuthMode.LOGIN_FLOW, False, False, False),
        # Plugin routes mount with the authenticated management API only.
        (AuthMode.SINGLE_USER_BASIC, False, True, False),
    ],
)
def test_status_reports_each_installed_plugin(
    mode, offline_access, available, expected
):
    """Every installed plugin gets a ``<name>_available`` key (ADR-040's
    ``sar_available`` is one), present even when false."""
    from nextcloud_mcp_server.plugins import Plugin  # noqa: PLC0415

    fake = Plugin(
        name="fake",
        available=lambda settings: available,
        register_tools=lambda mcp: None,
    )
    settings = create_mock_settings()
    settings.enable_offline_access = offline_access

    with (
        patch(
            "nextcloud_mcp_server.api.management.get_settings", return_value=settings
        ),
        patch(
            "nextcloud_mcp_server.api.management.detect_auth_mode",
            return_value=mode,
        ),
        patch(
            "nextcloud_mcp_server.api.management.load_plugins",
            return_value=(fake,),
        ),
    ):
        response = TestClient(create_test_app()).get("/api/v1/status")

    assert response.status_code == 200
    assert response.json()["fake_available"] is expected


def test_status_survives_a_plugin_whose_available_raises():
    """Astrolabe polls /api/v1/status; one faulty plugin reports unavailable
    instead of turning the whole response into a 500."""
    from nextcloud_mcp_server.plugins import Plugin  # noqa: PLC0415

    def boom(settings):
        raise RuntimeError("misconfigured")

    faulty = Plugin(name="faulty", available=boom, register_tools=lambda mcp: None)

    with (
        patch(
            "nextcloud_mcp_server.api.management.get_settings",
            return_value=create_mock_settings(),
        ),
        patch(
            "nextcloud_mcp_server.api.management.detect_auth_mode",
            return_value=AuthMode.LOGIN_FLOW,
        ),
        patch(
            "nextcloud_mcp_server.api.management.load_plugins",
            return_value=(faulty,),
        ),
    ):
        response = TestClient(create_test_app()).get("/api/v1/status")

    assert response.status_code == 200
    assert response.json()["faulty_available"] is False


@pytest.mark.parametrize(
    ("vector_sync", "ready", "expected"),
    [(True, True, True), (True, False, False), (False, True, False)],
)
def test_status_reports_the_effective_image_search_capability(
    vector_sync, ready, expected
):
    """ADR-042 §7: image_vector_ready, not the configured model, and always
    present so a client can tell "no" from "too old to know"."""
    settings = create_mock_settings(vector_sync_enabled=vector_sync)
    with (
        patch(
            "nextcloud_mcp_server.api.management.get_settings", return_value=settings
        ),
        patch(
            "nextcloud_mcp_server.api.management.detect_auth_mode",
            return_value=AuthMode.SINGLE_USER_BASIC,
        ),
        patch(
            "nextcloud_mcp_server.vector.qdrant_client.image_vector_ready",
            return_value=ready,
        ),
    ):
        response = TestClient(create_test_app()).get("/api/v1/status")

    assert response.json()["image_search"] is expected
