"""Lance upkeep during imports (ADR-047 §11): the run, its claim, its metrics."""

from __future__ import annotations

import asyncio
import logging
import math
import random
import re
import threading
import time
from types import SimpleNamespace
from typing import Any

import anyio
import anyio.from_thread
import anyio.to_thread
import lance
import pytest
from lance.commit import CommitConflictError

from nextcloud_mcp_server.config import Settings
from nextcloud_mcp_server.document_processors import _isolation as iso
from nextcloud_mcp_server.migrations import upgrade_database
from nextcloud_mcp_server.observability.metrics import (
    vector_store_fragments,
    vector_store_unindexed_rows,
    vector_store_upkeep_runs_total,
)
from nextcloud_mcp_server.vector.store import ChunkRecord, SparseVector
from nextcloud_mcp_server.vector.store.lance import maintenance as m
from nextcloud_mcp_server.vector.store.lance.keyword import Bm25Params
from nextcloud_mcp_server.vector.store.lance.store import (
    LanceVectorStore,
    _schema,
    encode_id,
)

pytestmark = pytest.mark.unit

DIM = 4
PARAMS = Bm25Params(k=1.2, b=0.75, avg_len=256.0)
KEY = "k"


class Clock:
    def __init__(self, now: float = 1_800_000_000.0) -> None:
        self.now = now

    def __call__(self) -> float:
        return self.now


@pytest.fixture
def clock():
    return Clock()


@pytest.fixture
def db(tmp_path, clock):
    url = f"sqlite+aiosqlite:///{tmp_path / 'server.db'}"
    upgrade_database(url, "head")
    return m.MaintenanceDB(url, clock)


def _settings(path, **kwargs: Any) -> Settings:
    return Settings(
        vector_backend="lance",
        lance_table_uri=str(path),
        qdrant_collection="chunks",
        **kwargs,
    )


def _vector(i: int) -> tuple[float, ...]:
    rng = random.Random(i)
    v = [rng.uniform(-1, 1) for _ in range(DIM)]
    norm = math.sqrt(sum(x * x for x in v)) or 1.0
    return tuple(x / norm for x in v)


def _chunk(i: int) -> ChunkRecord:
    return ChunkRecord(
        id=i,
        payload={"doc_id": str(i), "excerpt": f"text {i}", "file_path": f"/n{i}.md"},
        dense=_vector(i),
        sparse=SparseVector((i,), (1.0,)),
    )


def _indexed_table(path, batches: list[int]) -> LanceVectorStore:
    """A table whose scalar and full-text indexes were created empty, as the
    store creates them, then one commit per entry of ``batches`` (its rows)."""
    store = LanceVectorStore(
        str(path), "chunks", bm25_params=PARAMS, dense_dimension=DIM
    )
    schema = _schema(DIM, None)
    lance.write_dataset(schema.empty_table(), store.uri, schema=schema, mode="create")
    store._ensure_indexes(store._ds())
    next_id = 0
    for rows in batches:
        chunks = [_chunk(next_id + j) for j in range(rows)]
        next_id += rows
        asyncio.run(store.upsert_chunks(chunks))
    return store


def _counter(result: str) -> float:
    return vector_store_upkeep_runs_total.labels(
        store=m.STORE_LABEL, result=result
    )._value.get()


def _no_sleep(_seconds: float) -> None:
    return None


# --- settings (AC-11) -------------------------------------------------------


def test_upkeep_setting_defaults(tmp_path):
    s = _settings(tmp_path)
    assert s.lance_upkeep_small_fragments_value() == 32
    assert s.lance_upkeep_unindexed_rows_value() == 10_000
    assert s.lance_upkeep_min_interval_seconds() == 600


def test_upkeep_interval_zero_turns_it_off(tmp_path):
    s = _settings(tmp_path, lance_upkeep_min_interval="0")
    assert s.lance_upkeep_min_interval_seconds() == 0
    s._validate_lance_settings()


@pytest.mark.parametrize(
    ("field", "name", "value"),
    [
        ("lance_upkeep_small_fragments", "LANCE_UPKEEP_SMALL_FRAGMENTS", -1),
        ("lance_upkeep_small_fragments", "LANCE_UPKEEP_SMALL_FRAGMENTS", "many"),
        ("lance_upkeep_unindexed_rows", "LANCE_UPKEEP_UNINDEXED_ROWS", "-5"),
        ("lance_upkeep_unindexed_rows", "LANCE_UPKEEP_UNINDEXED_ROWS", True),
        ("lance_upkeep_min_interval", "LANCE_UPKEEP_MIN_INTERVAL", "-1"),
        ("lance_upkeep_min_interval", "LANCE_UPKEEP_MIN_INTERVAL", "soon"),
    ],
)
def test_invalid_upkeep_setting_stops_startup(tmp_path, field, name, value):
    kwargs = {field: value}
    # Settings checks the Lance settings when it is built (startup).
    with pytest.raises(ValueError, match=name):
        _settings(tmp_path, **kwargs)


# --- table state ------------------------------------------------------------


def test_table_state_counts_small_fragments_and_unindexed_rows(tmp_path):
    store = _indexed_table(tmp_path / "t", [3] * 5)
    state = m.table_state(store._ds())
    assert state.fragments == 5
    assert state.small_fragments == 5
    assert state.live_rows == 15
    # The indexes were created on the empty table: no row is indexed yet.
    assert state.unindexed_rows == 15


def test_table_state_without_indexes_has_no_unindexed_rows(tmp_path):
    store = LanceVectorStore(
        str(tmp_path / "t"), "chunks", bm25_params=PARAMS, dense_dimension=DIM
    )
    schema = _schema(DIM, None)
    lance.write_dataset(schema.empty_table(), store.uri, schema=schema, mode="create")
    asyncio.run(store.upsert_chunks([_chunk(1), _chunk(2)]))
    assert m.table_state(store._ds()).unindexed_rows == 0


# --- the run (AC-7, AC-8) ---------------------------------------------------


def test_upkeep_indexes_every_row_of_empty_created_indexes(tmp_path, db):
    store = _indexed_table(tmp_path / "t", [4] * 12)
    assert m.upkeep(store, db, KEY, sleep=_no_sleep) is m.UpkeepResult.DONE
    ds = store._ds()
    live = ds.count_rows()
    assert live == 48
    text_indexes = [i for i in ds.describe_indices() if m._is_text_index(i)]
    assert text_indexes
    for index in text_indexes:
        assert index.num_rows_indexed == live, index.name
    assert m.table_state(ds).fragments < 12


def test_upkeep_keeps_versions_and_records_no_success(tmp_path, db):
    store = _indexed_table(tmp_path / "t", [2] * 6)
    before = [int(v["version"]) for v in store._ds().versions()]
    assert m.upkeep(store, db, KEY, sleep=_no_sleep) is m.UpkeepResult.DONE
    after = [int(v["version"]) for v in store._ds().versions()]
    assert set(before) <= set(after)
    assert len(after) > len(before)
    lance.dataset(store.uri, version=min(before)).count_rows()
    assert db.last_success(KEY) is None
    assert db.claim_owner(KEY) is None


def test_upkeep_leaves_large_fragments_alone(tmp_path, db, monkeypatch):
    monkeypatch.setattr(m, "SMALL_FRAGMENT_ROWS", 10)
    store = _indexed_table(tmp_path / "t", [20, 2, 2, 2, 2])
    large = m.table_state(store._ds()).large_fragment_ids
    assert len(large) == 1
    rows_before = dict(m.table_state(store._ds()).rows_by_fragment)
    assert m.upkeep(store, db, KEY, sleep=_no_sleep) is m.UpkeepResult.DONE
    rows_after = dict(m.table_state(store._ds()).rows_by_fragment)
    assert rows_after[large[0]] == rows_before[large[0]] == 20
    assert store._ds().count_rows() == 28


def test_upkeep_reads_no_more_rows_than_its_bound(tmp_path, db):
    store = _indexed_table(tmp_path / "t", [3] * 10)
    before = m.table_state(store._ds())
    result = m.upkeep(store, db, KEY, sleep=_no_sleep, max_source_rows=9)
    assert result is m.UpkeepResult.DONE
    after = m.table_state(store._ds())
    assert 0 < after.rows_gone_since(before) <= 9
    assert after.fragments > 1
    assert store._ds().count_rows() == 30


def _vector_segments(store: LanceVectorStore) -> int:
    (index,) = [i for i in store._ds().describe_indices() if "dense" in i.field_names]
    return len(index.segments)


def test_upkeeps_keep_one_vector_segment_and_few_fragments(tmp_path, db):
    store = _indexed_table(tmp_path / "t", [300])
    store.vector_index_type = "IVF_FLAT"
    store.vector_index_partitions = 2
    store.build_vector_index()
    for r in range(5):
        for b in range(3):
            first = 1_000 + 100 * r + 10 * b
            asyncio.run(store.upsert_chunks([_chunk(first + j) for j in range(4)]))
        assert m.upkeep(store, db, KEY, sleep=_no_sleep) is m.UpkeepResult.DONE
    ds = store._ds()
    assert _vector_segments(store) == 1
    assert len(ds.get_fragments()) <= 2
    assert m.table_state(ds).unindexed_rows == 0
    assert ds.count_rows() == 360


def test_daily_run_merges_the_segments_a_table_already_has(tmp_path):
    store = _indexed_table(tmp_path / "t", [300])
    store.vector_index_type = "IVF_FLAT"
    store.vector_index_partitions = 2
    store.build_vector_index()
    for r in range(3):
        first = 1_000 + 10 * r
        asyncio.run(store.upsert_chunks([_chunk(first + j) for j in range(4)]))
        store._ds().optimize.optimize_indices(num_indices_to_merge=0)
    assert _vector_segments(store) == 4
    # The first run merges the segments, so the second can compact the files.
    for _ in range(2):
        m.run_steps(store, m.timedelta(days=1), sleep=_no_sleep)
    assert _vector_segments(store) == 1
    assert len(store._ds().get_fragments()) == 1
    assert store._ds().count_rows() == 312


# --- claim (AC-5) -----------------------------------------------------------


def test_upkeep_is_skipped_on_a_maintain_claim(tmp_path, db):
    store = _indexed_table(tmp_path / "t", [2, 2])
    assert db.take_claim(KEY, "maintainrun")
    skipped = _counter("skipped")
    assert m.upkeep(store, db, KEY, sleep=_no_sleep) is m.UpkeepResult.SKIPPED
    assert _counter("skipped") == skipped + 1
    assert db.claim_owner(KEY) == "maintainrun"


def test_upkeep_claim_owner_is_marked(tmp_path, db, monkeypatch):
    store = _indexed_table(tmp_path / "t", [2, 2])
    owners: list[str | None] = []

    def steps(*_a: Any, **_k: Any) -> None:
        owners.append(db.claim_owner(KEY))

    monkeypatch.setattr(m, "upkeep_steps", steps)
    m.upkeep(store, db, KEY, sleep=_no_sleep)
    assert owners and owners[0] is not None
    assert owners[0].startswith(m.UPKEEP_OWNER_PREFIX)


def _stub_maintain(monkeypatch, tmp_path) -> Settings:
    settings = _settings(tmp_path / "t")
    monkeypatch.setattr(m, "run_steps", lambda *a, **k: None)
    return settings


def test_maintain_waits_for_an_upkeep_claim_then_runs(tmp_path, db, monkeypatch):
    settings = _stub_maintain(monkeypatch, tmp_path)
    key = m.table_key(m.location_of(settings))
    owner = m.UPKEEP_OWNER_PREFIX + "abc"
    assert db.take_claim(key, owner)
    waits: list[float] = []

    def sleep(seconds: float) -> None:
        waits.append(seconds)
        if len(waits) == 2:
            db.release_claim(key, owner)

    outcome = m.maintain(settings, db, open_store=lambda s: object(), sleep=sleep)
    assert outcome is m.Outcome.DONE
    assert waits == [m.CLAIM_POLL_SECONDS] * 2
    assert db.last_success(key) is not None


def test_maintain_gives_up_after_one_claim_length(tmp_path, db, monkeypatch):
    settings = _stub_maintain(monkeypatch, tmp_path)
    key = m.table_key(m.location_of(settings))
    assert db.take_claim(key, m.UPKEEP_OWNER_PREFIX + "abc")
    waits: list[float] = []
    outcome = m.maintain(
        settings, db, open_store=lambda s: object(), sleep=waits.append
    )
    assert outcome is m.Outcome.SKIPPED
    assert sum(waits) == pytest.approx(m.CLAIM_SECONDS)


def test_maintain_skips_another_maintain_claim_at_once(tmp_path, db, monkeypatch):
    settings = _stub_maintain(monkeypatch, tmp_path)
    key = m.table_key(m.location_of(settings))
    assert db.take_claim(key, "othermaintainrun")
    waits: list[float] = []
    outcome = m.maintain(
        settings, db, open_store=lambda s: object(), sleep=waits.append
    )
    assert outcome is m.Outcome.SKIPPED
    assert waits == []


# --- results and metrics (AC-10) --------------------------------------------


def test_upkeep_counts_done_and_sets_the_gauges(tmp_path, db):
    store = _indexed_table(tmp_path / "t", [2] * 4)
    done = _counter("done")
    assert m.upkeep(store, db, KEY, sleep=_no_sleep) is m.UpkeepResult.DONE
    assert _counter("done") == done + 1
    state = m.table_state(store._ds())
    labels = {"store": m.STORE_LABEL}
    assert vector_store_fragments.labels(**labels)._value.get() == state.fragments
    assert vector_store_unindexed_rows.labels(**labels)._value.get() == 0


def test_upkeep_that_still_conflicts_counts_conflict(tmp_path, db, monkeypatch):
    store = _indexed_table(tmp_path / "t", [2, 2])
    calls: list[int] = []

    def compact(*_a: Any, **_k: Any) -> None:
        calls.append(1)
        raise CommitConflictError("conflict")

    monkeypatch.setattr(
        lance.dataset(store.uri).optimize.__class__, "compact_files", compact
    )
    conflict = _counter("conflict")
    assert m.upkeep(store, db, KEY, sleep=_no_sleep) is m.UpkeepResult.CONFLICT
    assert len(calls) == m.STEP_ATTEMPTS
    assert _counter("conflict") == conflict + 1
    assert db.claim_owner(KEY) is None


def test_upkeep_error_counts_failed_and_releases(tmp_path, db, monkeypatch):
    store = _indexed_table(tmp_path / "t", [2, 2])

    def boom(*_a: Any, **_k: Any) -> None:
        raise RuntimeError("disk gone")

    monkeypatch.setattr(m, "upkeep_steps", boom)
    failed = _counter("failed")
    assert m.upkeep(store, db, KEY, sleep=_no_sleep) is m.UpkeepResult.FAILED
    assert _counter("failed") == failed + 1
    assert db.claim_owner(KEY) is None


def test_daily_run_sets_the_gauges(tmp_path, db):
    store = _indexed_table(tmp_path / "t", [2] * 3)
    vector_store_fragments.labels(store=m.STORE_LABEL).set(-1)
    vector_store_unindexed_rows.labels(store=m.STORE_LABEL).set(-1)
    from datetime import timedelta

    m.run_steps(store, timedelta(days=1), sleep=_no_sleep)
    state = m.table_state(store._ds())
    labels = {"store": m.STORE_LABEL}
    assert vector_store_fragments.labels(**labels)._value.get() == state.fragments
    assert vector_store_unindexed_rows.labels(**labels)._value.get() == (
        state.unindexed_rows
    )


# --- trigger (AC-6) ---------------------------------------------------------


def _state(small: int = 0, unindexed: int = 0) -> m.TableState:
    return m.TableState(small, small, unindexed, unindexed, ())


@pytest.mark.parametrize(
    ("state", "last_start", "now", "interval", "fires"),
    [
        (_state(small=3), None, 100.0, 10, False),
        (_state(small=4), None, 100.0, 10, True),
        (_state(unindexed=50), None, 100.0, 10, True),
        (_state(unindexed=49), None, 100.0, 10, False),
        (_state(small=4), 95.0, 100.0, 10, False),
        (_state(small=4), 90.0, 100.0, 10, True),
        (_state(small=99, unindexed=999), None, 100.0, 0, False),
    ],
)
def test_should_start(state, last_start, now, interval, fires):
    assert (
        m.should_start(
            state,
            small_fragments=4,
            unindexed_rows=50,
            interval=interval,
            last_start=last_start,
            now=now,
        )
        is fires
    )


class _FakeStore:
    def __init__(self, state: m.TableState) -> None:
        self.state = state

    def _ds(self) -> Any:
        return self


def _runner(tmp_path, db, clock, runs: list[Any], **settings: Any) -> m.UpkeepRunner:
    defaults = {
        "lance_upkeep_small_fragments": 4,
        "lance_upkeep_unindexed_rows": 50,
        "lance_upkeep_min_interval": "10m",
        # The key-index refresh has its own runner tests.
        "lance_key_index_unindexed_rows": 0,
    }
    s = _settings(tmp_path / "t", **{**defaults, **settings})

    def run(store: Any, **_kw: Any) -> m.UpkeepResult:
        runs.append(store)
        return m.UpkeepResult.DONE

    return m.UpkeepRunner(
        s, db, KEY, open_store=lambda: _FakeStore(_state(small=9)), clock=clock, run=run
    )


@pytest.fixture
def fake_state(monkeypatch):
    monkeypatch.setattr(m, "table_state", lambda ds, small_rows=None: ds.state)


async def test_runner_starts_only_when_requested_and_due(
    tmp_path, db, clock, fake_state
):
    runs: list[Any] = []
    runner = _runner(tmp_path, db, clock, runs)
    assert await runner.step() is None  # no commit, no check
    runner.request()
    assert await runner.step() is m.UpkeepResult.DONE
    clock.now += m.CHECK_SECONDS
    runner.request()
    assert await runner.step() is None  # within the minimum interval
    clock.now += 600
    runner.request()
    assert await runner.step() is m.UpkeepResult.DONE
    assert len(runs) == 2


async def test_runner_checks_at_most_once_a_minute(tmp_path, db, clock, fake_state):
    runs: list[Any] = []
    runner = _runner(tmp_path, db, clock, runs, lance_upkeep_min_interval="1s")
    runner.request()
    await runner.step()
    clock.now += 30
    runner.request()
    assert await runner.step() is None
    assert runner.requested  # kept for the next check
    clock.now += 30
    assert await runner.step() is m.UpkeepResult.DONE
    assert len(runs) == 2


async def test_runner_drops_requests_while_an_upkeep_runs(
    tmp_path, db, clock, fake_state
):
    runner: m.UpkeepRunner
    seen: list[bool] = []

    def run(store: Any, **_kw: Any) -> m.UpkeepResult:
        runner.request()  # a commit while the upkeep runs
        seen.append(runner.requested)
        return m.UpkeepResult.DONE

    runner = _runner(tmp_path, db, clock, [], lance_upkeep_min_interval="1s")
    runner.run_upkeep = run
    runner.request()
    assert await runner.step() is m.UpkeepResult.DONE
    assert seen == [False]
    assert not runner.requested


async def test_runner_is_off_with_interval_zero(tmp_path, db, clock, fake_state):
    runs: list[Any] = []
    runner = _runner(tmp_path, db, clock, runs, lance_upkeep_min_interval="0")
    runner.request()
    assert await runner.step() is None
    assert runs == []


def test_upkeep_commits_never_request(tmp_path, db, clock, monkeypatch):
    """The upkeep commits outside the writer, so it never wakes the runner."""
    store = _indexed_table(tmp_path / "t", [2] * 4)
    requests: list[int] = []
    monkeypatch.setattr(m, "notify_commit", lambda: requests.append(1))
    assert m.upkeep(store, db, KEY, sleep=_no_sleep) is m.UpkeepResult.DONE
    assert requests == []
    asyncio.run(store.upsert_chunks([_chunk(1000)]))
    assert requests == [1]


# --- where it runs (AC-9) ---------------------------------------------------


@pytest.mark.parametrize(
    ("backend", "queue", "worker", "runs"),
    [
        ("lance", "postgres", True, True),
        ("lance", "postgres", False, False),
        ("lance", "", False, True),
        ("lance", "", True, False),
        ("qdrant", "postgres", True, False),
        ("qdrant", "", False, False),
    ],
)
async def test_upkeep_runner_starts_only_where_schedules_here(
    tmp_path, monkeypatch, backend, queue, worker, runs
):
    started: list[str] = []

    async def record(name: str) -> None:
        started.append(name)

    monkeypatch.setattr(m, "export_metric", lambda s: record("export"))
    monkeypatch.setattr(m, "run_schedule", lambda s: record("schedule"))
    monkeypatch.setattr(m, "run_upkeep_runner", lambda s: record("upkeep"))
    # A namespace: Settings refuses INGEST_QUEUE=postgres without Postgres.
    settings = SimpleNamespace(vector_backend=backend, ingest_queue=queue)
    await m.run_in_process(settings, worker=worker)  # type: ignore[arg-type]
    assert ("upkeep" in started) is runs


def test_vector_store_commands_start_no_runner(tmp_path, db):
    """``maintain`` (the commands' entry) never registers an upkeep runner."""
    store = _indexed_table(tmp_path / "t", [2])
    m.maintain(_settings(tmp_path / "t"), db, open_store=lambda s: store)
    assert m._runner is None


# --- import through the writer (AC-1) ---------------------------------------


def test_import_keeps_fragments_and_unindexed_rows_bounded(tmp_path, db, clock):
    small, unindexed = 8, 120
    store = _indexed_table(tmp_path / "t", [])
    settings = _settings(
        tmp_path / "t",
        lance_upkeep_small_fragments=small,
        lance_upkeep_unindexed_rows=unindexed,
        lance_upkeep_min_interval="1s",
        # This test covers compaction only: no vector build at 1,000 rows.
        lance_exact_scan_max_rows=1_000_000,
    )
    runner = m.UpkeepRunner(
        settings,
        db,
        KEY,
        open_store=lambda: store,
        clock=clock,
        run=lambda s, **kw: m.upkeep(s, db, KEY, sleep=_no_sleep, **kw),
    )
    rng = random.Random(7)
    m._runner = runner
    results: list[m.UpkeepResult | None] = []
    written = 0
    largest = 0
    try:
        while written < 2000:
            rows = rng.randint(5, 20)
            largest = max(largest, rows)
            chunks = [_chunk(written + j) for j in range(rows)]
            written += rows
            asyncio.run(store.upsert_chunks(chunks))
            clock.now += m.CHECK_SECONDS
            results.append(asyncio.run(runner.step()))
    finally:
        m._runner = None
    assert m.UpkeepResult.DONE in results
    state = m.table_state(store._ds())
    assert state.small_fragments <= small + 1
    assert state.unindexed_rows <= unindexed + largest
    ds = store._ds()
    assert ds.count_rows() == written
    ids = set(ds.to_table(columns=["id"]).column("id").to_pylist())
    assert ids == {encode_id(i) for i in range(written)}


# --- I/O buffer (AC-20) -----------------------------------------------------


@pytest.mark.parametrize(
    ("backend", "queue", "worker", "set_here"),
    [
        ("lance", "postgres", True, True),
        ("lance", "", False, True),
        ("lance", "postgres", False, False),
        ("lance", "", True, False),
        ("qdrant", "postgres", True, False),
        ("qdrant", "", False, False),
    ],
)
def test_io_buffer_default_where_the_upkeep_runs(
    monkeypatch, backend, queue, worker, set_here
):
    from nextcloud_mcp_server.vector.store.lance import build

    monkeypatch.delenv(build.IO_BUFFER_ENV, raising=False)
    settings = SimpleNamespace(vector_backend=backend, ingest_queue=queue)
    m.default_io_buffer_here(settings, worker=worker)  # type: ignore[arg-type]
    import os

    if set_here:
        assert os.environ[build.IO_BUFFER_ENV] == str(256 * 1024 * 1024)
    else:
        assert build.IO_BUFFER_ENV not in os.environ


@pytest.mark.parametrize("queue", ["postgres", ""])
def test_io_buffer_default_in_the_scanning_api_server(monkeypatch, queue):
    """Deck card #2978: the API server that runs the scans gets the 256 MiB
    buffer with either queue; ``LANCE_IO_THREADS`` stays unset; a worker
    with the Postgres queue that runs the upkeep gets it, one that runs no
    scan with the memory queue does not."""
    import os

    from nextcloud_mcp_server.vector.store.lance import build

    monkeypatch.delenv(build.IO_BUFFER_ENV, raising=False)
    monkeypatch.delenv(build.IO_THREADS_ENV, raising=False)
    settings = SimpleNamespace(
        vector_backend="lance", ingest_queue=queue, vector_sync_enabled=True
    )
    m.default_io_buffer_here(settings, worker=True)  # type: ignore[arg-type]
    assert (build.IO_BUFFER_ENV in os.environ) is (queue == "postgres")
    monkeypatch.delenv(build.IO_BUFFER_ENV, raising=False)
    m.default_io_buffer_here(settings, worker=False)  # type: ignore[arg-type]
    assert os.environ[build.IO_BUFFER_ENV] == str(256 * 1024 * 1024)
    assert build.IO_THREADS_ENV not in os.environ
    monkeypatch.setenv(build.IO_BUFFER_ENV, "12345")
    m.default_io_buffer_here(settings, worker=False)  # type: ignore[arg-type]
    assert os.environ[build.IO_BUFFER_ENV] == "12345"


def test_io_buffer_keeps_the_operators_value(monkeypatch):
    import os

    from nextcloud_mcp_server.vector.store.lance import build

    monkeypatch.setenv(build.IO_BUFFER_ENV, "12345")
    settings = SimpleNamespace(vector_backend="lance", ingest_queue="postgres")
    m.default_io_buffer_here(settings, worker=True)  # type: ignore[arg-type]
    assert os.environ[build.IO_BUFFER_ENV] == "12345"


def test_worker_sets_the_buffer_before_it_opens_the_store():
    """In ``cli.worker`` the buffer default comes before the store is opened."""
    import inspect

    from nextcloud_mcp_server import cli

    source = inspect.getsource(cli.worker.callback)
    assert "default_io_buffer_here(settings, worker=True)" in source
    buffer_at = source.index("default_io_buffer_here")
    assert "get_vector_store" not in source[:buffer_at]
    assert "_lance_maintenance" not in source[:buffer_at]


# --- parse gate (AC-17, AC-18, AC-19, AC-21) --------------------------------


def _fake_parse(
    release: threading.Event | None = None, started=None, ended: list | None = None
):
    """A parse worker stand-in, run where the subprocess would be."""

    def fn(*_a: Any) -> str:
        if started is not None:
            started.append(1)
        if release is not None:
            assert release.wait(10)
        if ended is not None:
            time.sleep(0.1)  # the thread outlives the release
            ended.append(1)
        return "parsed"

    return fn


async def _parse(fn, timeout: float = 0.05, slots: int = 2) -> Any:
    return await iso._run_one_shot(fn, (), timeout, iso.parse_process_limiter(slots))


@pytest.fixture
def fake_classified(monkeypatch):
    """``_run_classified`` without a subprocess, still applying its timeout."""

    async def classified(func, args, timeout_seconds, limiter):
        with anyio.move_on_after(timeout_seconds):
            return await anyio.to_thread.run_sync(func, *args)
        raise iso.PdfParseFailed("timeout", "parse exceeded")

    monkeypatch.setattr(iso, "_run_classified", classified)


async def test_no_parse_starts_while_the_gate_is_held(fake_classified):
    gate = iso.parse_gate()
    limiter = iso.parse_process_limiter(2)
    started: list[int] = []
    results: list[Any] = []
    async with anyio.create_task_group() as tg:
        async with gate.hold(limiter, 1.0):
            tg.start_soon(lambda: _collect(results, _parse(_fake_parse(None, started))))
            # Far longer than the parse's 0.05 s timeout.
            await anyio.sleep(0.3)
            assert started == []
            assert not gate.is_open
    assert started == [1]
    assert results == ["parsed"]  # no ``timeout`` from the wait
    assert gate.is_open


async def _collect(into: list[Any], coro) -> None:
    into.append(await coro)


async def test_a_cancelled_parse_keeps_the_gate_until_its_thread_ends(
    fake_classified,
):
    gate = iso.parse_gate()
    limiter = iso.parse_process_limiter(2)
    release = threading.Event()
    started: list[int] = []
    ended: list[int] = []
    with anyio.move_on_after(0.2):
        await _parse(_fake_parse(release, started, ended), timeout=30)
    assert started == [1]
    assert limiter.borrowed_tokens == 1  # the abandoned parse keeps its slot
    with pytest.raises(iso.GateBusy):
        async with gate.hold(limiter, 0.3):
            pass
    assert gate.is_open and limiter.borrowed_tokens == 1
    release.set()
    async with gate.hold(limiter, 5.0):
        assert ended == [1]


def _gate_runner(tmp_path, db, runs: list[Any], clock=None) -> m.UpkeepRunner:
    s = _settings(
        tmp_path / "t",
        lance_upkeep_small_fragments=1,
        lance_upkeep_min_interval="1s",
    )

    def run(store: Any, **kw: Any) -> m.UpkeepResult:
        runs.append(kw)
        return m.UpkeepResult.DONE

    return m.UpkeepRunner(
        s,
        db,
        KEY,
        open_store=lambda: _FakeStore(_state(small=9)),
        clock=clock or Clock(),
        run=run,
    )


async def test_busy_then_no_starvation(
    tmp_path, db, fake_state, fake_classified, monkeypatch
):
    monkeypatch.setattr(m, "GATE_WAIT_SECONDS", 0.2)
    clock = Clock()
    runs: list[Any] = []
    runner = _gate_runner(tmp_path, db, runs, clock)
    release = threading.Event()
    busy = _counter("busy")
    parses: list[Any] = []
    started: list[int] = []
    async with anyio.create_task_group() as tg:
        tg.start_soon(
            lambda: _collect(parses, _parse(_fake_parse(release, started), 30))
        )
        # Wait until this test's own parse runs in its thread (inside
        # ``counted``). ``live`` alone is not enough: the session shares one
        # event loop, so a parse thread left over from another test can make
        # it non-zero and then end before this parse has taken its slot.
        with anyio.fail_after(5):
            while not started:
                await anyio.sleep(0.01)
        for attempt in range(m.BUSY_STREAK):
            clock.now += 3600
            runner.request()
            assert await runner.step() is m.UpkeepResult.BUSY, attempt
            assert iso.parse_gate().is_open
            assert db.claim_owner(KEY) is None
        assert runner.busy_streak == m.BUSY_STREAK
        assert _counter("busy") == busy + m.BUSY_STREAK
        clock.now += 3600
        runner.request()
        # Unbounded now: it waits for the running parse, then runs.
        tg.start_soon(lambda: _later(0.4, release.set))
        assert await runner.step() is m.UpkeepResult.DONE
        assert runner.busy_streak == 0
    assert parses == ["parsed"]
    assert len(runs) == 1


async def _later(seconds: float, fn) -> None:
    await anyio.sleep(seconds)
    fn()


async def test_shutdown_releases_the_claim_and_reopens_the_gate(
    tmp_path, db, clock, fake_state
):
    entered = threading.Event()
    finish = threading.Event()
    stops: list[threading.Event] = []
    s = _settings(
        tmp_path / "t", lance_upkeep_small_fragments=1, lance_upkeep_min_interval="1s"
    )

    def run(store: Any, *, owner: str, stop: threading.Event, **_kw: Any):
        assert db.take_claim(KEY, owner)
        stops.append(stop)
        entered.set()
        finish.wait(10)
        return m.UpkeepResult.DONE

    runner = m.UpkeepRunner(
        s, db, KEY, open_store=lambda: _FakeStore(_state(small=9)), clock=clock, run=run
    )
    runner.request()
    async with anyio.create_task_group() as tg:
        tg.start_soon(runner.step)
        await anyio.to_thread.run_sync(entered.wait, 10)
        assert db.claim_owner(KEY).startswith(m.UPKEEP_OWNER_PREFIX)
        tg.cancel_scope.cancel()  # in_background exits
    assert stops[0].is_set()  # no further step
    assert db.claim_owner(KEY) is None
    assert iso.parse_gate().is_open
    finish.set()
    # A maintain() through a second database client takes the claim at once.
    other = m.MaintenanceDB(str(db.engine.url), clock)
    waits: list[float] = []
    settings = _settings(tmp_path / "t")
    key = m.table_key(m.location_of(settings))
    assert other.take_claim(key, "x") and other.claim_owner(key) == "x"
    other.release_claim(key, "x")
    assert m._take_claim_after_upkeep(other, KEY, "daily", waits.append)
    assert waits == []


# --- two processes, one claim database (AC-4) -------------------------------


def _upkeep_in_process(table: str, url: str, log: str, barrier) -> None:
    """A child process: one upkeep whose steps take a while and are logged."""
    import time as _time

    def slow_steps(store: Any, **_kw: Any) -> None:
        with open(log, "a") as fh:
            fh.write(f"start {_time.monotonic()}\n")
        _time.sleep(1.0)
        with open(log, "a") as fh:
            fh.write(f"end {_time.monotonic()}\n")

    m.upkeep_steps = slow_steps  # this child's own module
    store = LanceVectorStore(table, "chunks", bm25_params=PARAMS, dense_dimension=DIM)
    db = m.MaintenanceDB(url)
    barrier.wait(30)
    result = m.upkeep(store, db, KEY, sleep=_no_sleep)
    with open(log, "a") as fh:
        fh.write(f"result {result.value}\n")


def test_two_processes_one_upkeep(tmp_path, db):
    import multiprocessing

    store = _indexed_table(tmp_path / "t", [2, 2])
    url = str(db.engine.url).replace("sqlite://", "sqlite+aiosqlite://", 1)
    log = tmp_path / "log"
    ctx = multiprocessing.get_context("spawn")
    barrier = ctx.Barrier(2)
    procs = [
        ctx.Process(
            target=_upkeep_in_process,
            args=(str(tmp_path / "t"), url, str(log), barrier),
        )
        for _ in range(2)
    ]
    for p in procs:
        p.start()
    for p in procs:
        p.join(60)
        assert p.exitcode == 0
    lines = log.read_text().splitlines()
    results = sorted(line.split()[1] for line in lines if line.startswith("result"))
    assert results == ["done", "skipped"]
    starts = [line for line in lines if line.startswith("start")]
    assert len(starts) == 1  # only one ran its steps: no overlap
    assert store._ds().count_rows() == 4


# --- a write between the compaction plan and its commit (AC-3) --------------


def _stale_compaction_handle(store, monkeypatch, write) -> list[int]:
    """The compaction's handle is opened, then ``write`` commits through the
    writer before the compaction runs: its commit must lose to the write."""
    real = LanceVectorStore._ds
    calls: list[int] = []
    real_compact = m.upkeep_steps

    def steps(st: Any, **kw: Any) -> None:
        def ds_once(self: Any) -> Any:
            ds = real(self)
            if not calls:
                calls.append(1)
                write()
            return ds

        monkeypatch.setattr(LanceVectorStore, "_ds", ds_once)
        try:
            real_compact(st, **kw)
        finally:
            monkeypatch.setattr(LanceVectorStore, "_ds", real)

    monkeypatch.setattr(m, "upkeep_steps", steps)
    return calls


def test_write_between_plan_and_commit_is_kept(tmp_path, db, monkeypatch, caplog):
    store = _indexed_table(tmp_path / "t", [3] * 6)

    def write() -> None:
        asyncio.run(store.delete_chunks([1]))  # a row in a small fragment
        asyncio.run(store.upsert_chunks([_chunk(4)]))

    calls = _stale_compaction_handle(store, monkeypatch, write)
    caplog.set_level("WARNING")
    assert m.upkeep(store, db, KEY, sleep=_no_sleep) is m.UpkeepResult.DONE
    assert calls == [1]
    assert "conflicted with a concurrent change" in caplog.text  # repeated
    ids = set(store._ds().to_table(columns=["id"]).column("id").to_pylist())
    assert encode_id(1) not in ids
    assert encode_id(4) in ids
    assert len(ids) == 17


# --- an upkeep racing a stream of writes (AC-2) ------------------------------


def test_upkeep_racing_a_stream_of_writes_loses_none(tmp_path, db, monkeypatch, caplog):
    from nextcloud_mcp_server.vector.store import PayloadUpdate

    monkeypatch.setattr(m, "SMALL_FRAGMENT_ROWS", 10)
    # ids 0..29 in a large fragment the upkeep leaves alone, 30..69 small.
    store = _indexed_table(tmp_path / "t", [30] + [4] * 10)
    expected = {i: f"/n{i}.md" for i in range(70)}
    first_round = threading.Event()
    upkeep_done = threading.Event()
    real_state = m.table_state
    held: list[int] = []

    def table_state(ds: Any, *args: Any) -> Any:
        if args and threading.current_thread().name == "upkeep" and not held:
            # The compaction's handle is open and it plans on it; it commits
            # only after the stream has updated and deleted its rows.
            held.append(1)
            assert first_round.wait(30)
        return real_state(ds, *args)

    monkeypatch.setattr(m, "table_state", table_state)
    caplog.set_level("WARNING")
    result: list[Any] = []
    failed: list[BaseException] = []

    def run_upkeep() -> None:
        try:
            result.append(m.upkeep(store, db, KEY, sleep=_no_sleep))
        finally:
            upkeep_done.set()

    def moved(i: int, path: str) -> ChunkRecord:
        chunk = _chunk(i)
        return ChunkRecord(
            id=i,
            payload={**chunk.payload, "file_path": path},
            dense=chunk.dense,
            sparse=chunk.sparse,
        )

    def round_of(first: int, new: int) -> list[tuple[Any, Any]]:
        """An upsert of an existing row, a payload update, a delete and an
        upsert of a new row, on ids ``first``, ``first + 1``, ``first + 2``."""
        a, b, c = first, first + 1, first + 2
        return [
            (
                lambda: store.upsert_chunks([moved(a, f"/m{a}.md")]),
                lambda: expected.__setitem__(a, f"/m{a}.md"),
            ),
            (
                lambda: store.update_payloads(
                    [PayloadUpdate({"file_path": f"/u{b}.md"}, ids=(b,))]
                ),
                lambda: expected.__setitem__(b, f"/u{b}.md"),
            ),
            (lambda: store.delete_chunks([c]), lambda: expected.pop(c)),
            (
                lambda: store.upsert_chunks([_chunk(new)]),
                lambda: expected.__setitem__(new, f"/n{new}.md"),
            ),
        ]

    async def writes() -> None:
        # Round 0 changes rows of the fragments being compacted while the
        # compaction is held; later rounds keep writing, each to rows not
        # written before, until the upkeep ends (at most 9 rounds).
        rounds = 0
        while rounds < 3 or (rounds < 9 and not upkeep_done.is_set()):
            first = 30 if rounds == 0 else 3 * (rounds - 1)
            for call, confirm in round_of(first, 100 + rounds):
                try:
                    await call()
                    confirm()
                except Exception as exc:  # noqa: BLE001 -- recorded
                    failed.append(exc)
            rounds += 1
            first_round.set()
            await anyio.sleep(0)

    async def main() -> None:
        thread = threading.Thread(target=run_upkeep, name="upkeep")
        thread.start()
        await writes()
        await anyio.to_thread.run_sync(thread.join)

    anyio.run(main)
    assert result == [m.UpkeepResult.DONE]
    assert held == [1]
    assert failed == []
    # The interleaving happened: the held compaction lost to the writes.
    assert "upkeep compaction conflicted" in caplog.text
    rows = store._ds().to_table(columns=["id", "file_path"]).to_pylist()
    got = {row["id"]: row["file_path"] for row in rows}
    assert got == {encode_id(i): path for i, path in expected.items()}


# --- the held last compaction attempt (Deck card #2886) -----------------------


def _each_compaction(monkeypatch, write) -> list[bool]:
    """Before each compaction attempt plans, on its open handle, ``write(n,
    held)`` runs (``n`` counts the attempts, ``held``: the upkeep store's
    writer lock is held). Returns whether each attempt was held."""
    real = m._compact
    held: list[bool] = []

    def compact(store: Any, *args: Any) -> Any:
        real_ds = LanceVectorStore._ds
        is_held = store._writer.lock.locked()
        held.append(is_held)
        n = len(held)

        def ds_once(self: Any) -> Any:
            ds = real_ds(self)
            monkeypatch.setattr(LanceVectorStore, "_ds", real_ds)
            write(n, is_held)
            return ds

        monkeypatch.setattr(LanceVectorStore, "_ds", ds_once)
        try:
            return real(store, *args)
        finally:
            monkeypatch.setattr(LanceVectorStore, "_ds", real_ds)

    monkeypatch.setattr(m, "_compact", compact)
    return held


def _wait_queued(store: LanceVectorStore) -> None:
    for _ in range(1000):
        if store._writer.queued_ops():
            return
        time.sleep(0.01)
    raise AssertionError("the write never reached the queue")


def _held_upkeep(store, db, start_write) -> tuple[m.UpkeepResult, list[Any]]:
    """One upkeep in a worker thread with the runner's hold; ``start_write``
    gets a function that starts a coroutine on the loop without waiting."""
    errors: list[Any] = []

    async def main() -> m.UpkeepResult:
        async with anyio.create_task_group() as tg:

            async def guarded(coro_fn: Any) -> None:
                try:
                    await coro_fn()
                except Exception as exc:  # noqa: BLE001 -- recorded
                    errors.append(exc)

            start_write.append(
                lambda coro_fn: anyio.from_thread.run_sync(
                    tg.start_soon, guarded, coro_fn
                )
            )
            return await anyio.to_thread.run_sync(
                lambda: m.upkeep(
                    store, db, KEY, sleep=_no_sleep, hold=store.hold_writes
                )
            )

    return anyio.run(main), errors


def _write_each_attempt(store, op) -> tuple[Any, list[Any]]:
    """``op(n)`` (a coroutine function) commits during every unheld attempt
    and is started (queued) during the held one."""
    start: list[Any] = []

    def write(n: int, held: bool) -> None:
        if held:
            start[0](lambda: op(n))
            _wait_queued(store)
        else:
            anyio.from_thread.run(op, n)

    return write, start


VICTIMS = {1: 1, 2: 4, 3: 7}  # attempt -> a row in a small fragment


def test_held_attempt_wins_against_deletes(tmp_path, db, monkeypatch):
    store = _indexed_table(tmp_path / "t", [3] * 6)
    write, start = _write_each_attempt(
        store, lambda n: store.delete_chunks([VICTIMS[n]])
    )
    held = _each_compaction(monkeypatch, write)
    result, errors = _held_upkeep(store, db, start)
    assert result is m.UpkeepResult.DONE
    assert held == [False, False, True]
    assert errors == []
    ds = store._ds()
    assert len(ds.get_fragments()) < 6  # the small fragments were merged
    ids = set(ds.to_table(columns=["id"]).column("id").to_pylist())
    assert ids == {encode_id(i) for i in range(18)} - {
        encode_id(v) for v in VICTIMS.values()
    }


def _moved(i: int) -> ChunkRecord:
    chunk = _chunk(i)
    return ChunkRecord(
        id=i,
        payload={**chunk.payload, "file_path": f"/moved{i}.md"},
        dense=chunk.dense,
        sparse=chunk.sparse,
    )


def test_held_attempt_wins_against_updates(tmp_path, db, monkeypatch):
    store = _indexed_table(tmp_path / "t", [3] * 6)
    write, start = _write_each_attempt(
        store, lambda n: store.upsert_chunks([_moved(VICTIMS[n])])
    )
    held = _each_compaction(monkeypatch, write)
    result, errors = _held_upkeep(store, db, start)
    assert result is m.UpkeepResult.DONE
    assert held == [False, False, True]
    assert errors == []
    ds = store._ds()
    assert len(ds.get_fragments()) < 6
    rows = ds.to_table(columns=["id", "file_path"]).to_pylist()
    got = {row["id"]: row["file_path"] for row in rows}
    assert len(got) == 18
    for v in VICTIMS.values():
        assert got[encode_id(v)] == f"/moved{v}.md"


def test_write_during_the_hold_commits_after_the_compaction(tmp_path, db, monkeypatch):
    store = _indexed_table(tmp_path / "t", [3] * 6)
    events: list[str] = []
    real_compact = m._compact

    def compact(st: Any, *args: Any) -> Any:
        out = real_compact(st, *args)
        events.append("compaction committed")
        return out

    monkeypatch.setattr(m, "_compact", compact)
    monkeypatch.setattr(
        store, "_before_commit", lambda kind, operations: events.append("write")
    )
    write, start = _write_each_attempt(
        store,
        lambda n: (
            store.upsert_chunks([_chunk(100)])
            if n == 3
            else store.delete_chunks([VICTIMS[n]])
        ),
    )
    held = _each_compaction(monkeypatch, write)
    result, errors = _held_upkeep(store, db, start)
    assert result is m.UpkeepResult.DONE
    assert held == [False, False, True]
    assert errors == []  # the held write's caller returned without an error
    assert events[-2:] == ["compaction committed", "write"]
    ids = set(store._ds().to_table(columns=["id"]).column("id").to_pylist())
    assert encode_id(100) in ids


def test_held_attempt_is_bounded_and_measured(tmp_path, db, monkeypatch, caplog):
    from nextcloud_mcp_server.observability.metrics import (
        vector_store_upkeep_write_hold_seconds,
    )

    monkeypatch.setattr(m, "UPKEEP_HOLD_MAX_SOURCE_ROWS", 9)
    store = _indexed_table(tmp_path / "t", [3] * 10)
    start: list[Any] = []

    def write(_n: int, is_held: bool) -> None:
        # The unheld attempts lose; one write waits during the held one.
        if not is_held:
            raise CommitConflictError("conflict")
        start[0](lambda: store.upsert_chunks([_chunk(100)]))
        _wait_queued(store)

    held = _each_compaction(monkeypatch, write)
    hist = vector_store_upkeep_write_hold_seconds.labels(store=m.STORE_LABEL)
    count_before = sum(s.value for s in hist._samples() if s.name == "_count")
    caplog.set_level("INFO")
    result, errors = _held_upkeep(store, db, start)
    assert result is m.UpkeepResult.DONE
    assert held == [False, False, True]
    assert errors == []
    line = next(
        r.getMessage() for r in caplog.records if "held writes" in r.getMessage()
    )
    rows = int(re.search(r"rows_compacted=(\d+)", line).group(1))
    assert 0 < rows <= 9
    assert re.search(r"hold_seconds=\d+\.\d", line)
    assert "writes_waited=1" in line
    summary = next(
        r.getMessage() for r in caplog.records if "Lance upkeep done" in r.getMessage()
    )
    assert re.search(r"hold_seconds=\d+\.\d", summary)
    count_after = sum(s.value for s in hist._samples() if s.name == "_count")
    assert count_after == count_before + 1


def test_another_process_still_wins_the_held_attempt(tmp_path, db, monkeypatch):
    store = _indexed_table(tmp_path / "t", [3] * 6)
    assert m.table_state(store._ds()).unindexed_rows > 0
    other = LanceVectorStore(
        str(tmp_path / "t"), "chunks", bm25_params=PARAMS, dense_dimension=DIM
    )
    failed: list[BaseException] = []

    def write(n: int, _held: bool) -> None:
        try:
            asyncio.run(other.delete_chunks([VICTIMS[n]]))
        except BaseException as exc:  # noqa: BLE001 -- recorded
            failed.append(exc)

    held = _each_compaction(monkeypatch, write)
    result, errors = _held_upkeep(store, db, [])
    assert result is m.UpkeepResult.CONFLICT
    assert held == [False, False, True]
    assert failed == [] and errors == []
    state = m.table_state(store._ds())
    assert state.unindexed_rows == 0  # the index update still ran
    assert state.live_rows == 15


def test_upkeep_without_hold_makes_three_unheld_attempts(tmp_path, db, monkeypatch):
    store = _indexed_table(tmp_path / "t", [3] * 6)

    def write(n: int, _held: bool) -> None:
        asyncio.run(store.delete_chunks([VICTIMS[n]]))

    held = _each_compaction(monkeypatch, write)
    assert m.upkeep(store, db, KEY, sleep=_no_sleep) is m.UpkeepResult.CONFLICT
    assert held == [False, False, False]


def test_a_hold_that_never_ran_records_no_hold(tmp_path, monkeypatch, caplog):
    from nextcloud_mcp_server.observability.metrics import (
        vector_store_upkeep_write_hold_seconds,
    )

    store = _indexed_table(tmp_path / "t", [3] * 6)

    def write(_n: int, _held: bool) -> None:
        raise CommitConflictError("conflict")

    _each_compaction(monkeypatch, write)

    def hold(_fn: Any) -> Any:
        raise RuntimeError("the Lance writer is driven by another event loop")

    hist = vector_store_upkeep_write_hold_seconds.labels(store=m.STORE_LABEL)
    count_before = sum(s.value for s in hist._samples() if s.name == "_count")
    stats = m.HoldStats()
    caplog.set_level("INFO")
    with pytest.raises(RuntimeError):
        m.upkeep_steps(store, sleep=_no_sleep, hold=hold, stats=stats)
    assert stats.seconds is None
    assert not any("held writes" in r.getMessage() for r in caplog.records)
    count_after = sum(s.value for s in hist._samples() if s.name == "_count")
    assert count_after == count_before
    repeats = [r.getMessage() for r in caplog.records if "repeating" in r.getMessage()]
    assert len(repeats) == m.STEP_ATTEMPTS - 1
    assert "held" not in repeats[0] and repeats[-1].endswith("writes held")


# --- Lance's spent conflict retries count as a conflict ------------------------

TOO_MANY_WRITERS = (
    "Too many concurrent writers. Attempted 5 times, but failed on "
    "retry_timeout of 30.000 seconds."
)


def test_too_many_writers_in_an_unheld_attempt_reaches_the_held_one(
    tmp_path, db, monkeypatch
):
    store = _indexed_table(tmp_path / "t", [3] * 6)

    def write(_n: int, held: bool) -> None:
        if not held:
            raise OSError(TOO_MANY_WRITERS)

    held = _each_compaction(monkeypatch, write)
    result, errors = _held_upkeep(store, db, [])
    assert result is m.UpkeepResult.DONE
    assert held == [False, False, True]
    assert errors == []
    state = m.table_state(store._ds())
    assert len(store._ds().get_fragments()) < 6  # the held attempt merged them
    assert state.unindexed_rows == 0  # and the index update ran


def test_too_many_writers_in_the_index_update_is_repeated(tmp_path, db, monkeypatch):
    import sys

    optimizer = sys.modules["lance.dataset"].DatasetOptimizer
    real = optimizer.optimize_indices
    calls: list[int] = []

    def flaky(self: Any, **kwargs: Any) -> Any:
        calls.append(1)
        if len(calls) < m.STEP_ATTEMPTS:
            raise OSError(TOO_MANY_WRITERS)
        return real(self, **kwargs)

    store = _indexed_table(tmp_path / "t", [3] * 6)
    monkeypatch.setattr(optimizer, "optimize_indices", flaky)
    assert m.upkeep(store, db, KEY, sleep=_no_sleep) is m.UpkeepResult.DONE
    assert len(calls) == m.STEP_ATTEMPTS
    assert m.table_state(store._ds()).unindexed_rows == 0


def test_too_many_writers_on_every_index_update_counts_conflict(
    tmp_path, db, monkeypatch
):
    import sys

    optimizer = sys.modules["lance.dataset"].DatasetOptimizer

    def busy(self: Any, **kwargs: Any) -> Any:
        raise OSError(TOO_MANY_WRITERS)

    store = _indexed_table(tmp_path / "t", [3] * 6)
    monkeypatch.setattr(optimizer, "optimize_indices", busy)
    before = _counter("conflict")
    assert m.upkeep(store, db, KEY, sleep=_no_sleep) is m.UpkeepResult.CONFLICT
    assert _counter("conflict") == before + 1


# --- vector index build in the upkeep (ADR-047 §11) -------------------------

from nextcloud_mcp_server.observability.metrics import (  # noqa: E402
    vector_store_vector_builds_total,
    vector_store_vector_index_missing,
)

EXACT = 40


def _builds(result: str) -> float:
    return vector_store_vector_builds_total.labels(
        store=m.STORE_LABEL, result=result
    )._value.get()


def _missing_gauge() -> float:
    return vector_store_vector_index_missing.labels(store=m.STORE_LABEL)._value.get()


@pytest.fixture(autouse=True)
def _fresh_once(monkeypatch):
    monkeypatch.setattr(m, "_once", set())


def _build_table(path, rows: int) -> LanceVectorStore:
    """A table of ``rows`` rows (one commit), searched exactly at EXACT rows,
    with an IVF_FLAT index of 2 partitions (trains on few rows)."""
    store = _indexed_table(path, [rows] if rows else [])
    store.exact_scan_max_rows = EXACT
    store.vector_index_type = "IVF_FLAT"
    store.vector_index_partitions = 2
    return store


def _build_runner(
    tmp_path, db, clock, store, *, parse_gate: bool = False, **settings: Any
) -> m.UpkeepRunner:
    s = _settings(
        tmp_path / "t",
        lance_exact_scan_max_rows=EXACT,
        lance_upkeep_min_interval="1s",
        **settings,
    )
    return m.UpkeepRunner(
        s,
        db,
        KEY,
        open_store=lambda: store,
        clock=clock,
        run=lambda st, **kw: m.upkeep(st, db, KEY, sleep=_no_sleep, **kw),
        parse_gate=parse_gate,
    )


def _has_vector_index(store: LanceVectorStore) -> bool:
    return store._vector_index(store._ds(), "dense") is not None


def _check(runner: m.UpkeepRunner, clock: Clock) -> m.UpkeepResult | None:
    clock.now += m.CHECK_SECONDS
    runner.request()
    return asyncio.run(runner.step())


def test_runner_builds_a_missing_vector_index(tmp_path, db, clock, caplog):
    """AC-1, AC-10, AC-12, AC-18: rows imported past the threshold, then one
    runner check (no maintain(), no gate) builds the index."""
    store = _build_table(tmp_path / "t", 0)
    runner = _build_runner(tmp_path, db, clock, store)
    for start in range(0, 60, 20):
        asyncio.run(store.upsert_chunks([_chunk(start + j) for j in range(20)]))
    done = _builds("done")
    busy = _counter("busy")
    with caplog.at_level("INFO"):
        assert _check(runner, clock) is m.UpkeepResult.DONE
        assert _has_vector_index(store)
        assert _missing_gauge() == 0
        assert _check(runner, clock) is None  # nothing more to do
    assert _builds("done") == done + 1
    assert _counter("busy") == busy
    messages = [r.getMessage() for r in caplog.records]
    done_lines = [x for x in messages if "Lance index build done: kind=vector" in x]
    assert len(done_lines) == 1
    assert "reason=missing source=upkeep rows=60" in done_lines[0]
    assert sum("vector index build wanted" in x for x in messages) == 1
    assert db.unended_build_start(KEY) is None
    assert db.claim_owner(KEY) is None


def test_upkeep_builds_with_no_queue_job_or_gate(tmp_path, db):
    """AC-18: upkeep() alone, outside any event loop and without the gate."""
    store = _build_table(tmp_path / "t", 60)
    result = m.upkeep(store, db, KEY, sleep=_no_sleep, compact=False, build_vector=True)
    assert result is m.UpkeepResult.DONE
    assert _has_vector_index(store)


def test_gauge_and_log_once_per_process(tmp_path, db, clock, caplog):
    """AC-10: the gauge is 1 above the threshold with no index; INFO once."""
    store = _build_table(tmp_path / "t", 60)
    runner = _build_runner(
        tmp_path, db, clock, store, lance_upkeep_vector_build_max_rows=0
    )
    with caplog.at_level("INFO"):
        assert _check(runner, clock) is None
        assert _missing_gauge() == 1
        assert _check(runner, clock) is None
    wanted = [
        r for r in caplog.records if "vector index build wanted" in r.getMessage()
    ]
    assert len(wanted) == 1
    assert not _has_vector_index(store)


@pytest.mark.parametrize("rows", [0, EXACT])
def test_nothing_built_at_or_below_the_threshold(tmp_path, db, clock, rows):
    """AC-6, AC-10."""
    store = _build_table(tmp_path / "t", rows)
    runner = _build_runner(tmp_path, db, clock, store)
    done = _builds("done")
    assert _check(runner, clock) is None
    assert not _has_vector_index(store)
    assert _missing_gauge() == 0
    assert _builds("done") == done


def test_existing_index_is_not_rebuilt_for_growth(tmp_path, db, clock, monkeypatch):
    """AC-7: even where the daily job would rebuild for growth."""
    store = _build_table(tmp_path / "t", 60)
    store.build_vector_index()
    monkeypatch.setattr(m, "vector_build_reason", lambda *_a: m.GROWTH)
    calls: list[int] = []
    monkeypatch.setattr(store, "build_vector_index", lambda: calls.append(1))
    runner = _build_runner(tmp_path, db, clock, store)
    assert _check(runner, clock) is None
    assert calls == []


def test_cap_too_large_and_off(tmp_path, db, clock, caplog):
    """AC-8: above the cap no build, one WARNING over two checks, counted."""
    store = _build_table(tmp_path / "t", 60)
    runner = _build_runner(
        tmp_path, db, clock, store, lance_upkeep_vector_build_max_rows=50
    )
    too_large = _builds("too_large")
    with caplog.at_level("INFO"):
        assert _check(runner, clock) is None
        assert _check(runner, clock) is None
    warnings = [r for r in caplog.records if r.levelname == "WARNING"]
    assert len(warnings) == 1
    assert "rows" in warnings[0].getMessage() and "=50" in warnings[0].getMessage()
    assert _builds("too_large") == too_large + 2
    assert not _has_vector_index(store)
    off = _build_runner(
        tmp_path, db, clock, store, lance_upkeep_vector_build_max_rows=0
    )
    assert _check(off, clock) is None
    assert not _has_vector_index(store)


@pytest.mark.parametrize("value", ["-1", "many", True])
def test_invalid_vector_build_cap_fails_the_settings_check(tmp_path, value):
    with pytest.raises(ValueError, match="LANCE_UPKEEP_VECTOR_BUILD_MAX_ROWS"):
        _settings(tmp_path, lance_upkeep_vector_build_max_rows=value)


def test_vector_build_cap_default(tmp_path):
    assert _settings(tmp_path).lance_upkeep_vector_build_max_rows_value() == 50_000


def test_recent_unended_start_backs_off(tmp_path, db, clock):
    """AC-4: a start with no end, under an hour old, stops the build."""
    store = _build_table(tmp_path / "t", 60)
    db.record_build_start(KEY, "upkeep:other")
    runner = _build_runner(tmp_path, db, clock, store)
    backoff = _builds("backoff")
    clock.now += m.VECTOR_BUILD_RETRY_SECONDS - 2 * m.CHECK_SECONDS
    assert _check(runner, clock) is None  # decided before the gate and claim
    assert _builds("backoff") == backoff + 1
    assert not _has_vector_index(store)
    clock.now += 2 * m.CHECK_SECONDS
    assert _check(runner, clock) is m.UpkeepResult.DONE
    assert _has_vector_index(store)
    assert db.unended_build_start(KEY) is None


def test_failed_build_backs_off(tmp_path, db, clock, monkeypatch):
    """A failed build is not repeated at the next check, only after
    VECTOR_BUILD_RETRY_SECONDS."""
    store = _build_table(tmp_path / "t", 60)
    calls: list[int] = []
    real = LanceVectorStore.build_vector_index

    def failing(self) -> None:
        calls.append(1)
        raise OSError("storage unavailable")

    monkeypatch.setattr(LanceVectorStore, "build_vector_index", failing)
    runner = _build_runner(tmp_path, db, clock, store)
    failed = _builds("failed")
    backoff = _builds("backoff")
    assert _check(runner, clock) is m.UpkeepResult.FAILED
    assert _check(runner, clock) is None  # 60 s later: backed off
    assert calls == [1]
    assert _builds("failed") == failed + 1
    assert _builds("backoff") == backoff + 1
    last = db.last_build(KEY)
    assert last is not None and last.result == "failed"
    monkeypatch.setattr(LanceVectorStore, "build_vector_index", real)
    clock.now += m.VECTOR_BUILD_RETRY_SECONDS
    assert _check(runner, clock) is m.UpkeepResult.DONE
    assert _has_vector_index(store)
    assert db.last_build(KEY).result == "done"


@pytest.mark.parametrize("blocked", ["backoff", "shortfall"])
async def test_blocked_build_takes_neither_gate_nor_claim(
    tmp_path, db, clock, monkeypatch, blocked
):
    """With only the build wanted, a back-off or a shortfall is decided before
    the parse gate and the claim."""
    store = await anyio.to_thread.run_sync(_build_table, tmp_path / "t", 60)
    if blocked == "backoff":
        db.record_build_start(KEY, "upkeep:other")
    else:
        store.vector_index_partitions = 1000  # more than 60 rows can train
    runner = _build_runner(tmp_path, db, clock, store, parse_gate=True)

    def touched(*_a: Any, **_k: Any) -> Any:
        raise AssertionError("gate or claim touched")

    monkeypatch.setattr(iso, "parse_gate", touched)
    monkeypatch.setattr(db, "take_claim", touched)
    before = _builds(blocked)
    clock.now += m.CHECK_SECONDS
    runner.request()
    assert await runner.step() is None
    assert _builds(blocked) == before + 1
    assert not _has_vector_index(store)


async def test_cancel_leaves_another_owners_start(tmp_path, db, clock):
    """A cancelled upkeep that started no build ends no other run's start."""
    store = await anyio.to_thread.run_sync(_build_table, tmp_path / "t", 60)
    entered = threading.Event()
    finish = threading.Event()

    def racing(_store: Any, **_kw: Any) -> m.UpkeepResult:
        # Another process starts its build after this runner's check.
        db.record_build_start(KEY, "upkeep:other")
        entered.set()
        finish.wait(10)
        return m.UpkeepResult.DONE

    runner = _build_runner(tmp_path, db, clock, store, parse_gate=True)
    runner.run_upkeep = racing
    runner.request()
    async with anyio.create_task_group() as tg:
        tg.start_soon(runner.step)
        await anyio.to_thread.run_sync(entered.wait, 10)
        tg.cancel_scope.cancel()
    finish.set()
    last = db.last_build(KEY)
    assert last is not None
    assert last.owner == "upkeep:other"
    assert last.ended is None


def test_build_lost_to_compaction_ends_conflict(tmp_path, db, clock, monkeypatch):
    """AC-2: every attempt loses to a compaction (second handle, injected loss)."""
    store = _build_table(tmp_path / "t", 0)
    for start in range(0, 60, 10):
        asyncio.run(store.upsert_chunks([_chunk(start + j) for j in range(10)]))
    other = LanceVectorStore(
        str(tmp_path / "t"), "chunks", bm25_params=PARAMS, dense_dimension=DIM
    )
    real = LanceVectorStore.build_vector_index

    def losing(self) -> None:
        ds = self._writable()
        lance.dataset(other.uri).optimize.compact_files(target_rows_per_fragment=1000)
        # The compaction above committed after this build read its version;
        # the loss is injected, as a create_index over a small table can be
        # rebased onto a compaction instead of conflicting.
        del ds
        raise CommitConflictError("conflict")

    monkeypatch.setattr(LanceVectorStore, "build_vector_index", losing)
    runner = _build_runner(tmp_path, db, clock, store)
    conflict = _builds("conflict")
    assert _check(runner, clock) is m.UpkeepResult.CONFLICT
    assert _builds("conflict") == conflict + 1
    assert db.claim_owner(KEY) is None
    assert db.unended_build_start(KEY) is None
    monkeypatch.setattr(LanceVectorStore, "build_vector_index", real)
    assert _check(runner, clock) is m.UpkeepResult.DONE
    assert _has_vector_index(store)


async def test_cancelled_build_is_ended_and_repeated(tmp_path, db, clock, monkeypatch):
    """AC-3: shutdown during the build releases the claim and the gate and
    marks the build ended; a new runner's first check builds."""
    store = await anyio.to_thread.run_sync(_build_table, tmp_path / "t", 60)
    entered = threading.Event()
    finish = threading.Event()
    real = LanceVectorStore.build_vector_index

    def slow(self) -> None:
        entered.set()
        finish.wait(10)

    monkeypatch.setattr(LanceVectorStore, "build_vector_index", slow)
    runner = _build_runner(tmp_path, db, clock, store, parse_gate=True)
    runner.request()
    async with anyio.create_task_group() as tg:
        tg.start_soon(runner.step)
        await anyio.to_thread.run_sync(entered.wait, 10)
        assert db.unended_build_start(KEY) is not None
        tg.cancel_scope.cancel()
    assert db.claim_owner(KEY) is None
    assert iso.parse_gate().is_open
    assert db.unended_build_start(KEY) is None
    finish.set()
    monkeypatch.setattr(LanceVectorStore, "build_vector_index", real)
    fresh = _build_runner(tmp_path, db, clock, store)
    fresh.requested = True  # as run() asks for one check at start
    assert await fresh.step() is m.UpkeepResult.DONE
    assert _has_vector_index(store)


async def test_runner_asks_for_one_check_at_start(tmp_path, db, clock):
    store = await anyio.to_thread.run_sync(_build_table, tmp_path / "t", 60)
    runner = _build_runner(tmp_path, db, clock, store)

    async def stop(_s: float) -> None:
        raise anyio.get_cancelled_exc_class()()

    with pytest.raises(anyio.get_cancelled_exc_class()):
        await runner.run(sleep=stop)
    assert _has_vector_index(store)


async def test_gate_busy_means_no_build(
    tmp_path, db, clock, fake_classified, monkeypatch
):
    """AC-9: with the flag on, a parse holding the gate past the bound gives
    busy and no build."""
    monkeypatch.setattr(m, "GATE_WAIT_SECONDS", 0.2)
    store = await anyio.to_thread.run_sync(_build_table, tmp_path / "t", 60)
    runner = _build_runner(tmp_path, db, clock, store, parse_gate=True)
    release = threading.Event()
    started: list[int] = []
    parses: list[Any] = []
    async with anyio.create_task_group() as tg:
        tg.start_soon(
            lambda: _collect(parses, _parse(_fake_parse(release, started), 30))
        )
        with anyio.fail_after(5):
            while not started:
                await anyio.sleep(0.01)
        clock.now += m.CHECK_SECONDS
        runner.request()
        assert await runner.step() is m.UpkeepResult.BUSY
        assert not _has_vector_index(store)
        release.set()
    clock.now += m.CHECK_SECONDS
    runner.request()
    assert await runner.step() is m.UpkeepResult.DONE
    assert _has_vector_index(store)


def test_writes_during_the_build_are_kept(tmp_path, db, monkeypatch):
    """AC-5: a delete, an append and an update commit during the build,
    unheld; the build ends done."""
    store = _build_table(tmp_path / "t", 60)
    real = LanceVectorStore.build_vector_index
    holds: list[int] = []
    monkeypatch.setattr(store, "hold_writes", lambda fn: holds.append(1) or (fn(), 0))

    def with_writes(self) -> None:
        ds = self._writable()
        writer = LanceVectorStore(
            str(tmp_path / "t"), "chunks", bm25_params=PARAMS, dense_dimension=DIM
        )
        asyncio.run(writer.delete_documents(["1"]))
        asyncio.run(writer.upsert_chunks([_chunk(100)]))
        asyncio.run(writer.upsert_chunks([_moved(2)]))
        ds.create_index(
            "dense", "IVF_FLAT", num_partitions=2, metric="cosine", replace=True
        )

    monkeypatch.setattr(LanceVectorStore, "build_vector_index", with_writes)
    result = m.upkeep(
        store,
        db,
        KEY,
        sleep=_no_sleep,
        compact=False,
        build_vector=True,
        hold=store.hold_writes,
    )
    assert result is m.UpkeepResult.DONE
    monkeypatch.setattr(LanceVectorStore, "build_vector_index", real)
    assert holds == []
    assert _has_vector_index(store)
    ds = store._ds()
    ids = set(ds.to_table(columns=["id"]).column("id").to_pylist())
    assert encode_id(1) not in ids and encode_id(100) in ids
    assert ds.count_rows() == 60
    moved = ds.to_table(filter=f"id = '{encode_id(2)}'").to_pylist()
    assert moved and moved[0]["file_path"] == _moved(2).payload["file_path"]


async def test_search_above_the_threshold_without_index(tmp_path):
    """AC-11: dense and hybrid search scan, return results and do not raise."""
    store = await anyio.to_thread.run_sync(_build_table, tmp_path / "t", 60)
    assert not _has_vector_index(store)
    from nextcloud_mcp_server.vector.store import SearchRequest  # noqa: PLC0415

    dense = await store.search_dense(_vector(3), SearchRequest(limit=5))
    assert dense.hits
    hybrid = await store.search_hybrid(
        SearchRequest(limit=5), dense=_vector(3), sparse=SparseVector((3,), (1.0,))
    )
    assert hybrid.hits


# --- settled trigger (Deck card #2960) --------------------------------------


class _CountingStore(_FakeStore):
    """A fake store that counts its table-state reads."""

    def __init__(self, state: m.TableState) -> None:
        super().__init__(state)
        self.reads = 0

    def _ds(self) -> Any:
        self.reads += 1
        return self


def _settled_runner(
    tmp_path, db, clock, store: _FakeStore, runs: list[dict[str, Any]], **settings: Any
) -> m.UpkeepRunner:
    defaults = {
        "lance_upkeep_small_fragments": 32,
        "lance_upkeep_unindexed_rows": 10_000,
        "lance_upkeep_min_interval": "10m",
        "lance_upkeep_settle": "60s",
        "lance_upkeep_settled_unindexed_rows": 2_000,
        "lance_key_index_unindexed_rows": 0,
    }
    s = _settings(tmp_path / "t", **{**defaults, **settings})

    def run(_store: Any, **kw: Any) -> m.UpkeepResult:
        runs.append(kw)
        return m.UpkeepResult.DONE

    return m.UpkeepRunner(
        s, db, KEY, open_store=lambda: store, clock=clock, run=run, parse_gate=False
    )


def test_settled_setting_defaults(tmp_path):
    s = _settings(tmp_path)
    assert s.lance_upkeep_settle_seconds() == 60
    assert s.lance_upkeep_settled_unindexed_rows_value() == 2_000


async def test_settled_upkeep_runs_once_after_the_quiet_time(
    tmp_path, db, clock, fake_state
):
    store = _CountingStore(_state(small=5, unindexed=7_000))
    runs: list[dict[str, Any]] = []
    runner = _settled_runner(tmp_path, db, clock, store, runs)
    runner.request()
    assert await runner.step() is None  # threshold check: below both
    reads = store.reads
    for _ in range(59):
        clock.now += 1
        assert await runner.step() is None
    assert store.reads == reads  # not quiet yet: no table-state read
    clock.now += 1
    assert await runner.step() is m.UpkeepResult.DONE
    assert len(runs) == 1
    assert runs[0].get("compact", True) is True
    assert runs[0]["trigger"] == "settled"
    clock.now += 3_600
    assert await runner.step() is None  # disarmed: no commit since
    assert len(runs) == 1


def test_settled_upkeep_indexes_a_real_table(tmp_path, db, clock):
    store = _indexed_table(tmp_path / "t", [])
    settings = _settings(
        tmp_path / "t",
        lance_upkeep_small_fragments=0,
        lance_upkeep_unindexed_rows=50,
        lance_upkeep_min_interval="10m",
        lance_upkeep_settle="60s",
        lance_upkeep_settled_unindexed_rows=10,
        lance_key_index_unindexed_rows=0,
        lance_exact_scan_max_rows=1_000_000,
    )
    runner = m.UpkeepRunner(
        settings,
        db,
        KEY,
        open_store=lambda: store,
        clock=clock,
        run=lambda s, **kw: m.upkeep(s, db, KEY, sleep=_no_sleep, **kw),
        parse_gate=False,
    )
    m._runner = runner
    try:
        asyncio.run(store.upsert_chunks([_chunk(i) for i in range(20)]))
        asyncio.run(store.upsert_chunks([_chunk(i) for i in range(20, 30)]))
    finally:
        m._runner = None
    assert 10 <= m.table_state(store._ds()).unindexed_rows < 50
    assert asyncio.run(runner.step()) is None  # below the threshold
    clock.now += 60
    assert asyncio.run(runner.step()) is m.UpkeepResult.DONE
    assert m.table_state(store._ds()).unindexed_rows == 0


async def test_small_change_starts_nothing_and_disarms(tmp_path, db, clock, fake_state):
    store = _CountingStore(_state(small=1, unindexed=18))
    runs: list[dict[str, Any]] = []
    runner = _settled_runner(tmp_path, db, clock, store, runs)
    runner.request()
    await runner.step()
    clock.now += 60
    reads = store.reads
    assert await runner.step() is None
    assert store.reads == reads + 1  # one read, below the value
    assert not runner.settle_armed
    for _ in range(5):
        clock.now += 60
        assert await runner.step() is None
    assert store.reads == reads + 1  # disarmed: no further read
    assert runs == []


async def test_settled_upkeep_ignores_a_threshold_upkeeps_interval(
    tmp_path, db, clock, fake_state
):
    store = _CountingStore(_state(small=40, unindexed=7_000))
    runs: list[dict[str, Any]] = []
    runner = _settled_runner(tmp_path, db, clock, store, runs)
    runner.request()
    assert await runner.step() is m.UpkeepResult.DONE  # threshold upkeep
    assert "trigger" not in runs[0]
    store.state = _state(small=5, unindexed=7_000)
    clock.now += 10
    runner.request()  # the import goes on, then ends
    clock.now += 60
    assert await runner.step() is m.UpkeepResult.DONE  # settled, < 10m later
    assert runs[1]["trigger"] == "settled"
    settled_at = clock.now
    assert runner.last_start == settled_at
    clock.now += 10
    runner.request()
    clock.now += 60
    assert await runner.step() is None  # a second settled run is held back
    assert runner.settle_armed
    while clock.now < settled_at + 600 - 1:
        clock.now += 1
        assert await runner.step() is None
    clock.now += 1
    assert await runner.step() is m.UpkeepResult.DONE  # no further request
    assert runs[2]["trigger"] == "settled"
    assert len(runs) == 3


@pytest.mark.parametrize(
    "outcome",
    [m.UpkeepResult.SKIPPED, m.UpkeepResult.BUSY, m.UpkeepResult.FAILED],
)
async def test_unfinished_settled_upkeep_is_tried_again(
    tmp_path, db, clock, fake_state, outcome
):
    """At the end of an import no commit follows: a settled run that did not
    finish stays armed and runs again once the interval has passed."""
    store = _CountingStore(_state(small=5, unindexed=7_000))
    runs: list[dict[str, Any]] = []
    runner = _settled_runner(tmp_path, db, clock, store, runs)
    results = [outcome, m.UpkeepResult.DONE]

    def run(_store: Any, **kw: Any) -> m.UpkeepResult:
        runs.append(kw)
        return results[len(runs) - 1]

    runner.run_upkeep = run
    runner.request()
    assert await runner.step() is None  # below both thresholds
    clock.now += 60
    assert await runner.step() is outcome
    assert runner.settle_armed
    first = clock.now
    reads = store.reads
    while clock.now < first + 600 - 1:
        clock.now += 1
        assert await runner.step() is None
    assert store.reads == reads  # held back by the interval: no read
    clock.now += 1
    assert await runner.step() is m.UpkeepResult.DONE  # no further request
    assert [r["trigger"] for r in runs] == ["settled", "settled"]
    assert not runner.settle_armed
    clock.now += 3_600
    assert await runner.step() is None
    assert len(runs) == 2


def _threshold_then(outcome: m.UpkeepResult, runs: list[dict[str, Any]]) -> Any:
    """A run that returns ``outcome`` first, then ``DONE``."""

    def run(_store: Any, **kw: Any) -> m.UpkeepResult:
        runs.append(kw)
        return outcome if len(runs) == 1 else m.UpkeepResult.DONE

    return run


@pytest.mark.parametrize(
    "outcome",
    [
        m.UpkeepResult.CONFLICT,
        m.UpkeepResult.SKIPPED,
        m.UpkeepResult.BUSY,
        m.UpkeepResult.FAILED,
    ],
)
async def test_unfinished_threshold_upkeep_arms_the_settled_trigger(
    tmp_path, db, clock, fake_state, outcome
):
    """The import's last run is a threshold run that does not finish: with no
    later commit, one settled run follows after the quiet time."""
    store = _CountingStore(_state(small=40, unindexed=7_000))
    runs: list[dict[str, Any]] = []
    runner = _settled_runner(tmp_path, db, clock, store, runs)
    runner.run_upkeep = _threshold_then(outcome, runs)
    runner.request()
    assert await runner.step() is outcome  # threshold run
    assert "trigger" not in runs[0]
    assert runner.settle_armed
    store.state = _state(small=40, unindexed=7_000)
    clock.now += 60
    assert await runner.step() is m.UpkeepResult.DONE  # no further request
    assert [r.get("trigger") for r in runs] == [None, "settled"]
    assert not runner.settle_armed
    clock.now += 3_600
    assert await runner.step() is None
    assert len(runs) == 2


@pytest.mark.parametrize(
    "setting",
    [
        {"lance_upkeep_settle": "0"},
        {"lance_upkeep_settled_unindexed_rows": 0},
    ],
)
async def test_unfinished_threshold_upkeep_with_the_trigger_off(
    tmp_path, db, clock, fake_state, setting
):
    store = _CountingStore(_state(small=40, unindexed=7_000))
    runs: list[dict[str, Any]] = []
    runner = _settled_runner(tmp_path, db, clock, store, runs, **setting)
    runner.run_upkeep = _threshold_then(m.UpkeepResult.CONFLICT, runs)
    runner.request()
    assert await runner.step() is m.UpkeepResult.CONFLICT
    assert not runner.settle_armed
    for _ in range(3):
        clock.now += 600
        assert await runner.step() is None
    assert len(runs) == 1


async def test_commit_during_a_run_arms_the_settled_trigger(
    tmp_path, db, clock, fake_state
):
    store = _CountingStore(_state(small=40, unindexed=7_000))
    runs: list[dict[str, Any]] = []
    runner = _settled_runner(tmp_path, db, clock, store, runs)

    def run(_store: Any, **kw: Any) -> m.UpkeepResult:
        runs.append(kw)
        if len(runs) == 1:
            clock.now += 30  # the upkeep takes 30 s, and a batch commits
            runner.request()
            store.state = _state(small=5, unindexed=7_000)
        return m.UpkeepResult.DONE

    runner.run_upkeep = run
    runner.request()
    assert await runner.step() is m.UpkeepResult.DONE  # threshold upkeep
    committed = clock.now
    assert runner.settle_armed
    assert runner.last_commit == committed
    clock.now = committed + 59  # quiet counted from the commit in the run
    assert await runner.step() is None
    clock.now += 1
    assert await runner.step() is m.UpkeepResult.DONE
    assert runs[1]["trigger"] == "settled"
    # No commit came during the settled run: no further settled upkeep.
    clock.now += 3_600
    assert await runner.step() is None
    assert len(runs) == 2


async def test_no_settled_upkeep_after_an_upkeep_without_a_commit(
    tmp_path, db, clock, fake_state
):
    store = _CountingStore(_state(small=40, unindexed=7_000))
    runs: list[dict[str, Any]] = []
    runner = _settled_runner(tmp_path, db, clock, store, runs)
    runner.request()
    assert await runner.step() is m.UpkeepResult.DONE  # threshold upkeep
    store.state = _state(small=5, unindexed=7_000)
    reads = store.reads
    clock.now += 3_600
    assert await runner.step() is None
    assert store.reads == reads
    assert len(runs) == 1


@pytest.mark.parametrize(
    "setting",
    [
        {"lance_upkeep_settle": "0"},
        {"lance_upkeep_settled_unindexed_rows": 0},
        {"lance_upkeep_min_interval": "0"},
    ],
)
async def test_settled_trigger_off(tmp_path, db, clock, fake_state, setting):
    store = _CountingStore(_state(small=5, unindexed=7_000))
    runs: list[dict[str, Any]] = []
    runner = _settled_runner(tmp_path, db, clock, store, runs, **setting)
    runner.request()
    for _ in range(3):
        clock.now += 600
        assert await runner.step() is None
    assert runs == []
    assert not runner.settle_armed


def test_result_line_names_the_trigger(tmp_path, db, caplog):
    store = _indexed_table(tmp_path / "t", [3, 3])
    with caplog.at_level(logging.INFO, logger=m.logger.name):
        m.upkeep(store, db, KEY, sleep=_no_sleep, trigger="settled")
        m.upkeep(store, db, KEY, sleep=_no_sleep)
    lines = [
        r.getMessage() for r in caplog.records if "Lance upkeep done" in r.getMessage()
    ]
    assert len(lines) == 2
    assert lines[0].endswith("trigger=settled")
    assert lines[1].endswith("trigger=threshold")
