"""Several processes write one Lance table at once (ADR-047 §8).

Each writer is a process of a ``multiprocessing`` spawn context with its own
``LanceVectorStore`` on the same table, so the store's in-process lock does
not order them: only Lance's commits do. Every scenario runs on a local
folder and on moto's S3 server. All data is invented.

moto 5.2.x checks ``If-None-Match: *`` and then writes the object with no
lock in between, so two requests that interleave can both "create" the same
manifest. The server here therefore wraps moto's WSGI app in a lock and
handles one request at a time; the tests check that it did.
"""

from __future__ import annotations

import multiprocessing
import sqlite3
import threading
import time
import uuid
from collections.abc import Iterator

import anyio
import pytest

from nextcloud_mcp_server.lance_settings import S3Settings, storage_options
from nextcloud_mcp_server.migrations import upgrade_database
from nextcloud_mcp_server.vector.store import (
    ChunkRecord,
    Eq,
    PayloadUpdate,
    SparseVector,
)
from nextcloud_mcp_server.vector.store.lance import commit_store as cs
from nextcloud_mcp_server.vector.store.lance.keyword import Bm25Params
from nextcloud_mcp_server.vector.store.lance.store import (
    LanceVectorStore,
    table_location,
)

pytestmark = pytest.mark.timeout(170)

BUCKET = "lance-multi"
WRITERS = 3
SHARED = (1, 2, 3)
BARRIER_TIMEOUT = 60


class Serialised:
    """A WSGI app that runs one request at a time, body included."""

    def __init__(self, app):
        self.app = app
        self.lock = threading.Lock()
        self.active = 0
        self.max_active = 0

    def __call__(self, environ, start_response):
        with self.lock:
            self.active += 1
            self.max_active = max(self.max_active, self.active)
            try:
                body = b"".join(self.app(environ, start_response))
            finally:
                self.active -= 1
        return [body]


def _chunk(i: int, doc: str) -> ChunkRecord:
    return ChunkRecord(
        id=i,
        payload={"doc_id": doc, "user_id": "alice", "excerpt": f"text {i}"},
        dense=(1.0, float(i), 0.0, 0.0),
        sparse=SparseVector((i,), (1.0,)),
    )


def _store(root: str, options: dict[str, str] | None) -> LanceVectorStore:
    return LanceVectorStore(
        root,
        "chunks",
        bm25_params=Bm25Params(k=1.2, b=0.75, avg_len=256.0),
        dense_dimension=4,
        storage_options=options,
    )


def _writer(root: str, options, n: int, scenario: str, barrier, out) -> None:
    """One writer process; puts ``(n, error or None)`` on ``out``.

    Every writer waits on ``barrier`` right before its writes, once its store
    is open, so the writes of all processes start together and compete. A
    writer that fails aborts the barrier, so the others stop waiting at once.
    """

    async def run() -> None:
        store = _store(root, options)
        await store.ensure_ready()
        barrier.wait(BARRIER_TIMEOUT)
        if scenario == "A":
            own = [_chunk(100 * (n + 1) + i, f"own-{n}") for i in range(3)]
            await store.upsert_chunks(own)
            # The payload updates of the shared chunks compete too.
            barrier.wait(BARRIER_TIMEOUT)
            await store.update_payloads(
                [PayloadUpdate(changes={f"key_{n}": n}, ids=SHARED)]
            )
        else:
            await store.upsert_chunks([_chunk(i, "same") for i in (50, 51, 52)])

    try:
        anyio.run(run)
    except Exception as exc:  # reported to the test, which judges it
        barrier.abort()
        out.put((n, f"{type(exc).__name__}: {exc}"))
        return
    out.put((n, None))


def _run_writers(root: str, options, scenario: str) -> list[str | None]:
    ctx = multiprocessing.get_context("spawn")
    barrier, out = ctx.Barrier(WRITERS), ctx.Queue()
    procs = [
        ctx.Process(target=_writer, args=(root, options, n, scenario, barrier, out))
        for n in range(WRITERS)
    ]
    for proc in procs:
        proc.start()
    results = dict(out.get(timeout=150) for _ in procs)
    for proc in procs:
        proc.join(30)
    return [results[n] for n in range(WRITERS)]


@pytest.fixture
def serialised_s3(monkeypatch) -> Iterator[tuple[S3Settings, Serialised]]:
    moto_server = pytest.importorskip("moto.server")
    from moto.moto_server import threaded_moto_server as tms

    for name in ("NO_PROXY", "no_proxy"):
        monkeypatch.setenv(name, "127.0.0.1,localhost")
    wrapped: list[Serialised] = []

    class SerialisedMotoServer(moto_server.ThreadedMotoServer):
        def _server_entry(self) -> None:
            app = Serialised(tms.DomainDispatcherApplication(tms.create_backend_app))
            wrapped.append(app)
            self._server = tms.make_server(
                self._ip_address,
                self._port,
                app,
                True,
                request_handler=tms.MotoRequestHandler,
            )
            self._server_ready_event.set()
            self._server.serve_forever()

    server = SerialisedMotoServer(ip_address="127.0.0.1", port=0, verbose=False)
    server.start()
    _, port = server.get_host_and_port()
    settings = S3Settings(
        endpoint=f"http://127.0.0.1:{port}",
        region="us-east-1",
        access_key_id="test-key",
        secret_access_key="test-secret",
        path_style=True,
    )
    from nextcloud_mcp_server.vector.store.lance import probe as probe_mod

    probe_mod.make_client(settings).create_bucket(Bucket=BUCKET)  # type: ignore[attr-defined]
    try:
        assert isinstance(server._server.app, Serialised)  # ty: ignore[possibly-missing-attribute]
        yield settings, wrapped[0]
    finally:
        server.stop()


@pytest.fixture(params=["local", "moto"])
def table(request, tmp_path) -> Iterator[tuple[str, dict[str, str] | None]]:
    if request.param == "local":
        yield str(tmp_path), None
        return
    settings, app = request.getfixturevalue("serialised_s3")
    yield f"s3://{BUCKET}/{uuid.uuid4()}", storage_options(settings)
    # One request at a time, all through the serialised app.
    assert app.max_active == 1


async def _prepared(root: str, options) -> LanceVectorStore:
    store = _store(root, options)
    await store.ensure_ready()
    await store.upsert_chunks([_chunk(i, "shared") for i in SHARED])
    return store


async def test_writers_keep_their_documents_and_payload_keys(table):
    root, options = table
    store = await _prepared(root, options)
    errors = await anyio.to_thread.run_sync(_run_writers, root, options, "A")
    for n in range(WRITERS):
        own = await store.get_chunks([100 * (n + 1) + i for i in range(3)])
        assert len(own) == 3  # every process's own documents
    for chunk in await store.get_chunks(list(SHARED)):
        for n, error in enumerate(errors):
            if error is None:
                assert chunk.payload[f"key_{n}"] == n
    assert errors.count(None) >= 1, errors


async def test_writers_inserting_the_same_ids_store_each_once(table):
    root, options = table
    store = await _prepared(root, options)
    errors = await anyio.to_thread.run_sync(_run_writers, root, options, "B")
    ids = store._ds().to_table(columns=["id"]).column("id").to_pylist()
    assert len(ids) == len(set(ids))
    assert len(ids) == len(SHARED) + 3
    # A failed writer failed its own call: the ids are there all the same.
    assert errors.count(None) >= 1, errors


# --- a slow commit store (Deck card #2822) ---------------------------------------

SLOW = 0.02  # seconds added to every commit-store statement and storage call
DOCS = 4
PLACEHOLDER_GROUPS = 4


class _SlowConn:
    def __init__(self, inner) -> None:
        self.inner = inner

    def cursor(self):
        cur = self.inner.cursor()

        class C:
            def execute(self, sql, params=()):
                time.sleep(SLOW)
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
        self.inner.commit()

    def rollback(self):
        self.inner.rollback()

    def close(self):
        self.inner.close()


class _SlowStorage(cs.LocalStorage):
    def size(self, path):
        time.sleep(SLOW)
        return super().size(path)

    def copy(self, src, dst):
        time.sleep(SLOW)
        super().copy(src, dst)

    def any_under(self, prefix):
        time.sleep(SLOW)
        return super().any_under(prefix)


def _slow_store(root: str, db_path: str) -> LanceVectorStore:
    ns = cs.PostgresNamespace(
        lambda: _SlowConn(
            sqlite3.connect(db_path, check_same_thread=False, timeout=30)
        ),
        table_location(root, "chunks"),
        paramstyle="?",
        storage=_SlowStorage(),
    )
    return LanceVectorStore(
        root,
        "chunks",
        bm25_params=Bm25Params(k=1.2, b=0.75, avg_len=256.0),
        dense_dimension=4,
        commit_mode="postgres",
        commit_store=ns,
        write_retry_timeout_seconds=50,
    )


def _slow_writer(root: str, db_path: str, role: str, barrier, out) -> None:
    async def run() -> None:
        store = _slow_store(root, db_path)
        await store.ensure_ready()
        barrier.wait(BARRIER_TIMEOUT)
        if role == "placeholders":
            for g in range(PLACEHOLDER_GROUPS):
                await store.upsert_chunks(
                    [_chunk(1000 + 10 * g + i, f"pending-{g}-{i}") for i in range(3)]
                )
        else:
            for d in range(DOCS):
                doc = f"doc-{d}"
                await store.upsert_chunks(
                    [_chunk(2000 + 10 * d + i, doc) for i in (0, 1)]
                )
                await store.delete_where(Eq("doc_id", f"stub-{d}"))

    try:
        anyio.run(run)
    except Exception as exc:  # reported to the test, which judges it
        barrier.abort()
        out.put((role, f"{type(exc).__name__}: {exc}"))
        return
    out.put((role, None))


def _run_slow_writers(root: str, db_path: str) -> dict[str, str | None]:
    ctx = multiprocessing.get_context("spawn")
    roles = ("placeholders", "documents")
    barrier, out = ctx.Barrier(len(roles)), ctx.Queue()
    procs = [
        ctx.Process(target=_slow_writer, args=(root, db_path, role, barrier, out))
        for role in roles
    ]
    for proc in procs:
        proc.start()
    results = dict(out.get(timeout=150) for _ in procs)
    for proc in procs:
        proc.join(30)
    return results


@pytest.mark.unit
async def test_placeholders_and_documents_on_a_slow_commit_store_all_land(
    tmp_path, monkeypatch
):
    monkeypatch.setenv("LANCE_WRITE_RETRY_TIMEOUT_SECONDS", "50")
    db_path = tmp_path / "versions.db"
    upgrade_database(f"sqlite+aiosqlite:///{db_path}", "head")
    root = str(tmp_path / "table")
    store = _slow_store(root, str(db_path))
    await store.ensure_ready()
    started = time.monotonic()
    errors = await anyio.to_thread.run_sync(_run_slow_writers, root, str(db_path))
    assert errors == {"placeholders": None, "documents": None}
    assert time.monotonic() - started < 60
    ids = [1000 + 10 * g + i for g in range(PLACEHOLDER_GROUPS) for i in range(3)]
    ids += [2000 + 10 * d + i for d in range(DOCS) for i in (0, 1)]
    assert len(await store.get_chunks(ids)) == len(ids)
