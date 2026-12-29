"""GH #1982 on the /api/v1 search endpoints: path_prefixes resolve to folder
ids, so the folder scope is exact containment, and a missing folder is a 400.

Both endpoints share ``_search_with_acl``, so each case runs on both.
"""

from unittest.mock import AsyncMock, MagicMock, patch

import httpx2
import pytest
from starlette.applications import Starlette
from starlette.routing import Route
from starlette.testclient import TestClient

from nextcloud_mcp_server.api.visualization import unified_search, vector_search
from nextcloud_mcp_server.vector.oauth_sync import NotProvisionedError

pytestmark = pytest.mark.unit

_MOD = "nextcloud_mcp_server.api.visualization"
_ENDPOINTS = [
    pytest.param("/api/v1/search", id="unified_search"),
    pytest.param("/api/v1/vector-viz/search", id="vector_search"),
]


def _app() -> Starlette:
    app = Starlette(
        routes=[
            Route("/api/v1/search", unified_search, methods=["POST"]),
            Route("/api/v1/vector-viz/search", vector_search, methods=["POST"]),
        ]
    )
    app.state.oauth_context = {"config": {"nextcloud_host": "https://nc.example"}}
    return app


def _settings():
    s = MagicMock()
    s.vector_sync_enabled = True
    s.usage_metering_enabled = False
    s.search_rerank_enabled = False
    return s


def _post(path: str, get_fileid=None, provisioned: bool = True):
    """POST a folder-scoped search; return the response and the search mock."""
    algo = MagicMock()
    algo.search = AsyncMock(return_value=[])
    algo.query_token_count = 0
    algo.query_embedding = None

    client = MagicMock()
    client.webdav.get_fileid = get_fileid or AsyncMock(return_value="500")
    client.__aenter__ = AsyncMock(return_value=client)
    client.__aexit__ = AsyncMock(return_value=False)
    scope = MagicMock(owners=["alice"], share_root_ids=[])
    get_client = (
        AsyncMock(return_value=client)
        if provisioned
        else AsyncMock(side_effect=NotProvisionedError("alice"))
    )

    with (
        patch(f"{_MOD}.get_settings", return_value=_settings()),
        patch(
            f"{_MOD}.validate_token_and_get_user",
            new=AsyncMock(return_value=("alice", {})),
        ),
        patch(f"{_MOD}.build_search_algorithm", return_value=algo),
        patch(f"{_MOD}.list_accessible_scope", new=AsyncMock(return_value=scope)),
        patch(
            f"{_MOD}.verify_search_results",
            new=AsyncMock(side_effect=lambda c, r, **kw: (r, 0)),
        ),
        patch(f"{_MOD}.get_user_client_basic_auth", new=get_client),
    ):
        resp = TestClient(_app()).post(
            path,
            json={"query": "probe", "algorithm": "bm25", "path_prefixes": ["/P"]},
        )
    return resp, algo.search


@pytest.mark.parametrize("path", _ENDPOINTS)
def test_resolved_folder_ids_reach_the_search(path) -> None:
    resp, search = _post(path)
    assert resp.status_code == 200, resp.text
    assert search.await_args.kwargs["path_prefix_folder_ids"] == ["500"]


@pytest.mark.parametrize("path", _ENDPOINTS)
def test_missing_folder_is_a_400(path) -> None:
    resp, search = _post(path, get_fileid=AsyncMock(return_value=None))
    assert resp.status_code == 400
    assert resp.json() == {"error": "folder_not_found", "folders": ["/P"]}
    search.assert_not_awaited()


@pytest.mark.parametrize("path", _ENDPOINTS)
def test_failed_lookup_is_a_503(path) -> None:
    resp, search = _post(
        path, get_fileid=AsyncMock(side_effect=httpx2.ConnectError("down"))
    )
    assert resp.status_code == 503
    assert resp.json()["error"] == "folder_lookup_failed"
    search.assert_not_awaited()


@pytest.mark.parametrize("path", _ENDPOINTS)
def test_unprovisioned_caller_is_refused(path) -> None:
    """GHSA-46vf-qgrw-9845: without an app password nothing can be verified, and
    the index can still name the caller as a reader of a revoked share."""
    resp, search = _post(path, provisioned=False)
    assert resp.status_code == 428
    assert resp.json()["error"] == "Provisioning required"
    search.assert_not_awaited()
