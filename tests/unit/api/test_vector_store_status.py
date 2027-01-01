"""``GET /internal/vector-store/status`` (Deck #2699).

The endpoint reads only through a store the process has already opened, makes
one bounded ``get_collection_metadata()`` read and reports the result by class
name. These tests drive it over ASGI, on both backends.
"""

from __future__ import annotations

import os
import shutil
import threading
import time
from unittest.mock import AsyncMock, MagicMock

import anyio
import httpx2 as httpx
import pytest
from qdrant_client import AsyncQdrantClient
from qdrant_client.models import Distance, VectorParams
from starlette.applications import Starlette

from nextcloud_mcp_server.api import vector_store_status as status_mod
from nextcloud_mcp_server.config import _reload_config, get_settings
from nextcloud_mcp_server.vector.store import lance as lance_mod
from nextcloud_mcp_server.vector.store.factory import set_vector_store_override
from nextcloud_mcp_server.vector.store.lance import LanceVectorStore
from nextcloud_mcp_server.vector.store.lance.keyword import Bm25Params
from nextcloud_mcp_server.vector.store.qdrant import client as qdrant_client_mod

pytestmark = pytest.mark.unit

TOKEN = "invented-status-token-0123456789"
AUTH = {"Authorization": f"Bearer {TOKEN}"}
PATH = "/internal/vector-store/status"


@pytest.fixture
def configure(monkeypatch):
    """Set the env for one backend, reload settings, and reset every opened
    store; ``configure(**env)`` returns the reloaded settings."""
    monkeypatch.setattr(qdrant_client_mod, "_qdrant_client", None)
    monkeypatch.setattr(lance_mod, "_store", None)
    set_vector_store_override(None)

    def _configure(**env: str):
        base = {
            "NEXTCLOUD_HOST": "http://nextcloud.invalid",
            "NEXTCLOUD_USERNAME": "user",
            "NEXTCLOUD_PASSWORD": "pass",
            "VECTOR_SYNC_ENABLED": "true",
            "VECTOR_STORE_STATUS_TOKEN": TOKEN,
        }
        base.update(env)
        for key, value in base.items():
            if value is None:
                monkeypatch.delenv(key, raising=False)
            else:
                monkeypatch.setenv(key, value)
        _reload_config()
        return get_settings()

    yield _configure
    set_vector_store_override(None)
    monkeypatch.undo()
    _reload_config()


def _client() -> httpx.AsyncClient:
    app = Starlette(routes=status_mod.vector_store_status_routes(get_settings()))
    return httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://test"
    )


async def _get(headers=AUTH) -> httpx.Response:
    async with _client() as client:
        return await client.get(PATH, headers=headers)


async def _lance_store(path) -> LanceVectorStore:
    store = LanceVectorStore(
        str(path),
        "chunks",
        bm25_params=Bm25Params(k=1.2, b=0.75, avg_len=256.0),
        dense_dimension=4,
        image_dimension=4,
    )
    await store.ensure_ready()
    return store


class _CountingStore:
    """A fake store that counts every call made on it."""

    def __init__(self, delay: float = 0.0) -> None:
        self.calls: list[str] = []
        self.delay = delay

    def __getattr__(self, name):
        if name == "blocking_metadata_read":  # an async store, like Qdrant
            raise AttributeError(name)

        async def _record(*_a, **_k):
            self.calls.append(name)
            if self.delay:
                await anyio.sleep(self.delay)
            return None

        return _record


# --- healthy store (AC-1) ------------------------------------------------------


async def test_opened_qdrant_store_in_memory_reads_ok(configure, monkeypatch):
    settings = configure(VECTOR_BACKEND="qdrant", QDRANT_LOCATION=":memory:")
    client = AsyncQdrantClient(location=":memory:")
    await client.create_collection(
        settings.get_collection_name(),
        vectors_config=VectorParams(size=4, distance=Distance.COSINE),
    )
    monkeypatch.setattr(qdrant_client_mod, "_qdrant_client", client)

    response = await _get()

    assert response.status_code == 200
    body = response.json()
    assert body["backend"] == "qdrant"
    assert body["location"] == ":memory:"
    assert body["collection"] == settings.get_collection_name()
    assert body["read"] == "ok"
    assert body["error"] is None
    assert isinstance(body["elapsed_ms"], int)


async def test_opened_lance_store_on_local_folder_reads_ok(
    configure, monkeypatch, tmp_path
):
    configure(VECTOR_BACKEND="lance", LANCE_TABLE_URI=str(tmp_path))
    monkeypatch.setattr(lance_mod, "_store", await _lance_store(tmp_path))

    response = await _get()

    assert response.status_code == 200
    body = response.json()
    assert body == {
        "backend": "lance",
        "location": str(tmp_path),
        "collection": None,
        "read": "ok",
        "error": None,
        "elapsed_ms": body["elapsed_ms"],
    }
    assert isinstance(body["elapsed_ms"], int)


# --- unreachable store and timeout (AC-2) --------------------------------------


async def test_unreachable_qdrant_reports_the_class_name_only(configure, monkeypatch):
    configure(VECTOR_BACKEND="qdrant", QDRANT_URL="http://127.0.0.1:9")
    unreachable = AsyncQdrantClient(url="http://127.0.0.1:9", timeout=2)
    monkeypatch.setattr(qdrant_client_mod, "_qdrant_client", unreachable)

    body = (await _get()).json()

    assert body["read"] == "error"
    assert body["error"].isidentifier()  # a class name, no message
    assert "127.0.0.1:9" not in body["error"]


async def test_deleted_lance_table_reports_error_and_is_not_recreated(
    configure, monkeypatch, tmp_path
):
    configure(VECTOR_BACKEND="lance", LANCE_TABLE_URI=str(tmp_path))
    store = await _lance_store(tmp_path)
    monkeypatch.setattr(lance_mod, "_store", store)
    shutil.rmtree(store.uri)

    body = (await _get()).json()

    assert body["read"] == "error"
    assert body["error"].isidentifier()
    assert str(tmp_path) not in body["error"]
    assert not os.path.exists(store.uri)


async def test_slow_fake_store_gives_timeout(configure, monkeypatch):
    configure(VECTOR_BACKEND="qdrant")
    monkeypatch.setattr(status_mod, "READ_LIMIT_SECONDS", 0.2)
    set_vector_store_override(_CountingStore(delay=5))

    started = time.monotonic()
    body = (await _get()).json()

    assert body["read"] == "timeout"
    assert body["error"] is None
    assert time.monotonic() - started < 2


async def test_hung_blocking_reads_time_out_without_using_the_shared_limiter(
    configure, monkeypatch
):
    configure(VECTOR_BACKEND="lance", LANCE_TABLE_URI="/unused")
    monkeypatch.setattr(status_mod, "READ_LIMIT_SECONDS", 0.1)
    limiter = anyio.CapacityLimiter(2)
    monkeypatch.setattr(status_mod, "_read_limiter", limiter)
    release = threading.Event()
    store = MagicMock()
    store.blocking_metadata_read.side_effect = lambda: release.wait(30)
    set_vector_store_override(store)

    try:
        reads = [(await _get()).json()["read"] for _ in range(3)]
        shared = anyio.to_thread.current_default_thread_limiter().borrowed_tokens
        # The third request found both slots taken and started no thread.
        assert reads == ["timeout"] * 3
        assert store.blocking_metadata_read.call_count == 2
        assert (limiter.borrowed_tokens, shared) == (2, 0)
    finally:
        release.set()


# --- location never holds a credential (AC-3) ----------------------------------


async def test_location_drops_userinfo_and_query(configure, monkeypatch):
    uri = "s3://key-id:not-a-secret@example-bucket/index/?token=abc"
    configure(VECTOR_BACKEND="lance", LANCE_TABLE_URI=str("/unused"))
    settings = get_settings()
    monkeypatch.setattr(settings, "lance_table_uri", uri)
    monkeypatch.setattr(status_mod, "get_settings", lambda: settings)
    set_vector_store_override(_CountingStore())

    response = await _get()

    assert response.json()["location"] == "s3://example-bucket/index/"
    for secret in ("key-id", "not-a-secret", "token=abc", "abc", TOKEN):
        assert secret not in response.text


def test_public_location_keeps_host_port_and_path():
    assert (
        status_mod.public_location("https://u:p@qdrant.example:6333/x?k=v#f")
        == "https://qdrant.example:6333/x"
    )
    assert status_mod.public_location("/data/index") == "/data/index"
    assert status_mod.public_location(None) is None


# --- one read, nothing built (AC-4) --------------------------------------------


async def test_one_store_call_per_request_and_no_write(configure):
    configure(VECTOR_BACKEND="qdrant")
    store = _CountingStore()
    set_vector_store_override(store)

    await _get()
    assert store.calls == ["get_collection_metadata"]
    await _get()
    assert store.calls == ["get_collection_metadata"] * 2


async def test_lance_without_opened_store_builds_nothing(
    configure, monkeypatch, tmp_path
):
    configure(VECTOR_BACKEND="lance", LANCE_TABLE_URI=str(tmp_path))
    ensure_ready = AsyncMock()
    start_preload = MagicMock()
    monkeypatch.setattr(LanceVectorStore, "ensure_ready", ensure_ready)
    monkeypatch.setattr(LanceVectorStore, "start_preload", start_preload)
    get_lance_store = AsyncMock(side_effect=AssertionError("get_lance_store"))
    monkeypatch.setattr(lance_mod, "get_lance_store", get_lance_store)

    response = await _get()

    assert response.status_code == 200
    body = response.json()
    assert (body["read"], body["error"], body["elapsed_ms"]) == (
        "error",
        "StoreNotOpen",
        0,
    )
    assert os.listdir(tmp_path) == []
    assert lance_mod._store is None
    assert lance_mod.preload_state() is None
    ensure_ready.assert_not_called()
    start_preload.assert_not_called()
    get_lance_store.assert_not_called()


async def test_qdrant_without_opened_client_builds_nothing(configure, mocker):
    configure(VECTOR_BACKEND="qdrant", QDRANT_URL="http://127.0.0.1:9")
    factory = mocker.patch.object(
        qdrant_client_mod,
        "get_qdrant_client",
        side_effect=AssertionError("get_qdrant_client"),
    )

    body = (await _get()).json()

    assert (body["read"], body["error"]) == ("error", "StoreNotOpen")
    factory.assert_not_called()
    assert qdrant_client_mod._qdrant_client is None


# --- access (AC-5) -------------------------------------------------------------


async def test_route_absent_without_token(configure):
    configure(VECTOR_STORE_STATUS_TOKEN=None)
    assert (await _get()).status_code == 404


async def test_route_absent_without_vector_sync(configure):
    configure(VECTOR_SYNC_ENABLED="false")
    assert (await _get()).status_code == 404


@pytest.mark.parametrize(
    "headers",
    [{}, {"Authorization": "Bearer wrong-token"}, {"Authorization": TOKEN}],
)
async def test_missing_or_wrong_bearer_is_401_without_detail(configure, headers):
    configure()
    set_vector_store_override(_CountingStore())
    response = await _get(headers)
    assert response.status_code == 401
    assert response.content == b""


async def test_right_bearer_is_200(configure):
    configure()
    set_vector_store_override(_CountingStore())
    assert (await _get()).status_code == 200


# --- /health/ready unaffected (AC-6) -------------------------------------------


def test_health_ready_makes_no_store_call_with_the_route_registered(configure, mocker):
    from starlette.testclient import TestClient

    from nextcloud_mcp_server.app import get_app

    configure()
    store = _CountingStore()
    set_vector_store_override(store)
    factory = mocker.patch.object(
        qdrant_client_mod,
        "get_qdrant_client",
        side_effect=AssertionError("get_qdrant_client"),
    )
    app = get_app()
    assert PATH in {getattr(r, "path", None) for r in app.routes}

    response = TestClient(app).get("/health/ready")

    assert response.status_code in (200, 503), response.text
    assert store.calls == []
    factory.assert_not_called()


# --- the limit holds for a blocking Lance read (AC-13) -------------------------


async def test_blocking_lance_read_is_abandoned_at_the_limit(
    configure, monkeypatch, tmp_path
):
    configure(VECTOR_BACKEND="lance", LANCE_TABLE_URI=str(tmp_path))
    store = await _lance_store(tmp_path)
    monkeypatch.setattr(lance_mod, "_store", store)
    monkeypatch.setattr(status_mod, "READ_LIMIT_SECONDS", 0.3)
    monkeypatch.setattr(store, "_get_metadata", lambda: time.sleep(3))

    started = time.monotonic()
    body = (await _get()).json()
    elapsed = time.monotonic() - started

    assert body["read"] == "timeout"
    assert elapsed < 0.3 + 1.0  # well before the 3 s read ends


async def test_held_store_lock_does_not_delay_the_request(
    configure, monkeypatch, tmp_path
):
    configure(VECTOR_BACKEND="lance", LANCE_TABLE_URI=str(tmp_path))
    monkeypatch.setattr(lance_mod, "_store", await _lance_store(tmp_path))
    monkeypatch.setattr(status_mod, "READ_LIMIT_SECONDS", 0.5)

    async with lance_mod._store_lock:
        started = time.monotonic()
        body = (await _get()).json()
        elapsed = time.monotonic() - started

    assert body["read"] == "ok"
    assert elapsed < 0.5 + 1.0
