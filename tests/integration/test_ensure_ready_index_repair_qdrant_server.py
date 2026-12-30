"""``QdrantVectorStore.ensure_ready`` repairs a dropped payload index on a real
Qdrant server (ADR-047 Part 1d). Local mode keeps no payload indexes, so this
needs a server; it is skipped when none answers at ``QDRANT_TEST_URL``.
"""

import os
import uuid

import pytest
from qdrant_client import AsyncQdrantClient

from nextcloud_mcp_server.vector.store.qdrant import QdrantVectorStore

pytestmark = pytest.mark.integration

_URL = os.getenv("QDRANT_TEST_URL", "http://localhost:6333")
_API_KEY = os.getenv("QDRANT_API_KEY", "my_secret_api_key")


async def test_ensure_ready_recreates_a_dropped_doc_id_index():
    client = AsyncQdrantClient(url=_URL, api_key=_API_KEY, https=False)
    try:
        await client.get_collections()
    except Exception as e:  # noqa: BLE001 - no server: skip, not fail
        await client.close()
        pytest.skip(f"no Qdrant server at {_URL}: {e}")
    name = f"repair_{uuid.uuid4().hex[:8]}"
    store = QdrantVectorStore(client, name, dense_dimension=2, exact_match_index=False)
    try:
        await store.ensure_ready()
        info = await client.get_collection(name)
        assert "doc_id" in (info.payload_schema or {})
        assert "owner_id" in (info.payload_schema or {})

        await client.delete_payload_index(name, "doc_id", wait=True)
        info = await client.get_collection(name)
        assert "doc_id" not in (info.payload_schema or {})

        await store.ensure_ready()
        info = await client.get_collection(name)
        assert "doc_id" in (info.payload_schema or {})
    finally:
        await client.delete_collection(name)
        await client.close()
