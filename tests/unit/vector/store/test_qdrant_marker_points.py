"""The Qdrant store hides both marker points by point id (ADR-047).

The collection holds the collection-metadata point and the doc_id-backfill
marker. Neither is a chunk: no read, count, search or ``stats().chunks`` of
the store may return or count them, and the store drops them by id, never by
a payload field (``is_sentinel`` has no payload index).
"""

import pytest
from qdrant_client import AsyncQdrantClient, models

from nextcloud_mcp_server.vector.collection_metadata import SENTINEL_POINT_ID
from nextcloud_mcp_server.vector.qdrant_client import DOC_ID_BACKFILL_SENTINEL_ID
from nextcloud_mcp_server.vector.store import (
    ChunkRecord,
    SearchRequest,
    SparseVector,
)
from nextcloud_mcp_server.vector.store.qdrant.store import (
    MARKER_POINT_IDS,
    QdrantVectorStore,
    _chunk_filter,
)

pytestmark = [
    pytest.mark.unit,
    pytest.mark.filterwarnings("ignore:Payload indexes have no effect:UserWarning"),
]

DIM = 4
_MARKERS = {SENTINEL_POINT_ID, DOC_ID_BACKFILL_SENTINEL_ID}


@pytest.fixture
async def store():
    client = AsyncQdrantClient(location=":memory:")
    s = QdrantVectorStore(client, "markers", dense_dimension=DIM)
    await s.ensure_ready()
    await s.upsert_chunks(
        [
            ChunkRecord(
                id=1,
                payload={"doc_id": "1", "excerpt": "an invented note"},
                dense=(1.0, 0.0, 0.0, 0.0),
                sparse=SparseVector((1,), (1.0,)),
            )
        ]
    )
    await s.set_collection_metadata({"embedding_identity": "model-x"})
    # The backfill marker as vector/qdrant_client.py writes it: a near-zero
    # dense vector and no is_sentinel field.
    await client.upsert(
        "markers",
        points=[
            models.PointStruct(
                id=DOC_ID_BACKFILL_SENTINEL_ID,
                vector={
                    "dense": [1e-9, 0.0, 0.0, 0.0],
                    "sparse": models.SparseVector(indices=[1], values=[1.0]),
                },
                payload={"_migration_marker": "doc_id_v1"},
            )
        ],
    )
    try:
        yield s
    finally:
        await client.close()


async def test_both_markers_are_in_the_collection(store):
    points = await store.client.retrieve("markers", ids=list(_MARKERS))
    assert {str(p.id) for p in points} == _MARKERS


async def test_no_read_count_or_search_sees_a_marker(store):
    request = SearchRequest(limit=100)
    dense = (1.0, 0.0, 0.0, 0.0)
    sparse = SparseVector((1,), (1.0,))
    results = [
        [c.id for c in (await store.list_chunks(limit=100)).chunks],
        [h.id for h in (await store.search_dense(dense, request)).hits],
        [h.id for h in (await store.search_keyword(sparse, request)).hits],
        [
            h.id
            for h in (
                await store.search_hybrid(request, dense=dense, sparse=sparse)
            ).hits
        ],
        [c.id for c in (await store.search_exact("invented", request)).chunks],
    ]
    assert results == [[1]] * 5
    assert await store.count() == 1
    assert (await store.stats()).chunks == 1
    # The metadata itself stays readable.
    assert (await store.get_collection_metadata()) is not None


def test_markers_are_dropped_by_point_id_not_payload():
    qdrant_filter = _chunk_filter(None)
    assert qdrant_filter.must is None
    assert qdrant_filter.must_not == [
        models.HasIdCondition(has_id=list(MARKER_POINT_IDS))
    ]
    assert set(MARKER_POINT_IDS) == _MARKERS
    assert "is_sentinel" not in qdrant_filter.model_dump_json()


async def test_metadata_marker_matches_upsert_sentinel_with_dimension_in_metadata():
    """A store built without a dimension takes it from ``metadata["dimension"]``.

    The marker it writes is the one ``upsert_sentinel`` writes: same id, same
    vectors and the same payload, with no ``dimension`` key stored.
    """
    from nextcloud_mcp_server.vector.collection_metadata import upsert_sentinel

    config = {"strategy": "invented", "size": 512}
    points = {}
    for name in ("via_store", "via_sentinel"):
        client = AsyncQdrantClient(location=":memory:")
        try:
            await QdrantVectorStore(client, name, dense_dimension=DIM).ensure_ready()
            if name == "via_store":
                await QdrantVectorStore(client, name).set_collection_metadata(
                    {
                        "embedding_identity": "model-x",
                        "chunking_config": config,
                        "dimension": DIM,
                    }
                )
            else:
                await upsert_sentinel(
                    client,
                    name,
                    embedding_identity="model-x",
                    chunking_config=config,
                    dimension=DIM,
                )
            (points[name],) = await client.retrieve(
                name, ids=[SENTINEL_POINT_ID], with_payload=True, with_vectors=True
            )
        finally:
            await client.close()
    assert points["via_store"].payload == points["via_sentinel"].payload
    assert "dimension" not in points["via_store"].payload
    assert points["via_store"].vector == points["via_sentinel"].vector


async def test_metadata_marker_without_a_dimension_is_refused():
    client = AsyncQdrantClient(location=":memory:")
    try:
        with pytest.raises(ValueError, match="dense dimension"):
            await QdrantVectorStore(client, "nodim").set_collection_metadata(
                {"embedding_identity": "model-x"}
            )
    finally:
        await client.close()
