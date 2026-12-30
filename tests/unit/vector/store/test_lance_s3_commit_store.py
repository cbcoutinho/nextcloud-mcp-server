"""The Postgres commit store on S3 without conditional writes (moto server).

The moto server here answers every request with ``If-None-Match`` with 501,
as storage without conditional writes does. The commit store's tables live
in SQLite, so the test runs with the unit tests.
"""

from __future__ import annotations

import asyncio
import uuid
from collections.abc import Iterator
from pathlib import Path

import pytest

from nextcloud_mcp_server.lance_settings import S3Settings, storage_options
from nextcloud_mcp_server.vector.store import SearchRequest
from nextcloud_mcp_server.vector.store.lance import commit_store as cs
from nextcloud_mcp_server.vector.store.lance import probe as probe_mod
from nextcloud_mcp_server.vector.store.lance.keyword import Bm25Params
from nextcloud_mcp_server.vector.store.lance.store import (
    COMMIT_METHOD_KEY,
    LanceVectorStore,
    table_location,
)
from tests.unit.vector.store.test_lance_commit_store import (
    CrashBeforeCopy,
    _chunk,
    _sqlite_db,
    _versions,
)

moto_server = pytest.importorskip("moto.server")
werkzeug_serving = pytest.importorskip("werkzeug.serving")
moto_app = pytest.importorskip("moto.moto_server.werkzeug_app")

# A first folder named like the bucket: the keys must keep it.
BUCKET = "index"


def _refuse_conditional_writes(app):
    def wrapped(environ, start_response):
        if "HTTP_IF_NONE_MATCH" in environ:
            start_response("501 Not Implemented", [("Content-Length", "0")])
            return [b""]
        return app(environ, start_response)

    return wrapped


class NoConditionalWrites(moto_server.ThreadedMotoServer):
    def _server_entry(self) -> None:
        app = moto_app.DomainDispatcherApplication(moto_app.create_backend_app)
        self._server = werkzeug_serving.make_server(
            self._ip_address,
            self._port,
            _refuse_conditional_writes(app),
            True,
            request_handler=moto_app.MotoRequestHandler,
        )
        self._server_ready_event.set()
        self._server.serve_forever()


@pytest.fixture
def s3(monkeypatch) -> Iterator[S3Settings]:
    for name in ("NO_PROXY", "no_proxy"):
        monkeypatch.setenv(name, "127.0.0.1,localhost")
    server = NoConditionalWrites(ip_address="127.0.0.1", port=0, verbose=False)
    server.start()
    _, port = server.get_host_and_port()
    settings = S3Settings(
        endpoint=f"http://127.0.0.1:{port}",
        region="us-east-1",
        access_key_id="test-key",
        secret_access_key="test-secret",
        path_style=True,
    )
    probe_mod.make_client(settings).create_bucket(Bucket=BUCKET)  # type: ignore[attr-defined]
    try:
        yield settings
    finally:
        server.stop()


def _ns(db, root: str, s3: S3Settings, cls=cs.PostgresNamespace):
    location = table_location(root, "chunks")
    return cls(
        db.connect,
        location,
        storage_options=storage_options(s3),
        storage=cs.storage_for(location, s3),
        paramstyle=db.paramstyle,
    )


def _store(root: str, s3: S3Settings, ns, mode: str = "auto") -> LanceVectorStore:
    return LanceVectorStore(
        root,
        "chunks",
        bm25_params=Bm25Params(k=1.2, b=0.75, avg_len=256.0),
        dense_dimension=4,
        storage_options=storage_options(s3),
        commit_mode=mode,
        commit_store=ns,
        probe=lambda: probe_mod.probe(
            f"{root}/chunks.lance", probe_mod.make_client(s3)
        ),
    )


def test_the_server_refuses_conditional_writes(s3):
    client = probe_mod.make_client(s3)
    outcome, _detail = probe_mod.classify(client, BUCKET, f"{BUCKET}/probe-key")
    assert outcome is probe_mod.ProbeOutcome.NOT_SUPPORTED


def test_postgres_on_s3_without_conditional_writes(s3, tmp_path: Path):
    db = _sqlite_db(tmp_path)
    root = f"s3://{BUCKET}/{BUCKET}/{uuid.uuid4().hex}"
    ns = _ns(db, root, s3, CrashBeforeCopy)
    store = _store(root, s3, ns)
    asyncio.run(store.ensure_ready())
    assert store.method == "postgres"
    meta = store._ds().schema.metadata
    assert meta[COMMIT_METHOD_KEY.encode()] == b"postgres"

    asyncio.run(store.upsert_chunks([_chunk(1), _chunk(2), _chunk(3)]))
    hits = asyncio.run(store.search_dense((1.0, 1.0, 0.0, 0.0), SearchRequest(limit=5)))
    assert {h.id for h in hits.hits} == {1, 2, 3}
    asyncio.run(store.delete_documents(["3"]))
    assert asyncio.run(store.count()) == 2

    # A crash between claim and copy, read by a second store.
    ns.crash = True
    try:
        asyncio.run(store.upsert_chunks([_chunk(4)]))
    except Exception:  # noqa: BLE001 -- the writer may report an error
        pass
    latest = _versions(db, store.table_id)[-1][0]
    other = _store(root, s3, _ns(db, root, s3))
    asyncio.run(other.ensure_ready())
    assert asyncio.run(other.count()) == 3
    assert dict(_versions(db, store.table_id))[latest].endswith(".manifest")
