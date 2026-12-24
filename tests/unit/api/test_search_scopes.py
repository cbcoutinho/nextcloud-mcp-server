"""The scope check of the HTTP search routes: stored app-password scopes."""

import logging
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from starlette.applications import Starlette
from starlette.routing import Route
from starlette.testclient import TestClient

from nextcloud_mcp_server.api import management, visualization

pytestmark = pytest.mark.unit

ROUTES = {
    "/api/v1/search": ("POST", visualization.unified_search),
    "/api/v1/vector-viz/search": ("POST", visualization.vector_search),
    "/api/v1/chunk-context": ("GET", visualization.get_chunk_context),
}


def _call(monkeypatch, path, stored, *, login_flow=True, token_scopes=("openid",)):
    """An otherwise invalid request: a 400 means the scope check let it through."""
    token = {"scopes": list(token_scopes), "client_id": "c"}
    monkeypatch.setattr(
        visualization,
        "validate_token_and_get_user",
        AsyncMock(return_value=("alice", token)),
    )
    settings = SimpleNamespace(enable_login_flow=login_flow, vector_sync_enabled=True)
    monkeypatch.setattr(management, "get_settings", lambda: settings)
    monkeypatch.setattr(visualization, "get_settings", lambda: settings)
    monkeypatch.setattr(
        management, "_get_stored_scopes", AsyncMock(return_value=stored)
    )
    method, handler = ROUTES[path]
    app = Starlette(routes=[Route(path, handler, methods=[method])])
    body = {"json": {"modified_after": "x"}} if method == "POST" else {}
    return TestClient(app).request(method, path, **body)


@pytest.mark.parametrize("path", ROUTES)
def test_a_stored_list_without_semantic_read_is_refused(monkeypatch, path):
    response = _call(monkeypatch, path, ["notes.read"], token_scopes=("semantic.read",))
    assert response.status_code == 403
    assert response.json()["error"] == "insufficient_scope"


@pytest.mark.parametrize("path", ROUTES)
@pytest.mark.parametrize(
    ("stored", "login_flow"),
    [
        ("all", True),
        (["semantic.read"], True),
        (None, True),  # no app password: self-only search stays available
        (["notes.read"], False),
    ],
)
def test_everyone_else_passes_the_scope_check(monkeypatch, path, stored, login_flow):
    response = _call(monkeypatch, path, stored, login_flow=login_flow)
    assert response.status_code == 400


@pytest.mark.parametrize(
    ("token_scopes", "logged"), [(("openid",), True), (("semantic.read",), False)]
)
def test_a_token_without_semantic_read_is_logged(
    monkeypatch, caplog, token_scopes, logged
):
    caplog.set_level(logging.INFO, logger=management.__name__)
    _call(monkeypatch, "/api/v1/search", "all", token_scopes=token_scopes)
    assert ("lacks semantic.read" in caplog.text) is logged
