"""Lance search reads, preload order and provisional index defaults (ADR-047)."""

from __future__ import annotations

import asyncio
import logging
import math
import re

import numpy as np
import pytest

lance = pytest.importorskip("lance")

from nextcloud_mcp_server import lance_settings  # noqa: E402
from nextcloud_mcp_server.vector.store import (  # noqa: E402
    ChunkRecord,
    Eq,
    SearchRequest,
    SparseVector,
)
from nextcloud_mcp_server.vector.store.lance.keyword import Bm25Params  # noqa: E402
from nextcloud_mcp_server.vector.store.lance.store import (  # noqa: E402
    LanceVectorStore,
)

PARAMS = Bm25Params(k=1.2, b=0.75, avg_len=256.0)
DIM = 16


def _store(path, dim=DIM, **kwargs) -> LanceVectorStore:
    kwargs.setdefault("bm25_params", PARAMS)
    return LanceVectorStore(str(path), "chunks", dense_dimension=dim, **kwargs)


def _rows(n, *, dim=DIM, seed=7, every_without_vector=0):
    rng = np.random.default_rng(seed)
    vectors = rng.random((n, dim), dtype=np.float32) - 0.5
    rows, kept = [], {}
    for i in range(n):
        owner = "alice" if i % 10 == 0 else "bob"
        dense = None
        if not every_without_vector or i % every_without_vector:
            dense = tuple(float(x) for x in vectors[i])
            kept[i] = (owner, vectors[i])
        rows.append(
            ChunkRecord(
                i,
                {"doc_id": str(i), "user_id": owner, "excerpt": f"text {i}"},
                dense=dense,
                sparse=SparseVector((1, 2 + i % 3), (1.0, 1.0)),
            )
        )
    return rows, kept


async def _filled(store, n, **kwargs):
    await store.ensure_ready()
    rows, kept = _rows(n, **kwargs)
    for start in range(0, n, 1000):
        await store.upsert_chunks(rows[start : start + 1000])
    return kept


# --- partitions, sub-vectors, nprobes (AC-12) -----------------------------------


@pytest.mark.parametrize(
    ("rows", "partitions"),
    [
        (0, 16),
        (10_000, 16),
        (100_000, 32),
        (250_000, 64),
        (1_000_000, 256),
        (5_000_000, 1024),
        (10_000_000, 1024),
        (100_000_000, 1024),
    ],
)
def test_auto_partitions_is_the_nearest_power_of_two(rows, partitions):
    assert lance_settings.auto_partitions(rows) == partitions


async def test_build_with_auto_follows_the_row_count(tmp_path, monkeypatch):
    store = _store(tmp_path, dim=1024)
    await store.ensure_ready()
    built: list[dict] = []
    monkeypatch.setattr(
        lance.LanceDataset,
        "create_index",
        lambda self, column, kind, **kw: built.append(kw),
    )
    for rows, want in ((50_000, 16), (100_000, 32), (1_000_000, 256)):
        monkeypatch.setattr(
            lance.LanceDataset, "count_rows", lambda self, *a, _n=rows, **k: _n
        )
        await asyncio.to_thread(store.build_vector_index)
        assert built[-1]["num_partitions"] == want
        assert built[-1]["num_sub_vectors"] == 128


def _capture_nearest(monkeypatch) -> list[dict]:
    seen: list[dict] = []
    original = lance.LanceDataset.to_table

    def to_table(self, *args, **kwargs):
        if kwargs.get("nearest") is not None:
            seen.append(dict(kwargs["nearest"]))
        return original(self, *args, **kwargs)

    monkeypatch.setattr(lance.LanceDataset, "to_table", to_table)
    return seen


async def test_explicit_settings_win_and_auto_nprobes_reads_the_index(
    tmp_path, monkeypatch
):
    seen = _capture_nearest(monkeypatch)
    builder = _store(
        tmp_path,
        vector_index_type="IVF_FLAT",
        vector_index_partitions=10,
        exact_scan_max_rows=50,
    )
    await _filled(builder, 1000)
    await asyncio.to_thread(builder.build_vector_index)
    [idx] = [
        i
        for i in lance.dataset(builder.uri).describe_indices()
        if "dense" in i.field_names
    ]
    stats = lance.dataset(builder.uri).stats.index_stats(idx.name)
    assert stats["segments"][0]["num_partitions"] == 10

    # Another store whose own partition setting differs: auto probes the
    # built index's ceil(10 / 5) = 2, not the setting.
    reader = _store(tmp_path, vector_index_partitions=4096, exact_scan_max_rows=50)
    query = tuple([0.1] * DIM)
    await reader.search_dense(query, SearchRequest(limit=3))
    assert seen[-1]["use_index"] is True
    assert seen[-1]["minimum_nprobes"] == math.ceil(10 / 5)

    explicit = _store(tmp_path, nprobes=9, exact_scan_max_rows=50)
    await explicit.search_dense(query, SearchRequest(limit=3))
    assert seen[-1]["minimum_nprobes"] == 9


# --- no read of the vector column to filter (AC-1) ------------------------------


@pytest.mark.parametrize("owner", [None, "bob"])
async def test_dense_ranking_reads_a_fraction_of_the_vector_column(tmp_path, owner):
    dim, rows = 64, 8000
    store = _store(
        tmp_path,
        dim=dim,
        vector_index_partitions=16,
        exact_scan_max_rows=100,
    )
    await store.ensure_ready()
    batch, _kept = _rows(rows, dim=dim)
    for start in range(0, rows, 1000):
        await store.upsert_chunks(batch[start : start + 1000])
    await asyncio.to_thread(store.build_vector_index)
    column_bytes = rows * dim * 4
    query = [0.05] * dim
    ds = store._ds()
    where = store._where(Eq("user_id", owner), ds) if owner else None
    store._dense_ranking(ds, "dense", query, where, 10)  # open the index once
    # The counters add up over the dataset's life: measure the difference.
    before = ds.io_stats_snapshot().read_bytes
    ranked = store._dense_ranking(ds, "dense", query, where, 10)
    read = ds.io_stats_snapshot().read_bytes - before
    assert len(ranked) == 10
    assert read < column_bytes / 10, (read, column_bytes)


# --- rows without a vector never match (AC-2) -----------------------------------


def _reference(kept, query, owner, limit):
    q = np.asarray(query, dtype=np.float64)
    scored = []
    for i, (who, vec) in kept.items():
        if owner is not None and who != owner:
            continue
        v = vec.astype(np.float64)
        scored.append((i, float(q @ v / (np.linalg.norm(q) * np.linalg.norm(v)))))
    scored.sort(key=lambda t: -t[1])
    return scored[:limit]


@pytest.mark.parametrize("indexed", [True, False])
@pytest.mark.parametrize("owner", [None, "alice"])
async def test_rows_without_a_vector_never_match(tmp_path, indexed, owner):
    store = _store(
        tmp_path,
        vector_index_type="IVF_FLAT",
        vector_index_partitions=4,
        # Every partition probed: the indexed path is then exact too.
        nprobes=4,
        exact_scan_max_rows=10 if indexed else 100_000,
    )
    kept = await _filled(store, 1200, every_without_vector=3)
    if indexed:
        await asyncio.to_thread(store.build_vector_index)
    request = SearchRequest(filter=Eq("user_id", owner) if owner else None, limit=10)
    for query in ([0.3] * DIM, [(-1.0) ** j for j in range(DIM)]):
        want = _reference(kept, query, owner, 10)
        dense = await store.search_dense(tuple(query), request)
        assert [h.id for h in dense.hits] == [i for i, _ in want]
        assert [h.score for h in dense.hits] == pytest.approx(
            [s for _, s in want], abs=1e-4
        )
        # Hybrid with a keyword that matches nothing: the fused order is
        # the dense ranking's.
        hybrid = await store.search_hybrid(
            request, dense=tuple(query), sparse=SparseVector((99,), (1.0,))
        )
        assert [h.id for h in hybrid.hits] == [i for i, _ in want]


# --- preload: order, partial state, cache size (AC-3, AC-4, AC-5, AC-16) ---------


async def _indexed_default_store(tmp_path):
    store = _store(tmp_path)  # every setting at its default
    await _filled(store, 6000)
    await asyncio.to_thread(store.build_vector_index)
    return store


def _field_of(store, name):
    return {
        i.name: i.field_names[0] for i in lance.dataset(store.uri).describe_indices()
    }[name]


async def test_preload_loads_dense_before_keyword_and_ends_done(tmp_path, monkeypatch):
    store = await _indexed_default_store(tmp_path)
    warmed: list[str] = []
    original = lance.LanceDataset.prewarm_index

    def spy(self, name, **kwargs):
        warmed.append(_field_of(store, name))
        return original(self, name, **kwargs)

    monkeypatch.setattr(lance.LanceDataset, "prewarm_index", spy)
    await store.preload(60)
    assert store.preload_state == "done"
    assert warmed == ["dense", "keyword", "excerpt", "file_path"]


async def test_first_filtered_search_after_preload_loads_no_partition(
    tmp_path, monkeypatch
):
    store = await _indexed_default_store(tmp_path)
    await store.preload(60)
    assert store.preload_state == "done"
    plans: list[str] = []
    original = lance.LanceDataset.to_table

    def to_table(self, *args, **kwargs):
        nearest = kwargs.get("nearest")
        if nearest is not None and nearest.get("use_index"):
            # The plan of this very ranking, run before it: analyze_plan
            # executes the same query on the same dataset and session.
            plans.append(
                self.scanner(
                    columns=kwargs["columns"],
                    nearest=dict(nearest),
                    filter=kwargs.get("filter"),
                    prefilter=True,
                ).analyze_plan()
            )
        return original(self, *args, **kwargs)

    monkeypatch.setattr(lance.LanceDataset, "to_table", to_table)
    request = SearchRequest(filter=Eq("user_id", "bob"), limit=20)
    await store.search_hybrid(
        request, dense=tuple([0.2] * DIM), sparse=SparseVector((1,), (1.0,))
    )
    [plan] = plans
    [ann] = [line for line in plan.splitlines() if "ANNSubIndex" in line]
    # Scalar index pages of the filter column may load on first use; only
    # the vector partitions are checked here.
    assert re.search(r"index_cache_misses=0\b", ann), ann
    assert re.search(r"parts_loaded=0\b", ann), ann


async def test_one_failing_index_leaves_the_others_loaded(
    tmp_path, monkeypatch, caplog
):
    store = await _indexed_default_store(tmp_path)
    warmed: list[str] = []
    original = lance.LanceDataset.prewarm_index

    def flaky(self, name, **kwargs):
        field = _field_of(store, name)
        if field == "excerpt":
            raise OSError("1 partition(s) are not fully resident\nmore detail")
        warmed.append(field)
        return original(self, name, **kwargs)

    monkeypatch.setattr(lance.LanceDataset, "prewarm_index", flaky)
    with caplog.at_level(logging.INFO, logger=store_logger()):
        await store.preload(60)
    assert warmed == ["dense", "keyword", "file_path"]
    assert store.preload_state == "partial"
    assert store.preload_done  # /health/ready: ready for every state but pending
    failed = [r.getMessage() for r in caplog.records if r.levelno == logging.WARNING]
    assert any(
        "excerpt (INVERTED)" in m and "OSError" in m and "more detail" not in m
        for m in failed
    ), failed
    summary = [
        r.getMessage() for r in caplog.records if "failed excerpt" in r.getMessage()
    ]
    assert len(summary) == 1, caplog.text


async def test_preload_logs_the_cache_size_and_warns_near_the_cap(tmp_path, caplog):
    store = await _indexed_default_store(tmp_path)
    with caplog.at_level(logging.INFO, logger=store_logger()):
        await store.preload(60)
    size = store.session.index_cache_size_bytes()
    cap = lance_settings.DEFAULT_INDEX_CACHE_SIZE_BYTES
    info = [r.getMessage() for r in caplog.records if "index cache" in r.getMessage()]
    assert any(str(cap) in m and str(size) in m for m in info), info
    assert "LANCE_INDEX_CACHE_SIZE_BYTES=" not in caplog.text

    caplog.clear()
    store._index_cache_size_bytes = math.floor(size / 0.9)  # size is 90% of cap
    with caplog.at_level(logging.INFO, logger=store_logger()):
        store._log_cache_size()
    warnings = [r for r in caplog.records if r.levelno == logging.WARNING]
    assert len(warnings) == 1
    assert "LANCE_INDEX_CACHE_SIZE_BYTES" in warnings[0].getMessage()


def store_logger() -> str:
    return "nextcloud_mcp_server.vector.store.lance.store"
