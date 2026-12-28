"""``UnsupportedByStore`` names the operation and the store (ADR-047)."""

from dataclasses import replace

import pytest

from nextcloud_mcp_server.vector.store import (
    Fusion,
    SearchRequest,
    SparseVector,
    UnsupportedByStore,
)

pytestmark = pytest.mark.unit


def test_message_names_operation_and_store():
    err = UnsupportedByStore("search_hybrid(fusion=dbsf)", "fake")
    assert err.operation == "search_hybrid(fusion=dbsf)"
    assert err.store == "fake"
    assert "search_hybrid(fusion=dbsf)" in str(err)
    assert "fake" in str(err)


async def test_store_without_dbsf_raises_instead_of_returning_nothing(mocker):
    from nextcloud_mcp_server.vector.store.qdrant import (
        QDRANT_CAPABILITIES,
        QdrantVectorStore,
    )

    class _NoDbsfStore(QdrantVectorStore):
        name = "fake"
        capabilities = replace(QDRANT_CAPABILITIES, fusions=frozenset({Fusion.RRF}))

    client = mocker.AsyncMock()
    store = _NoDbsfStore(client, "c")
    request = SearchRequest()
    sparse = SparseVector((1,), (1.0,))

    with pytest.raises(UnsupportedByStore) as excinfo:
        await store.search_hybrid(
            request, dense=None, sparse=sparse, fusion=Fusion.DBSF
        )

    assert excinfo.value.store == "fake"
    assert "dbsf" in excinfo.value.operation
    client.query_points.assert_not_called()
    client.query_points_groups.assert_not_called()
