"""
Unit tests for POST /api/v1/users/{user_id}/revoke.

Revoking also drops the token verifier's cached verification results for the
user, in a step whose failure does not undo the (already done) revoke.
"""

from unittest.mock import AsyncMock, MagicMock

import pytest
from starlette.applications import Starlette
from starlette.routing import Route
from starlette.testclient import TestClient

from nextcloud_mcp_server.api.management import revoke_user_access

pytestmark = pytest.mark.unit

USER = "user-a"


def _build_app(token_verifier: MagicMock | None) -> tuple[Starlette, MagicMock]:
    token_broker = MagicMock()
    token_broker.storage.delete_refresh_token = AsyncMock()
    token_broker.cache.invalidate = AsyncMock()
    app = Starlette(
        routes=[
            Route(
                "/api/v1/users/{user_id}/revoke", revoke_user_access, methods=["POST"]
            )
        ]
    )
    context: dict = {"token_broker": token_broker}
    if token_verifier is not None:
        context["token_verifier"] = token_verifier
    app.state.oauth_context = context
    return app, token_broker


@pytest.fixture
def _validated_user(mocker):
    mocker.patch(
        "nextcloud_mcp_server.api.management.validate_token_and_get_user",
        new=AsyncMock(return_value=(USER, {"sub": USER})),
    )


@pytest.mark.usefixtures("_validated_user")
def test_revoke_clears_the_verifier_cache_for_the_validated_user():
    verifier = MagicMock()
    verifier.invalidate_user.return_value = 2
    app, broker = _build_app(verifier)

    response = TestClient(app).post(
        f"/api/v1/users/{USER}/revoke", headers={"Authorization": "Bearer t"}
    )

    assert response.status_code == 200
    assert response.json()["success"] is True
    broker.storage.delete_refresh_token.assert_awaited_once_with(USER)
    broker.cache.invalidate.assert_awaited_once_with(USER)
    verifier.invalidate_user.assert_called_once_with(USER)


@pytest.mark.usefixtures("_validated_user")
def test_verifier_cache_failure_still_reports_success(caplog):
    verifier = MagicMock()
    verifier.invalidate_user.side_effect = RuntimeError("cache broke")
    app, broker = _build_app(verifier)

    with caplog.at_level("WARNING", logger="nextcloud_mcp_server.api.management"):
        response = TestClient(app).post(
            f"/api/v1/users/{USER}/revoke", headers={"Authorization": "Bearer t"}
        )

    assert response.status_code == 200
    assert response.json()["success"] is True
    broker.storage.delete_refresh_token.assert_awaited_once_with(USER)
    records = [r for r in caplog.records if r.exc_info]
    assert records, "the cache failure must be logged with exc_info"


@pytest.mark.usefixtures("_validated_user")
def test_revoke_without_a_verifier_still_succeeds():
    app, broker = _build_app(None)

    response = TestClient(app).post(
        f"/api/v1/users/{USER}/revoke", headers={"Authorization": "Bearer t"}
    )

    assert response.status_code == 200
    broker.storage.delete_refresh_token.assert_awaited_once_with(USER)
