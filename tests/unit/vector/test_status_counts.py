"""Sync-status counts on the store match the client-based helpers (AC-10).

One in-memory collection holds text, hybrid, placeholder and image points,
the collection-metadata point and the doc_id-backfill marker. The store-based
helpers in ``vector/status_counts.py`` must report what the client-based ones
in ``vector/metrics_publisher.py`` report.
"""

import pytest
from qdrant_client import AsyncQdrantClient, models

from nextcloud_mcp_server.vector import payload_keys, status_counts
from nextcloud_mcp_server.vector.dead_letter import DEAD_LETTER_KEY
from nextcloud_mcp_server.vector.store import ChunkRecord
from nextcloud_mcp_server.vector.store.qdrant import QdrantVectorStore
from nextcloud_mcp_server.vector.store.qdrant.client import DOC_ID_BACKFILL_SENTINEL_ID
from nextcloud_mcp_server.vector.store.types import Eq

pytestmark = [
    pytest.mark.unit,
    pytest.mark.filterwarnings("ignore:Payload indexes have no effect:UserWarning"),
]

DIM = 2
HYBRID = {payload_keys.INDEX_MODE: payload_keys.INDEX_MODE_HYBRID}
IMAGE = {payload_keys.VECTOR_KIND: payload_keys.VECTOR_KIND_IMAGE}


def _chunk(point_id: int, **payload) -> ChunkRecord:
    return ChunkRecord(
        id=point_id,
        dense=(1.0, 0.0),
        payload={"doc_type": "file", "is_placeholder": False, **payload},
    )


@pytest.fixture
async def collection():
    client = AsyncQdrantClient(location=":memory:")
    store = QdrantVectorStore(client, "c", dense_dimension=DIM)
    await store.ensure_ready()
    await store.upsert_chunks(
        [
            # Document 1: two hybrid text chunks.
            _chunk(1, doc_id="1", chunk_index=0, **HYBRID),
            _chunk(2, doc_id="1", chunk_index=1, **HYBRID),
            # Document 2: one keyword-only chunk, and a skipped image on chunk 0.
            _chunk(
                3,
                doc_id="2",
                chunk_index=0,
                **{payload_keys.IMAGE_SKIPPED_REASON: "too_large"},
            ),
            # Document 3: an image-only file.
            _chunk(4, doc_id="3", **IMAGE, **{payload_keys.IMAGE_ONLY: True}),
            # Document 1's image point.
            _chunk(5, doc_id="1", **IMAGE),
            # An in-flight placeholder for an image file.
            _chunk(
                6,
                doc_id="4",
                is_placeholder=True,
                **{payload_keys.IMAGE_PENDING: True},
            ),
        ]
    )
    await store.set_collection_metadata({"embedding_identity": "model-x"})
    await client.upsert(
        "c",
        points=[
            models.PointStruct(
                id=DOC_ID_BACKFILL_SENTINEL_ID,
                vector={"dense": [1e-9, 0.0]},
                payload={"doc_id_backfill_complete": True},
            )
        ],
    )
    yield client, store
    await client.close()


async def test_store_counts(collection, monkeypatch):
    _, store = collection
    provider = type("P", (), {"get_dimension": lambda self: DIM})()
    monkeypatch.setattr("nextcloud_mcp_server.providers.get_provider", lambda: provider)

    assert await status_counts.count_indexed(store) == (2, 3)
    assert await status_counts.count_indexed(store, exact=False) == (2, 3)
    hybrid = await status_counts.count_hybrid_chunks(store)
    assert await status_counts.estimate_hybrid_vector_bytes(store, 1.5) == (
        hybrid,
        int(hybrid * DIM * 4 * 1.5),
    )
    images = await status_counts.count_images(store)
    assert images == status_counts.ImageCounts(
        pending=1, embedded=2, image_only=1, skipped=1
    )


async def test_count_dead_lettered_is_zero_without_markers(collection):
    _, store = collection
    assert await status_counts.count_dead_lettered(store) == 0
    assert await status_counts.count_dead_lettered(store, exact=False) == 0


async def test_count_dead_lettered_selects_dead_letter_true():
    calls = []

    class _Store:
        async def count(self, filter=None, *, exact=True):
            calls.append((filter, exact))
            return 7

    assert await status_counts.count_dead_lettered(_Store(), exact=False) == 7
    assert calls == [(Eq(DEAD_LETTER_KEY, True), False)]


def test_dead_letter_key_matches_the_marker_module():
    assert status_counts.DEAD_LETTER_KEY == DEAD_LETTER_KEY
