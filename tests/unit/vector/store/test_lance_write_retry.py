"""Lance's own conflict retries are bounded by LANCE_WRITE_RETRY_TIMEOUT_SECONDS
(ADR-047 §8, Deck card #2822); read-derived writes keep ``conflict_retries(0)``."""

from __future__ import annotations

from datetime import timedelta

import lance
import pytest
from lance.dataset import MergeInsertBuilder

from nextcloud_mcp_server.config import Settings
from nextcloud_mcp_server.vector.store import (
    ChunkRecord,
    Eq,
    PayloadUpdate,
    SparseVector,
)
from nextcloud_mcp_server.vector.store.lance import Bm25Params, LanceVectorStore

pytestmark = pytest.mark.unit

DIM = 4
PARAMS = Bm25Params(k=1.2, b=0.75, avg_len=256.0)
TIMEOUT = timedelta(seconds=45)


def _chunk(i: int) -> ChunkRecord:
    return ChunkRecord(
        id=i,
        payload={"doc_id": "doc-a", "user_id": "alice", "excerpt": f"text {i}"},
        dense=(1.0, float(i), 0.0, 0.0),
        sparse=SparseVector((i,), (1.0,)),
    )


@pytest.fixture
def calls(monkeypatch) -> list[tuple[str, object]]:
    seen: list[tuple[str, object]] = []
    retry_timeout = MergeInsertBuilder.retry_timeout
    conflict_retries = MergeInsertBuilder.conflict_retries
    delete = lance.LanceDataset.delete
    update = lance.LanceDataset.update

    def spy_timeout(self, timeout):
        seen.append(("merge_insert.retry_timeout", timeout))
        return retry_timeout(self, timeout)

    def spy_retries(self, n):
        seen.append(("merge_insert.conflict_retries", n))
        return conflict_retries(self, n)

    def spy_delete(self, predicate, *args, **kwargs):
        seen.append(("delete.retry_timeout", kwargs.get("retry_timeout")))
        return delete(self, predicate, *args, **kwargs)

    def spy_update(self, updates, *args, **kwargs):
        seen.append(("update.retry_timeout", kwargs.get("retry_timeout")))
        return update(self, updates, *args, **kwargs)

    monkeypatch.setattr(MergeInsertBuilder, "retry_timeout", spy_timeout)
    monkeypatch.setattr(MergeInsertBuilder, "conflict_retries", spy_retries)
    monkeypatch.setattr(lance.LanceDataset, "delete", spy_delete)
    monkeypatch.setattr(lance.LanceDataset, "update", spy_update)
    return seen


@pytest.fixture
async def store(tmp_path) -> LanceVectorStore:
    s = LanceVectorStore(
        str(tmp_path),
        "chunks",
        dense_dimension=DIM,
        image_dimension=DIM,
        bm25_params=PARAMS,
        write_retry_timeout_seconds=TIMEOUT.total_seconds(),
    )
    await s.ensure_ready()
    await s.upsert_chunks([_chunk(1), _chunk(2), _chunk(3)])
    return s


async def test_every_write_with_lance_retries_gets_the_retry_timeout(store, calls):
    calls.clear()
    await store.upsert_chunks([_chunk(4)])
    assert calls == [("merge_insert.retry_timeout", TIMEOUT)]

    calls.clear()
    await store.delete_chunks([4])
    assert calls == [("delete.retry_timeout", TIMEOUT)]

    calls.clear()  # a typed-only filter update of ``excerpt`` alone
    await store.update_payloads(
        [PayloadUpdate(changes={"excerpt": "new"}, filter=Eq("doc_id", "doc-a"))]
    )
    assert calls == [("update.retry_timeout", TIMEOUT)]

    calls.clear()  # an id-selected update of ``excerpt`` alone
    await store.update_payloads([PayloadUpdate(changes={"excerpt": "x"}, ids=(1,))])
    assert calls == [("merge_insert.retry_timeout", TIMEOUT)]


async def test_read_derived_writes_keep_conflict_retries_zero(store, calls):
    calls.clear()
    await store.update_payloads([PayloadUpdate(changes={"mine": "x"}, ids=(1, 2))])
    assert ("merge_insert.conflict_retries", 0) in calls
    assert not [c for c in calls if c[0].endswith("retry_timeout")]


def test_the_retry_timeout_defaults_to_120_seconds(tmp_path):
    settings = Settings(vector_backend="lance", lance_table_uri=str(tmp_path))
    assert settings.lance_write_retry_timeout_seconds == 120
    store = LanceVectorStore(
        str(tmp_path), "chunks", dense_dimension=DIM, bm25_params=PARAMS
    )
    assert store.write_retry_timeout == timedelta(seconds=120)


def test_the_retry_timeout_reads_a_number_of_seconds(tmp_path):
    settings = Settings(
        vector_backend="lance",
        lance_table_uri=str(tmp_path),
        lance_write_retry_timeout_seconds="7.5",
    )
    assert settings.lance_write_retry_timeout_seconds == pytest.approx(7.5)


@pytest.mark.parametrize("value", [0, -1, "abc", "0", "-1"])
def test_a_retry_timeout_that_is_not_positive_stops_startup(tmp_path, value):
    with pytest.raises(ValueError, match="LANCE_WRITE_RETRY_TIMEOUT_SECONDS"):
        Settings(
            vector_backend="lance",
            lance_table_uri=str(tmp_path),
            lance_write_retry_timeout_seconds=value,
        )
