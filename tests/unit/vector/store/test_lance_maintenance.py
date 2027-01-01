"""Lance maintenance: ``vector-store maintain`` and the schedule (ADR-047 §10)."""

from __future__ import annotations

import asyncio
import math
import os
import random
import sqlite3
import threading
import time
from types import SimpleNamespace
from typing import Any

import anyio
import lance
import pytest
from click.testing import CliRunner
from lance.commit import CommitConflictError

from nextcloud_mcp_server import cli as cli_mod
from nextcloud_mcp_server.config import Settings
from nextcloud_mcp_server.migrations import downgrade_database, upgrade_database
from nextcloud_mcp_server.observability.metrics import (
    vector_store_maintenance_last_success,
)
from nextcloud_mcp_server.vector.store import ChunkRecord, SparseVector
from nextcloud_mcp_server.vector.store.lance import maintenance as m
from nextcloud_mcp_server.vector.store.lance.keyword import Bm25Params
from nextcloud_mcp_server.vector.store.lance.store import LanceVectorStore, _schema

pytestmark = pytest.mark.unit

DIM = 4
PARAMS = Bm25Params(k=1.2, b=0.75, avg_len=256.0)
SECRET = "zebracornflakes"


class Clock:
    def __init__(self, now: float = 1_800_000_000.0) -> None:
        self.now = now

    def __call__(self) -> float:
        return self.now


@pytest.fixture
def db_url(tmp_path):
    url = f"sqlite+aiosqlite:///{tmp_path / 'server.db'}"
    upgrade_database(url, "head")
    return url


@pytest.fixture
def clock():
    return Clock()


@pytest.fixture
def db(db_url, clock):
    return m.MaintenanceDB(db_url, clock)


def _settings(path, **kwargs: Any) -> Settings:
    return Settings(
        vector_backend=kwargs.pop("vector_backend", "lance"),
        lance_table_uri=str(path),
        qdrant_collection="chunks",
        **kwargs,
    )


def _vector(i: int) -> tuple[float, ...]:
    rng = random.Random(i)
    v = [rng.uniform(-1, 1) for _ in range(DIM)]
    norm = math.sqrt(sum(x * x for x in v)) or 1.0
    return tuple(x / norm for x in v)


def _chunk(i: int, text: str | None = None) -> ChunkRecord:
    return ChunkRecord(
        id=i,
        payload={
            "doc_id": str(i),
            "excerpt": text or f"text {i}",
            "file_path": f"/n{i}.md",
        },
        dense=_vector(i),
        sparse=SparseVector((i,), (1.0,)),
    )


def _table(path, rows: int = 8) -> LanceVectorStore:
    store = LanceVectorStore(
        str(path), "chunks", bm25_params=PARAMS, dense_dimension=DIM
    )
    schema = _schema(DIM, None)
    lance.write_dataset(schema.empty_table(), store.uri, schema=schema, mode="create")
    # One write per chunk: many small fragments, each its own version.
    for i in range(rows):
        asyncio.run(store.upsert_chunks([_chunk(i, SECRET if i == 0 else None)]))
    return store


def _files_containing(root, needle: bytes) -> list[str]:
    found = []
    for folder, _dirs, files in os.walk(root):
        for name in files:
            path = os.path.join(folder, name)
            with open(path, "rb") as fh:
                if needle in fh.read():
                    found.append(path)
    return found


def _age_everything(root, seconds: float) -> None:
    old = time.time() - seconds
    for folder, _dirs, files in os.walk(root):
        for name in files:
            os.utime(os.path.join(folder, name), (old, old))


# --- settings -------------------------------------------------------------


@pytest.mark.parametrize(
    ("value", "seconds"),
    [("1d", 86400), ("12h", 43200), ("30m", 1800), ("90s", 90), ("0", 0), (60, 60)],
)
def test_parse_duration(value, seconds):
    from nextcloud_mcp_server.lance_settings import parse_duration

    assert parse_duration("X", value) == seconds


@pytest.mark.parametrize("value", ["1 week", "-1", "d", True, -5])
def test_parse_duration_rejects(value):
    from nextcloud_mcp_server.lance_settings import parse_duration

    with pytest.raises(ValueError, match="X"):
        parse_duration("X", value)


def test_defaults_are_one_day(tmp_path):
    s = _settings(tmp_path)
    assert s.lance_version_retention_seconds() == 86400
    assert s.lance_maintenance_interval_seconds() == 86400


def test_invalid_retention_stops_startup(tmp_path):
    with pytest.raises(ValueError, match="LANCE_VERSION_RETENTION"):
        _settings(tmp_path, lance_version_retention="soon")._validate_lance_settings()


# --- migration ------------------------------------------------------------


def test_migration_upgrades_and_downgrades_on_sqlite(tmp_path):
    path = tmp_path / "m.db"
    url = f"sqlite+aiosqlite:///{path}"
    upgrade_database(url, "head")
    names = {
        r[0]
        for r in sqlite3.connect(path).execute(
            "SELECT name FROM sqlite_master WHERE type='table'"
        )
    }
    assert {m.CLAIMS, m.RUNS} <= names
    downgrade_database(url, "017")
    names = {
        r[0]
        for r in sqlite3.connect(path).execute(
            "SELECT name FROM sqlite_master WHERE type='table'"
        )
    }
    assert not {m.CLAIMS, m.RUNS} & names


def test_claim_statements_use_short_transactions(db):
    """Every statement runs inside ``engine.begin()``; nothing session-level."""
    seen: list[str] = []
    from sqlalchemy import event

    event.listen(
        db.engine,
        "before_cursor_execute",
        lambda conn, cur, sql, *a: seen.append(sql.strip().split()[0].upper()),
    )
    assert db.take_claim("k", "a")
    db.renew_claim("k", "a")
    db.release_claim("k", "a")
    db.record_success("k")
    db.last_success("k")
    assert set(seen) <= {"DELETE", "INSERT", "UPDATE", "SELECT"}
    assert not any("ADVISORY" in s or "LISTEN" in s or s == "SET" for s in seen)


# --- claim ----------------------------------------------------------------


def test_second_claim_is_refused_until_expiry(db, clock):
    assert db.take_claim("k", "a")
    assert not db.take_claim("k", "b")
    clock.now += m.CLAIM_SECONDS - 1
    assert not db.take_claim("k", "b")
    clock.now += 2  # a crashed run never renewed: its claim lapses
    assert db.take_claim("k", "b")
    assert not db.renew_claim("k", "a")


def test_renewal_keeps_a_long_run_claimed(db, clock):
    assert db.take_claim("k", "a")
    for _ in range(30):  # 30 minutes, renewed every minute
        clock.now += m.RENEW_SECONDS
        assert db.renew_claim("k", "a")
        assert not db.take_claim("k", "b")


def test_running_process_renews_its_claim(tmp_path, db, clock):
    _table(tmp_path, 2)
    renewed = threading.Event()
    real = db.renew_claim

    def renew(key, owner):
        renewed.set()
        return real(key, owner)

    db.renew_claim = renew

    def slow_open(settings):
        assert renewed.wait(5)
        return m.open_table(settings)

    out = m.maintain(_settings(tmp_path), db, open_store=slow_open, renew_every=0.01)
    assert out is m.Outcome.DONE


# --- steps ----------------------------------------------------------------


def _stores_and_db(tmp_path, db):
    store = _table(tmp_path)
    settings = _settings(tmp_path, lance_version_retention="0")
    return store, settings


def test_deleted_text_leaves_every_file(tmp_path, db):
    store, settings = _stores_and_db(tmp_path, db)
    # A file of a write that never committed, past Lance's 7-day limit.
    orphan = os.path.join(store.uri, "data", "orphan-never-committed.lance")
    data_files = [
        p for p in _files_containing(store.uri, SECRET.encode()) if "/data/" in p
    ]
    with open(data_files[0], "rb") as src, open(orphan, "wb") as dst:
        dst.write(src.read())
    asyncio.run(store.delete_documents(["0"]))
    assert _files_containing(store.uri, SECRET.encode())
    _age_everything(store.uri, 8 * 86400)
    assert m.maintain(settings, db) is m.Outcome.DONE
    assert _files_containing(store.uri, SECRET.encode()) == []
    ds = lance.dataset(store.uri)
    assert ds.count_rows() == 7
    for v in ds.versions():
        lance.dataset(store.uri, version=v["version"]).count_rows()


def test_compaction_materializes_a_single_deletion(tmp_path, monkeypatch):
    store = _table(tmp_path, 4)
    asyncio.run(store.upsert_chunks([_chunk(i) for i in range(10, 20)]))
    asyncio.run(store.delete_chunks([10]))
    before = lance.dataset(store.uri)
    assert any(f.metadata.deletion_file is not None for f in before.get_fragments())
    m.run_steps(store, m.timedelta(days=1), sleep=lambda _s: None)
    after = lance.dataset(store.uri)
    assert all(f.metadata.deletion_file is None for f in after.get_fragments())
    assert after.count_rows() == 13


def test_retention_keeps_newer_versions_and_the_latest(tmp_path):
    store = _table(tmp_path, 4)
    m.run_steps(store, m.timedelta(days=1), sleep=lambda _s: None)
    # Nothing is a day old: every version stays.
    versions = [v["version"] for v in lance.dataset(store.uri).versions()]
    assert len(versions) > 4
    m.run_steps(store, m.timedelta(seconds=0), sleep=lambda _s: None)
    ds = lance.dataset(store.uri)
    remaining = [v["version"] for v in ds.versions()]
    assert ds.latest_version in remaining
    assert len(remaining) < len(versions)
    assert ds.count_rows() == 4


def test_cleanup_never_passes_delete_unverified(monkeypatch):
    calls: list[dict] = []

    class DS:
        def cleanup_old_versions(self, **kwargs):
            calls.append(kwargs)
            return SimpleNamespace(failed_deletes=0)

    store = SimpleNamespace(_ds=DS)
    m.cleanup(store, 1000.0 - 86400, lambda _s: None, clock=lambda: 1000.0)
    assert calls == [{"older_than": m.timedelta(days=1)}]


def test_every_step_uses_the_same_cutoff():
    """The clock moves between steps and between cleanup calls; step 3 and
    every cleanup call still use the one cut-off taken before step 3."""
    from datetime import datetime, timezone

    ticks = iter(range(1000, 2000, 10))
    reads: list[float] = []

    def clock() -> float:
        reads.append(float(next(ticks)))
        return reads[-1]

    retention = m.timedelta(seconds=100)
    cutoff = 1000.0 - 100  # the first clock read, before step 3
    cleanup_at: list[tuple[float, m.timedelta]] = []
    failed = [3, 1, 0]
    deleted: list[list[dict]] = []

    def at(ts: float):
        return datetime.fromtimestamp(ts, tz=timezone.utc)

    class DS:
        latest_version = 4
        optimize = SimpleNamespace(
            compact_files=lambda **kw: None, optimize_indices=lambda **kw: None
        )

        def describe_indices(self):
            return []

        def versions(self):
            return [
                {"version": 2, "timestamp": at(cutoff - 1)},
                {"version": 3, "timestamp": at(cutoff + 1)},
                {"version": 4, "timestamp": at(cutoff - 50)},
            ]

        def cleanup_old_versions(self, **kwargs):
            # The time maintenance read for this call.
            cleanup_at.append((reads[-1], kwargs["older_than"]))
            return SimpleNamespace(failed_deletes=failed.pop(0))

    ns = SimpleNamespace(
        batch_delete_table_versions=lambda req: (
            deleted.append(req["ranges"]),
            SimpleNamespace(deleted_count=1),
        )[1]
    )
    store = SimpleNamespace(
        _ds=DS,
        method="postgres",
        _namespace=lambda: ns,
        _table_id=lambda: "t",
    )
    m.run_steps(store, retention, sleep=lambda _s: None, clock=clock)
    # Step 3: only version 2 is older than the cut-off; the latest stays; the
    # leftover range covers the rows below the oldest listed version.
    assert deleted == [
        [
            {"start_version": 0, "end_version": 2},
            {"start_version": 2, "end_version": 3},
        ]
    ]
    assert len(cleanup_at) == 3
    # The clock moved between the calls, the cut-off did not.
    assert len({now for now, _o in cleanup_at}) == 3
    for now, older_than in cleanup_at:
        assert now - older_than.total_seconds() == cutoff


def _stub_store(results: list[int]):
    calls = []

    class DS:
        optimize = SimpleNamespace(
            compact_files=lambda **kw: None, optimize_indices=lambda **kw: None
        )

        def describe_indices(self):
            return []

        def cleanup_old_versions(self, **kwargs):
            calls.append(kwargs)
            return SimpleNamespace(failed_deletes=results.pop(0))

    return SimpleNamespace(_ds=DS, method="conditional"), calls


def test_failed_deletes_once_then_success(tmp_path, db):
    store, calls = _stub_store([2, 0])
    out = m.maintain(
        _settings(tmp_path), db, open_store=lambda s: store, sleep=lambda _s: None
    )
    assert out is m.Outcome.DONE
    assert len(calls) == 2
    assert db.last_success(m.table_key(m.location_of(_settings(tmp_path))))


def test_failed_deletes_three_times_fails_without_success(tmp_path, db, caplog):
    store, calls = _stub_store([5, 5, 5])
    with pytest.raises(m.MaintenanceError, match="5 files"):
        m.maintain(
            _settings(tmp_path), db, open_store=lambda s: store, sleep=lambda _s: None
        )
    assert len(calls) == 3
    assert db.last_success(m.table_key(m.location_of(_settings(tmp_path)))) is None
    # The claim was released on failure.
    assert db.take_claim(m.table_key(m.location_of(_settings(tmp_path))), "next")


def test_step_conflict_is_repeated_then_fails():
    calls = []

    def compact(**kw):
        calls.append(kw)
        raise CommitConflictError("conflict")

    store = SimpleNamespace(
        _ds=lambda: SimpleNamespace(optimize=SimpleNamespace(compact_files=compact)),
        method="conditional",
    )
    with pytest.raises(CommitConflictError):
        m.run_steps(store, m.timedelta(days=1), sleep=lambda _s: None)
    assert len(calls) == m.STEP_ATTEMPTS
    assert calls[0] == {"materialize_deletions_threshold": 0}


def test_new_rows_join_the_indexes(tmp_path):
    store = _table(tmp_path, 64)
    ds = lance.dataset(store.uri)
    store._ensure_indexes(ds)
    asyncio.run(store.upsert_chunks([_chunk(i) for i in range(100, 110)]))
    unindexed = lance.dataset(store.uri).stats.index_stats
    ds = lance.dataset(store.uri)
    names = [i.name for i in ds.describe_indices()]
    assert names
    before = {n: unindexed(n)["num_unindexed_rows"] for n in names}
    assert any(before.values())
    expected = ds.to_table(filter="doc_id = '105'").num_rows
    m.run_steps(store, m.timedelta(days=1), sleep=lambda _s: None)
    ds = lance.dataset(store.uri)
    for n in names:
        assert ds.stats.index_stats(n)["num_unindexed_rows"] == 0
    assert ds.to_table(filter="doc_id = '105'").num_rows == expected
    assert ds.count_rows() == 74


# --- one run at a time and the due checks ---------------------------------


def test_second_run_is_skipped_while_the_first_holds_the_claim(tmp_path, db):
    settings = _settings(tmp_path)
    key = m.table_key(m.location_of(settings))
    assert db.take_claim(key, "other")
    opened = []
    out = m.maintain(settings, db, open_store=opened.append)
    assert out is m.Outcome.SKIPPED
    assert opened == []
    assert db.last_success(key) is None


def test_scheduled_run_rechecks_due_after_the_claim(tmp_path, db, clock):
    settings = _settings(tmp_path)
    store, calls = _stub_store([0, 0])
    first = m.maintain(settings, db, scheduled=True, open_store=lambda s: store)
    second = m.maintain(settings, db, scheduled=True, open_store=lambda s: store)
    assert (first, second) == (m.Outcome.DONE, m.Outcome.SKIPPED)
    assert len(calls) == 1


def test_command_runs_even_when_not_due(tmp_path, db):
    settings = _settings(tmp_path)
    store, calls = _stub_store([0, 0])
    m.maintain(settings, db, open_store=lambda s: store)
    assert m.maintain(settings, db, open_store=lambda s: store) is m.Outcome.DONE
    assert len(calls) == 2


class Stop(BaseException):
    """Ends the schedule's loop in a test."""


class Sleeper:
    """A fake ``anyio.sleep`` that advances the clock; stops after ``limit``."""

    def __init__(self, clock: Clock, limit: int) -> None:
        self.clock, self.limit, self.waits = clock, limit, []

    async def __call__(self, seconds: float) -> None:
        self.waits.append(seconds)
        self.clock.now += seconds
        if len(self.waits) >= self.limit:
            raise Stop


def _schedule(settings, db, clock, run, limit):
    sleeper = Sleeper(clock, limit)
    with pytest.raises(Stop):
        anyio.run(lambda: m.run_schedule(settings, db, run=run, sleep=sleeper))
    return sleeper


def test_schedule_runs_at_start_with_no_success(tmp_path, db, clock):
    runs = []

    def run():
        runs.append(clock.now)
        db.record_success(m.table_key(m.location_of(settings)))
        return m.Outcome.DONE

    settings = _settings(tmp_path)
    start = clock.now
    sleeper = _schedule(settings, db, clock, run, limit=3)
    # Right away, then once a day.
    assert runs[0] == start
    assert runs == [start, start + 86400, start + 2 * 86400]
    assert sleeper.waits == [86400, 86400, 86400]


def test_schedule_runs_soon_after_an_overdue_success(tmp_path, db, clock):
    settings = _settings(tmp_path)
    key = m.table_key(m.location_of(settings))
    clock.now -= 2 * 86400
    db.record_success(key)
    clock.now += 2 * 86400
    start = clock.now
    runs = []

    def run():
        runs.append(clock.now)
        db.record_success(key)
        return m.Outcome.DONE

    _schedule(settings, db, clock, run, 1)
    assert runs == [start]


def test_schedule_waits_the_remaining_time(tmp_path, db, clock):
    settings = _settings(tmp_path)
    db.record_success(m.table_key(m.location_of(settings)))
    clock.now += 3600
    runs = []
    sleeper = _schedule(settings, db, clock, lambda: runs.append(1), limit=1)
    assert runs == []
    assert sleeper.waits == [86400 - 3600]


def test_failed_run_waits_an_hour(tmp_path, db, clock):
    settings = _settings(tmp_path)
    runs = []

    def run():
        runs.append(clock.now)
        raise RuntimeError("boom")

    start = clock.now
    sleeper = _schedule(settings, db, clock, run, limit=3)
    assert runs == [start, start + 3600, start + 7200]
    assert sleeper.waits == [3600, 3600, 3600]


def test_interval_zero_turns_the_schedule_off(tmp_path, db):
    settings = _settings(tmp_path, lance_maintenance_interval="0")
    runs = []
    anyio.run(lambda: m.run_schedule(settings, db, run=lambda: runs.append(1)))
    assert runs == []


@pytest.mark.parametrize(
    ("queue", "worker", "expected"),
    [
        ("postgres", True, True),
        ("postgres", False, False),
        ("memory", False, True),
        ("memory", True, False),
        (None, False, True),
    ],
)
def test_which_process_schedules(tmp_path, queue, worker, expected):
    settings = SimpleNamespace(vector_backend="lance", ingest_queue=queue)
    assert m.schedules_here(settings, worker=worker) is expected


# --- metric ---------------------------------------------------------------


def test_metric_reads_the_database(tmp_path, db, clock):
    settings = _settings(tmp_path)
    key = m.table_key(m.location_of(settings))
    assert vector_store_maintenance_last_success._labelnames == ("store",)
    other = m.MaintenanceDB(str(db.engine.url), clock)  # another process
    other.record_success(key)
    m.refresh_metric(db, key)
    value = vector_store_maintenance_last_success.labels(store="lance")._value.get()
    assert value == pytest.approx(clock.now)
    store, _calls = _stub_store([5, 5, 5])
    clock.now += 10
    with pytest.raises(m.MaintenanceError):
        m.maintain(settings, db, open_store=lambda s: store, sleep=lambda _s: None)
    m.refresh_metric(db, key)
    assert vector_store_maintenance_last_success.labels(
        store="lance"
    )._value.get() == pytest.approx(clock.now - 10)
    store, _calls = _stub_store([0])
    m.maintain(settings, db, open_store=lambda s: store)
    m.refresh_metric(db, key)
    assert vector_store_maintenance_last_success.labels(
        store="lance"
    )._value.get() == pytest.approx(clock.now)


def test_metric_export_does_not_wait_for_a_hanging_read(tmp_path, monkeypatch):
    """A database read that hangs neither holds the export past its timeout
    nor delays cancellation (shutdown)."""
    release = threading.Event()
    calls: list[int] = []

    def hanging(_db, _key):
        calls.append(1)
        release.wait(30)

    monkeypatch.setattr(m, "refresh_metric", hanging)
    monkeypatch.setattr(m, "MaintenanceDB", lambda _url: None)
    monkeypatch.setattr(m, "get_database_url", lambda: "sqlite://")

    async def main() -> float:
        start = time.monotonic()
        with anyio.move_on_after(0.5):
            await m.export_metric(_settings(tmp_path), every=0.01, timeout=0.1)
        return time.monotonic() - start

    try:
        elapsed = anyio.run(main)
    finally:
        release.set()
    assert elapsed < 2.0
    # The timeout gave up on each hanging read and the loop went on.
    assert len(calls) >= 2


async def test_hung_metric_reads_leave_the_shared_limiter_free(tmp_path, monkeypatch):
    release = threading.Event()
    calls: list[int] = []

    def hanging(_db, _key):
        calls.append(1)
        release.wait(30)

    monkeypatch.setattr(m, "refresh_metric", hanging)
    monkeypatch.setattr(m, "MaintenanceDB", lambda _url: None)
    monkeypatch.setattr(m, "get_database_url", lambda: "sqlite://")

    try:
        with anyio.move_on_after(0.5):
            await m.export_metric(_settings(tmp_path), every=0.01, timeout=0.05)
        shared = anyio.to_thread.current_default_thread_limiter()
        assert shared.borrowed_tokens == 0
        assert len(calls) == 2  # later rounds found both slots taken
    finally:
        release.set()


# --- command --------------------------------------------------------------


def _invoke(monkeypatch, settings, db_url):
    factory = settings if callable(settings) else lambda: settings
    monkeypatch.setattr(cli_mod, "get_settings", factory)
    monkeypatch.setattr(cli_mod, "get_database_url", lambda: db_url)
    return CliRunner().invoke(cli_mod.cli, ["vector-store", "maintain"])


def test_command_exit_0_on_success(tmp_path, monkeypatch, db_url):
    _table(tmp_path, 3)
    result = _invoke(monkeypatch, _settings(tmp_path), db_url)
    assert result.exit_code == 0, result.output


def test_command_exit_0_when_skipped(tmp_path, monkeypatch, db_url, db):
    settings = _settings(tmp_path)
    db.take_claim(m.table_key(m.location_of(settings)), "other")
    result = _invoke(monkeypatch, settings, db_url)
    assert result.exit_code == 0, result.output
    assert "skipped" in result.output


def test_command_exit_2_on_another_store(tmp_path, monkeypatch, db_url):
    result = _invoke(monkeypatch, _settings(tmp_path, vector_backend="qdrant"), db_url)
    assert result.exit_code == 2
    assert "only to the Lance store" in result.output


def test_command_exit_2_on_invalid_retention(tmp_path, monkeypatch, db_url):
    def settings():
        return _settings(tmp_path, lance_version_retention="soon")

    result = _invoke(monkeypatch, settings, db_url)
    assert result.exit_code == 2
    assert "LANCE_VERSION_RETENTION" in result.output


def test_command_exit_1_on_failure(tmp_path, monkeypatch, db_url):
    # No table under the folder: opening it fails.
    result = _invoke(monkeypatch, _settings(tmp_path), db_url)
    assert result.exit_code == 1
    assert "Maintenance failed" in result.output


# --- reads during cleanup ---------------------------------------------------


def test_read_after_its_files_were_removed_reads_the_latest(tmp_path):
    store = _table(tmp_path, 4)
    opened = lance.dataset(store.uri)
    lance.dataset(store.uri).optimize.compact_files()
    lance.dataset(store.uri).cleanup_old_versions(older_than=m.timedelta(0))
    datasets = [opened]

    def read():
        ds = datasets.pop(0) if datasets else store._ds()
        return ds.to_table().num_rows

    assert anyio.run(store._run, read) == 4


def test_permission_error_is_not_retried(tmp_path):
    store = _table(tmp_path, 1)
    calls = []

    def read():
        calls.append(1)
        raise OSError("LanceError(IO): Permission denied: /t/data/x.lance")

    with pytest.raises(OSError, match="Permission denied"):
        anyio.run(store._run, read)
    assert calls == [1]


def test_second_removed_file_error_is_raised(tmp_path):
    store = _table(tmp_path, 1)
    calls = []

    def read():
        calls.append(1)
        raise ValueError("LanceError(IO): Generic error: Not found: /t/data/x.lance")

    with pytest.raises(ValueError, match="Not found"):
        anyio.run(store._run, read)
    assert calls == [1, 1]


# --- writes and overlapping runs during maintenance -------------------------


def _every_version_opens(uri: str) -> None:
    for v in lance.dataset(uri).versions():
        lance.dataset(uri, version=v["version"]).count_rows()


def test_writes_during_maintenance_are_kept_or_raised(tmp_path, db, monkeypatch):
    from nextcloud_mcp_server.vector.store import PayloadUpdate
    from nextcloud_mcp_server.vector.store.lance import writer as batching

    store = _table(tmp_path, 12)
    held = []
    real_exclusive = batching.Writer.exclusive

    async def exclusive(self, fn, *args):
        held.append(threading.current_thread().name)
        return await real_exclusive(self, fn, *args)

    monkeypatch.setattr(batching.Writer, "exclusive", exclusive)
    settings = _settings(tmp_path, lance_version_retention="0")
    outcome: dict[str, Any] = {}
    confirmed: dict[str, list] = {"upsert": [], "delete": [], "update": []}
    failed: list[BaseException] = []

    async def main():
        async def maintain():
            outcome["run"] = await anyio.to_thread.run_sync(
                lambda: m.maintain(
                    settings, db, open_store=lambda s: store, sleep=lambda _s: None
                )
            )

        async def writes():
            for i in range(6):
                for kind, call in (
                    ("upsert", lambda i=i: store.upsert_chunks([_chunk(200 + i)])),
                    ("delete", lambda i=i: store.delete_documents([str(i)])),
                    (
                        "update",
                        lambda i=i: store.update_payloads(
                            [PayloadUpdate({"file_path": f"/u{i}.md"}, ids=(6 + i,))]
                        ),
                    ),
                ):
                    try:
                        await call()
                        confirmed[kind].append(i)
                    except Exception as exc:  # noqa: BLE001 -- recorded
                        failed.append(exc)

        async with anyio.create_task_group() as tg:
            tg.start_soon(maintain)
            tg.start_soon(writes)

    anyio.run(main)
    assert outcome["run"] is m.Outcome.DONE
    assert held == []  # maintenance never took the writer's lock
    ds = lance.dataset(store.uri)
    ids = set(ds.to_table(columns=["id"]).column("id").to_pylist())
    from nextcloud_mcp_server.vector.store.lance.store import encode_id

    for i in confirmed["upsert"]:
        assert encode_id(200 + i) in ids
    for i in confirmed["delete"]:
        assert encode_id(i) not in ids
    for i in confirmed["update"]:
        row = anyio.run(store.get_chunks, [6 + i])
        assert row[0].payload["file_path"] == f"/u{i}.md"
    assert len(confirmed["upsert"]) + len(failed) >= 6
    _every_version_opens(store.uri)


def test_overlapping_runs_after_an_early_expiry_are_harmless(tmp_path, db):
    store = _table(tmp_path, 10)
    asyncio.run(store.delete_documents(["3"]))
    rows = lance.dataset(store.uri).count_rows()
    db.take_claim = lambda key, owner: True  # the claim expired: both run
    settings = _settings(tmp_path, lance_version_retention="0")
    results: list[Any] = []

    def run():
        try:
            results.append(m.maintain(settings, db, sleep=lambda _s: None))
        except Exception as exc:  # noqa: BLE001 -- a clear error is allowed
            results.append(exc)

    threads = [threading.Thread(target=run) for _ in range(2)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    assert len(results) == 2
    for r in results:
        assert r is m.Outcome.DONE or str(r)
    assert lance.dataset(store.uri).count_rows() == rows
    _every_version_opens(store.uri)


def test_searches_return_the_same_after_maintenance(tmp_path):
    from nextcloud_mcp_server.vector.store import SearchRequest
    from nextcloud_mcp_server.vector.store.lance.store import _SCALAR_INDEXES

    store = _table(tmp_path, 64)
    store._ensure_indexes(lance.dataset(store.uri))
    asyncio.run(store.upsert_chunks([_chunk(i) for i in range(100, 110)]))
    field = _SCALAR_INDEXES[0][0]

    async def searches():
        dense = await store.search_dense(_vector(105), SearchRequest(limit=5))
        keyword = await store.search_keyword(
            SparseVector((105,), (1.0,)), SearchRequest(limit=5)
        )
        exact = await store.count()
        return (
            [h.id for h in dense.hits],
            [h.id for h in keyword.hits],
            exact,
        )

    before = anyio.run(searches)
    assert before[0][0] == 105
    m.run_steps(store, m.timedelta(days=1), sleep=lambda _s: None)
    assert anyio.run(searches) == before
    ds = lance.dataset(store.uri)
    for idx in ds.describe_indices():
        if idx.field_names[0] == field:
            assert ds.stats.index_stats(idx.name)["num_unindexed_rows"] == 0


# --- the command's build phase ----------------------------------------------

BUILD_ROWS = 40


def _bulk_table(path, rows: int = BUILD_ROWS) -> LanceVectorStore:
    store = LanceVectorStore(
        str(path), "chunks", bm25_params=PARAMS, dense_dimension=DIM
    )
    schema = _schema(DIM, None)
    lance.write_dataset(schema.empty_table(), store.uri, schema=schema, mode="create")
    asyncio.run(store.upsert_chunks([_chunk(i) for i in range(rows)]))
    return store


def _build_settings(path, **kwargs: Any) -> Settings:
    kwargs.setdefault("lance_exact_scan_max_rows", 10)
    # IVF_FLAT trains every requested partition on a few dozen rows.
    kwargs.setdefault("lance_vector_index_type", "IVF_FLAT")
    return _settings(path, **kwargs)


def _vector_partitions(path) -> int | None:
    ds = lance.dataset(str(path / "chunks.lance"))
    for idx in ds.describe_indices():
        if "dense" in idx.field_names and "IVF" in str(idx.index_type).upper():
            stats = ds.stats.index_stats(idx.name)
            return max(int(s["num_partitions"]) for s in stats["segments"])
    return None


def _auto(monkeypatch, partitions: int) -> None:
    from nextcloud_mcp_server import lance_settings

    monkeypatch.setattr(lance_settings, "auto_partitions", lambda rows: partitions)


def _seed_index(store: LanceVectorStore, partitions: int) -> None:
    store.vector_index_partitions = partitions
    store.vector_index_type = "IVF_FLAT"
    store.build_vector_index()


def _warnings(caplog, needle: str) -> list[str]:
    return [
        r.getMessage()
        for r in caplog.records
        if r.levelname == "WARNING" and needle in r.getMessage()
    ]


def test_command_builds_a_missing_vector_index(tmp_path, monkeypatch, db_url):
    store = _bulk_table(tmp_path)
    assert store._vector_index(lance.dataset(store.uri), "dense") is None
    settings = _build_settings(tmp_path, lance_vector_index_partitions=16)
    result = _invoke(monkeypatch, settings, db_url)
    assert result.exit_code == 0, result.output
    assert _vector_partitions(tmp_path) == 16


def test_build_success_logs_one_info_line(tmp_path, monkeypatch, db_url, caplog):
    _bulk_table(tmp_path)
    settings = _build_settings(tmp_path, lance_vector_index_partitions=16)
    with caplog.at_level("INFO"):
        result = _invoke(monkeypatch, settings, db_url)
    assert result.exit_code == 0, result.output
    lines = [
        r.getMessage()
        for r in caplog.records
        if r.levelname == "INFO"
        and "Lance index build done: kind=vector" in r.getMessage()
    ]
    assert len(lines) == 1
    line = lines[0]
    assert "reason=missing source=command" in line
    assert f"rows={BUILD_ROWS}" in line
    assert "partitions=16" in line
    assert "seconds=" in line


def test_small_table_gets_no_vector_index(tmp_path, monkeypatch, db_url):
    _bulk_table(tmp_path, 8)
    settings = _settings(tmp_path, lance_vector_index_type="IVF_FLAT")  # 1000 rows
    result = _invoke(monkeypatch, settings, db_url)
    assert result.exit_code == 0, result.output
    assert _vector_partitions(tmp_path) is None


def test_table_too_small_to_train_gets_no_index(tmp_path, monkeypatch, db_url, caplog):
    _bulk_table(tmp_path, 12)
    # Above the exact-scan limit, but 16 partitions need 16 vectors.
    settings = _build_settings(
        tmp_path, lance_exact_scan_max_rows=5, lance_vector_index_partitions=16
    )
    with caplog.at_level("INFO"):
        result = _invoke(monkeypatch, settings, db_url)
    assert result.exit_code == 0, result.output
    assert _vector_partitions(tmp_path) is None
    assert any("Vector index skipped" in r.getMessage() for r in caplog.records)


def test_table_above_the_build_limit_only_warns(
    tmp_path, monkeypatch, db_url, db, caplog, capfd
):
    _table(tmp_path, 20)
    settings = _build_settings(
        tmp_path, lance_vector_index_partitions=16, lance_index_build_max_rows=15
    )
    ran = []
    cleanup, compact = m.cleanup, m.run_steps

    def spy_cleanup(*args, **kwargs):
        ran.append("cleanup")
        return cleanup(*args, **kwargs)

    def spy_steps(*args, **kwargs):
        ran.append("steps")
        return compact(*args, **kwargs)

    monkeypatch.setattr(m, "cleanup", spy_cleanup)
    monkeypatch.setattr(m, "run_steps", spy_steps)
    with caplog.at_level("INFO"):
        result = _invoke(monkeypatch, settings, db_url)
    assert result.exit_code == 0, result.output
    assert ran == ["steps", "cleanup"]
    assert len(lance.dataset(str(tmp_path / "chunks.lance")).get_fragments()) == 1
    assert _vector_partitions(tmp_path) is None
    warned = _warnings(caplog, "vector-store build-index")
    assert len(warned) == 1
    assert "20 rows" in warned[0]
    assert "LANCE_INDEX_BUILD_MAX_ROWS=15" in warned[0]
    assert "doc_id" in warned[0]  # the missing scalar indexes are named
    assert db.last_success(m.table_key(m.location_of(settings))) is not None


def test_growth_rebuilds_at_twice_the_built_partitions(tmp_path, monkeypatch, db):
    store = _bulk_table(tmp_path)
    _seed_index(store, 16)
    settings = _build_settings(tmp_path)  # auto partitions
    _auto(monkeypatch, 31)
    m.maintain(settings, db, build_indexes=True)
    assert _vector_partitions(tmp_path) == 16
    _auto(monkeypatch, 32)
    m.maintain(settings, db, build_indexes=True)
    assert _vector_partitions(tmp_path) == 32


def test_fixed_partitions_never_rebuild_on_growth(tmp_path, monkeypatch, db):
    store = _bulk_table(tmp_path)
    _seed_index(store, 16)
    settings = _build_settings(tmp_path, lance_vector_index_partitions=16)
    _auto(monkeypatch, 4096)
    calls = []
    monkeypatch.setattr(LanceVectorStore, "build_vector_index", calls.append)
    m.maintain(settings, db, build_indexes=True)
    assert calls == []
    assert _vector_partitions(tmp_path) == 16


def test_schedule_never_builds(tmp_path, monkeypatch, db, clock):
    _bulk_table(tmp_path)
    settings = _build_settings(tmp_path, lance_vector_index_partitions=16)
    builds = []
    monkeypatch.setattr(m, "build_phase", lambda *a, **k: builds.append(a) or [])
    monkeypatch.setattr(
        LanceVectorStore, "build_vector_index", lambda self: builds.append(self)
    )
    sleeper = Sleeper(clock, 1)
    with pytest.raises(Stop):
        anyio.run(lambda: m.run_schedule(settings, db, sleep=sleeper))
    key = m.table_key(m.location_of(settings))
    assert db.last_success(key) is not None  # the scheduled run maintained
    assert builds == []
    assert _vector_partitions(tmp_path) is None


def test_failed_vector_build_keeps_maintenance_and_the_old_index(
    tmp_path, monkeypatch, db_url, db, caplog, capfd
):
    store = _bulk_table(tmp_path)
    _seed_index(store, 16)
    settings = _build_settings(tmp_path)
    _auto(monkeypatch, 32)  # growth
    steps = []
    run_steps = m.run_steps
    monkeypatch.setattr(
        m, "run_steps", lambda *a, **k: steps.append(1) or run_steps(*a, **k)
    )

    def boom(self):
        raise RuntimeError("no memory left\nsecond line")

    monkeypatch.setattr(LanceVectorStore, "build_vector_index", boom)
    result = _invoke(monkeypatch, settings, db_url)
    assert result.exit_code == 1
    # Click wrote the message to the process stderr here, not the runner.
    message = result.output + capfd.readouterr().err
    assert "maintenance succeeded" in message
    assert "vector-store build-index" in message
    assert steps == [1]
    assert _vector_partitions(tmp_path) == 16
    key = m.table_key(m.location_of(settings))
    assert db.last_success(key) is not None
    assert db.take_claim(key, "next")  # released
    # The text step still ran after the vector failure.
    assert store.missing_indexes(lance.dataset(store.uri)) == []


def test_build_failure_logs_one_error_line(tmp_path, monkeypatch, db, caplog):
    _bulk_table(tmp_path)
    settings = _build_settings(tmp_path, lance_vector_index_partitions=16)

    def boom(self):
        raise RuntimeError("no memory left\nsecond line")

    monkeypatch.setattr(LanceVectorStore, "build_vector_index", boom)
    with pytest.raises(m.BuildPhaseError):
        m.maintain(settings, db, build_indexes=True)
    records = [r for r in caplog.records if r.levelname == "ERROR"]
    errors = [r.getMessage() for r in records]
    assert len(errors) == 1
    # The traceback rides on the record; the message stays one line.
    assert records[0].exc_info is not None
    assert "kind=vector" in errors[0]
    assert "RuntimeError: no memory left" in errors[0]
    assert "second line" not in errors[0]
    assert "seconds=" in errors[0]


def test_missing_text_indexes_are_built(tmp_path, monkeypatch, db_url, caplog):
    store = _bulk_table(tmp_path, 8)
    assert store.missing_indexes(lance.dataset(store.uri))
    with caplog.at_level("INFO"):
        result = _invoke(monkeypatch, _settings(tmp_path), db_url)
    assert result.exit_code == 0, result.output
    assert store.missing_indexes(lance.dataset(store.uri)) == []
    assert any(
        "Lance index build done: kind=text reason=missing" in r.getMessage()
        for r in caplog.records
    )


def test_nothing_to_build_logs_nothing_above_debug(tmp_path, monkeypatch, db, caplog):
    store = _bulk_table(tmp_path, 8)
    store._ensure_indexes(lance.dataset(store.uri))
    with caplog.at_level("DEBUG", logger=m.logger.name):
        m.build_phase(m.open_table(_settings(tmp_path)), 1_000_000)
    assert [r for r in caplog.records if r.levelno > 10] == []


@pytest.mark.parametrize("value", [-1, "-1", "abc"])
def test_command_exit_2_on_invalid_build_limit(tmp_path, monkeypatch, db_url, value):
    def settings():
        return _settings(tmp_path, lance_index_build_max_rows=value)

    result = _invoke(monkeypatch, settings, db_url)
    assert result.exit_code == 2
    assert "LANCE_INDEX_BUILD_MAX_ROWS" in result.output


def test_build_limit_zero_turns_the_build_off(tmp_path, monkeypatch, db_url, caplog):
    _bulk_table(tmp_path)
    settings = _build_settings(
        tmp_path, lance_vector_index_partitions=16, lance_index_build_max_rows=0
    )
    result = _invoke(monkeypatch, settings, db_url)
    assert result.exit_code == 0, result.output
    assert _vector_partitions(tmp_path) is None
    assert _warnings(caplog, "build-index") == []


# --- the commands' Lance I/O buffer ------------------------------------------


def _record_open(monkeypatch) -> list[str | None]:
    from nextcloud_mcp_server.vector.store.lance import build

    seen: list[str | None] = []

    def recording_open(settings):
        seen.append(os.environ.get("LANCE_DEFAULT_IO_BUFFER_SIZE"))
        raise RuntimeError("stop here")

    monkeypatch.setattr(build, "open_table", recording_open)
    return seen


@pytest.mark.parametrize("command", ["maintain", "build-index"])
@pytest.mark.parametrize(
    ("operator", "expected"), [(None, "268435456"), ("536870912", "536870912")]
)
def test_commands_set_the_io_buffer_before_opening(
    tmp_path, monkeypatch, db_url, command, operator, expected
):
    monkeypatch.delenv("LANCE_DEFAULT_IO_BUFFER_SIZE", raising=False)
    if operator is not None:
        monkeypatch.setenv("LANCE_DEFAULT_IO_BUFFER_SIZE", operator)
    seen = _record_open(monkeypatch)
    settings = _settings(tmp_path)
    monkeypatch.setattr(cli_mod, "get_settings", lambda: settings)
    monkeypatch.setattr(cli_mod, "get_database_url", lambda: db_url)
    result = CliRunner().invoke(cli_mod.cli, ["vector-store", command])
    assert result.exit_code == 1  # the recording open stops the command
    assert seen == [expected]


def test_schedule_leaves_the_io_buffer_alone(tmp_path, monkeypatch, db, clock):
    monkeypatch.delenv("LANCE_DEFAULT_IO_BUFFER_SIZE", raising=False)
    seen = _record_open(monkeypatch)
    sleeper = Sleeper(clock, 1)
    with pytest.raises(Stop):
        anyio.run(lambda: m.run_schedule(_settings(tmp_path), db, sleep=sleeper))
    assert seen == [None]


def test_failed_build_check_keeps_the_recorded_success(tmp_path, monkeypatch, db):
    _bulk_table(tmp_path)
    settings = _build_settings(tmp_path, lance_vector_index_partitions=16)

    def broken(*args):
        raise OSError("stats unreadable")

    monkeypatch.setattr(m, "vector_build_reason", broken)
    with pytest.raises(m.BuildPhaseError, match="maintenance succeeded") as raised:
        m.maintain(settings, db, build_indexes=True)
    assert "the check before the index build failed" in str(raised.value)
    key = m.table_key(m.location_of(settings))
    assert db.last_success(key) is not None
    assert db.take_claim(key, "next")


# --- the commands' Lance read threads ------------------------------------------


def _record_threads(monkeypatch) -> list[str | None]:
    from nextcloud_mcp_server.vector.store.lance import build

    seen: list[str | None] = []

    def recording_open(settings):
        seen.append(os.environ.get("LANCE_IO_THREADS"))
        raise RuntimeError("stop here")

    monkeypatch.setattr(build, "open_table", recording_open)
    return seen


def _run_command(monkeypatch, tmp_path, db_url, command):
    settings = _settings(tmp_path)
    monkeypatch.setattr(cli_mod, "get_settings", lambda: settings)
    monkeypatch.setattr(cli_mod, "get_database_url", lambda: db_url)
    return CliRunner().invoke(cli_mod.cli, ["vector-store", command])


@pytest.mark.parametrize("command", ["maintain", "build-index"])
@pytest.mark.parametrize(("operator", "expected"), [(None, "8"), ("16", "16")])
def test_commands_set_the_read_threads_before_opening(
    tmp_path, monkeypatch, db_url, command, operator, expected
):
    monkeypatch.delenv("LANCE_IO_THREADS", raising=False)
    if operator is not None:
        monkeypatch.setenv("LANCE_IO_THREADS", operator)
    seen = _record_threads(monkeypatch)
    result = _run_command(monkeypatch, tmp_path, db_url, command)
    assert result.exit_code == 1  # the recording open stops the command
    assert seen == [expected]


@pytest.mark.parametrize("command", ["maintain", "build-index"])
@pytest.mark.parametrize("operator", ["abc", "0", "-1"])
def test_invalid_read_threads_stop_the_command(
    tmp_path, monkeypatch, db_url, command, operator
):
    monkeypatch.setenv("LANCE_IO_THREADS", operator)
    seen = _record_threads(monkeypatch)
    result = _run_command(monkeypatch, tmp_path, db_url, command)
    assert result.exit_code == 2
    assert "LANCE_IO_THREADS" in result.output
    assert seen == []  # stopped before the table is opened


@pytest.mark.parametrize("command", ["maintain", "build-index"])
def test_invalid_stall_timeout_stops_the_command(
    tmp_path, monkeypatch, db_url, command
):
    seen = _record_threads(monkeypatch)
    settings = _settings(tmp_path)
    # Set after construction: the settings check would reject it earlier.
    settings.lance_index_build_stall_timeout = "soon"
    monkeypatch.setattr(cli_mod, "get_settings", lambda: settings)
    monkeypatch.setattr(cli_mod, "get_database_url", lambda: db_url)
    result = CliRunner().invoke(cli_mod.cli, ["vector-store", command])
    assert result.exit_code == 2
    assert "LANCE_INDEX_BUILD_STALL_TIMEOUT" in result.output
    assert seen == []


def test_upkeep_process_leaves_the_read_threads_alone(tmp_path, monkeypatch, db, clock):
    monkeypatch.delenv("LANCE_IO_THREADS", raising=False)
    m.default_io_buffer_here(_settings(tmp_path), worker=False)
    assert "LANCE_IO_THREADS" not in os.environ
    seen = _record_threads(monkeypatch)
    sleeper = Sleeper(clock, 1)
    with pytest.raises(Stop):
        anyio.run(lambda: m.run_schedule(_settings(tmp_path), db, sleep=sleeper))
    assert seen == [None]
    assert "LANCE_IO_THREADS" not in os.environ


@pytest.mark.parametrize("rows", [10_000_000, 100_000_000])
def test_growth_never_rebuilds_an_index_above_the_auto_cap(rows):
    store = SimpleNamespace(
        vector_index_partitions="auto",
        _vector_index=lambda ds, column: object(),
        _index_partitions=lambda ds, index: 4096,
    )
    assert m.vector_build_reason(store, None, rows) is None
