"""A full payload-buffer batch against a real Qdrant server (Deck #2697 AC-19).

The scanner flushes its buffered reader updates in one ``update_payloads``
call of up to ``FLUSH_CAP`` updates. This checks that a full batch, re-read
and written against a server with the startup migration's payload indexes,
finishes within the network client's timeout and gives every document the
new reader. All data is invented.

Skips when no Qdrant server answers at ``QDRANT_TEST_URL``.
"""

import os
import time
import uuid

import pytest
from qdrant_client import AsyncQdrantClient

from nextcloud_mcp_server.vector.payload_buffer import FLUSH_CAP, PayloadBuffer
from nextcloud_mcp_server.vector.store import ChunkRecord, Eq, SparseVector
from nextcloud_mcp_server.vector.store.qdrant import QdrantVectorStore
from nextcloud_mcp_server.vector.store.qdrant.client import _PAYLOAD_INDEX_FIELDS

pytestmark = pytest.mark.integration

_URL = os.getenv("QDRANT_TEST_URL", "http://localhost:6333")
_API_KEY = os.getenv("QDRANT_API_KEY", "my_secret_api_key")
# The production network client's timeout (vector/store/qdrant/client.py).
_CLIENT_TIMEOUT_S = 30
_CHUNKS_PER_DOC = 4


class _CountingStore:
    def __init__(self, inner: QdrantVectorStore):
        self.inner = inner
        self.write_calls = 0

    async def update_payloads(self, updates):
        self.write_calls += 1
        await self.inner.update_payloads(updates)

    def __getattr__(self, name):
        return getattr(self.inner, name)


def _doc(doc_id: str, first_id: int) -> list[ChunkRecord]:
    common = {
        "doc_id": doc_id,
        "doc_type": "file",
        "user_id": "owner-a",
        "acl_principals": ["user:owner-a"],
        "is_placeholder": False,
        "modified_at": 100,
    }
    return [
        ChunkRecord(
            id=first_id + i,
            payload={**common, "chunk_index": i},
            dense=(1.0, 0.0, 0.0, 0.0),
            sparse=SparseVector((), ()),
        )
        for i in range(_CHUNKS_PER_DOC)
    ]


async def test_full_batch_of_reader_updates_fits_the_client_timeout():
    client = AsyncQdrantClient(
        url=_URL, api_key=_API_KEY, https=False, timeout=_CLIENT_TIMEOUT_S
    )
    try:
        await client.get_collections()
    except Exception as e:  # noqa: BLE001 - no server: skip, not fail
        await client.close()
        pytest.skip(f"no Qdrant server at {_URL}: {e}")
    name = f"buffer_{uuid.uuid4().hex[:8]}"
    store = QdrantVectorStore(client, name, dense_dimension=4)
    try:
        await store.ensure_ready()
        for field, schema in _PAYLOAD_INDEX_FIELDS.items():
            await client.create_payload_index(
                name, field_name=field, field_schema=schema, wait=True
            )
        doc_ids = [str(1000 + i) for i in range(FLUSH_CAP)]
        records = [
            r for n, d in enumerate(doc_ids) for r in _doc(d, 1 + n * _CHUNKS_PER_DOC)
        ]
        for start in range(0, len(records), 256):
            await store.upsert_chunks(records[start : start + 256])

        counting = _CountingStore(store)
        buffer = PayloadBuffer(counting)  # ty: ignore[invalid-argument-type]
        for d in doc_ids:
            buffer.add_reader(d, "file", "user:reader-b")
        assert buffer.full

        started = time.monotonic()
        written = await buffer.flush()
        elapsed = time.monotonic() - started

        assert written == FLUSH_CAP
        assert counting.write_calls == 1
        assert elapsed < _CLIENT_TIMEOUT_S
        cursor = None
        seen = 0
        while True:
            page = await store.list_chunks(
                Eq("doc_type", "file"), cursor, 512, fields=["acl_principals"]
            )
            for c in page.chunks:
                assert (c.payload or {})["acl_principals"] == [
                    "user:owner-a",
                    "user:reader-b",
                ]
                seen += 1
            cursor = page.next_cursor
            if cursor is None:
                break
        assert seen == len(records)
    finally:
        await client.delete_collection(name)
        await client.close()
