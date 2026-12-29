"""The Lance store against MinIO (ADR-047).

Needs the docker-compose ``minio-test`` service; skipped unless
``LANCE_TEST_S3_ENDPOINT`` is set (for example ``http://127.0.0.1:9002``).
The bucket ``LANCE_TEST_S3_BUCKET`` (default ``lance-test``) is created if
missing. Not part of the unit tier: it is marked ``minio`` only.
"""

from __future__ import annotations

import os
import uuid

import lance
import pytest

from nextcloud_mcp_server.vector.lance_options import S3Settings, storage_options
from nextcloud_mcp_server.vector.store import ChunkRecord, SearchRequest, SparseVector
from nextcloud_mcp_server.vector.store.lance import probe as probe_mod
from nextcloud_mcp_server.vector.store.lance.keyword import Bm25Params
from nextcloud_mcp_server.vector.store.lance.store import LanceVectorStore

ENDPOINT = os.environ.get("LANCE_TEST_S3_ENDPOINT")

pytestmark = [
    pytest.mark.minio,
    pytest.mark.skipif(not ENDPOINT, reason="LANCE_TEST_S3_ENDPOINT is not set"),
]

BUCKET = os.environ.get("LANCE_TEST_S3_BUCKET", "lance-test")
S3 = S3Settings(
    endpoint=ENDPOINT,
    region="us-east-1",
    access_key_id=os.environ.get("LANCE_TEST_S3_ACCESS_KEY_ID", "minio-test"),
    secret_access_key=os.environ.get(
        "LANCE_TEST_S3_SECRET_ACCESS_KEY", "minio-test-secret"
    ),
    path_style=True,
)


@pytest.fixture
def table_root() -> str:
    client = probe_mod.make_client(S3)
    try:
        client.create_bucket(Bucket=BUCKET)  # type: ignore[attr-defined]
    except Exception:  # noqa: BLE001 -- it exists already
        pass
    return f"s3://{BUCKET}/{uuid.uuid4()}"


def _store(root: str) -> LanceVectorStore:
    return LanceVectorStore(
        root,
        "chunks",
        bm25_params=Bm25Params(k=1.2, b=0.75, avg_len=256.0),
        dense_dimension=4,
        storage_options=storage_options(S3),
        commit_mode="conditional",
        probe=lambda: probe_mod.probe(
            f"{root}/chunks.lance", probe_mod.make_client(S3)
        ),
    )


def _reads(ds: lance.LanceDataset) -> int:
    return ds.io_stats_snapshot().read_iops


async def test_probe_chooses_conditional_and_reuse_reads_less(table_root, capsys):
    store = _store(table_root)
    await store.ensure_ready()
    assert store.probe_outcome == probe_mod.ProbeOutcome.HONOURS.value
    await store.upsert_chunks(
        [
            ChunkRecord(
                i,
                {"doc_id": str(i), "excerpt": f"text {i}"},
                dense=(1.0, float(i), 0.0, 0.0),
                sparse=SparseVector((i,), (1.0,)),
            )
            for i in range(1, 50)
        ]
    )
    query = (1.0, 2.0, 0.0, 0.0)
    await store.search_dense(query, SearchRequest(limit=5))  # warm the session

    def search(ds: lance.LanceDataset) -> int:
        ds.io_stats_snapshot()  # reset the counters
        ds.to_table(
            columns=["id"], nearest={"column": "dense", "q": list(query), "k": 5}
        )
        return _reads(ds)

    reused = search(store._ds())
    fresh = search(lance.dataset(store.uri, storage_options=store.storage_options))
    with capsys.disabled():
        print(f"\nread requests: reused session {reused}, fresh open {fresh}")
    assert reused <= fresh
