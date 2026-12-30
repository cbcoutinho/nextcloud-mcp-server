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
    if backend == "lance":
        try:
            from nextcloud_mcp_server.vector.store.lance import (  # noqa: PLC0415 -- lazy: no store library on import
                get_lance_store,
            )
        except ImportError as exc:
            raise RuntimeError(
                "VECTOR_BACKEND=lance needs the 'lance' extra: install "
                "nextcloud-mcp-server[lance]"
            ) from exc
        return await get_lance_store()
    raise ValueError(f"Unknown VECTOR_BACKEND: {backend!r}")


def opened_vector_store() -> VectorStore | None:
    """The store this process has already opened, without building one.

    Returns the :func:`set_vector_store_override` store when set, else the
    configured backend's opened store, else None. Takes no store or init lock
    and does no I/O, so a status read never creates a client, collection or
    table (Deck #2699).
    """
    if _override is not None:
        return _override
    from nextcloud_mcp_server.config import get_settings  # noqa: PLC0415

    backend = get_settings().vector_backend
    if backend == "qdrant":
        from nextcloud_mcp_server.vector.store.qdrant import (  # noqa: PLC0415 -- lazy: no store library on import
            opened_qdrant_store,
        )

        return opened_qdrant_store()
    if backend == "lance":
        try:
            from nextcloud_mcp_server.vector.store.lance import (  # noqa: PLC0415 -- lazy: no store library on import
                opened_lance_store,
            )
        except ImportError:
            return None
        return opened_lance_store()
    return None


def image_vector_ready() -> bool:
    """True when the configured store can store image embeddings (ingest).

    Search callers also check ``capabilities.image_search``: Lance stores
    image vectors but does not search them.
    """
    from nextcloud_mcp_server.config import get_settings  # noqa: PLC0415

    if get_settings().vector_backend == "lance":
        from nextcloud_mcp_server.vector.store.lance import (  # noqa: PLC0415
            image_vector_ready as _lance_image_vector_ready,
        )

        return _lance_image_vector_ready()
    from nextcloud_mcp_server.vector.store.qdrant import (  # noqa: PLC0415
        image_vector_ready as _qdrant_image_vector_ready,
    )

    return _qdrant_image_vector_ready()


# Whether each backend searches image vectors (``Capabilities.image_search``),
# known without importing the store library.
_IMAGE_SEARCH = {"qdrant": True, "lance": False}


def image_search_ready() -> bool:
    """True when the configured store stores image vectors *and* searches them.

    Lance stores image vectors but never searches them, so a default hybrid
    search on Lance stays text-only.
    """
    if _override is not None:
        searches = _override.capabilities.image_search
    else:
        from nextcloud_mcp_server.config import get_settings  # noqa: PLC0415

        searches = _IMAGE_SEARCH.get(get_settings().vector_backend, False)
    return searches and image_vector_ready()


def set_vector_store_override(store: VectorStore | None) -> None:
    """Make :func:`get_vector_store` return ``store`` (``None`` resets it).

    For tests: put a fake or in-memory store in place of the configured one.
    """
    global _override
    _override = store


__all__ = [
    "get_vector_store",
    "image_search_ready",
    "image_vector_ready",
    "opened_vector_store",
    "set_vector_store_override",
]
