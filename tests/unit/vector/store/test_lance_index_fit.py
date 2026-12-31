"""One fit rule for the preload and the index watcher (ADR-047 §13).

Greedy in priority order (vector index, ``keyword``, ``excerpt``,
``file_path``): an index is warmed when its estimate plus the estimates
accepted before it fits ``LANCE_INDEX_CACHE_SIZE_BYTES``. Fake datasets drive
the rule; one test runs it on a real table and searches it.
"""

import asyncio
import logging
from types import SimpleNamespace

import lance
import pytest

from nextcloud_mcp_server import lance_settings as lance_options
from nextcloud_mcp_server.observability import metrics
from nextcloud_mcp_server.vector.store import ChunkRecord, SearchRequest, SparseVector
from nextcloud_mcp_server.vector.store.lance import Bm25Params, LanceVectorStore
from nextcloud_mcp_server.vector.store.lance import store as store_mod

pytestmark = pytest.mark.unit

TEXT = ("keyword (INVERTED)", "excerpt (INVERTED)", "file_path (INVERTED)")


def _store(path, **kwargs):
    return LanceVectorStore(
        str(path),
        "fit",
        bm25_params=Bm25Params(k=1.2, b=0.75, avg_len=256.0),
        dense_dimension=4,
        **kwargs,
    )


def _count(result: str) -> float:
    return metrics.vector_store_index_warmups_total.labels(
        store="lance", result=result
    )._value.get()


def _index(name, field, kind, uuid, total):
    return SimpleNamespace(
        name=name,
        field_names=[field],
        index_type=kind,
        total_size_bytes=total,
        segments=[SimpleNamespace(uuid=f"{uuid}-0", size_bytes=total)],
    )


def _pq_stats(rows: int) -> dict:
    """``index_stats`` of a one-segment IVF_PQ index."""
    return {
        "segments": [
            {
                "num_partitions": 2,
                "sub_index": {"nbits": 8, "dimension": 4, "num_sub_vectors": 2},
                "partitions": [{"size": rows // 2}, {"size": rows - rows // 2}],
            }
        ]
    }


VECTOR_STATS = _pq_stats(10_000)
VECTOR = store_mod.estimate_index_cache_bytes(VECTOR_STATS)
assert VECTOR is not None


class _FakeDs:
    def __init__(self, indexes, stats=None):
        self.indexes = indexes
        self.version = 1
        self.warmed: list[str] = []
        self._stats = stats
        if stats is not None:
            self.stats = SimpleNamespace(index_stats=lambda name: self._stats)

    def describe_indices(self):
        return self.indexes

    def prewarm_index(self, name, **kwargs):
        self.warmed.append(name)


def _indexes(text_disk: int, vector_disk: int = 1000, suffix: str = "a"):
    """In describe order (not priority order): the rule sorts them."""
    return [
        _index("fp", "file_path", "INVERTED", f"fp{suffix}", text_disk),
        _index("kw", "keyword", "INVERTED", f"kw{suffix}", text_disk),
        _index("ex", "excerpt", "INVERTED", f"ex{suffix}", text_disk),
        _index("vec", "dense", "IVF_PQ", f"vec{suffix}", vector_disk),
    ]


def _fake(tmp_path, monkeypatch, ds, cap, name="s"):
    s = _store(tmp_path / name, index_cache_size_bytes=cap)
    monkeypatch.setattr(s, "_ds", lambda: ds)
    monkeypatch.setattr(s, "session", SimpleNamespace(index_cache_size_bytes=lambda: 0))
    return s


def _preload(s):
    watcher = s.start_preload(timeout_seconds=30)
    watcher.join(10)
    return s.preload_state


# --- AC-2: everything fits ----------------------------------


def test_all_four_fit_vector_index_first_and_done(tmp_path, monkeypatch):
    ds = _FakeDs(_indexes(text_disk=10), stats=VECTOR_STATS)
    s = _fake(tmp_path, monkeypatch, ds, cap=VECTOR + 3 * 30)
    assert _preload(s) == "done"
    assert ds.warmed == ["vec", "kw", "ex", "fp"]


# --- AC-1 and AC-8: the vector index fits, the text indexes do not ---------------


def test_cap_of_the_vector_index_alone_skips_the_text_indexes(tmp_path, monkeypatch):
    ds = _FakeDs(_indexes(text_disk=10), stats=VECTOR_STATS)
    s = _fake(tmp_path, monkeypatch, ds, cap=VECTOR + 29)
    assert _preload(s) == "partial"
    assert ds.warmed == ["vec"]


def test_partial_preload_with_skipped_text_indexes_is_ready(tmp_path, monkeypatch):
    from nextcloud_mcp_server.vector.store import lance as lance_pkg  # noqa: PLC0415

    ds = _FakeDs(_indexes(text_disk=10), stats=VECTOR_STATS)
    s = _fake(tmp_path, monkeypatch, ds, cap=VECTOR)
    assert _preload(s) == "partial"
    monkeypatch.setattr(lance_pkg, "_store", s)
    # /health/ready is "not ready" only while the state is "pending"
    # (test_lance_lifespan.py runs the endpoint on this store).
    assert lance_pkg.preload_state() == "partial"


def test_nothing_fits_is_failed(tmp_path, monkeypatch):
    ds = _FakeDs(_indexes(text_disk=10), stats=VECTOR_STATS)
    s = _fake(tmp_path, monkeypatch, ds, cap=1)
    assert _preload(s) == "failed"
    assert ds.warmed == []


def _chunk(i: int) -> ChunkRecord:
    return ChunkRecord(
        id=i,
        payload={"doc_id": str(i), "excerpt": f"text {i}", "file_path": f"/n{i}.md"},
        dense=(1.0, float(i), 0.0, 0.0),
        sparse=SparseVector((i % 7,), (1.0,)),
    )


async def test_skipped_text_indexes_return_the_same_hybrid_hits(tmp_path, monkeypatch):
    big = _store(tmp_path, vector_index_type="IVF_FLAT", vector_index_partitions=2)
    await big.ensure_ready()
    await big.upsert_chunks([_chunk(i) for i in range(64)])
    await asyncio.to_thread(big.build_vector_index)
    ds = big._ds()
    plan = big._plan_warmups(ds, big._current_preload_indexes(ds))
    assert [f.label for f in plan] == ["dense (IVF)", *TEXT]
    assert all(f.estimate for f in plan)
    dense_estimate = plan[0].estimate

    small = _store(
        tmp_path,
        vector_index_type="IVF_FLAT",
        vector_index_partitions=2,
        index_cache_size_bytes=dense_estimate,
    )
    await small.ensure_ready()
    fields = {i.name: i.field_names[0] for i in ds.describe_indices()}
    warmed: list[str] = []
    real = lance.LanceDataset.prewarm_index

    def spy(self, name, **kwargs):
        warmed.append(fields[name])
        return real(self, name, **kwargs)

    monkeypatch.setattr(lance.LanceDataset, "prewarm_index", spy)
    await big.preload(30)
    assert big.preload_state == "done"
    assert warmed == ["dense", "keyword", "excerpt", "file_path"]
    warmed.clear()
    await small.preload(30)
    assert small.preload_state == "partial"
    assert warmed == ["dense"]

    request = SearchRequest(limit=10)
    query = dict(dense=(1.0, 3.0, 0.0, 0.0), sparse=SparseVector((3,), (1.0,)))
    want = await big.search_hybrid(request, **query)
    got = await small.search_hybrid(request, **query)
    assert want.hits
    assert [h.id for h in got.hits] == [h.id for h in want.hits]


# --- AC-3: the preload and the watcher decide alike ------------------------------


def test_preload_and_watcher_decide_alike_through_one_function(tmp_path, monkeypatch):
    cap = VECTOR + 30 + 5  # vector and keyword (30 each) fit, excerpt does not
    calls: list[str] = []
    real = LanceVectorStore._plan_warmups

    def spy(self, ds, current):
        calls.append(self.name)
        return real(self, ds, current)

    monkeypatch.setattr(LanceVectorStore, "_plan_warmups", spy)
    pre_ds = _FakeDs(_indexes(text_disk=10), stats=VECTOR_STATS)
    pre = _fake(tmp_path, monkeypatch, pre_ds, cap, "pre")
    watch_ds = _FakeDs(_indexes(text_disk=10), stats=VECTOR_STATS)
    watch = _fake(tmp_path, monkeypatch, watch_ds, cap, "watch")

    pre._preload()
    # All indexes new to this store: no preload ran.
    loaded = watch.watch_indexes_once()

    assert len(calls) == 2
    assert pre_ds.warmed == watch_ds.warmed == ["vec", "kw"]
    assert loaded == ["dense (IVF)", "keyword (INVERTED)"]
    assert set(pre._warmed) == set(watch._warmed)


# --- AC-4: a changed vector index that fits alone is warmed ----------------------


def test_watcher_warms_a_changed_vector_index_that_fits_alone(tmp_path, monkeypatch):
    ds = _FakeDs(_indexes(text_disk=1000), stats=VECTOR_STATS)
    s = _fake(tmp_path, monkeypatch, ds, cap=VECTOR + 10)
    for idx in ds.indexes:
        s._warmed[idx.field_names[0]] = store_mod._index_identity(idx)
    s._warmed["dense"] = ("vec", "old-0")
    # The four together (VECTOR + 3 * 3000) exceed the cap.
    assert s.watch_indexes_once() == ["dense (IVF)"]
    assert ds.warmed == ["vec"]


# --- AC-5: greedy, a skipped index adds nothing ----------------------------------


def test_too_large_vector_index_is_skipped_and_keyword_warmed(tmp_path, monkeypatch):
    ds = _FakeDs(_indexes(text_disk=10), stats=VECTOR_STATS)
    s = _fake(tmp_path, monkeypatch, ds, cap=VECTOR - 1)
    assert 30 * 3 < VECTOR - 1
    assert _preload(s) == "partial"
    assert ds.warmed == ["kw", "ex", "fp"]

    ds = _FakeDs(_indexes(text_disk=10), stats=VECTOR_STATS)
    s = _fake(tmp_path, monkeypatch, ds, cap=35, name="t")
    assert _preload(s) == "partial"
    assert ds.warmed == ["kw"]


# --- AC-6: one WARNING per skip, counted, not seen again by the watcher ----------


def test_preload_skips_warn_count_and_the_watcher_leaves_them(
    tmp_path, monkeypatch, caplog
):
    ds = _FakeDs(_indexes(text_disk=10), stats=VECTOR_STATS)
    s = _fake(tmp_path, monkeypatch, ds, cap=VECTOR)
    skipped = _count("skipped_too_large")
    with caplog.at_level(logging.WARNING):
        s._preload()
    warnings = [r.getMessage() for r in caplog.records if r.levelno == logging.WARNING]
    assert len(warnings) == 3
    for label, message in zip(TEXT, warnings, strict=True):
        assert label in message
        assert "estimated 30 bytes" in message
        assert f"plus {VECTOR} bytes" in message
        assert f"LANCE_INDEX_CACHE_SIZE_BYTES={VECTOR}" in message
    assert _count("skipped_too_large") == skipped + 3

    caplog.clear()
    with caplog.at_level(logging.WARNING):
        assert s.watch_indexes_once() == []
    assert not [r for r in caplog.records if r.levelno >= logging.WARNING]
    assert ds.warmed == ["vec"]
    assert _count("skipped_too_large") == skipped + 3


def test_preload_summary_lists_skipped_apart_from_failed(tmp_path, monkeypatch, caplog):
    ds = _FakeDs(_indexes(text_disk=10), stats=VECTOR_STATS)
    s = _fake(tmp_path, monkeypatch, ds, cap=VECTOR + 30)

    def broken(name, **kwargs):
        if name == "kw":
            raise OSError("gone")
        ds.warmed.append(name)

    ds.prewarm_index = broken
    with caplog.at_level(logging.INFO):
        loaded, missing = s._preload()
    # A failed index was accepted: its estimate still counts.
    assert loaded == ["dense (IVF)"]
    assert missing == ["keyword (INVERTED)", "excerpt (INVERTED)", *TEXT[2:]]
    summary = next(
        r.getMessage()
        for r in caplog.records
        if "index preload: loaded" in r.getMessage()
    )
    assert "skipped (too large) excerpt (INVERTED), file_path (INVERTED)" in summary
    assert "failed keyword (INVERTED)" in summary


# --- AC-7: the vector estimate comes from the index stats ------------------------


def test_vector_estimate_from_the_stats_in_both_paths(tmp_path, monkeypatch):
    # Disk size x 8 would be far above the cap; the stats estimate fits it.
    big_disk = VECTOR
    pre_ds = _FakeDs(_indexes(text_disk=10, vector_disk=big_disk), stats=VECTOR_STATS)
    pre = _fake(tmp_path, monkeypatch, pre_ds, cap=VECTOR, name="pre")
    vec = pre_ds.indexes[-1]
    assert pre._estimate(pre_ds, "dense", "IVF", vec) == VECTOR
    pre._preload()
    assert pre_ds.warmed == ["vec"]

    watch_ds = _FakeDs(_indexes(text_disk=10, vector_disk=big_disk), stats=VECTOR_STATS)
    watch = _fake(tmp_path, monkeypatch, watch_ds, cap=VECTOR, name="watch")
    assert watch.watch_indexes_once() == ["dense (IVF)"]


@pytest.mark.parametrize(
    "stats",
    [None, {"segments": [{"num_partitions": 2, "sub_index": {}, "partitions": []}]}],
    ids=["unreadable", "missing-field"],
)
def test_vector_estimate_falls_back_to_disk_times_eight(tmp_path, monkeypatch, stats):
    ds = _FakeDs(_indexes(text_disk=10, vector_disk=1000), stats=stats)
    s = _fake(tmp_path, monkeypatch, ds, cap=8000)
    vec = ds.indexes[-1]
    assert lance_options.DEFAULT_VECTOR_INDEX_CACHE_RATIO == 8.0
    assert s._estimate(ds, "dense", "IVF", vec) == 8000
    # The preload still runs: the vector index fills the cap alone.
    assert _preload(s) == "partial"
    assert ds.warmed == ["vec"]


# --- AC-11: text default x 3, then the measured ratio ----------------------------


@pytest.mark.parametrize("field", ["keyword", "excerpt", "file_path"])
def test_text_estimate_default_three_then_measured(tmp_path, monkeypatch, field):
    idx = _index("t", field, "INVERTED", "a", 100)
    ds = _FakeDs([idx])
    cache = {"size": 0}
    s = _fake(tmp_path, monkeypatch, ds, cap=10_000)
    monkeypatch.setattr(
        s, "session", SimpleNamespace(index_cache_size_bytes=lambda: cache["size"])
    )
    assert lance_options.DEFAULT_TEXT_INDEX_CACHE_RATIO == 3.0
    assert s._estimate(ds, field, "INVERTED", idx) == 300

    def prewarm(name, **kwargs):
        cache["size"] += 520

    ds.prewarm_index = prewarm
    s._preload()
    assert s._estimate(ds, field, "INVERTED", idx) == 520
