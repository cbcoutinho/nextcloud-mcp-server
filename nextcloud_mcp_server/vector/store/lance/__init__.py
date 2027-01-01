"""The Lance vector store on a local folder (ADR-047).

Imported only when ``VECTOR_BACKEND=lance``, by the store factory: importing
it needs the ``lance`` extra (``pylance``).
"""

# ruff: noqa: E402 -- lance_logs.install() runs before the store imports
from __future__ import annotations

import logging

import anyio

from nextcloud_mcp_server.observability import lance_logs

# Before the first ``import lance`` (in .store): Lance's log lines go through
# Python logging, in the process's LOG_FORMAT.
lance_logs.install()

from nextcloud_mcp_server import lance_settings as lance_options
from nextcloud_mcp_server.config import get_settings
from nextcloud_mcp_server.vector.store.lance import probe
from nextcloud_mcp_server.vector.store.lance.keyword import (
    Bm25Params,
    Bm25ParamsUnavailable,
    bm25_params_of,
    keyword_tokens,
    recover_counts,
)
from nextcloud_mcp_server.vector.store.lance.store import (
    COMMIT_METHOD,
    COMMIT_METHOD_CONDITIONAL,
    COMMIT_METHOD_KEY,
    LANCE_CAPABILITIES,
    PAYLOAD_FORMAT,
    PAYLOAD_FORMAT_KEY,
    PRIMARY_KEY_METADATA,
    TYPED_FIELDS,
    CommitMethodMismatch,
    LanceVectorStore,
    PayloadFormatMismatch,
    PrimaryKeyMissing,
    table_location,
)

logger = logging.getLogger(__name__)

_store: LanceVectorStore | None = None
_image_vector_ready = False
_store_lock = anyio.Lock()


async def _image_width() -> int | None:
    """The confirmed image model's width, or None (ADR-042)."""
    from nextcloud_mcp_server.providers import get_provider  # noqa: PLC0415

    if get_settings().image_embedding_model is None:
        return None
    try:
        provider = get_provider()
        if await provider.confirm_image_embeddings():
            return provider.get_image_dimension() or None
    except Exception:  # noqa: BLE001 -- an optional feature never stops startup
        logger.warning("image model confirmation failed", exc_info=True)
    return None


def opened_lance_store() -> LanceVectorStore | None:
    """The store this process has already opened, else None.

    Takes no lock and builds nothing, like :func:`preload_state`.
    """
    return _store


async def get_lance_store(*, preload: bool = True) -> LanceVectorStore:
    """The store over the configured collection, created on first use.

    ``preload=False`` opens the store (all startup checks run) without the
    index preload: the ingest worker only writes, so it never loads indexes
    into its session cache. It only matters on the call that creates the store.
    """
    if _store is not None:
        return _store
    # Concurrent first calls build one store: each store has its own write
    # lock, so two stores in one process would not serialise their writes.
    async with _store_lock:
        if _store is not None:
            return _store
        return await _create_store(preload=preload)


async def _create_store(*, preload: bool = True) -> LanceVectorStore:
    global _store, _image_vector_ready
    from nextcloud_mcp_server.providers import get_provider  # noqa: PLC0415
    from nextcloud_mcp_server.providers.bm25 import get_bm25_service  # noqa: PLC0415

    settings = get_settings()
    try:
        params: Bm25Params | None = bm25_params_of(await get_bm25_service())
    except Bm25ParamsUnavailable:
        params = None  # ensure_ready fails with the reason
    provider = get_provider()
    if hasattr(provider, "_detect_dimension"):
        await provider._detect_dimension()  # type: ignore[attr-defined]  # ty: ignore[not-callable]
    width = await _image_width()
    uri = settings.lance_table_uri or ""
    storage: dict[str, str] = {}
    run_probe = None
    if lance_options.is_s3(uri):
        s3 = settings.lance_s3_settings()
        storage = lance_options.storage_options(s3)
        table_uri = f"{uri.strip().rstrip('/')}/{settings.get_collection_name()}.lance"

        def run_probe() -> object:
            return probe.probe(table_uri, probe.make_client(s3))

    commit_store = _commit_store(settings, uri, storage)
    store = LanceVectorStore(
        settings.lance_table_uri or "",
        settings.get_collection_name(),
        bm25_params=params,
        dense_dimension=provider.get_dimension(),
        image_dimension=width,
        exact_scan_max_rows=settings.lance_exact_scan_max_rows,
        nprobes=settings.lance_nprobes,
        vector_index_type=settings.lance_vector_index_type,
        vector_index_partitions=settings.lance_vector_index_partitions,
        vector_index_num_bits=settings.lance_vector_index_num_bits,
        vector_index_sample_rate=settings.lance_vector_index_sample_rate,
        storage_options=storage,
        index_cache_size_bytes=settings.lance_index_cache_size_bytes,
        metadata_cache_size_bytes=settings.lance_metadata_cache_size_bytes,
        search_candidates=settings.lance_search_candidates,
        commit_mode=settings.lance_commit,
        probe=run_probe,
        write_batch_max_rows=settings.lance_write_batch_max_rows,
        write_conflict_rounds=settings.lance_write_conflict_rounds,
        commit_store=commit_store,
        write_retry_timeout_seconds=float(settings.lance_write_retry_timeout_seconds),
        write_max_wait_seconds=float(settings.lance_write_max_wait_seconds()),
        write_min_rows=settings.lance_write_min_rows,
        write_queue_max_rows=settings.lance_write_queue_max_rows,
        payload_rewrite_max_rows=settings.lance_payload_rewrite_max_rows_value(),
    )
    await store.ensure_ready()
    # In the background: the server answers while the indexes load, and
    # /health/ready reports "not ready" until preload_state leaves "pending".
    # Only the API server preloads; the ingest worker never searches.
    if preload:
        store.start_preload(settings.lance_preload_timeout_seconds)
        # Warms indexes another process builds or updates later (ADR-047 §13).
        store.start_index_watcher(settings.lance_index_watch_seconds)
    _image_vector_ready = width is not None
    _store = store
    return store


def _commit_store(settings, uri: str, storage: dict[str, str]):
    """The Postgres commit store when a version store is set, else None.

    With ``LANCE_COMMIT=postgres`` a missing psycopg stops startup naming
    the ``postgres`` extra; with ``auto`` the store then has no commit store.
    """
    from nextcloud_mcp_server.vector.store.lance import (  # noqa: PLC0415
        commit_store as cs,
    )

    dsn = settings.lance_version_store_url()
    if dsn is None:
        return None
    try:
        connect = cs.psycopg_connect(dsn)
    except cs.VersionStoreError:
        if settings.lance_commit == "postgres":
            raise
        logger.warning("psycopg is not installed: Lance has no commit store")
        return None
    location = table_location(uri, settings.get_collection_name())
    s3 = settings.lance_s3_settings() if lance_options.is_s3(uri) else None
    return cs.PostgresNamespace(
        connect,
        location,
        storage_options=storage,
        storage=cs.storage_for(location, s3),
    )


def preload_state() -> str | None:
    """The store's preload state, or None before the store exists.

    In memory only: ``/health/ready`` reads it and makes no store call.
    """
    return _store.preload_state if _store is not None else None


def image_vector_ready() -> bool:
    """True when the table has an ``image`` column for the confirmed model.

    Storage only: Lance does not search image vectors
    (``capabilities.image_search`` is False).
    """
    return _image_vector_ready


__all__ = [
    "COMMIT_METHOD",
    "COMMIT_METHOD_CONDITIONAL",
    "COMMIT_METHOD_KEY",
    "LANCE_CAPABILITIES",
    "PAYLOAD_FORMAT",
    "PAYLOAD_FORMAT_KEY",
    "PRIMARY_KEY_METADATA",
    "TYPED_FIELDS",
    "Bm25Params",
    "Bm25ParamsUnavailable",
    "CommitMethodMismatch",
    "LanceVectorStore",
    "PayloadFormatMismatch",
    "PrimaryKeyMissing",
    "bm25_params_of",
    "get_lance_store",
    "opened_lance_store",
    "image_vector_ready",
    "preload_state",
    "keyword_tokens",
    "recover_counts",
]
