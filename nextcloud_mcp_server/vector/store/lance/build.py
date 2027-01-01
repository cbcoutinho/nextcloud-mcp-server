"""The index build of ``nextcloud-mcp-server vector-store build-index`` (ADR-047 §8).

A short-lived process of its own: an index build on a large table takes more
memory than the server has. It opens the existing table directly (never
``ensure_ready``), so it needs neither the embedding provider nor the BM25
service, creates no table and preloads nothing. It takes no lock a server's
write waits on: Lance rebases its index commit over the server's commits.
"""

from __future__ import annotations

import logging
import os

from lance.commit import CommitConflictError

from nextcloud_mcp_server import lance_settings as lance_options
from nextcloud_mcp_server.config import Settings
from nextcloud_mcp_server.vector.store.lance.store import (
    LanceVectorStore,
    check_primary_key,
    is_commit_conflict,
)

logger = logging.getLogger(__name__)

TEXT = "text"
VECTOR = "vector"
VECTOR_ATTEMPTS = 3


IO_BUFFER_ENV = "LANCE_DEFAULT_IO_BUFFER_SIZE"
COMMAND_IO_BUFFER_BYTES = 256 * 1024 * 1024


def default_io_buffer() -> None:
    """Give this command's process a 256 MiB Lance I/O buffer, unless set.

    Lance reads ``LANCE_DEFAULT_IO_BUFFER_SIZE`` once per process, at its
    first read (a lazily initialised static), and its default of 2 GiB is
    used by scans and compaction. So this must run before the command opens
    the table; a later change has no effect in the same process. A value the
    operator set is kept. The ``vector-store maintain`` and ``build-index``
    commands call it, and so does the one process that runs the upkeep and
    the in-process schedule (``maintenance.default_io_buffer_here``: the
    worker with ``INGEST_QUEUE=postgres``, else the API server), where it
    also applies to that process's searches. Other processes keep Lance's
    default.
    """
    os.environ.setdefault(IO_BUFFER_ENV, str(COMMAND_IO_BUFFER_BYTES))


IO_THREADS_ENV = "LANCE_IO_THREADS"
COMMAND_IO_THREADS = 8


def default_io_threads() -> str:
    """Give this command's process 8 parallel Lance reads, unless set; the value.

    Only the ``vector-store maintain`` and ``build-index`` commands call it.
    With Lance's default (64 on object storage) and 4096 partitions, the
    vector build on 10 million rows hung in every run measured; with 8 it
    finished every time. That is a workaround, not a root-cause fix. Lance
    reads the variable on every call, so the server and worker keep Lance's
    default: there it would also limit searches. A value the operator set is
    kept; one that is not a positive integer raises ``ValueError`` (Lance
    would panic on it, or clamp 0 to 1 without a word).
    """
    value = os.environ.get(IO_THREADS_ENV)
    if value is None:
        os.environ[IO_THREADS_ENV] = str(COMMAND_IO_THREADS)
        return str(COMMAND_IO_THREADS)
    text = value.strip()
    if not text.isdigit() or int(text) < 1:
        raise ValueError(f"{IO_THREADS_ENV} must be a positive integer; got {value!r}")
    return value


class BuildError(RuntimeError):
    """A build that failed; the message says what failed and what to do."""


def _lost_to_concurrent_change(attempts: int | None = None) -> BuildError:
    tries = f" after {attempts} attempts" if attempts else ""
    return BuildError(
        "The index build lost to a concurrent change of the table (for example "
        f"a compaction){tries}; run the command again"
    )


def open_table(settings: Settings) -> LanceVectorStore:
    """The store over the existing configured table, checked for a build.

    The commit method is resolved as the server resolves it (``LANCE_COMMIT``,
    the recorded method, the registry row and ``LANCE_VERSION_STORE_DSN``), so
    a ``postgres`` table opens through its commit store. Nothing is created:
    no table, and no registry row declared or retired. The dense width comes
    from the table's ``dense`` column. Raises ``BuildError`` when there is no
    table, and ``CommitMethodMismatch``, ``PrimaryKeyMissing`` or the
    missing-version-store ``ValueError`` from the store's own checks.
    """
    from nextcloud_mcp_server.vector.store.lance import (  # noqa: PLC0415
        _commit_store,
    )

    uri = settings.lance_table_uri or ""
    storage: dict[str, str] = {}
    if lance_options.is_s3(uri):
        storage = lance_options.storage_options(settings.lance_s3_settings())
    store = LanceVectorStore(
        uri,
        settings.get_collection_name(),
        bm25_params=None,
        exact_scan_max_rows=settings.lance_exact_scan_max_rows,
        nprobes=settings.lance_nprobes,
        vector_index_type=settings.lance_vector_index_type,
        vector_index_partitions=settings.lance_vector_index_partitions,
        vector_index_num_bits=settings.lance_vector_index_num_bits,
        vector_index_sample_rate=settings.lance_vector_index_sample_rate,
        storage_options=storage,
        index_cache_size_bytes=settings.lance_index_cache_size_bytes,
        metadata_cache_size_bytes=settings.lance_metadata_cache_size_bytes,
        commit_mode=settings.lance_commit,
        commit_store=_commit_store(settings, uri, storage),
    )
    ds = store._resolve_existing(retire=False)
    if ds is None:
        raise BuildError(
            f"Lance table {store.collection!r} does not exist under "
            "LANCE_TABLE_URI; start the server once to create it, then run "
            "the command again"
        )
    check_primary_key(ds, store.collection)
    store._check_writable(ds)
    store.dense_dimension = ds.schema.field("dense").type.list_size
    return store


def vector_rows_needed(store: LanceVectorStore, rows: int) -> int:
    """Rows with a dense vector needed to train the vector index.

    The partition count ``build_vector_index`` uses for a table of ``rows``
    rows, and for a ``PQ`` type at least ``2 ** num_bits`` (one row per code).
    """
    partitions = store.vector_index_partitions
    if lance_options.is_auto(partitions):
        partitions = lance_options.auto_partitions(rows)
    needed = int(partitions)
    if store.vector_index_type.endswith("PQ"):
        needed = max(needed, 2**store.vector_index_num_bits)
    return needed


def vector_shortfall(store: LanceVectorStore) -> str | None:
    """Why the table is too small to train the vector index, or None."""
    ds = store._ds()
    with_vector = ds.count_rows("dense IS NOT NULL")
    needed = vector_rows_needed(store, ds.count_rows())
    if with_vector >= needed:
        return None
    return (
        f"Vector index skipped: Lance table {store.collection!r} has "
        f"{with_vector} rows with a dense vector, and "
        f"{store.vector_index_type} needs {needed} to train "
        "(LANCE_VECTOR_INDEX_PARTITIONS, LANCE_VECTOR_INDEX_NUM_BITS)"
    )


def build_text(store: LanceVectorStore) -> list[str]:
    """Build the scalar and full-text indexes the table lacks; their columns."""
    ds = store._ds()
    missing = store.missing_indexes(ds)
    if not missing:
        logger.info(
            "Lance table %r has every scalar and full-text index; nothing to build",
            store.collection,
        )
        return []
    try:
        store._ensure_indexes(ds)  # retries CommitConflictError itself
    except Exception as exc:
        if is_commit_conflict(exc) or isinstance(exc, CommitConflictError):
            raise _lost_to_concurrent_change() from exc
        raise
    logger.info(
        "Lance table %r: built the indexes on %s", store.collection, ", ".join(missing)
    )
    return missing


def build_vector(store: LanceVectorStore, attempts: int = VECTOR_ATTEMPTS) -> None:
    """Build (replace) the dense vector index, retrying a commit conflict.

    Each attempt opens the latest table version (``build_vector_index``).
    """
    for attempt in range(1, attempts + 1):
        try:
            store.build_vector_index()
        except Exception as exc:
            if isinstance(exc, CommitConflictError) and not exc.retryable:
                # Lost to a concurrent change, and a repeat would lose again.
                raise _lost_to_concurrent_change(attempt) from exc
            if not is_commit_conflict(exc):
                raise
            logger.warning(
                "Lance vector index commit conflicted with a concurrent change "
                "(attempt %d of %d)",
                attempt,
                attempts,
            )
            continue
        logger.info("Lance table %r: built the vector index", store.collection)
        return
    raise _lost_to_concurrent_change(attempts)


def run(store: LanceVectorStore, only: str | None) -> None:
    """Build the requested indexes; ``BuildError`` on a failure."""
    if only in (None, TEXT):
        build_text(store)
    if only not in (None, VECTOR):
        return
    reason = vector_shortfall(store)
    if reason is not None:
        if only == VECTOR:
            raise BuildError(reason)
        logger.warning(reason)
        return
    build_vector(store)


__all__ = [
    "TEXT",
    "VECTOR",
    "VECTOR_ATTEMPTS",
    "COMMAND_IO_BUFFER_BYTES",
    "IO_BUFFER_ENV",
    "BuildError",
    "build_text",
    "default_io_buffer",
    "build_vector",
    "is_commit_conflict",
    "open_table",
    "run",
    "vector_rows_needed",
    "vector_shortfall",
]
