"""Lance hybrid search runs its keyword and dense rankings at the same time,
on one dataset version (ADR-047 §13)."""

import threading
import time

import pytest

from nextcloud_mcp_server.vector.store import ChunkRecord, SearchRequest, SparseVector
from nextcloud_mcp_server.vector.store.lance import Bm25Params, LanceVectorStore

pytestmark = pytest.mark.unit


@pytest.fixture
async def store(tmp_path):
    s = LanceVectorStore(
        str(tmp_path),
        "parallel",
        bm25_params=Bm25Params(k=1.2, b=0.75, avg_len=256.0),
        dense_dimension=4,
    )
    await s.ensure_ready()
    await s.upsert_chunks(
        [
            ChunkRecord(
                id=i,
                payload={"doc_id": str(i), "doc_type": "note", "user_id": "dana"},
                dense=(1.0, 0.1 * i, 0.0, 0.0),
                sparse=SparseVector((1,), (1.0,)),
            )
            for i in range(1, 4)
        ]
    )
    return s


def _recording(real, name, seen, barrier):
    def ranking(ds, *args):
        start = time.monotonic()
        # Both rankings must reach the barrier before either returns: this
        # only passes when they run at the same time.
        barrier.wait(timeout=10)
        result = real(ds, *args)
        seen[name] = {
            "thread": threading.get_ident(),
            "start": start,
            "end": time.monotonic(),
            "version": ds.version,
        }
        return result

    return ranking


async def test_rankings_overlap_on_the_same_version(store, monkeypatch):
    seen: dict = {}
    barrier = threading.Barrier(2)
    monkeypatch.setattr(
        store,
        "_dense_ranking",
        _recording(store._dense_ranking, "dense", seen, barrier),
    )
    monkeypatch.setattr(
        store,
        "_keyword_ranking",
        _recording(store._keyword_ranking, "keyword", seen, barrier),
    )

    result = await store.search_hybrid(
        SearchRequest(limit=10),
        dense=(1.0, 0.0, 0.0, 0.0),
        sparse=SparseVector((1,), (1.0,)),
    )

    assert {h.id for h in result.hits} == {1, 2, 3}
    dense, keyword = seen["dense"], seen["keyword"]
    assert dense["thread"] != keyword["thread"]
    assert dense["version"] == keyword["version"]
    assert dense["start"] < keyword["end"] and keyword["start"] < dense["end"]


@pytest.mark.parametrize("failing", ["dense", "keyword"])
async def test_one_failing_ranking_raises_after_the_other_returned(
    store, monkeypatch, failing
):
    done = threading.Event()
    other = "keyword" if failing == "dense" else "dense"
    real = {"dense": store._dense_ranking, "keyword": store._keyword_ranking}

    def broken(*args):
        raise RuntimeError("ranking failed")

    def slow(*args):
        time.sleep(0.05)
        result = real[other](*args)
        done.set()
        return result

    monkeypatch.setattr(store, f"_{failing}_ranking", broken)
    monkeypatch.setattr(store, f"_{other}_ranking", slow)

    with pytest.raises(RuntimeError, match="ranking failed"):
        await store.search_hybrid(
            SearchRequest(limit=10),
            dense=(1.0, 0.0, 0.0, 0.0),
            sparse=SparseVector((1,), (1.0,)),
        )
    assert done.is_set()


async def test_allowed_row_count_is_cached_by_version(tmp_path, monkeypatch):
    import lance

    s = LanceVectorStore(
        str(tmp_path),
        "counts",
        bm25_params=Bm25Params(k=1.2, b=0.75, avg_len=256.0),
        dense_dimension=4,
    )
    await s.ensure_ready()
    # One document of many chunks: a grouped search for two documents must
    # double its depth until the ranking runs out.
    rows = [
        ChunkRecord(
            id=i,
            payload={"doc_id": "1", "doc_type": "note", "user_id": "dana"},
            dense=(1.0, 0.01 * i, 0.0, 0.0),
        )
        for i in range(1, 21)
    ]
    await s.upsert_chunks(rows)
    calls = []
    real = lance.LanceDataset.count_rows

    def counting(self, *args, **kwargs):
        calls.append(self.version)
        return real(self, *args, **kwargs)

    monkeypatch.setattr(lance.LanceDataset, "count_rows", counting)
    grouped = SearchRequest(limit=2, group_by_document=True)
    doubled = []
    real_dense = s._dense_ranking

    def spy(ds, column, vector, where, k):
        doubled.append(k)
        return real_dense(ds, column, vector, where, k)

    monkeypatch.setattr(s, "_dense_ranking", spy)

    await s.search_dense((1.0, 0.0, 0.0, 0.0), grouped)
    assert len(doubled) > 1  # the depth was doubled
    assert len(calls) == 1

    await s.search_dense((1.0, 0.0, 0.0, 0.0), grouped)
    assert len(calls) == 1

    await s.upsert_chunks(
        [ChunkRecord(id=99, payload={"doc_id": "2"}, dense=(0.0, 1.0, 0.0, 0.0))]
    )
    await s.search_dense((1.0, 0.0, 0.0, 0.0), grouped)
    assert len(calls) == 2
    assert calls[1] > calls[0]


async def test_rankings_request_no_id_column(store, monkeypatch):
    import lance

    seen = []
    real = lance.LanceDataset.to_table

    def spy(self, *args, **kwargs):
        if "nearest" in kwargs or "full_text_query" in kwargs:
            seen.append(list(kwargs.get("columns") or []))
        return real(self, *args, **kwargs)

    monkeypatch.setattr(lance.LanceDataset, "to_table", spy)
    result = await store.search_hybrid(
        SearchRequest(limit=10),
        dense=(1.0, 0.0, 0.0, 0.0),
        sparse=SparseVector((1,), (1.0,)),
    )

    assert sorted(map(tuple, seen)) == [("_distance",), ("_score",)]
    # Fixed invented table; the order the store returned before the change
    # (checked against the ranking that read the id column).
    assert [h.id for h in result.hits] == [2, 1, 3]
    assert len({h.id for h in result.hits}) == len(result.hits)
