"""``authenticate``: the plugin_api entry point plugin HTTP routes use to
authenticate a request and check its scopes."""

import json
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from starlette.requests import Request
from starlette.responses import JSONResponse

from nextcloud_mcp_server.api import management
from nextcloud_mcp_server.api.management import authenticate

pytestmark = pytest.mark.unit


@pytest.fixture(autouse=True)
def no_stored_restriction(monkeypatch):
    """An app password with no scope list, so the token alone decides."""
    monkeypatch.setattr(management, "_get_stored_scopes", AsyncMock(return_value="all"))


def _request() -> Request:
    return Request({"type": "http", "method": "GET", "path": "/x", "headers": []})


def _validated(monkeypatch, result=None, error=None) -> None:
    mock = AsyncMock(return_value=result, side_effect=error)
    monkeypatch.setattr(management, "validate_token_and_get_user", mock)


async def test_success_returns_the_user_id(monkeypatch):
    _validated(monkeypatch, ("alice", {"scopes": ["sar.read", "sar.write"]}))
    assert await authenticate(_request(), "sar.read") == "alice"


async def test_an_invalid_token_is_a_401(monkeypatch):
    _validated(monkeypatch, error=ValueError("bad token"))
    response = await authenticate(_request(), "sar.read")
    assert isinstance(response, JSONResponse)
    assert response.status_code == 401
    assert json.loads(bytes(response.body))["error"] == "Unauthorized"


@pytest.mark.parametrize("granted", [["sar.read"], [], None])
async def test_a_missing_scope_is_a_403(monkeypatch, granted):
    _validated(monkeypatch, ("alice", {"scopes": granted}))
    response = await authenticate(_request(), "sar.read", "sar.write")
    assert isinstance(response, JSONResponse)
    assert response.status_code == 403
    body = json.loads(bytes(response.body))
    assert body["error"] == "insufficient_scope"
    assert "sar.write" in body["message"]


@pytest.mark.parametrize(
    ("login_flow", "stored", "error"),
    [
        (True, ["notes.read"], "insufficient_scope"),
        (True, [], "insufficient_scope"),
        # Stored scopes only narrow: sar.write is not on the token.
        (True, ["sar.write"], "insufficient_scope"),
        (True, None, "not_provisioned"),
        (True, ["sar.read"], None),
        (True, "all", None),
        (False, ["notes.read"], None),
    ],
)
async def test_stored_scopes_narrow_the_token(monkeypatch, login_flow, stored, error):
    _validated(monkeypatch, ("alice", {"scopes": ["sar.read"]}))
    settings = SimpleNamespace(enable_login_flow=login_flow)
    monkeypatch.setattr(management, "get_settings", lambda: settings)
    lookup = AsyncMock(return_value=stored)
    monkeypatch.setattr(management, "_get_stored_scopes", lookup)

    needed = "sar.write" if stored == ["sar.write"] else "sar.read"
    response = await authenticate(_request(), needed)

    if error is None:
        assert response == "alice"
        return
    assert isinstance(response, JSONResponse)
    assert response.status_code == 403
    assert json.loads(bytes(response.body))["error"] == error
