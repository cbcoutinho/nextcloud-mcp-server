"""With vector sync disabled, the search routes answer an explicit algorithm
with 422 ``unsupported_search_type`` (ADR-030) after the bearer check, and a
request without one with 404 before it.

Goes through the real ``validate_token_and_get_user`` with a fake verifier on
``app.state.oauth_context``, not a patched one."""

from unittest.mock import patch

import pytest
from starlette.applications import Starlette
from starlette.routing import Route
from starlette.testclient import TestClient

from nextcloud_mcp_server.api.visualization import unified_search, vector_search
from tests.support.provider_app import TEST_BEARER, FakeTokenVerifier, provider_settings

pytestmark = pytest.mark.unit

_PATHS = ["/api/v1/search", "/api/v1/vector-viz/search"]


@pytest.fixture
def client():
    settings = provider_settings(vector_sync_enabled=False)
    app = Starlette(
        routes=[
            Route("/api/v1/search", unified_search, methods=["POST"]),
            Route("/api/v1/vector-viz/search", vector_search, methods=["POST"]),
        ]
    )
    app.state.oauth_context = {"token_verifier": FakeTokenVerifier()}
    with (
        patch(
            "nextcloud_mcp_server.api.visualization.get_settings",
            return_value=settings,
        ),
        patch(
            "nextcloud_mcp_server.api.management.get_settings",
            return_value=settings,
        ),
        patch(
            "nextcloud_mcp_server.api.management._get_stored_scopes",
            return_value="all",
        ),
    ):
        yield TestClient(app)


def _auth(token: str = TEST_BEARER) -> dict[str, str]:
    return {"Authorization": f"Bearer {token}"}


@pytest.mark.parametrize("path", _PATHS)
def test_explicit_algorithm_is_unsupported(client, path):
    resp = client.post(
        path, json={"query": "budget", "algorithm": "semantic"}, headers=_auth()
    )
    assert resp.status_code == 422
    assert resp.json() == {
        "error": "unsupported_search_type",
        "requested": "semantic",
        "supported_search_types": [],
    }


@pytest.mark.parametrize("path", _PATHS)
def test_no_algorithm_is_still_404(client, path):
    resp = client.post(path, json={"query": "budget"}, headers=_auth())
    assert resp.status_code == 404


@pytest.mark.parametrize("path", _PATHS)
def test_no_algorithm_without_a_token_is_404(client, path):
    resp = client.post(path, json={"query": "budget"})
    assert resp.status_code == 404


@pytest.mark.parametrize("path", _PATHS)
def test_explicit_algorithm_with_a_rejected_token_is_401(client, path):
    resp = client.post(
        path,
        json={"query": "budget", "algorithm": "semantic"},
        headers=_auth("another-bearer"),
    )
    assert resp.status_code == 401
