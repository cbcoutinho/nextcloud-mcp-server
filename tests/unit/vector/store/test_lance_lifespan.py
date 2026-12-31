"""The lifespan opens the Lance store and readiness waits for its preload (ADR-047).

Runs the real server lifespan (multi-user BasicAuth with vector sync, the
background machinery replaced by no-ops) with ``VECTOR_BACKEND=lance``:
store errors stop startup, no Qdrant client is created, and ``/health/ready``
answers 503 while the index preload runs, from memory only.
"""

from __future__ import annotations

import threading
from pathlib import Path

import pytest
from starlette.testclient import TestClient

import nextcloud_mcp_server.app as app_module
from nextcloud_mcp_server.config import _reload_config
from nextcloud_mcp_server.vector.store import lance as lance_pkg
from nextcloud_mcp_server.vector.store.lance import probe as probe_mod
from nextcloud_mcp_server.vector.store.lance.store import LanceVectorStore
from tests.unit.test_oidc_deferred_setup import (  # noqa: F401 -- fixtures
    Discovery,
    env,
    fake_verifier,
    hybrid_env,
    running_app,
)

pytestmark = pytest.mark.unit


@pytest.fixture
def lance_env(hybrid_env, monkeypatch, tmp_path, mocker):  # noqa: F811
    monkeypatch.setenv("VECTOR_BACKEND", "lance")
    monkeypatch.setenv("LANCE_TABLE_URI", str(tmp_path / "tables"))
    _reload_config()
    monkeypatch.setattr(lance_pkg, "_store", None)
    qdrant_init = mocker.AsyncMock()
    monkeypatch.setattr(app_module, "_init_qdrant_collection_with_retry", qdrant_init)
    qdrant_client = mocker.patch(
        "nextcloud_mcp_server.vector.store.qdrant.client.get_qdrant_client",
        side_effect=AssertionError("get_qdrant_client"),
    )
    yield qdrant_init, qdrant_client
    monkeypatch.setattr(lance_pkg, "_store", None)


def _ready(client: TestClient):
    return client.get("/health/ready")


def test_failing_probe_stops_startup_and_never_opens_qdrant(lance_env, monkeypatch):
    qdrant_init, qdrant_client = lance_env

    async def failing_store(**_kwargs):
        raise probe_mod.ProbeFailed(probe_mod.ProbeOutcome.UNCLEAR, "status 503")

    monkeypatch.setattr(lance_pkg, "get_lance_store", failing_store)
    with pytest.raises(RuntimeError, match="Lance store failed to open"):
        with running_app(Discovery(status=404)):
            pass
    qdrant_init.assert_not_called()
    qdrant_client.assert_not_called()


class _FakeStore:
    preload_state = "pending"


@pytest.mark.parametrize("outcome", ["done", "partial", "failed", "timed_out"])
def test_readiness_is_503_while_the_preload_runs(lance_env, monkeypatch, outcome):
    qdrant_init, qdrant_client = lance_env
    store = _FakeStore()

    async def opened_store(**_kwargs):
        lance_pkg._store = store  # ty: ignore[invalid-assignment]
        return store

    monkeypatch.setattr(lance_pkg, "get_lance_store", opened_store)
    with running_app(Discovery(status=404)) as client:
        response = _ready(client)
        assert response.status_code == 503, response.text
        assert response.json()["checks"]["lance_preload"] == "pending"
        assert client.get("/health/live").status_code == 200
        store.preload_state = outcome
        response = _ready(client)
        assert response.status_code == 200, response.text
        assert response.json()["checks"]["lance_preload"] == outcome
    qdrant_init.assert_not_called()
    qdrant_client.assert_not_called()


def test_qdrant_readiness_has_no_preload_check(hybrid_env, mocker):  # noqa: F811
    init = mocker.patch.object(app_module, "_init_qdrant_collection_with_retry")
    with running_app(Discovery(status=404)) as client:
        response = _ready(client)
    assert "lance_preload" not in response.json()["checks"]
    assert response.status_code == 200, response.text
    init.assert_called_once()


async def test_store_start_does_not_wait_for_the_preload(tmp_path, monkeypatch):
    """The real store: start_preload returns at once, state follows the work."""
    import lance  # noqa: PLC0415

    from nextcloud_mcp_server.vector.store.lance.keyword import (  # noqa: PLC0415
        Bm25Params,
    )

    store = LanceVectorStore(
        str(tmp_path),
        "chunks",
        bm25_params=Bm25Params(k=1.2, b=0.75, avg_len=256.0),
        dense_dimension=4,
    )
    await store.ensure_ready()
    release = threading.Event()
    monkeypatch.setattr(
        lance.LanceDataset, "prewarm_index", lambda self, *a, **k: release.wait(10)
    )
    watcher = store.start_preload(30)
    assert store.preload_state == "pending"
    assert await store.count() == 0  # requests answer during the preload
    release.set()
    watcher.join(10)
    assert store.preload_state == "done"


# --- only the API server preloads; the ingest worker does not ----------------


class _FakeProvider:
    def get_dimension(self) -> int:
        return 4


class _FailingPool:
    """``open_async()`` that fails, so the worker stops right after its start."""

    async def __aenter__(self):
        raise RuntimeError("queue pool stopped by the test")

    async def __aexit__(self, *exc):
        return False


@pytest.fixture
def real_store(lance_env, monkeypatch, mocker):
    """The real ``_create_store`` on a temporary folder, with spies on the preload."""
    import lance

    from nextcloud_mcp_server.vector.store.lance.keyword import Bm25Params

    monkeypatch.setattr(
        lance_pkg, "bm25_params_of", lambda _svc: Bm25Params(1.2, 0.75, 256.0)
    )
    mocker.patch("nextcloud_mcp_server.providers.bm25.get_bm25_service")
    mocker.patch(
        "nextcloud_mcp_server.providers.get_provider", return_value=_FakeProvider()
    )
    warmed: list[str] = []
    watchers: list[threading.Thread] = []
    monkeypatch.setattr(
        lance.LanceDataset,
        "prewarm_index",
        lambda self, name, **_k: warmed.append(name),
    )
    original = LanceVectorStore.start_preload

    def start_preload(self, timeout_seconds):
        watcher = original(self, timeout_seconds)
        watchers.append(watcher)
        return watcher

    monkeypatch.setattr(LanceVectorStore, "start_preload", start_preload)
    return warmed, watchers


async def test_worker_start_opens_the_store_without_preload(real_store):
    from nextcloud_mcp_server import cli  # noqa: PLC0415
    from nextcloud_mcp_server.config import get_settings  # noqa: PLC0415

    warmed, watchers = real_store
    fake_app = type("App", (), {"open_async": lambda self: _FailingPool()})()
    with pytest.raises(RuntimeError, match="stopped by the test"):
        await cli._run_ingest_worker(
            fake_app,  # ty: ignore[invalid-argument-type]
            get_settings(),
            queues=["ingest-fast"],
            workers=1,
            tier=None,
        )
    store = lance_pkg._store
    assert store is not None, "the worker opens the store at start"
    assert Path(store.uri).exists(), "the table was created at worker start"
    assert watchers == [] and warmed == []
    assert store.preload_state == "pending"


def test_api_lifespan_still_preloads(real_store):
    warmed, watchers = real_store
    with running_app(Discovery(status=404)):
        assert len(watchers) == 1
        watchers[0].join(30)
        assert lance_pkg._store is not None
        assert lance_pkg._store.preload_state == "done"
    assert warmed, "the API server loads the indexes at start"


def test_preload_with_skipped_text_indexes_is_ready(lance_env, monkeypatch, tmp_path):
    """A store whose preload skipped the text indexes (cap of the vector
    index alone) ends ``partial`` and reports ready (ADR-047 §13)."""
    from tests.unit.vector.store import test_lance_index_fit as fit  # noqa: PLC0415

    ds = fit._FakeDs(fit._indexes(text_disk=10), stats=fit.VECTOR_STATS)
    store = fit._fake(tmp_path, monkeypatch, ds, cap=fit.VECTOR)
    assert fit._preload(store) == "partial"
    assert ds.warmed == ["vec"]

    async def opened_store(**_kwargs):
        lance_pkg._store = store
        return store

    monkeypatch.setattr(lance_pkg, "get_lance_store", opened_store)
    with running_app(Discovery(status=404)) as client:
        response = _ready(client)
    assert response.status_code == 200, response.text
    assert response.json()["checks"]["lance_preload"] == "partial"
