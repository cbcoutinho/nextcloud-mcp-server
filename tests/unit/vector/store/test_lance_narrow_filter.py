"""Narrow-filter search method: every partition when the index fits the cache (ADR-047)."""

from __future__ import annotations

import asyncio
import logging
import math

import numpy as np
import pyarrow as pa
import pytest

lance = pytest.importorskip("lance")

from nextcloud_mcp_server.vector.store import (  # noqa: E402
    ChunkRecord,
    Eq,
    SearchRequest,
    SparseVector,
)
from nextcloud_mcp_server.vector.store.lance.keyword import Bm25Params  # noqa: E402
from nextcloud_mcp_server.vector.store.lance.store import (  # noqa: E402
    LanceVectorStore,
    decode_id,
    estimate_index_cache_bytes,
)

PARAMS = Bm25Params(k=1.2, b=0.75, avg_len=256.0)
LOGGER = "nextcloud_mcp_server.vector.store.lance.store"


def _store(path, dim, **kwargs) -> LanceVectorStore:
    kwargs.setdefault("bm25_params", PARAMS)
    return LanceVectorStore(str(path), "chunks", dense_dimension=dim, **kwargs)


def _capture_nearest(monkeypatch) -> list[dict]:
    seen: list[dict] = []
    original = lance.LanceDataset.to_table

    def to_table(self, *args, **kwargs):
        if kwargs.get("nearest") is not None:
            seen.append(dict(kwargs["nearest"]))
        return original(self, *args, **kwargs)

    monkeypatch.setattr(lance.LanceDataset, "to_table", to_table)
    return seen


def _records(vectors, owners, start=0):
    return [
        ChunkRecord(
            start + i,
            {"doc_id": str(start + i), "user_id": owner, "excerpt": "x"},
            dense=tuple(float(x) for x in vec),
            sparse=SparseVector((1,), (1.0,)),
        )
        for i, (vec, owner) in enumerate(zip(vectors, owners, strict=True))
    ]


def _clustered(n, dim, clusters, seed):
    rng = np.random.default_rng(seed)
    centres = rng.normal(size=(clusters, dim)).astype(np.float32)
    labels = rng.integers(0, clusters, size=n)
    return centres[labels] + 0.3 * rng.normal(size=(n, dim)).astype(np.float32)


async def _indexed(tmp_path, *, n=3000, dim=32, partitions=8, **kwargs):
    """An IVF_PQ-indexed store where one owner ("carol") has every 50th row."""
    kwargs.setdefault("exact_scan_max_rows", 100)
    store = _store(
        tmp_path,
        dim,
        vector_index_type="IVF_PQ",
        vector_index_partitions=partitions,
        **kwargs,
    )
    await store.ensure_ready()
    vectors = _clustered(n, dim, 8, seed=3)
    owners = ["carol" if i % 50 == 0 else "dave" for i in range(n)]
    for start in range(0, n, 1000):
        await store.upsert_chunks(
            _records(vectors[start : start + 1000], owners[start : start + 1000], start)
        )
    await asyncio.to_thread(store.build_vector_index)
    return store, vectors


NARROW = SearchRequest(filter=Eq("user_id", "carol"), limit=5)
WIDE = SearchRequest(filter=Eq("user_id", "dave"), limit=5)


# --- method choice (AC-1) --------------------------------------------------------


async def test_small_table_without_index_scans_exactly(tmp_path, monkeypatch):
    seen = _capture_nearest(monkeypatch)
    store = _store(tmp_path, 8, exact_scan_max_rows=1000)
    await store.ensure_ready()
    vectors = _clustered(200, 8, 4, seed=1)
    await store.upsert_chunks(_records(vectors, ["carol"] * 200))
    await asyncio.to_thread(store.build_vector_index)  # below the threshold: no-op
    hits = await store.search_dense(tuple(vectors[0]), NARROW)
    assert hits.hits
    assert seen[-1]["use_index"] is False
    assert "minimum_nprobes" not in seen[-1]


@pytest.mark.parametrize("nprobes", ["auto", 3])
async def test_narrow_filter_probes_every_partition_when_index_fits(
    tmp_path, monkeypatch, nprobes
):
    seen = _capture_nearest(monkeypatch)
    store, vectors = await _indexed(tmp_path, nprobes=nprobes, search_candidates=40)
    ds = store._ds()
    [index] = [i for i in ds.describe_indices() if "dense" in i.field_names]
    partitions, estimate = store._index_info(ds, index)
    assert partitions == 8
    assert estimate is not None
    store._index_cache_size_bytes = estimate  # the whole cap, no headroom

    await store.search_dense(tuple(vectors[0]), NARROW)
    assert seen[-1]["use_index"] is True
    assert seen[-1]["minimum_nprobes"] == 8
    assert seen[-1]["refine_factor"] == math.ceil(40 / 5)


@pytest.mark.parametrize("nprobes", ["auto", 3])
async def test_narrow_filter_scans_exactly_when_index_does_not_fit(
    tmp_path, monkeypatch, nprobes
):
    seen = _capture_nearest(monkeypatch)
    store, vectors = await _indexed(tmp_path, nprobes=nprobes, index_cache_size_bytes=1)
    hits = await store.search_dense(tuple(vectors[0]), NARROW)
    assert hits.hits
    assert seen[-1]["use_index"] is False
    assert "minimum_nprobes" not in seen[-1]


@pytest.mark.parametrize("cap", [1, 2**34])
@pytest.mark.parametrize(("nprobes", "want"), [("auto", math.ceil(8 / 5)), (3, 3)])
async def test_wide_filter_keeps_the_nprobes_setting(
    tmp_path, monkeypatch, cap, nprobes, want
):
    seen = _capture_nearest(monkeypatch)
    store, vectors = await _indexed(
        tmp_path, nprobes=nprobes, index_cache_size_bytes=cap
    )
    await store.search_dense(tuple(vectors[1]), WIDE)
    assert seen[-1]["use_index"] is True
    assert seen[-1]["minimum_nprobes"] == want


# --- recall on the all-partition path (AC-2) -------------------------------------


def _recall(got, want):
    return len(set(got) & set(want)) / len(want)


async def test_all_partition_recall_against_an_exact_scan(tmp_path):
    n, dim, partitions = 20_000, 64, 32
    rng = np.random.default_rng(11)
    vectors = _clustered(n, dim, 40, seed=11)
    owner_rows = set(rng.choice(n, size=300, replace=False).tolist())
    owners = ["erin" if i in owner_rows else "frank" for i in range(n)]
    store = _store(
        tmp_path,
        dim,
        vector_index_type="IVF_PQ",
        vector_index_partitions=partitions,
        exact_scan_max_rows=1000,
        index_cache_size_bytes=2**34,
    )
    await store.ensure_ready()
    # 5,000-row writes: the owner's rows land in every fragment.
    for start in range(0, n, 5000):
        await store.upsert_chunks(
            _records(vectors[start : start + 5000], owners[start : start + 5000], start)
        )
    await asyncio.to_thread(store.build_vector_index)
    ds = store._ds()
    [index] = [i for i in ds.describe_indices() if "dense" in i.field_names]
    assert store._narrow_filter_partitions(ds, index) == partitions
    where = store._where(Eq("user_id", "erin"), ds)

    queries = _clustered(60, dim, 40, seed=12)
    full, partial = [], []
    for q in queries:
        exact = (
            ds.to_table(
                columns=["_distance"],
                nearest={
                    "column": "dense",
                    "q": list(q),
                    "k": 10,
                    "metric": "cosine",
                    "use_index": False,
                },
                filter=where,
                prefilter=True,
                with_row_id=True,
            )
            .column("_rowid")
            .to_pylist()
        )
        # Rankings key on the Lance row id (ids are read once, for the hits).
        got = [r for r, _r, _s in store._dense_ranking(ds, "dense", q, where, 10)]
        few = (
            ds.to_table(
                columns=["_distance"],
                nearest={
                    "column": "dense",
                    "q": list(q),
                    "k": 10,
                    "metric": "cosine",
                    "use_index": True,
                    "minimum_nprobes": math.ceil(partitions / 5),
                    "refine_factor": 4,
                },
                filter=where,
                prefilter=True,
                with_row_id=True,
            )
            .column("_rowid")
            .to_pylist()
        )
        full.append(_recall(got, exact))
        partial.append(_recall(few, exact))
    assert np.mean(full) >= 0.97
    assert np.mean(full) >= np.mean(partial)


# --- rows appended after the build (AC-3) ----------------------------------------


async def test_unindexed_rows_are_found_in_exact_order(tmp_path):
    dim = 32
    store, _vectors = await _indexed(tmp_path, dim=dim, index_cache_size_bytes=2**34)
    late = _clustered(20, dim, 2, seed=21)
    await store.upsert_chunks(_records(late, ["grace"] * 20, start=10_000))
    ds = store._ds()
    [index] = [i for i in ds.describe_indices() if "dense" in i.field_names]
    assert store._narrow_filter_partitions(ds, index) == 8
    where = store._where(Eq("user_id", "grace"), ds)
    q = list(late[0])
    exact = (
        ds.to_table(
            columns=["id"],
            nearest={
                "column": "dense",
                "q": q,
                "k": 10,
                "metric": "cosine",
                "use_index": False,
            },
            filter=where,
            prefilter=True,
        )
        .column("id")
        .to_pylist()
    )
    hits = await store.search_dense(
        tuple(q), SearchRequest(filter=Eq("user_id", "grace"), limit=10)
    )
    assert len(exact) == 10
    assert [h.id for h in hits.hits] == [decode_id(i) for i in exact]


# --- estimate against Lance's own count (AC-7) -----------------------------------


@pytest.mark.parametrize(
    ("dim", "sub_vectors", "partitions", "rows"),
    [(64, 8, 4, 4000), (128, 16, 8, 4000), (256, 32, 16, 6000)],
)
def test_estimate_covers_lances_cache_count(
    tmp_path, dim, sub_vectors, partitions, rows
):
    rng = np.random.default_rng(dim)
    flat = rng.random((rows, dim), dtype=np.float32).ravel()
    table = pa.table(
        {
            "id": pa.array(range(rows)),
            "dense": pa.FixedSizeListArray.from_arrays(pa.array(flat), dim),
        }
    )
    uri = str(tmp_path / "t.lance")
    ds = lance.write_dataset(table, uri)
    ds.create_index(
        "dense",
        "IVF_PQ",
        num_partitions=partitions,
        num_sub_vectors=sub_vectors,
        metric="cosine",
    )
    [index] = ds.describe_indices()
    estimate = estimate_index_cache_bytes(ds.stats.index_stats(index.name))
    session = lance.Session(index_cache_size_bytes=2**31)
    lance.dataset(uri, session=session).prewarm_index(index.name)
    counted = int(session.index_cache_size_bytes())
    assert estimate is not None
    assert counted <= estimate <= 1.5 * counted, (estimate, counted)


# --- one log line per index key (AC-8) -------------------------------------------


@pytest.mark.parametrize("fits", [True, False])
async def test_first_narrow_search_logs_the_method_once(tmp_path, caplog, fits):
    store, vectors = await _indexed(
        tmp_path, index_cache_size_bytes=2**34 if fits else 1
    )
    ds = store._ds()
    [index] = [i for i in ds.describe_indices() if "dense" in i.field_names]
    estimate = estimate_index_cache_bytes(ds.stats.index_stats(index.name))
    store._index_info_by_key.clear()
    with caplog.at_level(logging.INFO, logger=LOGGER):
        await store.search_dense(tuple(vectors[0]), NARROW)
        first = [
            r.getMessage() for r in caplog.records if "cache estimate" in r.getMessage()
        ]
        await store.search_dense(tuple(vectors[1]), NARROW)
        both = [
            r.getMessage() for r in caplog.records if "cache estimate" in r.getMessage()
        ]
    assert len(first) == 1
    assert both == first
    [line] = first
    assert str(estimate) in line
    assert str(store._index_cache_size_bytes) in line
    if fits:
        assert "probe every partition" in line
    else:
        assert "scan exactly" in line
        assert "LANCE_INDEX_CACHE_SIZE_BYTES" in line


# --- unreadable stats fall back to the exact scan (AC-9) -------------------------


def _raise(*_a, **_k):
    raise RuntimeError("stats unavailable")


def _without_sub_index(original):
    def stats(self, name):
        out = original(self, name)
        for seg in out["segments"]:
            seg.pop("sub_index", None)
        return out

    return stats


@pytest.mark.parametrize("broken", ["raise", "no_sub_index"])
async def test_unreadable_stats_scan_exactly(tmp_path, monkeypatch, broken):
    store, vectors = await _indexed(tmp_path, index_cache_size_bytes=2**34)
    seen = _capture_nearest(monkeypatch)
    store._index_info_by_key.clear()
    stats_type = type(store._ds().stats)
    if broken == "raise":
        monkeypatch.setattr(stats_type, "index_stats", _raise)
    else:
        monkeypatch.setattr(
            stats_type, "index_stats", _without_sub_index(stats_type.index_stats)
        )
    hits = await store.search_dense(tuple(vectors[0]), NARROW)
    assert hits.hits
    assert seen[-1]["use_index"] is False
