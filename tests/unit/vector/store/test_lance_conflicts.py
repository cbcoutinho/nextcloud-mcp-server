"""Read-derived payload updates on Lance never replay a stale read
(ADR-047 §8 "Commit conflicts").

A second writer commits between the store's read and its commit:
``_before_commit`` runs in the commit thread after the step's read version
was opened, so the store's commit conflicts with it. All data is invented.
"""

import json

import lance
import pyarrow as pa
import pytest
from prometheus_client import REGISTRY

from nextcloud_mcp_server.observability import metrics
from nextcloud_mcp_server.vector.store import (
    ChunkRecord,
    Eq,
    PayloadUpdate,
    SparseVector,
)
from nextcloud_mcp_server.vector.store.lance import Bm25Params, LanceVectorStore
from nextcloud_mcp_server.vector.store.lance.store import (
    CommitConflictError,
    encode_id,
    is_commit_conflict,
)

pytestmark = pytest.mark.unit

DIM = 4
PARAMS = Bm25Params(k=1.2, b=0.75, avg_len=256.0)
CONFLICT = {"store": "lance", "result": "conflict"}


def _chunk(i: int, doc: str) -> ChunkRecord:
    return ChunkRecord(
        id=i,
        payload={"doc_id": doc, "user_id": "alice", "excerpt": f"text {i}"},
        dense=(1.0, float(i), 0.0, 0.0),
        sparse=SparseVector((i,), (1.0,)),
    )


@pytest.fixture
async def store(tmp_path):
    s = LanceVectorStore(
        str(tmp_path),
        "chunks",
        dense_dimension=DIM,
        image_dimension=DIM,
        bm25_params=PARAMS,
    )
    await s.ensure_ready()
    await s.upsert_chunks([_chunk(1, "doc-a"), _chunk(2, "doc-a")])
    return s


def _sample(name: str, **labels) -> float:
    return REGISTRY.get_sample_value(name, labels) or 0.0


class OtherWriter:
    """Before the store's first ``rounds`` update commits, another writer
    adds its own JSON key to chunk 1 and commits."""

    def __init__(self, store: LanceVectorStore, rounds: int = 1):
        self.uri = store.uri
        self.left = rounds
        self.writes = 0
        store._before_commit = self  # type: ignore[method-assign]

    def __call__(self, kind: str, operations: int) -> None:
        if kind != "update" or self.left == 0:
            return
        self.left -= 1
        self.writes += 1
        ds = lance.dataset(self.uri)
        row = ds.to_table(
            columns=["id", "payload"], filter=f"id = '{encode_id(1)}'"
        ).to_pylist()[0]
        payload = json.loads(row["payload"] or "{}")
        payload[f"other_{self.writes}"] = self.writes
        table = pa.table(
            {"id": [row["id"]], "payload": [json.dumps(payload)]},
            schema=pa.schema([ds.schema.field("id"), ds.schema.field("payload")]),
        )
        ds.merge_insert("id").when_matched_update_all().execute(table)


async def _payload(store, i: int) -> dict:
    [chunk] = await store.get_chunks([i])
    return dict(chunk.payload)


@pytest.mark.parametrize(
    "update",
    [
        PayloadUpdate(changes={"mine": "x"}, ids=(1, 2)),
        PayloadUpdate(changes={"mine": "x"}, filter=Eq("doc_id", "doc-a")),
    ],
    ids=["id-selected", "filter-selected"],
)
async def test_a_conflict_reads_again_instead_of_replaying(store, update):
    other = OtherWriter(store)
    before = _sample("mcp_vector_store_commits_total", **CONFLICT)
    await store.update_payloads([update])
    assert other.writes == 1
    payload = await _payload(store, 1)
    # The other commit's key survives: the values were computed again.
    assert payload["other_1"] == 1
    assert payload["mine"] == "x"
    assert (await _payload(store, 2))["mine"] == "x"
    assert _sample("mcp_vector_store_commits_total", **CONFLICT) - before == 1


async def test_the_conflict_is_raised_after_the_limit(store):
    store.write_conflict_rounds = 3
    other = OtherWriter(store, rounds=100)
    before = _sample("mcp_vector_store_commits_total", **CONFLICT)
    with pytest.raises(OSError):
        await store.update_payloads(
            [PayloadUpdate(changes={"mine": "x"}, filter=Eq("doc_id", "doc-a"))]
        )
    assert other.writes == 3
    # One count per conflicting attempt, labels store and result only.
    assert _sample("mcp_vector_store_commits_total", **CONFLICT) - before == 3
    assert metrics.vector_store_commits_total._labelnames == ("store", "result")
    # Nothing of the failed update is applied by a later commit.
    other.left = 0
    await store.update_payloads([PayloadUpdate(changes={"later": 1}, ids=(2,))])
    assert "mine" not in await _payload(store, 1)
    assert "mine" not in await _payload(store, 2)


async def test_typed_only_updates_keep_lances_own_retries(store):
    other = OtherWriter(store)
    before = _sample("mcp_vector_store_commits_total", **CONFLICT)
    await store.update_payloads(
        [PayloadUpdate(changes={"user_id": "bob"}, filter=Eq("doc_id", "doc-a"))]
    )
    assert other.writes == 1
    assert _sample("mcp_vector_store_commits_total", **CONFLICT) == before
    assert (await _payload(store, 1))["user_id"] == "bob"
    assert (await _payload(store, 1))["other_1"] == 1


def test_conflict_errors_are_told_apart():
    assert is_commit_conflict(
        OSError("Too many concurrent writers. Attempted 0 retries.")
    )
    assert is_commit_conflict(CommitConflictError("preempted"))
    assert not is_commit_conflict(CommitConflictError("no", retryable=False))
    assert not is_commit_conflict(OSError("disk full"))
    assert not is_commit_conflict(ValueError("Too many concurrent writers"))
