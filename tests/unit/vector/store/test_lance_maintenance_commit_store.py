"""Lance maintenance on a commit-store (``LANCE_COMMIT=postgres``) table.

Each test runs against the commit store's tables in SQLite (unit) and, with
the ``postgres-test`` service, in Postgres (marked ``postgres``).
"""

from __future__ import annotations

import asyncio
import os
import uuid
from datetime import timedelta

import pytest

from nextcloud_mcp_server.vector.store.lance import maintenance as m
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
    removed = m.remove_version_rows(store, timedelta(0))
    rows = _versions(vdb, store.table_id)
    assert removed > 0
    assert [v for v, _p in rows] == [store._ds().latest_version]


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
