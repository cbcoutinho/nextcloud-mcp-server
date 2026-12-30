"""``opened_vector_store()`` returns a store without building one (Deck #2699)."""

from __future__ import annotations

from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import pytest
from qdrant_client import AsyncQdrantClient

from nextcloud_mcp_server.vector.store import factory
from nextcloud_mcp_server.vector.store import lance as lance_mod
from nextcloud_mcp_server.vector.store.qdrant import QdrantVectorStore
from nextcloud_mcp_server.vector.store.qdrant import client as qdrant_client_mod

pytestmark = pytest.mark.unit


class _Lock:
    """A lock that fails the test when anything takes it."""

    async def __aenter__(self):
        raise AssertionError("lock taken")

    async def __aexit__(self, *exc):
        return False

    def acquire(self, *a, **k):
        raise AssertionError("lock taken")


@pytest.fixture
def guarded(monkeypatch):
    """No opened store; factories and locks fail when used."""
    monkeypatch.setattr(qdrant_client_mod, "_qdrant_client", None)
    monkeypatch.setattr(lance_mod, "_store", None)
    monkeypatch.setattr(qdrant_client_mod, "_qdrant_init_lock", _Lock())
    monkeypatch.setattr(lance_mod, "_store_lock", _Lock())
    mocks = {
        "get_qdrant_client": AsyncMock(side_effect=AssertionError("client")),
        "get_lance_store": AsyncMock(side_effect=AssertionError("lance")),
    }
    monkeypatch.setattr(
        qdrant_client_mod, "get_qdrant_client", mocks["get_qdrant_client"]
    )
    monkeypatch.setattr(lance_mod, "get_lance_store", mocks["get_lance_store"])
    factory.set_vector_store_override(None)
    yield mocks
    factory.set_vector_store_override(None)


def _backend(monkeypatch, backend: str) -> None:
    settings = SimpleNamespace(
        vector_backend=backend,
        get_collection_name=lambda: "invented_collection",
        exact_match_index_enabled=True,
    )
    monkeypatch.setattr("nextcloud_mcp_server.config.get_settings", lambda: settings)
    monkeypatch.setattr(
        "nextcloud_mcp_server.vector.store.qdrant.get_settings", lambda: settings
    )


def test_override_wins(guarded):
    fake = MagicMock()
    factory.set_vector_store_override(fake)
    assert factory.opened_vector_store() is fake


@pytest.mark.parametrize("backend", ["qdrant", "lance"])
def test_none_before_a_store_was_opened(guarded, monkeypatch, backend):
    _backend(monkeypatch, backend)
    assert factory.opened_vector_store() is None
    for mock in guarded.values():
        mock.assert_not_called()


def test_qdrant_store_over_the_assigned_client(guarded, monkeypatch):
    _backend(monkeypatch, "qdrant")
    client = AsyncQdrantClient(location=":memory:")
    monkeypatch.setattr(qdrant_client_mod, "_qdrant_client", client)

    store = factory.opened_vector_store()

    assert isinstance(store, QdrantVectorStore)
    assert store.client is client
    assert store.collection == "invented_collection"
    for mock in guarded.values():
        mock.assert_not_called()


def test_lance_opened_store_is_returned(guarded, monkeypatch):
    _backend(monkeypatch, "lance")
    opened = MagicMock()
    monkeypatch.setattr(lance_mod, "_store", opened)

    assert factory.opened_vector_store() is opened
    for mock in guarded.values():
        mock.assert_not_called()
