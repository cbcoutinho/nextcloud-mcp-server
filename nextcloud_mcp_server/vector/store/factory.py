"""The backend-neutral store factory (ADR-047).

Callers get their ``VectorStore`` here, never from ``vector.store.qdrant``
directly, so the backend ``VECTOR_BACKEND`` names can change without touching
them. The store implementation is imported inside the functions, so importing
this module pulls in no store client library
(``tests/unit/test_core_import_boundary.py``).
"""

from __future__ import annotations

from nextcloud_mcp_server.vector.store.protocol import VectorStore

_override: VectorStore | None = None


async def get_vector_store() -> VectorStore:
    """The configured store for ``VECTOR_BACKEND``, over the configured
    collection. A store set with :func:`set_vector_store_override` wins."""
    if _override is not None:
        return _override
    from nextcloud_mcp_server.config import get_settings  # noqa: PLC0415

    backend = get_settings().vector_backend
    if backend == "qdrant":
        from nextcloud_mcp_server.vector.store.qdrant import (  # noqa: PLC0415 -- lazy: no store library on import
            get_qdrant_store,
        )

        return await get_qdrant_store()
    raise ValueError(f"Unknown VECTOR_BACKEND: {backend!r}")


def image_vector_ready() -> bool:
    """True when the configured store can store and search image embeddings."""
    from nextcloud_mcp_server.vector.store.qdrant import (  # noqa: PLC0415
        image_vector_ready as _qdrant_image_vector_ready,
    )

    return _qdrant_image_vector_ready()


def set_vector_store_override(store: VectorStore | None) -> None:
    """Make :func:`get_vector_store` return ``store`` (``None`` resets it).

    For tests: put a fake or in-memory store in place of the configured one.
    """
    global _override
    _override = store


__all__ = ["get_vector_store", "image_vector_ready", "set_vector_store_override"]
