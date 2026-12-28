"""``UnsupportedByStore`` is a client error on the REST search surfaces (ADR-047).

A search the configured vector store cannot run (for example DBSF fusion on a
store without it) answers 422 ``unsupported_by_store`` naming the operation
and the store, never an empty result and never a generic 500.
"""

from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from starlette.applications import Starlette
from starlette.routing import Route
from starlette.testclient import TestClient

from nextcloud_mcp_server.api.visualization import unified_search, vector_search
from nextcloud_mcp_server.vector.store import UnsupportedByStore

pytestmark = pytest.mark.unit


def _app() -> Starlette:
    return Starlette(
        routes=[
            Route("/api/v1/search", unified_search, methods=["POST"]),
            Route("/api/v1/vector-viz/search", vector_search, methods=["POST"]),
        ]
    )


@pytest.mark.parametrize("path", ["/api/v1/search", "/api/v1/vector-viz/search"])
def test_unsupported_by_store_is_a_422_naming_operation_and_store(path: str):
    settings = MagicMock()
    settings.vector_sync_enabled = True
    error = UnsupportedByStore("search_hybrid(fusion=dbsf)", "fake")
    with (
        patch(
            "nextcloud_mcp_server.api.visualization.get_settings",
            return_value=settings,
        ),
        patch(
            "nextcloud_mcp_server.api.visualization.validate_token_and_get_user",
            new=AsyncMock(return_value=("alice", {})),
        ),
        patch(
            "nextcloud_mcp_server.search.selection.BM25HybridSearchAlgorithm",
            side_effect=error,
        ),
    ):
        resp = TestClient(_app()).post(
            path,
            json={"query": "garden plan", "algorithm": "hybrid", "fusion": "dbsf"},
        )

    assert resp.status_code == 422
    assert resp.json() == {
        "error": "unsupported_by_store",
        "operation": "search_hybrid(fusion=dbsf)",
        "store": "fake",
    }
