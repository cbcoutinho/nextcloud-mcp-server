"""The Qdrant vector store (ADR-047), the only home of ``qdrant_client``
imports. ``client`` provisions the shared client; ``store`` maps the protocol."""

from nextcloud_mcp_server.config import get_settings
from nextcloud_mcp_server.vector.store.qdrant import client as _client
from nextcloud_mcp_server.vector.store.qdrant.client import (
    get_qdrant_client,
    image_vector_ready,
)
from nextcloud_mcp_server.vector.store.qdrant.store import (
    QDRANT_CAPABILITIES,
    QdrantVectorStore,
    to_qdrant_condition,
    to_qdrant_filter,
)


def _store_over(client) -> QdrantVectorStore:
    settings = get_settings()
    return QdrantVectorStore(
        client,
        settings.get_collection_name(),
        dense_dimension=None,
        exact_match_index=settings.exact_match_index_enabled,
    )


async def get_qdrant_store() -> QdrantVectorStore:
    """The store over the configured collection, built on the server's
    shared, provisioned client (``client.get_qdrant_client``)."""
    return _store_over(await get_qdrant_client())


def opened_qdrant_store() -> QdrantVectorStore | None:
    """A store over the shared client when it is already assigned, else None.

    Never builds the client and never runs ``ensure_ready``: no lock, no I/O.
    """
    client = _client.opened_qdrant_client()
    return None if client is None else _store_over(client)


__all__ = [
    "QDRANT_CAPABILITIES",
    "QdrantVectorStore",
    "get_qdrant_store",
    "image_vector_ready",
    "opened_qdrant_store",
    "to_qdrant_condition",
    "to_qdrant_filter",
]
