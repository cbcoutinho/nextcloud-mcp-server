"""The Lance store on S3-compatible storage, against moto in server mode (ADR-047).

moto (5.2.7) answers a second ``put_object(IfNoneMatch="*")`` on the same key
with 412, so the real probe chooses ``conditional``, and Lance's conditional
put commits work against it. The server runs in this process on a free local
port, so the test needs no extra service and runs with the unit tests.
"""

from __future__ import annotations

import uuid
from collections.abc import Iterator

import lance
import pytest

from nextcloud_mcp_server.lance_settings import S3Settings, storage_options
from nextcloud_mcp_server.vector.store import ChunkRecord, SearchRequest, SparseVector
from nextcloud_mcp_server.vector.store.lance import probe as probe_mod
from nextcloud_mcp_server.vector.store.lance.keyword import Bm25Params
from nextcloud_mcp_server.vector.store.lance.store import (
    COMMIT_METHOD_KEY,
    LanceVectorStore,
)

moto_server = pytest.importorskip("moto.server")

BUCKET = "lance-test"


@pytest.fixture
def s3(monkeypatch) -> Iterator[S3Settings]:
    # A local server: keep any HTTP proxy of the environment out of the way.
    for name in ("NO_PROXY", "no_proxy"):
        monkeypatch.setenv(name, "127.0.0.1,localhost")
    server = moto_server.ThreadedMotoServer(
        ip_address="127.0.0.1", port=0, verbose=False
    )
    server.start()
    _, port = server.get_host_and_port()
    settings = S3Settings(
        endpoint=f"http://127.0.0.1:{port}",
        region="us-east-1",
        access_key_id="test-key",
        secret_access_key="test-secret",
        path_style=True,
    )
    probe_mod.make_client(settings).create_bucket(Bucket=BUCKET)  # type: ignore[attr-defined]
    try:
        yield settings
    finally:
        server.stop()


def _store(root: str, s3: S3Settings, mode: str = "conditional") -> LanceVectorStore:
    probed: list[str] = []

    def run_probe():
        probed.append(root)
        return probe_mod.probe(f"{root}/chunks.lance", probe_mod.make_client(s3))

    store = LanceVectorStore(
        root,
        "chunks",
        bm25_params=Bm25Params(k=1.2, b=0.75, avg_len=256.0),
        dense_dimension=4,
        storage_options=storage_options(s3),
        commit_mode=mode,
        probe=run_probe,
    )
    store.probed = probed  # ty: ignore[unresolved-attribute]
    return store


def _chunks(n: int) -> list[ChunkRecord]:
    return [
        ChunkRecord(
            i,
            {"doc_id": str(i), "excerpt": f"text {i}"},
            dense=(1.0, float(i), 0.0, 0.0),
            sparse=SparseVector((i,), (1.0,)),
        )
        for i in range(1, n + 1)
    ]


def test_moto_honours_if_none_match(s3):
    root = f"s3://{BUCKET}/{uuid.uuid4()}"
    client = probe_mod.make_client(s3)
    assert probe_mod.probe(f"{root}/chunks.lance", client) is (
        probe_mod.ProbeOutcome.HONOURS
    )
    # The probe deleted its own key and nothing else.
    listed = client.list_objects_v2(Bucket=BUCKET, Prefix=root.split("/", 3)[3])  # type: ignore[attr-defined]
    assert listed.get("KeyCount", 0) == 0


async def test_probe_create_write_reopen_and_request_counts(s3, capsys):
    root = f"s3://{BUCKET}/{uuid.uuid4()}"
    store = _store(root, s3)
    await store.ensure_ready()
    assert store.probe_outcome == probe_mod.ProbeOutcome.HONOURS.value
    assert store.probed == [root]  # ty: ignore[unresolved-attribute]
    await store.upsert_chunks(_chunks(49))
    schema = lance.dataset(store.uri, storage_options=store.storage_options).schema
    assert (schema.metadata or {})[COMMIT_METHOD_KEY.encode()] == b"conditional"

    # A second store on the existing table: auto follows the recorded method,
    # runs no probe, sees the first store's rows and writes.
    other = _store(root, s3, mode="auto")
    await other.ensure_ready()
    assert other.probed == []  # ty: ignore[unresolved-attribute]
    assert await other.count() == 49
    await other.upsert_chunks(_chunks(50)[-1:])
    assert await store.count() == 50  # the first store sees the new version

    query = (1.0, 2.0, 0.0, 0.0)
    await store.search_dense(query, SearchRequest(limit=5))  # warm the session

    def search(ds: lance.LanceDataset) -> int:
        ds.io_stats_snapshot()  # reset the counters
        ds.to_table(
            columns=["id", "_distance"],
            nearest={"column": "dense", "q": list(query), "k": 5},
        )
        return ds.io_stats_snapshot().read_iops

    reused = search(store._ds())
    fresh = search(lance.dataset(store.uri, storage_options=store.storage_options))
    with capsys.disabled():
        print(f"\nread requests: reused session {reused}, fresh open {fresh}")
    assert reused <= fresh
