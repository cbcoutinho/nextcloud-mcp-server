"""The Postgres commit store of the Lance store (``LANCE_COMMIT=postgres``).

Every store case runs on a local folder against the commit store's tables in
SQLite (marked ``unit``) and, when ``TEST_DATABASE_URL`` reaches the
``postgres-test`` service, in Postgres (marked ``postgres``).
"""

from __future__ import annotations

import asyncio
import logging
import shutil
import sqlite3
import sys
import threading
import uuid
from pathlib import Path
from typing import Any

import pytest

from nextcloud_mcp_server import config as config_mod
from nextcloud_mcp_server import lance_settings as lance_options
from nextcloud_mcp_server.config import Settings
from nextcloud_mcp_server.migrations import downgrade_database, upgrade_database
from nextcloud_mcp_server.vector.store import (
    ChunkRecord,
    Eq,
    Range,
    SearchRequest,
    SparseVector,
    all_of,
)
from nextcloud_mcp_server.vector.store.lance import commit_store as cs
from nextcloud_mcp_server.vector.store.lance import probe as probe_mod
from nextcloud_mcp_server.vector.store.lance.keyword import Bm25Params
from nextcloud_mcp_server.vector.store.lance.store import (
    COMMIT_METHOD_KEY,
    TABLE_ID_KEY,
    CommitMethodMismatch,
    LanceVectorStore,
    table_location,
)
from tests.fixtures.storage_backend import _postgres_reachable, _postgres_url

DIM = 4
PARAMS = Bm25Params(k=1.2, b=0.75, avg_len=256.0)


def _chunk(i: int) -> ChunkRecord:
    return ChunkRecord(
        id=i,
        payload={"doc_id": str(i), "excerpt": f"text {i}", "file_path": f"/n{i}.md"},
        dense=(1.0, float(i), 0.0, 0.0),
        sparse=SparseVector((i,), (1.0,)),
    )


# --- the database behind the commit store ------------------------------------


class Db:
    """Connections to the commit store's tables, migrated to head."""

    def __init__(self, url: str, connect, paramstyle: str) -> None:
        self.url = url
        self.connect = connect
        self.paramstyle = paramstyle

    def execute(self, sql: str, params: tuple = ()) -> None:
        conn = self.connect()
        try:
            conn.cursor().execute(sql.replace("%s", self.paramstyle), params)
            conn.commit()
        finally:
            conn.close()

    def rows(self, sql: str, params: tuple = ()) -> list[tuple]:
        conn = self.connect()
        try:
            cur = conn.cursor()
            cur.execute(sql.replace("%s", self.paramstyle), params)
            out = [tuple(r) for r in cur.fetchall()]
            conn.commit()
            return out
        finally:
            conn.close()


def _sqlite_db(tmp_path: Path) -> Db:
    path = tmp_path / "versions.db"
    upgrade_database(f"sqlite+aiosqlite:///{path}", "head")

    def connect():
        return sqlite3.connect(path, check_same_thread=False, timeout=30)

    return Db(str(path), connect, "?")


def _postgres_db() -> Db:
    url = _postgres_url()
    if url is None or not _postgres_reachable(url):
        pytest.skip("postgres-test service not reachable (TEST_DATABASE_URL)")
    upgrade_database(url, "head")
    dsn = lance_options.version_store_dsn(None, url)
    assert dsn is not None
    return Db(url, cs.psycopg_connect(dsn), "%s")


@pytest.fixture(
    params=[
        pytest.param("sqlite", marks=pytest.mark.unit),
        pytest.param("postgres", marks=pytest.mark.postgres),
    ]
)
def db(request, tmp_path) -> Db:
    return _sqlite_db(tmp_path) if request.param == "sqlite" else _postgres_db()


def _ns(db: Db, folder: Path, cls=cs.PostgresNamespace) -> cs.PostgresNamespace:
    return cls(
        db.connect, table_location(str(folder), "chunks"), paramstyle=db.paramstyle
    )


def _store(folder: Path, ns, **kwargs) -> LanceVectorStore:
    kwargs.setdefault("bm25_params", PARAMS)
    kwargs.setdefault("dense_dimension", DIM)
    kwargs.setdefault("commit_mode", "postgres")
    return LanceVectorStore(str(folder), "chunks", commit_store=ns, **kwargs)


@pytest.fixture
def folder(tmp_path) -> Path:
    # A unique folder per test: Postgres rows outlive tmp_path.
    path = tmp_path / uuid.uuid4().hex
    path.mkdir()
    return path


def _ready(store: LanceVectorStore) -> LanceVectorStore:
    asyncio.run(store.ensure_ready())
    return store


def _versions(db: Db, table_id: str) -> list[tuple[int, str]]:
    return db.rows(
        f"SELECT version, manifest_path FROM {cs.VERSIONS} WHERE table_id = %s "
        "ORDER BY version",
        (table_id,),
    )


# --- settings (requirement 1.7) -----------------------------------------------


@pytest.mark.unit
def test_dsn_defaults_to_a_postgres_database_url_without_driver_tag():
    url = "postgresql+psycopg://u:p@db:5432/mcp?sslmode=require"
    assert (
        lance_options.version_store_dsn(None, url)
        == "postgresql://u:p@db:5432/mcp?sslmode=require"
    )
    assert lance_options.version_store_dsn(None, "sqlite+aiosqlite:///x.db") is None
    assert (
        lance_options.version_store_dsn("postgresql://other/db", url)
        == "postgresql://other/db"
    )


@pytest.mark.unit
def test_a_sqlite_database_url_alone_fails_a_postgres_start(monkeypatch, tmp_path):
    monkeypatch.setattr(
        config_mod, "get_database_url", lambda: "sqlite+aiosqlite:///t.db"
    )
    with pytest.raises(ValueError) as exc:
        Settings(
            vector_backend="lance",
            lance_table_uri=str(tmp_path),
            lance_commit="postgres",
        )
    assert "LANCE_VERSION_STORE_DSN" in str(exc.value)
    assert "DATABASE_URL" in str(exc.value).replace("LANCE_VERSION_STORE_DSN", "")


@pytest.mark.unit
def test_lance_commit_postgres_is_accepted_with_a_version_store(monkeypatch, tmp_path):
    monkeypatch.setattr(
        config_mod, "get_database_url", lambda: "postgresql+psycopg://u@db/mcp"
    )
    s = Settings(
        vector_backend="lance", lance_table_uri=str(tmp_path), lance_commit="postgres"
    )
    assert s.lance_version_store_url() == "postgresql://u@db/mcp"


@pytest.mark.unit
def test_a_missing_psycopg_names_the_postgres_extra(monkeypatch):
    monkeypatch.setitem(sys.modules, "psycopg", None)
    with pytest.raises(cs.VersionStoreError, match="'postgres' extra"):
        cs.psycopg_connect("postgresql://u@db/mcp")


@pytest.mark.unit
def test_missing_tables_name_db_upgrade(tmp_path):
    path = tmp_path / "empty.db"
    ns = cs.PostgresNamespace(
        lambda: sqlite3.connect(path, check_same_thread=False),
        str(tmp_path / "chunks.lance"),
        paramstyle="?",
    )
    with pytest.raises(cs.VersionStoreError, match="db upgrade --database-url"):
        ns.check_tables()


# --- PgBouncer in transaction mode (AC-11) -------------------------------------


class _RecordingConn:
    def __init__(self, sink: list[str], inner) -> None:
        self.sink, self.inner = sink, inner

    def cursor(self):
        cur = self.inner.cursor()
        sink = self.sink

        class C:
            def execute(self, sql, params=()):
                sink.append(sql)
                cur.execute(sql, params)
                return self

            def fetchone(self):
                return cur.fetchone()

            def fetchall(self):
                return cur.fetchall()

            @property
            def rowcount(self):
                return cur.rowcount

        return C()

    def commit(self):
        self.sink.append("COMMIT")
        self.inner.commit()

    def rollback(self):
        self.sink.append("ROLLBACK")
        self.inner.rollback()

    def close(self):
        self.inner.close()


@pytest.mark.unit
def test_connections_use_no_prepared_statements_or_session_state(
    monkeypatch, tmp_path, folder
):
    seen: dict[str, Any] = {}

    class FakePsycopg:
        @staticmethod
        def connect(dsn, **kwargs):
            seen.update(kwargs)
            return object()

    monkeypatch.setitem(sys.modules, "psycopg", FakePsycopg)
    cs.psycopg_connect("postgresql://u@db/mcp")()
    assert seen["prepare_threshold"] is None
    assert seen["autocommit"] is True

    db = _sqlite_db(tmp_path)
    sql: list[str] = []
    ns = cs.PostgresNamespace(
        lambda: _RecordingConn(sql, db.connect()),
        table_location(str(folder), "chunks"),
        paramstyle="?",
    )
    store = _ready(_store(folder, ns))
    asyncio.run(store.upsert_chunks([_chunk(1), _chunk(2)]))
    asyncio.run(store.delete_chunks([1]))
    assert asyncio.run(store.count()) == 1
    statements = [s.strip().upper() for s in sql if s != "COMMIT"]
    assert statements
    for text in statements:
        assert text.split()[0] in ("BEGIN", "SELECT", "INSERT", "UPDATE", "DELETE"), (
            text
        )
        for banned in ("LISTEN", "PG_ADVISORY", "PREPARE", "SET SESSION"):
            assert banned not in text


# --- method and identity (AC-12, AC-26, AC-1) -----------------------------------


def test_a_new_table_records_postgres_and_its_table_id(db, folder):
    store = _ready(_store(folder, _ns(db, folder)))
    meta = store._ds().schema.metadata
    assert meta[COMMIT_METHOD_KEY.encode()] == b"postgres"
    assert meta[TABLE_ID_KEY.encode()].decode() == store.table_id
    asyncio.run(store.upsert_chunks([_chunk(1)]))
    assert asyncio.run(store.count()) == 1
    assert all(p.endswith(".manifest") for _v, p in _versions(db, store.table_id))


def test_conditional_server_refuses_to_write_a_postgres_table(db, folder):
    _ready(_store(folder, _ns(db, folder)))
    other = _ready(_store(folder, _ns(db, folder), commit_mode="conditional"))
    with pytest.raises(CommitMethodMismatch) as exc:
        asyncio.run(other.upsert_chunks([_chunk(1)]))
    assert "'postgres'" in str(exc.value) and "'conditional'" in str(exc.value)


def test_auto_follows_the_recorded_method(db, folder):
    first = _ready(_store(folder, _ns(db, folder)))
    asyncio.run(first.upsert_chunks([_chunk(1)]))
    auto = _ready(_store(folder, _ns(db, folder), commit_mode="auto"))
    assert auto.method == "postgres"
    asyncio.run(auto.upsert_chunks([_chunk(2)]))
    assert asyncio.run(auto.count()) == 2


@pytest.mark.unit
def test_a_postgres_table_without_a_version_store_fails_startup(tmp_path, folder):
    db = _sqlite_db(tmp_path)
    _ready(_store(folder, _ns(db, folder)))
    store = _store(folder, None, commit_mode="auto")
    with pytest.raises(ValueError, match="LANCE_VERSION_STORE_DSN"):
        _ready(store)
    with pytest.raises(ValueError, match="LANCE_VERSION_STORE_DSN"):
        _ready(_store(folder, None, commit_mode="postgres"))


def _failing_probe(outcome):
    def run():
        raise probe_mod.ProbeFailed(outcome, "fake")

    return run


@pytest.mark.unit
@pytest.mark.parametrize(
    "outcome", [probe_mod.ProbeOutcome.IGNORES, probe_mod.ProbeOutcome.NOT_SUPPORTED]
)
def test_auto_picks_postgres_when_the_probe_finds_no_conditional_writes(
    tmp_path, folder, outcome
):
    db = _sqlite_db(tmp_path)
    store = _ready(
        _store(
            folder,
            _ns(db, folder),
            commit_mode="auto",
            probe=_failing_probe(outcome),
        )
    )
    assert store.method == "postgres"
    assert store._ds().schema.metadata[COMMIT_METHOD_KEY.encode()] == b"postgres"


@pytest.mark.unit
def test_auto_without_a_version_store_names_the_setting(folder):
    store = _store(
        folder,
        None,
        commit_mode="auto",
        probe=_failing_probe(probe_mod.ProbeOutcome.NOT_SUPPORTED),
    )
    with pytest.raises(ValueError, match="LANCE_VERSION_STORE_DSN"):
        _ready(store)
    assert not (folder / "chunks.lance").exists()


@pytest.mark.unit
def test_an_unclear_probe_chooses_nothing_and_creates_nothing(tmp_path, folder):
    db = _sqlite_db(tmp_path)
    store = _store(
        folder,
        _ns(db, folder),
        commit_mode="auto",
        probe=_failing_probe(probe_mod.ProbeOutcome.UNCLEAR),
    )
    with pytest.raises(probe_mod.ProbeFailed):
        _ready(store)
    assert not (folder / "chunks.lance").exists()
    assert db.rows(f"SELECT * FROM {cs.TABLES}") == []


# --- fault cases (AC-2, AC-21, AC-22, AC-24) -----------------------------------


def test_two_writers_committing_at_once_lose_nothing(db, folder):
    a = _ready(_store(folder, _ns(db, folder)))
    b = _ready(_store(folder, _ns(db, folder)))
    errors: list[BaseException] = []

    def write(store, start):
        try:
            for i in range(start, start + 5):
                asyncio.run(store.upsert_chunks([_chunk(i)]))
        except BaseException as exc:  # noqa: BLE001 -- an error is allowed
            errors.append(exc)

    threads = [
        threading.Thread(target=write, args=(a, 0)),
        threading.Thread(target=write, args=(b, 100)),
    ]
    for t in threads:
        t.start()
    for t in threads:
        t.join(timeout=120)
    reader = _ready(_store(folder, _ns(db, folder)))
    count = asyncio.run(reader.count())
    # Every committed row present, or an error raised: never a silent loss.
    assert count == 10 or errors


class DropAfterClaim(cs.PostgresNamespace):
    """The claim's INSERT commits, then the call reports a dropped connection."""

    drops = 1

    def _insert(self, table_id, request):
        super()._insert(table_id, request)
        if self.drops:
            self.drops -= 1
            raise ConnectionError("connection dropped after commit")


def test_a_dropped_connection_after_the_claim_is_a_success(db, folder):
    ns = _ns(db, folder, DropAfterClaim)
    store = _ready(_store(folder, ns))
    before = len(_versions(db, store.table_id))
    ns.drops = 1
    asyncio.run(store.upsert_chunks([_chunk(1), _chunk(2)]))
    assert asyncio.run(store.count()) == 2
    # One new version for the write: Lance did not commit it a second time.
    assert len(_versions(db, store.table_id)) == before + 1


class LookupFails(DropAfterClaim):
    failing = True

    def _row(self, table_id, version):
        if self.failing:
            raise ConnectionError("lookup failed")
        return super()._row(table_id, version)


def test_a_failing_lookup_raises_and_a_repeat_adds_no_duplicates(db, folder):
    ns = _ns(db, folder, LookupFails)
    ns.failing, ns.drops = False, 0
    store = _ready(_store(folder, ns))
    ns.failing, ns.drops = True, 1000
    # Lance takes each failed lookup for a conflict and retries at a later
    # version; its reader may then open a version this writer claimed. The
    # call either raises or returns: both are allowed, a loss is not.
    try:
        asyncio.run(store.upsert_chunks([_chunk(1), _chunk(2)]))
    except Exception:  # noqa: BLE001
        pass
    ns.failing, ns.drops = False, 0
    asyncio.run(store.upsert_chunks([_chunk(1), _chunk(2)]))
    assert asyncio.run(store.count()) == 2


def test_a_stalled_writer_resumes_after_another_committed(db, folder):
    a = _ready(_store(folder, _ns(db, folder)))
    ds = a._ds()  # the stalled writer's view of the table
    b = _ready(_store(folder, _ns(db, folder)))
    asyncio.run(b.upsert_chunks([_chunk(1)]))
    import pyarrow as pa  # noqa: PLC0415

    row = b._ds().to_table(filter="id = 'i:00000000000000000001'").to_pylist()[0]
    row["id"] = "i:00000000000000000002"
    ds.merge_insert(
        "id"
    ).when_matched_update_all().when_not_matched_insert_all().execute(
        pa.Table.from_pylist([row], schema=ds.schema)
    )
    assert asyncio.run(b.count()) == 2


class CrashBeforeCopy(cs.PostgresNamespace):
    """A writer that dies between claim and copy: after the failed copy it
    answers nothing more, as a dead process would not."""

    crash = False
    dead = False

    def copy_manifest(self, staging, final):
        if self.crash:
            self.crash, self.dead = False, True
            raise OSError("writer crashed between claim and copy")
        super().copy_manifest(staging, final)

    def describe_table_version(self, request):
        if self.dead:
            raise OSError("writer is gone")
        return super().describe_table_version(request)

    def list_table_versions(self, request):
        if self.dead:
            raise OSError("writer is gone")
        return super().list_table_versions(request)


class Recording(cs.PostgresNamespace):
    """Records every path the read path answered, and its own copies."""

    def __init__(self, *args, **kwargs) -> None:
        super().__init__(*args, **kwargs)
        self.answers: list[str] = []
        self.copies = 0

    def copy_manifest(self, staging, final):
        self.copies += 1
        super().copy_manifest(staging, final)

    def describe_table_version(self, request):
        out = super().describe_table_version(request)
        self.answers.append(out.version.manifest_path)
        return out

    def list_table_versions(self, request):
        out = super().list_table_versions(request)
        self.answers.extend(v.manifest_path for v in out.versions)
        return out


def test_a_crash_between_claim_and_copy_is_read_by_another_server(db, folder):
    ns = _ns(db, folder, CrashBeforeCopy)
    store = _ready(_store(folder, ns))
    ns.crash = True
    try:
        asyncio.run(store.upsert_chunks([_chunk(1), _chunk(2)]))
    except Exception:  # noqa: BLE001 -- the writer may report an error
        pass
    latest = _versions(db, store.table_id)[-1]
    assert not latest[1].endswith(".manifest")  # the writer never copied
    reader = _ns(db, folder, Recording)
    other = _ready(_store(folder, reader))
    assert asyncio.run(other.count()) == 2
    # The other server's read path made the final copy, not Lance.
    assert reader.copies >= 1
    assert reader.answers
    assert all(p.endswith(".manifest") for p in reader.answers)
    row = dict(_versions(db, store.table_id))[latest[0]]
    assert row.endswith(".manifest")


class HeldWriter(Recording):
    """Holds the writer once, before its copy or after it (in repoint)."""

    hold_at: str | None = None

    def _hold(self, where: str) -> None:
        if self.hold_at == where:
            self.hold_at = None
            self.held.set()
            assert self.release.wait(60)

    def copy_manifest(self, staging, final):
        self._hold("copy")
        super().copy_manifest(staging, final)

    def _point(self, table_id, version, staging, final):
        self._hold("repoint")
        return super()._point(table_id, version, staging, final)


@pytest.mark.parametrize("hold_at", ["copy", "repoint"])
def test_a_reader_between_claim_and_repoint_gets_the_new_version(db, folder, hold_at):
    ns = _ns(db, folder, HeldWriter)
    store = _ready(_store(folder, ns))
    asyncio.run(store.upsert_chunks([_chunk(1)]))
    ns.held, ns.release = threading.Event(), threading.Event()
    ns.hold_at = hold_at
    errors: list[BaseException] = []

    def write():
        try:
            asyncio.run(store.upsert_chunks([_chunk(2)]))
        except BaseException as exc:  # noqa: BLE001
            errors.append(exc)

    writer = threading.Thread(target=write)
    writer.start()
    try:
        assert ns.held.wait(60)
        reader = _ns(db, folder, Recording)
        other = _ready(_store(folder, reader))
        assert asyncio.run(other.count()) == 2
        assert reader.answers
        assert all(p.endswith(".manifest") for p in reader.answers)
    finally:
        ns.release.set()
        writer.join(timeout=120)
    assert errors == []
    assert asyncio.run(store.count()) == 2
    assert all(p.endswith(".manifest") for _v, p in _versions(db, store.table_id))


class CountingStorage(cs.LocalStorage):
    def __init__(self) -> None:
        self.calls = 0

    def size(self, path):
        self.calls += 1
        return super().size(path)

    def copy(self, src, dst):
        self.calls += 1
        super().copy(src, dst)

    def any_under(self, prefix):
        self.calls += 1
        return super().any_under(prefix)


def test_the_read_path_makes_no_storage_request_for_final_rows(db, folder):
    storage = CountingStorage()
    ns = cs.PostgresNamespace(
        db.connect,
        table_location(str(folder), "chunks"),
        paramstyle=db.paramstyle,
        storage=storage,
    )
    store = _ready(_store(folder, ns))
    asyncio.run(store.upsert_chunks([_chunk(1)]))
    assert all(p.endswith(".manifest") for _v, p in _versions(db, store.table_id))
    storage.calls = 0
    ns.describe_table_version({"id": [store.table_id], "version": None})
    ns.describe_table_version({"id": [store.table_id], "version": 1})
    ns.list_table_versions({"id": [store.table_id], "descending": True})
    assert storage.calls == 0


class CopyFails(cs.PostgresNamespace):
    def copy_manifest(self, staging, final):
        raise OSError("storage unavailable")


def test_a_failing_copy_on_the_read_path_returns_the_staging_path(db, folder):
    ns = _ns(db, folder, CopyFails)
    table_id = ns.register()
    staging = f"{ns.location}/_versions/1.manifest-{uuid.uuid4()}"
    request = {
        "version": 1,
        "manifest_path": staging,
        "manifest_size": 10,
        "naming_scheme": "V2",
    }
    assert ns.claim(table_id, request)
    described = ns.describe_table_version({"id": [table_id], "version": 1})
    assert described.version.manifest_path == staging
    listed = ns.list_table_versions({"id": [table_id]})
    assert [v.manifest_path for v in listed.versions] == [staging]


def test_two_stores_creating_one_table_end_on_one_table(db, folder):
    stores = [_store(folder, _ns(db, folder)) for _ in range(2)]
    errors: list[BaseException] = []

    def ready(s):
        try:
            _ready(s)
        except BaseException as exc:  # noqa: BLE001
            errors.append(exc)

    threads = [threading.Thread(target=ready, args=(s,)) for s in stores]
    for t in threads:
        t.start()
    for t in threads:
        t.join(timeout=120)
    assert errors == []
    assert stores[0].table_id == stores[1].table_id
    asyncio.run(stores[0].upsert_chunks([_chunk(1)]))
    asyncio.run(stores[1].upsert_chunks([_chunk(2)]))
    assert asyncio.run(stores[0].count()) == 2


# --- table identity (AC-23) ---------------------------------------------------


def test_a_removed_folder_gets_a_new_table_id(db, folder):
    first = _ready(_store(folder, _ns(db, folder)))
    asyncio.run(first.upsert_chunks([_chunk(1)]))
    old_id = first.table_id
    old_rows = _versions(db, old_id)
    shutil.rmtree(folder / "chunks.lance")
    second = _ready(_store(folder, _ns(db, folder)))
    assert second.table_id != old_id
    assert asyncio.run(second.count()) == 0
    assert _versions(db, old_id) == old_rows
    retired = db.rows(
        f"SELECT retired_at FROM {cs.TABLES} WHERE table_id = %s", (old_id,)
    )
    assert retired[0][0] is not None


def test_a_folder_of_another_table_fails_startup(db, folder):
    first = _ready(_store(folder, _ns(db, folder)))
    # The registry now names another id than the folder's schema.
    for table in (cs.TABLES, cs.VERSIONS):
        db.execute(
            f"UPDATE {table} SET table_id = %s WHERE table_id = %s",
            ("f" * 32, first.table_id),
        )
    with pytest.raises(CommitMethodMismatch) as exc:
        _ready(_store(folder, _ns(db, folder)))
    assert first.table_id in str(exc.value) and "f" * 32 in str(exc.value)
    assert "belongs to another table" in str(exc.value)


def test_a_location_with_a_manifest_is_never_retired(db, folder):
    first = _ready(_store(folder, _ns(db, folder)))
    asyncio.run(first.upsert_chunks([_chunk(1)]))
    ns = _ns(db, folder)
    assert ns.manifests_exist(first.table_id)
    _ready(_store(folder, ns))
    rows = db.rows(
        f"SELECT retired_at FROM {cs.TABLES} WHERE table_id = %s", (first.table_id,)
    )
    assert rows[0][0] is None


# --- batch_delete_table_versions and the migration (AC-27) ----------------------


def test_batch_delete_removes_version_rows(db, folder):
    store = _ready(_store(folder, _ns(db, folder)))
    asyncio.run(store.upsert_chunks([_chunk(1)]))
    from lance_namespace_urllib3_client.models import (  # noqa: PLC0415
        BatchDeleteTableVersionsRequest,
        VersionRange,
    )

    out = store.commit_store.batch_delete_table_versions(
        BatchDeleteTableVersionsRequest(
            id=[store.table_id],
            ranges=[VersionRange(start_version=1, end_version=2)],
        )
    )
    assert out.deleted_count == 1
    assert [v for v, _p in _versions(db, store.table_id)][0] >= 2


@pytest.mark.unit
def test_migration_up_and_down_on_sqlite(tmp_path):
    url = f"sqlite+aiosqlite:///{tmp_path / 'm.db'}"
    upgrade_database(url, "head")
    _assert_tables(sqlite3.connect(tmp_path / "m.db"), present=True)
    downgrade_database(url, "016")
    _assert_tables(sqlite3.connect(tmp_path / "m.db"), present=False)


@pytest.mark.postgres
def test_migration_up_and_down_on_postgres():
    db = _postgres_db()
    db.rows(f"SELECT 1 FROM {cs.TABLES} WHERE 1 = 0")
    downgrade_database(db.url, "016")
    try:
        with pytest.raises(Exception):  # noqa: B017 -- the table is gone
            db.rows(f"SELECT 1 FROM {cs.TABLES} WHERE 1 = 0")
    finally:
        upgrade_database(db.url, "head")


def _assert_tables(conn: sqlite3.Connection, *, present: bool) -> None:
    names = {r[0] for r in conn.execute("SELECT name FROM sqlite_master")}
    conn.close()
    assert ({cs.TABLES, cs.VERSIONS} <= names) is present


# --- review round: idle connections, keys, repoint, startup checks --------------


def test_a_search_after_the_idle_connections_died_succeeds(db, folder):
    ns = _ns(db, folder)
    store = _ready(_store(folder, ns))
    asyncio.run(store.upsert_chunks([_chunk(1), _chunk(2)]))
    # A database or PgBouncer restart: every pooled connection is dead.
    idle = list(ns._pool._idle.queue)
    assert idle
    for conn in idle:
        conn.close()
    hits = asyncio.run(store.search_dense((1.0, 1.0, 0.0, 0.0), SearchRequest(limit=5)))
    assert {h.id for h in hits.hits} == {1, 2}


@pytest.mark.unit
def test_a_read_on_a_new_connection_is_not_repeated():
    calls = []

    def connect():
        calls.append(1)
        raise ConnectionError("unreachable")

    pool = cs._Pool(connect)
    with pytest.raises(ConnectionError):
        pool.read(lambda cur: cur.execute("SELECT 1").fetchone())
    assert len(calls) == 1


class _FakeS3:
    def __init__(self) -> None:
        self.keys: list[str] = []

    def head_object(self, Bucket, Key):
        self.keys.append(Key)
        return {"ContentLength": 1}


@pytest.mark.unit
def test_a_key_whose_first_folder_is_named_like_the_bucket_is_kept():
    client = _FakeS3()
    storage = cs.S3Storage(client, "index")
    storage.size("index/chunks.lance/_versions/1.manifest")
    storage.size("s3://index/index/chunks.lance/_versions/2.manifest")
    assert client.keys == [
        "index/chunks.lance/_versions/1.manifest",
        "index/chunks.lance/_versions/2.manifest",
    ]


class RepointFails(cs.PostgresNamespace):
    failing = False

    def _point(self, table_id, version, staging, final):
        if self.failing:
            raise ConnectionError("row update failed")
        return super()._point(table_id, version, staging, final)


def test_a_failed_row_update_after_the_copy_is_a_success(db, folder):
    ns = _ns(db, folder, RepointFails)
    store = _ready(_store(folder, ns))
    before = len(_versions(db, store.table_id))
    ns.failing = True
    asyncio.run(store.upsert_chunks([_chunk(1)]))
    ns.failing = False
    assert len(_versions(db, store.table_id)) == before + 1
    assert asyncio.run(store.count()) == 1


@pytest.mark.unit
def test_postgres_on_a_conditional_table_fails_startup(tmp_path, folder):
    db = _sqlite_db(tmp_path)
    conditional = _ready(_store(folder, None, commit_mode="conditional"))
    asyncio.run(conditional.upsert_chunks([_chunk(1)]))
    with pytest.raises(CommitMethodMismatch) as exc:
        _ready(_store(folder, _ns(db, folder)))
    assert "'conditional'" in str(exc.value) and "'postgres'" in str(exc.value)


@pytest.mark.unit
def test_an_unreachable_database_does_not_name_db_upgrade(tmp_path):
    def connect():
        raise ConnectionError("connection refused")

    ns = cs.PostgresNamespace(connect, str(tmp_path / "chunks.lance"))
    with pytest.raises(cs.VersionStoreError) as exc:
        ns.check_tables()
    assert "cannot be reached" in str(exc.value)
    assert "db upgrade" not in str(exc.value)


@pytest.mark.unit
def test_an_empty_versions_folder_reads_no_version_row(tmp_path, folder):
    db = _sqlite_db(tmp_path)
    ns = _ns(db, folder)
    store = _ready(_store(folder, ns))
    asyncio.run(store.upsert_chunks([_chunk(1)]))
    shutil.rmtree(folder / "chunks.lance")
    ns._pool.read = None  # type: ignore[method-assign]  # no query is made
    assert ns.manifests_exist(store.table_id) is False


# --- vector-store build-index on a ``postgres`` table ------------------------


def _build_settings(folder: Path, **kwargs) -> Settings:
    return Settings(
        vector_backend="lance",
        lance_table_uri=str(folder),
        qdrant_collection="chunks",
        lance_vector_index_type="IVF_FLAT",
        lance_vector_index_partitions=4,
        **kwargs,
    )


def _with_commit_store(monkeypatch, ns) -> None:
    from nextcloud_mcp_server.vector.store import lance as lance_pkg  # noqa: PLC0415

    monkeypatch.setattr(lance_pkg, "_commit_store", lambda *_args: ns)


def _registry(db: Db) -> list[tuple]:
    return db.rows(f"SELECT * FROM {cs.TABLES} ORDER BY table_id")


def test_build_index_on_a_postgres_table(db, folder, monkeypatch):
    from nextcloud_mcp_server.vector.store.lance import build as lance_build  # noqa: PLC0415

    writer = _ready(_store(folder, _ns(db, folder)))
    asyncio.run(writer.upsert_chunks([_chunk(i) for i in range(64)]))
    before = writer._ds().version
    registry = _registry(db)
    _with_commit_store(monkeypatch, _ns(db, folder))
    store = lance_build.open_table(_build_settings(folder, lance_commit="auto"))
    assert store.method == "postgres" and store.table_id == writer.table_id
    lance_build.run(store, None)
    assert _registry(db) == registry

    # A second store finds the new version through the commit store, and its
    # search uses the vector index.
    reader = _ready(_store(folder, _ns(db, folder), exact_scan_max_rows=0))
    ds = reader._ds()
    assert ds.version > before
    assert max(v for v, _ in _versions(db, reader.table_id)) == ds.version
    indexed = {i.field_names[0] for i in ds.describe_indices()}
    assert {"dense", "excerpt"} <= indexed
    used: list[bool] = []
    import lance  # noqa: PLC0415

    original = lance.LanceDataset.to_table

    def to_table(self, *args, **kwargs):
        nearest = kwargs.get("nearest")
        if nearest is not None and nearest.get("column") == "dense":
            used.append(bool(nearest.get("use_index")))
        return original(self, *args, **kwargs)

    monkeypatch.setattr(lance.LanceDataset, "to_table", to_table)
    result = asyncio.run(
        reader.search_dense((1.0, 3.0, 0.0, 0.0), SearchRequest(limit=3))
    )
    assert result.hits
    assert used and all(used)


def test_build_index_on_a_missing_table_creates_nothing(db, folder, monkeypatch):
    from nextcloud_mcp_server.vector.store.lance import build as lance_build  # noqa: PLC0415

    # The commit store is patched in; the DSN only passes the settings check.
    settings = _build_settings(
        folder, lance_commit="postgres", lance_version_store_dsn="postgresql://x/y"
    )
    _with_commit_store(monkeypatch, _ns(db, folder))
    registry = _registry(db)
    with pytest.raises(lance_build.BuildError):
        lance_build.open_table(settings)
    assert _registry(db) == registry
    assert list(folder.iterdir()) == []

    # A registered table whose folder was removed: its row is not retired.
    store = _ready(_store(folder, _ns(db, folder)))
    asyncio.run(store.upsert_chunks([_chunk(1)]))
    shutil.rmtree(folder / "chunks.lance")
    registry = _registry(db)
    with pytest.raises(lance_build.BuildError):
        lance_build.open_table(settings)
    assert _registry(db) == registry
    assert list(folder.iterdir()) == []


@pytest.mark.unit
def test_build_index_on_a_postgres_table_needs_a_version_store(
    tmp_path, folder, monkeypatch
):
    from nextcloud_mcp_server.vector.store.lance import build as lance_build  # noqa: PLC0415

    db = _sqlite_db(tmp_path)
    store = _ready(_store(folder, _ns(db, folder)))
    asyncio.run(store.upsert_chunks([_chunk(1)]))
    _with_commit_store(monkeypatch, None)
    for mode in ("auto", "postgres"):
        with pytest.raises(ValueError, match="LANCE_VERSION_STORE_DSN"):
            lance_build.open_table(_build_settings(folder, lance_commit=mode))


# --- round trips of one read and of one commit (Deck card #2822) ----------------


class SpyStorage(cs.LocalStorage):
    def __init__(self) -> None:
        self.calls: list[str] = []

    def size(self, path):
        self.calls.append("size")
        return super().size(path)

    def copy(self, src, dst):
        self.calls.append("copy")
        super().copy(src, dst)

    def any_under(self, prefix):
        self.calls.append("any_under")
        return super().any_under(prefix)


def _recording_ns(db: Db, folder: Path) -> tuple[cs.PostgresNamespace, list[str]]:
    sql: list[str] = []
    ns = cs.PostgresNamespace(
        lambda: _RecordingConn(sql, db.connect()),
        table_location(str(folder), "chunks"),
        paramstyle=db.paramstyle,
        storage=SpyStorage(),
    )
    return ns, sql


@pytest.mark.unit
def test_single_statement_reads_send_one_statement_and_no_transaction(tmp_path, folder):
    db = _sqlite_db(tmp_path)
    store = _ready(_store(folder, _ns(db, folder)))
    asyncio.run(store.upsert_chunks([_chunk(1)]))
    table_id = store.table_id
    version, path = _versions(db, table_id)[-1]
    assert path.endswith(".manifest")
    ns, sql = _recording_ns(db, folder)
    reads = {
        "live_table_id": ns.live_table_id,
        "has_versions": lambda: ns.has_versions(table_id),
        "_row": lambda: ns._row(table_id, version),
        "_versions": lambda: ns._versions(table_id, descending=True, limit=1),
        "describe_table_version": lambda: ns.describe_table_version(
            {"id": [table_id], "version": version}
        ),
    }
    for name, read in reads.items():
        sql.clear()
        read()
        assert len(sql) == 1, (name, sql)
        assert sql[0].split()[0].upper() == "SELECT", (name, sql)
    assert ns.storage.calls == []


def test_batch_delete_is_atomic_when_a_later_range_fails(db, folder):
    store = _ready(_store(folder, _ns(db, folder)))
    asyncio.run(store.upsert_chunks([_chunk(1)]))
    before = _versions(db, store.table_id)
    assert before[0][0] == 1
    with pytest.raises(ValueError):
        store.commit_store.batch_delete_table_versions(
            {
                "id": [store.table_id],
                "ranges": [
                    {"start_version": 1, "end_version": 2},
                    {"start_version": "not a version", "end_version": 3},
                ],
            }
        )
    assert _versions(db, store.table_id) == before


def _staged(ns: cs.PostgresNamespace, table_id: str, version: int) -> str:
    """A claimed row naming a staging manifest that exists in storage."""
    staging = f"{ns.location}/_versions/{version}.manifest-{uuid.uuid4()}"
    Path(cs._local(staging)).write_bytes(b"m" * 10)
    request = {
        "id": [table_id],
        "version": version,
        "manifest_path": staging,
        "manifest_size": 10,
        "naming_scheme": "V2",
    }
    assert ns.claim(table_id, request)
    return staging


def _sql_only(sql: list[str]) -> list[str]:
    # ``commit()`` is a no-op on an autocommit connection; sqlite3 needs it.
    return [s.split()[0].upper() for s in sql if s != "COMMIT"]


@pytest.mark.unit
def test_complete_sends_one_conditional_update_and_no_read_or_head(tmp_path, folder):
    db = _sqlite_db(tmp_path)
    store = _ready(_store(folder, _ns(db, folder)))
    ns, sql = _recording_ns(db, folder)
    staging = _staged(ns, store.table_id, 99)
    sql.clear()
    ns.storage.calls.clear()
    final = ns.complete(store.table_id, 99, staging)
    assert final == cs.final_path(staging) and final.endswith("99.manifest")
    assert _sql_only(sql) == ["UPDATE"]
    assert ns.storage.calls == ["copy"]
    assert ns._row(store.table_id, 99)[0] == final


@pytest.mark.unit
def test_complete_after_a_reader_completed_the_commit_is_a_success(
    tmp_path, folder, caplog
):
    db = _sqlite_db(tmp_path)
    store = _ready(_store(folder, _ns(db, folder)))
    ns, sql = _recording_ns(db, folder)
    staging = _staged(ns, store.table_id, 99)
    # A reader (#2823's read-side completion) copies and repoints first.
    reader = _ns(db, folder)
    reader.describe_table_version({"id": [store.table_id], "version": 99})
    assert reader._row(store.table_id, 99)[0] == cs.final_path(staging)
    sql.clear()
    with caplog.at_level(logging.WARNING, logger=cs.logger.name):
        final = ns.complete(store.table_id, 99, staging)
    assert final == cs.final_path(staging)
    assert _sql_only(sql) == ["UPDATE"]
    assert not [r for r in caplog.records if r.levelno >= logging.WARNING]


@pytest.mark.unit
def test_repair_latest_still_rereads_checks_the_size_and_copies(tmp_path, folder):
    db = _sqlite_db(tmp_path)
    store = _ready(_store(folder, _ns(db, folder)))
    ns, sql = _recording_ns(db, folder)
    staging = _staged(ns, store.table_id, 99)
    assert not Path(cs._local(cs.final_path(staging))).exists()
    sql.clear()
    ns.storage.calls.clear()
    ns.repair_latest(store.table_id)
    assert ns.storage.calls == ["size", "copy", "size"]
    assert _sql_only(sql) == ["SELECT", "SELECT", "UPDATE"]
    assert Path(cs._local(cs.final_path(staging))).read_bytes() == b"m" * 10
    assert ns._row(store.table_id, 99)[0] == cs.final_path(staging)


# The commit-store work of indexing one document of 2 chunks with today's write
# sequence (upsert, prune of later chunks, placeholder delete): ceilings at the
# counts this change reaches, so a regression that adds round trips fails.
STATEMENT_CEILING = 9  # 3 commits x (latest read, claim INSERT, repoint UPDATE)
STORAGE_CEILING = 3  # 3 commits x one manifest copy


@pytest.mark.unit
def test_indexing_a_two_chunk_document_stays_within_its_commit_store_ceilings(
    tmp_path, folder
):
    db = _sqlite_db(tmp_path)
    ns, sql = _recording_ns(db, folder)
    store = _ready(_store(folder, ns))
    doc = "Garden plan - spring.md"
    chunks = [
        ChunkRecord(
            id=100 + i,
            payload={
                "doc_id": doc,
                "doc_type": "file",
                "chunk_index": i,
                "excerpt": f"Sow the beans in row {i}",
                "file_path": f"/{doc}",
            },
            dense=(1.0, float(i), 0.0, 0.0),
            sparse=SparseVector((i,), (1.0,)),
        )
        for i in range(2)
    ]
    sql.clear()
    ns.storage.calls.clear()
    asyncio.run(store.upsert_chunks(chunks))
    asyncio.run(
        store.delete_where(
            all_of(
                Eq("doc_id", doc), Eq("doc_type", "file"), Range("chunk_index", gte=2)
            )
        )
    )
    asyncio.run(store.delete_where(all_of(Eq("doc_id", doc), Eq("doc_type", "stub"))))
    statements = [s for s in sql if s not in ("COMMIT", "ROLLBACK")]
    counts = (len(statements), len(ns.storage.calls))
    assert asyncio.run(store.count()) == 2
    assert counts[0] <= STATEMENT_CEILING, (counts, statements)
    assert counts[1] <= STORAGE_CEILING, (counts, ns.storage.calls)


# --- a listing must be complete before a folder counts as empty (card #2941) --


class _S3Error(Exception):
    def __init__(self, status: int) -> None:
        super().__init__(f"HTTP {status}")
        self.response = {"ResponseMetadata": {"HTTPStatusCode": status}}


class _PagedS3:
    """A fake S3 client over the local folder: ``pages`` are the scripted
    answers of ``list_objects_v2`` (an exception is raised), ``head`` is
    ``"local"`` (stat the file), ``"missing"`` (404) or ``"error"`` (500)."""

    def __init__(self, pages: list[Any], head: str = "local") -> None:
        self.pages = list(pages)
        self.head = head
        self.calls: list[tuple[str, dict]] = []

    def list_objects_v2(self, **kwargs):
        self.calls.append(("list_objects_v2", kwargs))
        page = self.pages.pop(0)
        if isinstance(page, BaseException):
            raise page
        return page

    def head_object(self, Bucket, Key):
        self.calls.append(("head_object", {"Key": Key}))
        if self.head == "error":
            raise _S3Error(500)
        if self.head == "missing" or not Path("/" + Key).exists():
            raise _S3Error(404)
        return {"ContentLength": Path("/" + Key).stat().st_size}

    def copy_object(self, Bucket, Key, CopySource):
        self.calls.append(("copy_object", {"Key": Key}))
        shutil.copyfile("/" + CopySource["Key"], "/" + Key)


def _empty(token: str | None = None) -> dict:
    page: dict[str, Any] = {"KeyCount": 0, "IsTruncated": token is not None}
    if token is not None:
        page["NextContinuationToken"] = token
    return page


_FULL = {"KeyCount": 1, "Contents": [{"Key": "x"}], "IsTruncated": False}


def _s3_ns(db: Db, folder: Path, client: _PagedS3) -> cs.PostgresNamespace:
    return cs.PostgresNamespace(
        db.connect,
        table_location(str(folder), "chunks"),
        paramstyle=db.paramstyle,
        storage=cs.S3Storage(client, "bucket"),
    )


def _written(db: Db, folder: Path) -> LanceVectorStore:
    store = _ready(_store(folder, _ns(db, folder)))
    asyncio.run(store.upsert_chunks([_chunk(1)]))
    return store


def _all_rows(db: Db) -> tuple[list[tuple], list[tuple]]:
    return (
        db.rows(f"SELECT * FROM {cs.TABLES} ORDER BY table_id"),
        db.rows(f"SELECT * FROM {cs.VERSIONS} ORDER BY table_id, version"),
    )


@pytest.mark.unit
def test_an_empty_truncated_page_followed_by_keys_is_not_empty():
    client = _PagedS3([_empty("t1"), _FULL])
    assert cs.S3Storage(client, "bucket").any_under("s3://bucket/t/_versions")
    assert [c[1].get("ContinuationToken") for c in client.calls] == [None, "t1"]


@pytest.mark.unit
def test_an_empty_truncated_page_does_not_retire_the_table(tmp_path, folder):
    db = _sqlite_db(tmp_path)
    first = _written(db, folder)
    client = _PagedS3([_empty("t1"), _FULL], head="missing")
    store = _store(folder, _s3_ns(db, folder, client))
    assert store._open_postgres() is not None
    assert store.table_id == first.table_id
    assert db.rows(
        f"SELECT retired_at FROM {cs.TABLES} WHERE table_id = %s", (first.table_id,)
    ) == [(None,)]


@pytest.mark.unit
def test_a_complete_empty_listing_retires_and_recreates_the_table(tmp_path, folder):
    db = _sqlite_db(tmp_path)
    first = _written(db, folder)
    shutil.rmtree(folder / "chunks.lance")
    client = _PagedS3([_empty("t1"), _empty("t2"), _empty()])
    assert cs.S3Storage(client, "bucket").any_under("s3://bucket/t/_versions") is False
    client = _PagedS3([_empty("t1"), _empty("t2"), _empty()])
    second = _ready(_store(folder, _s3_ns(db, folder, client)))
    assert second.table_id not in (None, first.table_id)
    assert asyncio.run(second.count()) == 0
    assert db.rows(
        f"SELECT retired_at IS NOT NULL FROM {cs.TABLES} WHERE table_id = %s",
        (first.table_id,),
    ) == [(1,)]


_INCONCLUSIVE = {
    "past_the_page_limit": [_empty(f"t{i}") for i in range(cs.LISTING_PAGE_LIMIT)],
    "no_continuation_token": [{"KeyCount": 0, "IsTruncated": True}],
    "the_call_fails": [_S3Error(503)],
}


@pytest.mark.unit
@pytest.mark.parametrize("cause", sorted(_INCONCLUSIVE))
def test_an_inconclusive_listing_raises_and_changes_nothing(tmp_path, folder, cause):
    db = _sqlite_db(tmp_path)
    _written(db, folder)
    before = _all_rows(db)
    client = _PagedS3(_INCONCLUSIVE[cause], head="missing")
    store = _store(folder, _s3_ns(db, folder, client))
    created: list[bool] = []
    store._create_postgres = lambda: created.append(True)  # type: ignore[method-assign]
    with pytest.raises(cs.StorageListingInconclusive) as exc:
        _ready(store)
    assert "restart retries" in str(exc.value)
    assert "_versions" not in str(exc.value)
    assert _all_rows(db) == before
    assert created == []
    assert [name for name, _ in client.calls if name == "copy_object"] == []
    assert client.pages == []


@pytest.mark.unit
def test_an_existing_newest_manifest_opens_without_a_listing(tmp_path, folder):
    db = _sqlite_db(tmp_path)
    first = _written(db, folder)
    ns, _sql = _recording_ns(db, folder)
    store = _ready(_store(folder, ns))
    assert store.table_id == first.table_id
    assert "size" in ns.storage.calls
    assert "any_under" not in ns.storage.calls


@pytest.mark.unit
def test_a_failing_manifest_lookup_raises_and_retires_nothing(tmp_path, folder):
    db = _sqlite_db(tmp_path)
    _written(db, folder)
    before = _all_rows(db)
    client = _PagedS3([], head="error")
    store = _store(folder, _s3_ns(db, folder, client))
    with pytest.raises(cs.StorageListingInconclusive):
        _ready(store)
    assert _all_rows(db) == before
    assert [name for name, _ in client.calls] == ["head_object"]


@pytest.mark.unit
def test_the_listing_is_a_plain_list_at_the_default_page_size():
    client = _PagedS3([_empty("t1"), _empty()])
    cs.S3Storage(client, "bucket").any_under("s3://bucket/t/_versions")
    assert client.calls == [
        ("list_objects_v2", {"Bucket": "bucket", "Prefix": "t/_versions/"}),
        (
            "list_objects_v2",
            {"Bucket": "bucket", "Prefix": "t/_versions/", "ContinuationToken": "t1"},
        ),
    ]


def _retire(db: Db, table_id: str) -> None:
    db.execute(
        f"UPDATE {cs.TABLES} SET retired_at = %s WHERE table_id = %s",
        (1, table_id),
    )


def test_a_table_retired_by_mistake_is_restored(db, folder, caplog):
    first = _written(db, folder)
    _retire(db, first.table_id)
    with caplog.at_level(logging.WARNING):
        second = _ready(_store(folder, _ns(db, folder)))
    assert second.table_id == first.table_id
    assert asyncio.run(second.count()) == 1
    assert db.rows(
        f"SELECT retired_at FROM {cs.TABLES} WHERE table_id = %s", (first.table_id,)
    ) == [(None,)]
    assert any(
        first.table_id in r.getMessage() and "restored" in r.getMessage()
        for r in caplog.records
    )


def test_a_restore_is_a_no_op_when_a_live_row_exists(db, folder):
    first = _written(db, folder)
    _retire(db, first.table_id)
    ns = _ns(db, folder)
    live = ns.register()
    before = _all_rows(db)
    assert ns.restore(first.table_id) is False
    assert _all_rows(db) == before
    assert ns.live_table_id() == live


def test_a_second_restore_matches_no_row(db, folder):
    first = _written(db, folder)
    _retire(db, first.table_id)
    ns = _ns(db, folder)
    assert ns.restore(first.table_id) is True
    assert ns.restore(first.table_id) is False
    assert ns.live_table_id() == first.table_id


def test_a_folder_of_another_retired_id_names_the_repair(db, folder):
    first = _written(db, folder)
    other = "e" * 32
    for table in (cs.TABLES, cs.VERSIONS):
        db.execute(
            f"UPDATE {table} SET table_id = %s WHERE table_id = %s",
            (other, first.table_id),
        )
    _retire(db, other)
    store = _store(folder, _ns(db, folder))
    with pytest.raises(CommitMethodMismatch) as exc:
        _ready(store)
    message = str(exc.value)
    assert other in message and first.table_id in message
    assert "SET retired_at = NULL" in message
    assert db.rows(
        f"SELECT retired_at FROM {cs.TABLES} WHERE table_id = %s", (other,)
    ) == [(1,)]
