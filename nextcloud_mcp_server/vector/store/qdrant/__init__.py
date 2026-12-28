"""The Qdrant vector store (ADR-047). The only home of ``qdrant_client``
imports once the not-yet-migrated modules have moved (Parts 1b and 1c)."""

from nextcloud_mcp_server.config import get_settings
from nextcloud_mcp_server.vector.qdrant_client import (
    get_qdrant_client,
    image_vector_ready,
)
from nextcloud_mcp_server.vector.store.qdrant.store import (
    QDRANT_CAPABILITIES,
    QdrantVectorStore,
    to_qdrant_condition,
    to_qdrant_filter,
)


async def get_qdrant_store() -> QdrantVectorStore:
    """The store over the configured collection, built on the server's
    shared, provisioned client (``vector.qdrant_client.get_qdrant_client``)."""
    settings = get_settings()
    return QdrantVectorStore(
        await get_qdrant_client(),
        settings.get_collection_name(),
        dense_dimension=None,
        exact_match_index=settings.exact_match_index_enabled,
    )


__all__ = [
    "QDRANT_CAPABILITIES",
    "QdrantVectorStore",
    "get_qdrant_store",
    "image_vector_ready",
    "to_qdrant_condition",
    "to_qdrant_filter",
]
