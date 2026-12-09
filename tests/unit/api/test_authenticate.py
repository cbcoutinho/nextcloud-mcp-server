"""``authenticate``: the plugin_api entry point plugin HTTP routes use to
authenticate a request and check its scopes."""

import json
from unittest.mock import AsyncMock

import pytest
from starlette.requests import Request
from starlette.responses import JSONResponse

from nextcloud_mcp_server.api import management
from nextcloud_mcp_server.api.management import authenticate

pytestmark = pytest.mark.unit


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
