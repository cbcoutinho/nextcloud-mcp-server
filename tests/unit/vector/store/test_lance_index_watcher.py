"""The API server's index watcher warms a new or updated index in the
background (ADR-047 §13). Cycles are called directly: no sleeps."""

import logging
import threading
from types import SimpleNamespace

import pytest

from nextcloud_mcp_server import lance_settings as lance_options
from nextcloud_mcp_server.observability import metrics
from nextcloud_mcp_server.vector.store import ChunkRecord, SparseVector
from nextcloud_mcp_server.vector.store.lance import Bm25Params, LanceVectorStore
from nextcloud_mcp_server.vector.store.lance import store as store_mod

pytestmark = pytest.mark.unit

CAP = 512 * 1024 * 1024


def _store(path, **kwargs):
    return LanceVectorStore(
        str(path),
        "watch",
        bm25_params=Bm25Params(k=1.2, b=0.75, avg_len=256.0),
        dense_dimension=4,
        **kwargs,
    )


def _count(result: str) -> float:
    return metrics.vector_store_index_warmups_total.labels(
        store="lance", result=result
    )._value.get()


def _index(name, field, kind, uuid, total=None, segment_sizes=(None,)):
    return SimpleNamespace(
        name=name,
        field_names=[field],
        index_type=kind,
        total_size_bytes=total,
        segments=[
            SimpleNamespace(uuid=f"{uuid}-{n}", size_bytes=s)
            for n, s in enumerate(segment_sizes)
        ],
    )


class _FakeDs:
    def __init__(self, indexes):
        self.indexes = indexes
        self.version = 1
        self.warmed: list[str] = []

    def describe_indices(self):
        return self.indexes

    def prewarm_index(self, name, **kwargs):
        self.warmed.append(name)


@pytest.fixture
def fake(tmp_path, monkeypatch):
    s = _store(tmp_path)
    ds = _FakeDs([])
    monkeypatch.setattr(s, "_ds", lambda: ds)
    monkeypatch.setattr(s, "_index_partitions", lambda ds, idx: 16)
    cache = {"size": 0}
    monkeypatch.setattr(
        s,
        "session",
        SimpleNamespace(index_cache_size_bytes=lambda: cache["size"]),
    )
    return s, ds, cache


async def test_an_index_built_by_another_store_is_warmed_once(tmp_path, monkeypatch):
    api = _store(tmp_path)
    await api.ensure_ready()
    await api.upsert_chunks(
        [
            ChunkRecord(
                id=i,
                payload={"doc_id": str(i), "excerpt": f"word {i}"},
                dense=(1.0, 0.1 * i, 0.0, 0.0),
                sparse=SparseVector((1,), (1.0,)),
            )
            for i in range(1, 6)
        ]
    )
    api._preload()
    # Another "process" builds an index after the preload.
    other = _store(tmp_path)
    before = {
        i.name for i in other._ds().describe_indices() if "keyword" in i.field_names
    }
    other._ds().create_scalar_index(
        "excerpt", "INVERTED", replace=True, with_position=True
    )

    warmed: list[str] = []
    searched: list[str] = []
    real = store_mod.lance.LanceDataset.prewarm_index

    def spy(self, name, **kwargs):
        warmed.append(name)
        return real(self, name, **kwargs)

    monkeypatch.setattr(store_mod.lance.LanceDataset, "prewarm_index", spy)
    monkeypatch.setattr(api, "_dense_ranking", lambda *a: searched.append("d"))
    monkeypatch.setattr(api, "_keyword_ranking", lambda *a: searched.append("k"))

    loaded = api.watch_indexes_once()

    assert loaded == ["excerpt (INVERTED)"]
    assert len(warmed) == 1 and warmed[0] not in before
    assert searched == []
    assert api.watch_indexes_once() == []
    assert len(warmed) == 1


def test_too_large_is_skipped_once_with_one_warning(fake, caplog):
    s, ds, cache = fake
    ds.indexes = [_index("kw", "keyword", "INVERTED", "a", total=CAP // 2)]
    skipped = _count("skipped_too_large")
    with caplog.at_level(logging.WARNING):
        # Default text ratio 3: CAP / 2 * 3 = 1.5 * CAP > CAP.
        assert s.watch_indexes_once() == []
        assert s.watch_indexes_once() == []
    assert ds.warmed == []
    warnings = [r for r in caplog.records if r.levelno == logging.WARNING]
    assert len(warnings) == 1
    assert "LANCE_INDEX_CACHE_SIZE_BYTES" in warnings[0].getMessage()
    assert _count("skipped_too_large") == skipped + 1


def test_estimate_uses_the_measured_ratio_and_segment_sum(fake):
    s, ds, cache = fake
    idx = _index("kw", "keyword", "INVERTED", "a", total=100)
    assert (
        s._estimate(ds, "keyword", "INVERTED", idx)
        == 100 * lance_options.DEFAULT_TEXT_INDEX_CACHE_RATIO
        == 300
    )
    s._cache_ratio["keyword"] = 3.5
    assert s._estimate(ds, "keyword", "INVERTED", idx) == 350
    by_segments = _index(
        "kw", "keyword", "INVERTED", "b", total=None, segment_sizes=(40, 60)
    )
    assert s._estimate(ds, "keyword", "INVERTED", by_segments) == 350
    unknown = _index("kw", "keyword", "INVERTED", "c")
    assert s._estimate(ds, "keyword", "INVERTED", unknown) is None
    s._cache_growth["keyword"] = 1234
    assert s._estimate(ds, "keyword", "INVERTED", unknown) == 1234


def test_ratio_is_measured_at_warm_up_and_never_below_one(fake):
    s, ds, cache = fake
    idx = _index("kw", "keyword", "INVERTED", "a", total=100)
    ds.indexes = [idx]

    def prewarm(name, **kwargs):
        cache["size"] += 650

    ds.prewarm_index = prewarm
    assert s.watch_indexes_once() == ["keyword (INVERTED)"]
    assert s._cache_ratio["keyword"] == pytest.approx(6.5)
    assert s._cache_growth["keyword"] == 650

    ds.indexes = [_index("kw", "keyword", "INVERTED", "b", total=10_000)]
    assert s.watch_indexes_once() == ["keyword (INVERTED)"]
    assert s._cache_ratio["keyword"] == 1.0


def test_unknown_size_without_a_measure_is_warmed_with_an_info_line(fake, caplog):
    s, ds, cache = fake
    ds.indexes = [_index("kw", "keyword", "INVERTED", "a")]
    with caplog.at_level(logging.INFO):
        assert s.watch_indexes_once() == ["keyword (INVERTED)"]
    assert any("size unknown" in r.getMessage() for r in caplog.records)


def test_a_cache_full_of_a_replaced_version_does_not_stop_the_warm_up(fake, caplog):
    s, ds, cache = fake
    s._index_cache_size_bytes = 1000
    s._cache_ratio["keyword"] = 2.0
    s._warmed["keyword"] = ("kw", "old-0")
    # The cache is full of the replaced version's entries.
    cache["size"] = 1000
    ds.indexes = [
        _index("kw", "keyword", "INVERTED", "new", total=300),
        _index("ex", "excerpt", "INVERTED", "e", total=50),
    ]
    s._warmed["excerpt"] = ("ex", "e-0")
    s._cache_ratio["excerpt"] = 2.0
    done = _count("done")
    with caplog.at_level(logging.WARNING):
        assert s.watch_indexes_once() == ["keyword (INVERTED)"]
    assert ds.warmed == ["kw"]
    assert not [r for r in caplog.records if r.levelno >= logging.WARNING]
    assert _count("done") == done + 1


def test_a_failed_warm_up_is_logged_counted_and_not_retried(fake, caplog):
    s, ds, cache = fake
    ds.indexes = [_index("kw", "keyword", "INVERTED", "a", total=10)]

    def broken(name, **kwargs):
        raise OSError("disk gone\nmore")

    ds.prewarm_index = broken
    failed = _count("failed")
    with caplog.at_level(logging.WARNING):
        assert s.watch_indexes_once() == []
        assert s.watch_indexes_once() == []
    assert _count("failed") == failed + 1
    assert "OSError: disk gone" in caplog.records[0].getMessage()


def test_zero_starts_no_watcher(tmp_path):
    assert _store(tmp_path).start_index_watcher(0) is None


@pytest.mark.parametrize(("preload", "expected"), [(False, []), (True, [60])])
async def test_only_the_preloading_api_server_starts_a_watcher(
    monkeypatch, preload, expected
):
    from unittest.mock import AsyncMock, MagicMock

    import nextcloud_mcp_server.providers as providers
    import nextcloud_mcp_server.providers.bm25 as bm25
    from nextcloud_mcp_server.vector.store import lance as lance_pkg

    settings = MagicMock(lance_table_uri="/tmp/x", lance_index_watch_seconds=60)
    store = MagicMock()
    store.ensure_ready = AsyncMock()
    started: list = []
    store.start_index_watcher = lambda seconds: started.append(seconds)
    monkeypatch.setattr(lance_pkg, "get_settings", lambda: settings)
    monkeypatch.setattr(lance_pkg, "LanceVectorStore", lambda *a, **k: store)
    monkeypatch.setattr(lance_pkg, "_image_width", AsyncMock(return_value=None))
    monkeypatch.setattr(lance_pkg, "_commit_store", lambda *a: None)
    monkeypatch.setattr(lance_pkg, "bm25_params_of", lambda svc: None)
    monkeypatch.setattr(lance_pkg, "_store", None)
    monkeypatch.setattr(bm25, "get_bm25_service", AsyncMock())
    provider = MagicMock(spec=["get_dimension"])
    provider.get_dimension.return_value = 4
    monkeypatch.setattr(providers, "get_provider", lambda: provider)

    await lance_pkg._create_store(preload=preload)

    assert started == expected


def test_a_cycle_during_the_startup_preload_warms_nothing(fake):
    s, ds, cache = fake
    ds.indexes = [_index("kw", "keyword", "INVERTED", "a", total=1)]
    started, release = threading.Event(), threading.Event()
    real = ds.prewarm_index

    def blocking(name, **kwargs):
        real(name, **kwargs)
        started.set()
        assert release.wait(10)

    ds.prewarm_index = blocking
    watcher = s.start_preload(timeout_seconds=30)
    assert started.wait(10)
    ds.prewarm_index = real
    # The preload holds the warm-up; the cycle loads nothing a second time.
    assert s.watch_indexes_once() == []
    assert ds.warmed == ["kw"]
    assert s.preload_state == "pending"

    release.set()
    watcher.join(10)
    assert s.preload_state == "done"
    # After the preload a changed index is warmed as usual.
    ds.indexes = [_index("kw2", "keyword", "INVERTED", "b", total=1)]
    assert s.watch_indexes_once() == ["keyword (INVERTED)"]
    assert ds.warmed == ["kw", "kw2"]
