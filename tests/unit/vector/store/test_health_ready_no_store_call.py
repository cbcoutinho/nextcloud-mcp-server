"""``/health/ready`` makes no vector store call (Deck #302, ADR-047).

Readiness may only report a snapshot of the store; every store operation,
client construction included, is turned into a failure here, so any call
from the probe shows up as an error or a 500.
"""

import pytest
from starlette.testclient import TestClient

from nextcloud_mcp_server.app import get_app
from nextcloud_mcp_server.config import _reload_config
from nextcloud_mcp_server.vector.store import VectorStore
from nextcloud_mcp_server.vector.store.qdrant import QdrantVectorStore

pytestmark = pytest.mark.unit

_PROTOCOL_METHODS = sorted(
    name
    for name in vars(VectorStore)
    if not name.startswith("_") and callable(getattr(VectorStore, name))
)


def test_protocol_methods_are_all_covered():
    assert {"ensure_ready", "search_dense", "update_payloads", "stats"} <= set(
        _PROTOCOL_METHODS
    )


@pytest.mark.parametrize("vector_sync", ["true"])
def test_health_ready_makes_no_store_call(monkeypatch, mocker, vector_sync):
    monkeypatch.setenv("NEXTCLOUD_HOST", "http://nextcloud.invalid")
    monkeypatch.setenv("NEXTCLOUD_USERNAME", "user")
    monkeypatch.setenv("NEXTCLOUD_PASSWORD", "pass")
    monkeypatch.setenv("VECTOR_SYNC_ENABLED", vector_sync)
    _reload_config()
    try:
        calls = {
            name: mocker.patch.object(
                QdrantVectorStore, name, side_effect=AssertionError(name)
            )
            for name in _PROTOCOL_METHODS
        }
        factory = mocker.patch(
            "nextcloud_mcp_server.vector.store.qdrant.client.get_qdrant_client",
            side_effect=AssertionError("get_qdrant_client"),
        )
        store_factory = mocker.patch(
            "nextcloud_mcp_server.vector.store.qdrant.get_qdrant_store",
            side_effect=AssertionError("get_qdrant_store"),
        )
        # No lifespan: only the request handler runs.
        client = TestClient(get_app(), raise_server_exceptions=True)
        response = client.get("/health/ready")
    finally:
        monkeypatch.undo()
        _reload_config()

    assert response.status_code in (200, 503), response.text
    assert {n: m.call_count for n, m in calls.items() if m.called} == {}
    factory.assert_not_called()
    store_factory.assert_not_called()
