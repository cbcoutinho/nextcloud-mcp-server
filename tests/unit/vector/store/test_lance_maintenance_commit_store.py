"""Lance maintenance on a commit-store (``LANCE_COMMIT=postgres``) table.

Each test runs against the commit store's tables in SQLite (unit) and, with
the ``postgres-test`` service, in Postgres (marked ``postgres``).
"""

from __future__ import annotations

import asyncio
import os
import time
import uuid
from datetime import timedelta

import pytest

from nextcloud_mcp_server.vector.store.lance import maintenance as m
from nextcloud_mcp_server.vector.store.lance.commit_store import _local
from tests.unit.vector.store.test_lance_commit_store import (
    CrashBeforeCopy,
    Db,
    _chunk,
    _ns,
    _postgres_db,
    _ready,
    _sqlite_db,
    _store,
    _versions,
)
from tests.unit.vector.store.test_lance_maintenance import (
    _files_containing,
    _settings,
)

SECRET = "quokkamarmalade"


@pytest.fixture(
    params=[
        pytest.param("sqlite", marks=pytest.mark.unit),
        pytest.param("postgres", marks=pytest.mark.postgres),
    ]
)
def vdb(request, tmp_path) -> Db:
    return _sqlite_db(tmp_path) if request.param == "sqlite" else _postgres_db()


@pytest.fixture
def folder(tmp_path):
    path = tmp_path / uuid.uuid4().hex
    path.mkdir()
    return path


@pytest.fixture
def mdb(tmp_path):
    from nextcloud_mcp_server.migrations import upgrade_database

    url = f"sqlite+aiosqlite:///{tmp_path / 'maint.db'}"
    upgrade_database(url, "head")
    return m.MaintenanceDB(url)


def _opener(store):
    def open_store(_settings):
        # Step 0 as the command runs it: open through the commit store,
        # which completes a claimed version whose manifest was not copied.
        assert store._resolve_existing(retire=False) is not None
        return store

    return open_store


def _every_listed_version_opens(store, vdb) -> None:
    """Every version the commit store lists (its rows) opens."""
    ds = store._ds()
    for version, _path in _versions(vdb, store.table_id):
        ds.checkout_version(version).count_rows()


def _written(folder, vdb, ns_cls=None):
    ns = _ns(vdb, folder) if ns_cls is None else _ns(vdb, folder, ns_cls)
    store = _ready(_store(folder, ns))
    for i in range(6):
        chunk = _chunk(i)
        if i == 0:
            chunk.payload["excerpt"] = SECRET
        asyncio.run(store.upsert_chunks([chunk]))
    return store


def test_deleted_text_leaves_a_commit_store_table(vdb, folder, mdb):
    store = _written(folder, vdb)
    data = [p for p in _files_containing(folder, SECRET.encode()) if "/data/" in p]
    assert data
    orphan = os.path.join(os.path.dirname(data[0]), "never-committed.lance")
    with open(data[0], "rb") as src, open(orphan, "wb") as dst:
        dst.write(src.read())
    asyncio.run(store.delete_documents(["0"]))
    # Only the leftover is aged past Lance's 7-day limit.
    old = os.path.getmtime(orphan) - 8 * 86400
    os.utime(orphan, (old, old))
    settings = _settings(folder, lance_version_retention="0")
    assert m.maintain(settings, mdb, open_store=_opener(store)) is m.Outcome.DONE
    assert _files_containing(folder, SECRET.encode()) == []
    assert asyncio.run(store.count()) == 5
    _every_listed_version_opens(store, vdb)


def test_rows_go_before_files_and_a_crash_between_recovers(
    vdb, folder, mdb, monkeypatch
):
    store = _written(folder, vdb)
    asyncio.run(store.delete_documents(["0"]))
    before = len(_versions(vdb, store.table_id))
    settings = _settings(folder, lance_version_retention="0")
    real_cleanup = m.cleanup

    def crash(*_a, **_k):
        raise RuntimeError("process killed")

    monkeypatch.setattr(m, "cleanup", crash)
    with pytest.raises(RuntimeError):
        m.maintain(settings, mdb, open_store=_opener(store))
    # The version rows went first; every version still listed opens.
    assert len(_versions(vdb, store.table_id)) < before
    _every_listed_version_opens(store, vdb)
    monkeypatch.setattr(m, "cleanup", real_cleanup)
    assert m.maintain(settings, mdb, open_store=_opener(store)) is m.Outcome.DONE
    _every_listed_version_opens(store, vdb)
    assert _files_containing(folder, SECRET.encode()) == []
    assert asyncio.run(store.count()) == 5


def test_a_writer_crash_between_claim_and_copy_is_completed(vdb, folder, mdb):
    store = _written(folder, vdb, CrashBeforeCopy)
    store.commit_store.crash = True
    try:
        asyncio.run(store.upsert_chunks([_chunk(10), _chunk(11)]))
    except Exception:  # noqa: BLE001 -- the writer may report an error
        pass
    other = _store(folder, _ns(vdb, folder))
    settings = _settings(folder, lance_version_retention="0")
    assert m.maintain(settings, mdb, open_store=_opener(other)) is m.Outcome.DONE
    _every_listed_version_opens(other, vdb)
    assert asyncio.run(other.count()) == 8


def test_version_rows_keep_the_latest(vdb, folder):
    store = _written(folder, vdb)
    removed = m.remove_version_rows(store, time.time() + 1)
    rows = _versions(vdb, store.table_id)
    assert removed > 0
    assert [v for v, _p in rows] == [store._ds().latest_version]


def test_a_version_passing_the_retention_between_steps_keeps_row_and_files(vdb, folder):
    """Step 3 runs an hour (on the clock) before step 4: a version that passes
    the retention in between keeps both its row and its files."""
    store = _written(folder, vdb)
    before = {v for v, _p in _versions(vdb, store.table_id)}
    reads = iter([time.time() - 3600])

    def clock() -> float:
        # The cut-off is read an hour ago; every later read is now.
        return next(reads, time.time())

    m.run_steps(store, timedelta(0), sleep=lambda _s: None, clock=clock)
    rows = {v for v, _p in _versions(vdb, store.table_id)}
    assert before <= rows
    _every_listed_version_opens(store, vdb)
    listed = {int(v["version"]) for v in store._ds().versions()}
    assert rows <= listed
    assert asyncio.run(store.count()) == 6


def test_a_leftover_row_without_a_manifest_is_removed(vdb, folder):
    """A row whose manifest an earlier run's cleanup removed goes on the next
    run, even though nothing is older than the retention."""
    store = _written(folder, vdb)
    rows = _versions(vdb, store.table_id)
    oldest, path = rows[0]
    assert oldest < store._ds().latest_version
    os.remove(_local(path))
    assert oldest not in {int(v["version"]) for v in store._ds().versions()}
    m.run_steps(store, timedelta(days=1), sleep=lambda _s: None)
    remaining = {v for v, _p in _versions(vdb, store.table_id)}
    assert oldest not in remaining
    assert store._ds().latest_version in remaining
    _every_listed_version_opens(store, vdb)
    assert asyncio.run(store.count()) == 6


@pytest.mark.postgres
def test_migration_upgrades_and_downgrades_on_postgres():
    import sqlalchemy as sa

    from nextcloud_mcp_server.migrations import downgrade_database, upgrade_database
    from tests.fixtures.storage_backend import _postgres_reachable, _postgres_url

    url = _postgres_url()
    if url is None or not _postgres_reachable(url):
        pytest.skip("postgres-test service not reachable (TEST_DATABASE_URL)")
    upgrade_database(url, "head")
    engine = sa.create_engine(m.sync_url(url), poolclass=sa.pool.NullPool)
    try:
        assert {m.CLAIMS, m.RUNS} <= set(sa.inspect(engine).get_table_names())
        downgrade_database(url, "017")
        assert not {m.CLAIMS, m.RUNS} & set(sa.inspect(engine).get_table_names())
    finally:
        upgrade_database(url, "head")
        engine.dispose()
