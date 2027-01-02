"""The Lance implementation of ``VectorStore`` on a local folder (ADR-047).

One table per collection at ``<LANCE_TABLE_URI>/<collection>.lance``. Every
store call commits at once (no batching across calls); ``update_payloads``
commits once per distinct set of changed fields among its id-selected
updates, plus once per filter-selected update.

Columns: ``id`` (an encoded string that keeps int and string ids apart and
in Qdrant's order), ``dense`` (nullable fixed-size), ``sparse_indices`` /
``sparse_values``, ``image`` (nullable, when the image model is confirmed),
one column per field in :data:`TYPED_FIELDS`, ``excerpt``, ``file_path``,
``keyword`` (see :mod:`.keyword`) and ``payload`` (the whole payload except
``excerpt`` as canonical JSON, ``PAYLOAD_FORMAT``; reads rebuild a payload
from ``payload`` and ``excerpt`` only, and the typed columns, kept for
filters and indexes, always equal it). Typed scalar fields hold the JSON text of their value, so
ints, strings and bools round-trip with their type; list fields hold a list
of JSON texts.

The collection metadata lives in the table's schema metadata rather than in
a marker row, so no marker ever appears in a read, a count or a search.
"""

from __future__ import annotations

import contextvars
import dataclasses
import json
import logging
import math
import re
import threading
import time
from collections import OrderedDict
from collections.abc import AsyncGenerator, Callable, Generator, Iterable, Sequence
from contextlib import contextmanager
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any, Literal, NamedTuple

import anyio
import anyio.to_thread
import lance
import pyarrow as pa
from lance.commit import CommitConflictError
from lance.query import (
    FullTextOperator,
    MatchQuery,
    PhraseQuery,
)
from opentelemetry import trace
from opentelemetry.trace import Status, StatusCode

from nextcloud_mcp_server import build_watchdog
from nextcloud_mcp_server import lance_settings as lance_options
from nextcloud_mcp_server.observability import metrics, tracing
from nextcloud_mcp_server.observability.tracing import trace_operation
from nextcloud_mcp_server.vector.store.lance import probe as probe_mod
from nextcloud_mcp_server.vector.store.lance import writer as batching
from nextcloud_mcp_server.vector.store.lance.commit_store import (
    ClaimLost,
    VersionStoreError,
)
from nextcloud_mcp_server.vector.store.lance.keyword import (
    Bm25Params,
    keyword_tokens,
)
from nextcloud_mcp_server.vector.store.spans import sibling_store_spans, store_call
from nextcloud_mcp_server.vector.store.types import (
    And,
    AnyOf,
    Capabilities,
    ChunkId,
    ChunkPage,
    ChunkRecord,
    DocumentWriteResult,
    Eq,
    Filter,
    Fusion,
    Grouping,
    IsEmpty,
    KeywordRanking,
    Not,
    Or,
    PayloadUpdate,
    Phrase,
    Range,
    ReadAfterWrite,
    SearchHit,
    SearchRequest,
    SearchResult,
    SparseVector,
    StoreStats,
    TextMatch,
    UnsupportedByStore,
)

logger = logging.getLogger(__name__)


def _index_identity(idx: Any) -> tuple[str, ...]:
    """An index's name plus its segment UUIDs: changes on a build or update."""
    return (idx.name, *(str(getattr(s, "uuid", "")) for s in idx.segments))


class _Fit(NamedTuple):
    """One index in the fit plan: its estimate, the sum of the estimates
    accepted before it, and whether it fits (ADR-047 §13)."""

    field: str
    want: str
    idx: Any
    estimate: int | None
    total: int
    accepted: bool

    @property
    def label(self) -> str:
        return f"{self.field} ({self.want})"


def _index_disk_size(idx: Any) -> int | None:
    """``total_size_bytes``, else the sum of the segments' ``size_bytes``."""
    total = getattr(idx, "total_size_bytes", None)
    if total is not None:
        return int(total)
    sizes = [getattr(s, "size_bytes", None) for s in idx.segments]
    if not sizes or any(v is None for v in sizes):
        return None
    return sum(int(v) for v in sizes if v is not None)


# Entries of the allowed-row count cache (ADR-047 §13). A constant, not a
# setting: each entry is two ints and a filter string.
_ALLOWED_COUNT_CACHE_SIZE = 256

# The commit method recorded in every table's schema metadata at creation.
# Writes to a table that records no method, or another one, are refused.
COMMIT_METHOD_KEY = "nextcloud_mcp.commit_method"
COMMIT_METHOD_CONDITIONAL = "conditional"
COMMIT_METHOD_POSTGRES = "postgres"
COMMIT_METHOD = (COMMIT_METHOD_KEY, COMMIT_METHOD_CONDITIONAL)
# The random id of a ``postgres`` table's registry row (commit_store).
TABLE_ID_KEY = "nextcloud_mcp.table_id"

_METADATA_KEY = "nextcloud_mcp.collection_metadata"

# The layout of the ``payload`` column, recorded at creation (ADR-047 §8):
# the whole payload as canonical JSON except ``excerpt``, which lives only in
# its own column. A table that records no format, or another one, is refused.
PAYLOAD_FORMAT_KEY = "nextcloud_mcp.payload_format"
PAYLOAD_FORMAT = "json-without-excerpt-v1"
# The one typed field ``payload`` never holds.
EXCERPT = "excerpt"

# Lance's primary-key marker on the ``id`` field. Without it, two writers that
# ``merge_insert`` the same new id at once both insert it, and the id is
# stored twice with no error. With it, the second commit conflicts, Lance
# replays it on the newer version, and the replay updates the row instead.
PRIMARY_KEY_METADATA = "lance-schema:unenforced-primary-key"
_PRIMARY_KEY = {PRIMARY_KEY_METADATA: "true"}

# Filtered payload fields with a typed column (JSON text of the value).
LIST_FIELDS: tuple[str, ...] = ("acl_principals", "folder_ancestors")
SCALAR_FIELDS: tuple[str, ...] = (
    "doc_id",
    "user_id",
    "owner_id",
    "doc_type",
    "vector_kind",
    "image_skipped_reason",
    "image_only",
    "image_pending",
    "is_placeholder",
    "dead_letter",
    "chunk_index",
    "chunk_start_offset",
    "chunk_end_offset",
    "modified_at",
    "etag",
    "index_mode",
    # The payload backfill filters on IsEmpty(key) for its default keys.
    "processor_version",
    "pipeline_tier",
    "embedding_identity",
)
# Plain-text columns with a full-text index.
TEXT_FIELDS: tuple[str, ...] = ("excerpt", "file_path")
TYPED_FIELDS: tuple[str, ...] = SCALAR_FIELDS + LIST_FIELDS + TEXT_FIELDS
"""Every payload field a filter may name on Lance (Q-4 A)."""
INDEXED_PAYLOAD_FIELDS: frozenset[str] = frozenset(TYPED_FIELDS)
"""Payload fields whose column has a scalar or full-text index. An in-place
column patch of one takes every fragment it touches out of that index
(Lance v15.0.0 ``rewritten_physical_columns``, ADR-047 §11)."""

VECTOR_INDEX_TYPES = lance_options.VECTOR_INDEX_TYPES

# pylance 15.0.0 raises DatasetNotFound (an object-store NotFound on the
# manifest) as a ValueError with this message; every other open error
# (permission, login, network, corrupt manifest) has another class or text.
_NOT_FOUND = re.compile(r"^Dataset at path .* was not found")

LANCE_CAPABILITIES = Capabilities(
    keyword_ranking=KeywordRanking.FULL_TEXT,
    fusions=frozenset({Fusion.RRF}),
    image_vectors=True,
    grouping=Grouping.CLIENT,
    read_after_write=ReadAfterWrite.AFTER_REFRESH,
    image_search=False,
    combined_cleanup_delete=True,
)

_RESERVED = {"id", "dense", "sparse_indices", "sparse_values", "image", "keyword"}


class CommitMethodMismatch(RuntimeError):
    """The table does not record the commit method this store writes with."""


class PayloadFormatMismatch(RuntimeError):
    """The table does not record the payload format this store reads."""


def _notify_upkeep() -> None:
    from nextcloud_mcp_server.vector.store.lance import (  # noqa: PLC0415
        maintenance,
    )

    maintenance.notify_commit()


PAYLOAD_PIECES_MAX = 10
"""Most pieces one payload step is rewritten in (ADR-047 §11). A step that
needs more is patched in place as one commit plus one list-index update: a
piece took 80 to 130 s at 1 million chunks (2027-01-01), so 10 pieces already
take about 15 minutes. A judgement, not a measurement."""


@dataclasses.dataclass
class _PayloadWrite:
    """The rows one payload step writes, as computed from its read."""

    table: pa.Table
    changed: frozenset[str]
    docs: list[tuple[str, str]]
    """``(doc_type, doc_id)`` of each row, in table order (the split)."""
    race_check: bool = False
    replayable: bool = False


def _doc_key(payload: dict[str, Any], row_id: str) -> tuple[str, str]:
    """A row's document: its ``doc_type`` and ``doc_id``; a row without them
    is a document of its own."""
    doc_id = payload.get("doc_id")
    if doc_id is None:
        return ("", row_id)
    return (str(payload.get("doc_type") or ""), str(doc_id))


def _notify_list_indexes(changed: Iterable[str], mode: str) -> None:
    """After an in-place payload patch of a list column, ask the upkeep
    runner for one update of the list indexes it invalidated (ADR-047 §11)."""
    columns = [c for c in LIST_FIELDS if c in changed]
    if mode != "auto" or not columns:
        return
    from nextcloud_mcp_server.vector.store.lance import (  # noqa: PLC0415
        maintenance,
    )

    maintenance.request_list_index_update(columns)


def check_payload_format(ds: lance.LanceDataset, collection: str) -> None:
    """Refuse a table whose ``PAYLOAD_FORMAT_KEY`` is missing or differs."""
    recorded = (ds.schema.metadata or {}).get(PAYLOAD_FORMAT_KEY.encode())
    value = recorded.decode() if recorded is not None else None
    if value != PAYLOAD_FORMAT:
        shown = "no payload format" if value is None else f"{value!r}"
        raise PayloadFormatMismatch(
            f"Lance table {collection!r} records {shown} under "
            f"{PAYLOAD_FORMAT_KEY!r}; this store reads only tables that record "
            f"{PAYLOAD_FORMAT!r}. Refusing to use it: recreate the table"
        )


class PrimaryKeyMissing(RuntimeError):
    """The table's ``id`` field does not carry the primary-key metadata."""


def check_primary_key(ds: lance.LanceDataset, collection: str) -> None:
    """Refuse a table whose ``id`` lacks ``PRIMARY_KEY_METADATA`` = true."""
    meta = ds.schema.field("id").metadata or {}
    value = meta.get(PRIMARY_KEY_METADATA.encode())
    if value is None or value.decode().lower() != "true":
        raise PrimaryKeyMissing(
            f"Lance table {collection!r} has no {PRIMARY_KEY_METADATA!r} = "
            "'true' metadata on its 'id' field, so concurrent inserts of the "
            "same new id could both be stored. Refusing to use it: recreate "
            "the table"
        )


class DimensionMismatch(ValueError):
    """A vector column's width differs from the configured model's."""


class WriteRaceError(RuntimeError):
    """A filter-selected payload update gave up: other commits kept landing
    between its read and its commit (``LANCE_WRITE_CONFLICT_ROUNDS``)."""


# The commits and conflicts of the batch being committed in this thread
# (the ``vector_store.lance.batch`` span's counts).
_batch_stats: contextvars.ContextVar[dict[str, int] | None] = contextvars.ContextVar(
    "lance_batch_stats", default=None
)


# Lance 15 counts a few tens of KB per cached IVF_PQ partition beyond the
# codebook and the codes (about 36 KB measured); the allowance keeps the
# estimate at or above Lance's own count (test_lance_narrow_filter.py).
PARTITION_CACHE_ALLOWANCE_BYTES = 64 * 1024


def estimate_index_cache_bytes(stats: Any) -> int | None:
    """Estimate Lance's index cache count for an IVF_PQ index, or ``None``.

    Summed over the segments of ``ds.stats.index_stats(name)``: per partition
    about twice the PQ codebook (2^nbits x dimension x 4 bytes) plus an
    allowance, and per indexed row its code plus an 8-byte row id. ``None``
    when a field is missing (an IVF_FLAT index, or stats of another shape).
    """
    try:
        total = 0
        for seg in stats["segments"]:
            sub = seg["sub_index"]
            nbits = int(sub["nbits"])
            dimension = int(sub["dimension"])
            code_bytes = math.ceil(int(sub["num_sub_vectors"]) * nbits / 8)
            partitions = int(seg["num_partitions"])
            rows = sum(int(p["size"]) for p in seg["partitions"])
            codebook = (2**nbits) * dimension * 4
            total += partitions * (2 * codebook + PARTITION_CACHE_ALLOWANCE_BYTES)
            total += rows * (code_bytes + 8)
        return total
    except (KeyError, TypeError, ValueError):
        return None


def _count(result: Any, key: str) -> int | None:
    """A row count from what ``merge_insert(...).execute()`` or ``delete``
    returned (a dict in pylance), or None."""
    value = result.get(key) if isinstance(result, dict) else getattr(result, key, None)
    return value if isinstance(value, int) else None


@contextmanager
def _commit_span(
    kind: str,
    operations: int,
    rows: int | None,
    split: bool,
    round: int | None,
    piece: int | None = None,
) -> Generator[Any]:
    """The ``vector_store.lance.commit`` span of one Lance commit: counts
    only, and an error status with the exception type (set by the caller),
    never its message."""
    tracer = tracing.get_tracer()
    if tracer is None:
        yield None
        return
    attributes: dict[str, Any] = {
        "vector_store.backend": "lance",
        "vector_store.commit.kind": kind,
        "vector_store.operations": operations,
        "vector_store.commit.split": split,
    }
    if rows is not None:
        attributes["vector_store.rows"] = rows
    if round is not None:
        attributes["vector_store.commit.round"] = round
    if piece is not None:
        attributes["vector_store.commit.piece"] = piece
    with tracer.start_as_current_span(
        "vector_store.lance.commit",
        attributes=attributes,
        record_exception=False,
        set_status_on_exception=False,
    ) as span:
        yield span


def is_commit_conflict(exc: BaseException) -> bool:
    """Whether ``exc`` is a Lance commit conflict that a new read may get
    past. The one check of the store, the upkeep and maintenance
    (``maintenance``) and the index build (``build``):

    - ``CommitConflictError`` from a commit handler, by its ``retryable``
      flag;
    - an ``OSError`` saying "Too many concurrent writers": pylance 15 raises
      it once a call's own conflict retries are spent (``compact_files`` and
      ``optimize_indices`` included);
    - an ``OSError`` naming a conflict: Lance's retryable or incompatible
      commit conflict ("Retryable commit conflict for version …").
    """
    if isinstance(exc, CommitConflictError):
        return exc.retryable
    if not isinstance(exc, OSError):
        return False
    text = str(exc)
    return "Too many concurrent writers" in text or "conflict" in text.lower()


def is_store_error(exc: BaseException) -> bool:
    """Whether ``exc`` concerns the store rather than one operation's rows,
    so splitting the failed upsert group could not isolate a bad operation
    (ADR-047 §8, "Failures"):

    - ``OSError`` (``TimeoutError`` included): pylance reports storage,
      network and IO errors, and a commit conflict whose retries are spent,
      this way (:func:`is_commit_conflict`);
    - ``CommitConflictError``: another writer won the commit;
    - ``VersionStoreError`` and ``ClaimLost``: the Postgres commit store
      failed, or the outcome of a version claim is unknown;
    - ``CommitMethodMismatch``, ``PayloadFormatMismatch``,
      ``PrimaryKeyMissing`` and ``WriteRaceError``: the table itself refuses
      writes, whatever rows they hold;
    - any ``BaseException`` that is not an ``Exception``, cancellation
      included: nothing should commit after it.
    """
    if not isinstance(exc, Exception):
        return True
    return isinstance(
        exc,
        (
            OSError,
            TimeoutError,
            CommitConflictError,
            VersionStoreError,
            ClaimLost,
            CommitMethodMismatch,
            PayloadFormatMismatch,
            PrimaryKeyMissing,
            WriteRaceError,
        ),
    )


# Extra commits one batch may make to isolate failing upserts: enough to
# isolate one bad operation among 256 (two halves per level, 8 levels).
SPLIT_MAX_EXTRA_COMMITS = 16


class _SplitStopped(Exception):
    """A store error ended a split; ``error`` fails the rest."""

    def __init__(self, error: Exception) -> None:
        super().__init__(str(error))
        self.error = error


# pylance 15.0.0 reports a data, deletion or index file that vanished under
# an open version as an IO error naming the file; a permission or network
# error has another text.
_REMOVED_FILE = re.compile(r"\bNot found: \S*/(?:data|_deletions|_indices)/\S+")


def is_removed_file(exc: BaseException) -> bool:
    """True only for Lance's "not found" on a file of an opened version."""
    return isinstance(exc, (OSError, ValueError)) and bool(
        _REMOVED_FILE.search(str(exc))
    )


def is_dataset_not_found(exc: BaseException) -> bool:
    """True only for Lance's "dataset not found" (ADR-047, missing table)."""
    return isinstance(exc, ValueError) and bool(_NOT_FOUND.match(str(exc)))


# --- ids ----------------------------------------------------------------------


def encode_id(value: ChunkId) -> str:
    """Ints sort numerically and before strings, as on Qdrant."""
    if isinstance(value, bool):
        raise TypeError("A chunk id cannot be a bool")
    if isinstance(value, int):
        return f"i:{value:020d}"
    return f"s:{value}"


def decode_id(value: str) -> ChunkId:
    return int(value[2:]) if value.startswith("i:") else value[2:]


# --- SQL ----------------------------------------------------------------------


def _quote(text: str) -> str:
    return "'" + text.replace("'", "''") + "'"


def _json(value: Any) -> str:
    return json.dumps(value, sort_keys=True, separators=(",", ":"), default=str)


def _literal(field: str, value: Any) -> str:
    """The SQL literal a typed column holds for ``value``."""
    if field in TEXT_FIELDS:
        return "NULL" if value is None else _quote(str(value))
    if field in LIST_FIELDS:
        if value is None:
            return "NULL"
        items = ", ".join(_quote(_json(v)) for v in value)
        return f"arrow_cast(make_array({items}), 'List(Utf8)')"
    return "NULL" if value is None else _quote(_json(value))


def _in_literals(field: str, values: tuple[Any, ...]) -> str:
    """The ``IN`` list of a non-list column: plain text on text fields,
    JSON text on scalar fields."""
    return ", ".join(
        _quote(str(v)) if field in TEXT_FIELDS else _quote(_json(v)) for v in values
    )


def _column(field: str) -> str:
    if field not in TYPED_FIELDS:
        raise UnsupportedByStore(f"filter on field {field!r}", "lance")
    return f"`{field}`"


def _bound(field: str, value: float | datetime) -> tuple[str, str]:
    """The two sides of a range comparison: datetimes compare as ISO text."""
    if isinstance(value, datetime):
        return _column(field), _quote(_json(value.isoformat()))
    number = float(value)
    if not math.isfinite(number):
        raise ValueError(f"range bound on {field!r} must be finite, got {number!r}")
    return f"TRY_CAST({_column(field)} AS DOUBLE)", repr(number)


# --- arrow --------------------------------------------------------------------


def _schema(
    dense_dimension: int,
    image_dimension: int | None,
    method: str = COMMIT_METHOD_CONDITIONAL,
    table_id: str | None = None,
) -> pa.Schema:
    fields = [
        pa.field("id", pa.utf8(), nullable=False, metadata=_PRIMARY_KEY),
        pa.field("dense", pa.list_(pa.float32(), dense_dimension), nullable=True),
        pa.field("sparse_indices", pa.list_(pa.uint32()), nullable=True),
        pa.field("sparse_values", pa.list_(pa.float32()), nullable=True),
    ]
    if image_dimension is not None:
        fields.append(
            pa.field("image", pa.list_(pa.float32(), image_dimension), nullable=True)
        )
    fields += [pa.field(f, pa.utf8()) for f in SCALAR_FIELDS]
    fields += [pa.field(f, pa.list_(pa.utf8())) for f in LIST_FIELDS]
    fields += [pa.field(f, pa.utf8()) for f in TEXT_FIELDS]
    fields += [pa.field("keyword", pa.utf8()), pa.field("payload", pa.utf8())]
    metadata = {COMMIT_METHOD_KEY: method, PAYLOAD_FORMAT_KEY: PAYLOAD_FORMAT}
    if table_id is not None:
        metadata[TABLE_ID_KEY] = table_id
    return pa.schema(fields, metadata=metadata)


def _apply(payload: dict[str, Any], changes: dict[str, Any]) -> None:
    """Apply ``changes`` to a ``payload`` column value in place: ``excerpt``
    is skipped (own column only) and a typed key set to None is removed, as
    its column turns null."""
    for key, value in changes.items():
        if key == EXCERPT:
            continue
        if value is None and key in TYPED_FIELDS:
            payload.pop(key, None)
        else:
            payload[key] = value


def _typed_value(field: str, value: Any) -> Any:
    if value is None:
        return None
    if field in TEXT_FIELDS:
        return str(value)
    if field in LIST_FIELDS:
        return [_json(v) for v in value]
    return _json(value)


_FTS_TEXT = {
    "base_tokenizer": "simple",
    "stem": False,
    "remove_stop_words": False,
    "lower_case": True,
}
_SCALAR_INDEXES: tuple[tuple[str, Any, dict[str, Any]], ...] = (
    *((f, "BTREE", {}) for f in SCALAR_FIELDS),
    *((f, "LABEL_LIST", {}) for f in LIST_FIELDS),
    ("id", "BTREE", {}),
    ("excerpt", "INVERTED", {**_FTS_TEXT, "with_position": True}),
    ("file_path", "INVERTED", {**_FTS_TEXT, "with_position": False}),
    (
        "keyword",
        "INVERTED",
        {
            "base_tokenizer": "whitespace",
            "with_position": False,
            "stem": False,
            "remove_stop_words": False,
            "lower_case": False,
        },
    ),
)


def _is_full_text(node: Filter) -> bool:
    """A ``Phrase`` / ``TextMatch``, or an ``Or`` of only those."""
    if isinstance(node, (Phrase, TextMatch)):
        return True
    return (
        isinstance(node, Or)
        and bool(node.children)
        and all(isinstance(c, (Phrase, TextMatch)) for c in node.children)
    )


def _split_full_text(node: Filter | None) -> tuple[Filter | None, Filter | None]:
    """The first full-text node (``_is_full_text``) that is the whole filter or
    a direct child of the top-level ``And``, and the rest of the filter."""
    if node is not None and _is_full_text(node):
        return node, None
    if isinstance(node, And):
        for i, child in enumerate(node.children):
            if _is_full_text(child):
                rest = node.children[:i] + node.children[i + 1 :]
                if not rest:
                    return child, None
                return child, rest[0] if len(rest) == 1 else And(tuple(rest))
    return None, node


def _full_text_leaves(node: Filter) -> tuple[Filter, ...]:
    """The single-leaf nodes of a full-text node (``_is_full_text``): the
    children of an ``Or``, or the node itself."""
    return node.children if isinstance(node, Or) else (node,)


def _full_text_query(node: Filter) -> Any:
    """A single-leaf Lance full-text query for a ``Phrase`` or ``TextMatch``.

    Workaround for lance-format/lance#11258, seen on pylance 15.0.0: a
    compound ``BooleanQuery`` with ``prefilter=True`` shares one prefilter
    stream across its leaves, and loses matches when the filter mixes a part
    an index can answer with one it cannot and the scan has ``order_by`` (or
    a fragment is not in the full-text index). So an ``Or`` is refused here
    and ``_list`` runs one scan per leaf instead. Remove this refusal (and
    build a ``BooleanQuery`` of ``Occur.SHOULD`` clauses again) once a stable
    pylance release with the fix is pinned.
    """
    if isinstance(node, Phrase):
        return PhraseQuery(node.text, _text_column(node.field))
    if not isinstance(node, TextMatch):
        raise TypeError(
            f"single-leaf full-text query expected, got {type(node).__name__}"
        )
    return MatchQuery(
        node.text, _text_column(node.field), operator=FullTextOperator.AND
    )


def table_location(table_uri: str, collection: str) -> str:
    """The table folder: ``<LANCE_TABLE_URI>/<collection>.lance``."""
    if lance_options.is_s3(table_uri):
        return f"{table_uri.strip().rstrip('/')}/{collection}.lance"
    base = table_uri.removeprefix("file://")
    return str(Path(base) / f"{collection}.lance")


class _BatchReader:
    """One Lance scan read batch by batch (``LanceVectorStore.iter_chunks``).

    ``read_next`` runs in a worker thread and returns the next batch's rows,
    or None at the end; ``close`` ends the scan without reading the rest.
    """

    def __init__(self, reader: pa.RecordBatchReader) -> None:
        self._reader = reader

    def read_next(self) -> list[dict[str, Any]] | None:
        try:
            return self._reader.read_next_batch().to_pylist()
        except StopIteration:
            return None

    def close(self) -> None:
        self._reader.close()


class LanceVectorStore:
    """``VectorStore`` over one Lance table in a local folder."""

    name = "lance"
    capabilities = LANCE_CAPABILITIES

    def __init__(
        self,
        table_uri: str,
        collection: str,
        *,
        bm25_params: Bm25Params | None,
        dense_dimension: int | None = None,
        image_dimension: int | None = None,
        exact_scan_max_rows: int = 1000,
        nprobes: int | str = lance_options.DEFAULT_NPROBES,
        vector_index_type: str = "IVF_PQ",
        vector_index_partitions: int | str = (
            lance_options.DEFAULT_VECTOR_INDEX_PARTITIONS
        ),
        vector_index_num_bits: int = 8,
        vector_index_sample_rate: int = 64,
        storage_options: dict[str, str] | None = None,
        index_cache_size_bytes: int = lance_options.DEFAULT_INDEX_CACHE_SIZE_BYTES,
        metadata_cache_size_bytes: int = (
            lance_options.DEFAULT_METADATA_CACHE_SIZE_BYTES
        ),
        search_candidates: int = lance_options.DEFAULT_SEARCH_CANDIDATES,
        commit_mode: str = "auto",
        probe: Callable[[], object] | None = None,
        write_batch_max_rows: int = 1000,
        write_conflict_rounds: int = 5,
        commit_store: Any = None,
        write_retry_timeout_seconds: float = 120.0,
        write_max_wait_seconds: float = 0.0,
        write_min_rows: int = 500,
        write_queue_max_rows: int | None = None,
        payload_rewrite_max_rows: int = 5_000,
    ) -> None:
        # Each upsert call is at least one commit, which takes seconds on
        # object storage: the processor sends calls of this many rows.
        self.capabilities = dataclasses.replace(
            LANCE_CAPABILITIES, upsert_batch_rows=write_batch_max_rows
        )
        # ``probe`` checks that an s3:// storage honours conditional writes
        # (``probe.probe``); None for a local folder, which never probes.
        self.commit_mode = commit_mode
        # The Postgres commit store (``commit_store.PostgresNamespace``) when a
        # version store is set; ``method`` is the commit method the table
        # records, resolved by ``ensure_ready``.
        self.commit_store = commit_store
        self.method: str = (
            COMMIT_METHOD_POSTGRES
            if commit_mode == COMMIT_METHOD_POSTGRES
            else COMMIT_METHOD_CONDITIONAL
        )
        self.table_id: str | None = None
        self._probe = probe
        self.probe_outcome: str | None = None
        # "pending" until the index preload ends: "done" (every index loaded),
        # "partial", "failed" (none loaded) or "timed_out".
        self.preload_state = "pending"
        self.uri = table_location(table_uri, collection)
        self.storage_options = dict(storage_options or {})
        self.search_candidates = search_candidates
        # One session for the store's lifetime: index and metadata caches
        # survive between opens, bounded by the LANCE_*_CACHE_SIZE_BYTES.
        self.session = lance.Session(
            index_cache_size_bytes=index_cache_size_bytes,
            metadata_cache_size_bytes=metadata_cache_size_bytes,
        )
        self._index_cache_size_bytes = index_cache_size_bytes
        # Partition count and cache estimate of a built vector index, by its
        # name and segment uuids.
        self._index_info_by_key: dict[tuple[str, ...], tuple[int, int | None]] = {}
        # Allowed-row counts by (table version, filter SQL): a new version is a
        # new key, so a cached count is never stale (ADR-047 §13).
        self._allowed_counts: OrderedDict[tuple[int, str | None], int] = OrderedDict()
        self._allowed_counts_lock = threading.Lock()
        # Index watcher state (ADR-047 §13), by preload field: the identity
        # last warmed (or skipped), the cache growth per on-disk byte and the
        # cache growth last measured.
        self._warmed: dict[str, tuple[str, ...]] = {}
        self._cache_ratio: dict[str, float] = {}
        self._cache_growth: dict[str, int] = {}
        self._watch_stop = threading.Event()
        # Held by the startup preload for its whole run: a watcher cycle that
        # finds it taken does nothing, so one warm-up runs at a time.
        self._warm_lock = threading.Lock()
        self.collection = collection
        self.bm25_params = bm25_params
        self.dense_dimension = dense_dimension
        self.image_dimension = image_dimension
        self.exact_scan_max_rows = exact_scan_max_rows
        self.nprobes = nprobes
        self.vector_index_type = vector_index_type
        self.vector_index_partitions = vector_index_partitions
        self.vector_index_num_bits = vector_index_num_bits
        self.vector_index_sample_rate = vector_index_sample_rate
        self._write_checked = False
        self.write_batch_max_rows = write_batch_max_rows
        # Commits one read-derived update may make (ADR-047 §8).
        self.write_conflict_rounds = write_conflict_rounds
        # A payload-update step that changes an indexed column and writes at
        # most this many rows rewrites whole rows (LANCE_PAYLOAD_REWRITE_MAX_ROWS,
        # ADR-047 §11); 0 = never.
        self.payload_rewrite_max_rows = payload_rewrite_max_rows
        # Lance's own conflict retries stop after this long (ADR-047 §8,
        # LANCE_WRITE_RETRY_TIMEOUT_SECONDS); Lance's default is 30 s.
        self.write_retry_timeout = timedelta(seconds=write_retry_timeout_seconds)
        # The batching writer (ADR-047 §8): one batch commits at a time.
        # Ingest writes may wait for more documents (write_pacing).
        self.write_max_wait_seconds = write_max_wait_seconds
        self.write_min_rows = write_min_rows
        self.write_queue_max_rows = write_queue_max_rows
        self._writer = batching.Writer(
            self._commit_batch,
            lambda: self.write_batch_max_rows,
            max_wait=lambda: self.write_max_wait_seconds,
            min_rows=lambda: self.write_min_rows,
            queue_max_rows=lambda: self.write_queue_max_rows,
        )
        # Wakes this process's upkeep runner, if it has one (ADR-047 §11).
        self._writer.on_commit = _notify_upkeep

    # --- helpers ---------------------------------------------------------

    def _params(self) -> Bm25Params:
        if self.bm25_params is None:
            raise RuntimeError(
                "The Lance store needs the BM25 encoder's k, b and avg_len, "
                "and they cannot be read"
            )
        return self.bm25_params

    def _ds(self) -> lance.LanceDataset:
        # Opened per call through the shared session: every read and search
        # sees the latest version, while the session's caches are reused.
        # A ``postgres`` table opens through its commit store, so every
        # read, search and commit goes through it.
        if self.method == COMMIT_METHOD_POSTGRES:
            return lance.dataset(
                namespace_client=self._namespace(),
                table_id=[self._table_id()],
                session=self.session,
                storage_options=self.storage_options or None,
            )
        return lance.dataset(
            self.uri,
            session=self.session,
            storage_options=self.storage_options or None,
        )

    def _namespace(self) -> Any:
        if self.commit_store is None:
            raise lance_options.no_version_store_error()
        return self.commit_store

    def _table_id(self) -> str:
        if self.table_id is None:
            raise RuntimeError(f"Lance table {self.collection!r} has no table id")
        return self.table_id

    async def _run(self, fn, *args):
        """A read or search: no lock. Each call opens the latest table
        version itself, so it neither waits for nor blocks a write.

        A read whose data or index file was removed by maintenance (the
        version it opened was cleaned up meanwhile) opens the latest version
        and tries once more; a second failure is raised (ADR-047 §11)."""
        try:
            return await anyio.to_thread.run_sync(fn, *args)
        except Exception as exc:
            if not is_removed_file(exc):
                raise
            logger.info(
                "Lance table %r: a file of the opened version was removed; "
                "reading the latest version",
                self.collection,
            )
        return await anyio.to_thread.run_sync(fn, *args)

    async def _run_exclusive(self, fn, *args):
        """``ensure_ready``: alone, outside the batches and their metrics."""
        return await self._writer.exclusive(fn, *args)

    def hold_writes(self, fn: Callable[[], Any]) -> tuple[Any, int]:
        """Run ``fn`` with no batch of this store's writer committing.

        Called from a worker thread that ``anyio.to_thread`` started on the
        loop driving the writer (the upkeep's, ADR-047 §11): the lock is
        taken on that loop. Writes submitted meanwhile wait in the queue and
        commit afterwards. Returns ``fn``'s result and the writes that
        waited (queued when ``fn`` ended)."""
        import anyio.from_thread  # noqa: PLC0415

        writer = self._writer

        def run() -> tuple[Any, int]:
            return fn(), writer.queued_ops()

        async def held() -> tuple[Any, int]:
            writer.check_driver()
            return await writer.exclusive(run)

        return anyio.from_thread.run(held)

    async def _submit(self, op: batching.Op) -> None:
        """Queue one checked write and wait for its commits."""
        if not self._write_checked:
            await self._run(self._writable)
        await self._writer.submit(op)

    async def _submit_many(self, ops: list[batching.Op]) -> None:
        """Queue checked writes together and wait until all are done (each
        keeps its own ``error``)."""
        if not self._write_checked:
            await self._run(self._writable)
        await self._writer.submit_many(ops)

    def _before_commit(self, kind: str, operations: int) -> None:
        """Called in the commit thread before each Lance commit (tests)."""

    def _commit(
        self,
        kind: str,
        operations: int,
        fn,
        *args,
        rows: int | None = None,
        split: bool = False,
        round: int | None = None,
        piece: int | None = None,
    ) -> Any:
        """One Lance commit, with its metrics and its
        ``vector_store.lance.commit`` span (a child of the batch span);
        returns what ``fn`` returns."""
        metrics.vector_store_commit_operations.labels(store=self.name).observe(
            operations
        )
        stats = _batch_stats.get()
        if stats is not None:
            stats["commits"] += 1
        with _commit_span(kind, operations, rows, split, round, piece) as span:
            start = time.perf_counter()
            try:
                self._before_commit(kind, operations)
                returned = fn(*args)
            except BaseException as exc:
                result = "conflict" if is_commit_conflict(exc) else "failed"
                if stats is not None and result == "conflict":
                    stats["conflicts"] += 1
                metrics.vector_store_commits_total.labels(
                    store=self.name, result=result
                ).inc()
                if span is not None:
                    span.set_attribute("vector_store.commit.result", result)
                    span.set_status(Status(StatusCode.ERROR, type(exc).__name__))
                raise
            finally:
                metrics.vector_store_commit_duration_seconds.labels(
                    store=self.name
                ).observe(time.perf_counter() - start)
            # A call that keeps Lance's own retries does not report the
            # conflicts it retried, so a commit that returned is ``success``.
            metrics.vector_store_commits_total.labels(
                store=self.name, result="success"
            ).inc()
            if kind == batching.DELETE:
                deleted = _count(returned, "num_deleted_rows")
                if deleted is not None:
                    metrics.vector_store_commit_rows.labels(
                        store=self.name, kind=batching.DELETE
                    ).observe(deleted)
                    if span is not None:
                        span.set_attribute("vector_store.rows", deleted)
            if span is not None:
                for key in ("num_inserted_rows", "num_updated_rows"):
                    value = _count(returned, key)
                    if value is not None:
                        span.set_attribute("vector_store.rows_" + key[4:-5], value)
                span.set_attribute("vector_store.commit.result", "success")
                span.set_status(Status(StatusCode.OK))
        return returned

    def _commit_batch(self, batch: list[batching.Op]) -> None:
        """Commit one batch, group by group (``writer.plan``).

        A group failing with a store error (:func:`is_store_error`), or any
        failed delete, update or metadata group, fails its operations and
        every one not committed yet; none of them is applied later. An
        upsert group failing with another error is split in halves down to
        single operations (:meth:`_split_upsert`), so only the operations
        that fail alone get the error; the later groups still commit, and
        a later operation that conflicts with a failed one fails with its
        error."""
        stats = {"commits": 0, "conflicts": 0}
        token = _batch_stats.set(stats)
        try:
            self._commit_groups(batch)
        finally:
            _batch_stats.reset(token)
            span = trace.get_current_span()
            span.set_attribute("vector_store.commits", stats["commits"])
            span.set_attribute("vector_store.conflicts", stats["conflicts"])

    def _commit_groups(self, batch: list[batching.Op]) -> None:
        groups = batching.plan(batch)
        known: dict[str, str] = {}
        for op in batch:
            known.update(op.id_docs)
        failed: list[batching.Op] = []
        budget = [SPLIT_MAX_EXTRA_COMMITS]
        for n, (kind, ops) in enumerate(groups):
            pending = []
            for op in ops:
                cause = next(
                    (f for f in failed if batching.conflicts(f, op, known)), None
                )
                error = cause.error if cause is not None else _follow_error(op)
                if error is not None:
                    op.error, op.done = error, True
                    failed.append(op)
                else:
                    pending.append(op)
            if not pending:
                continue
            try:
                self._commit_group(kind, pending)
            except BaseException as exc:
                err = batching.as_error(exc)
                stop: Exception | None = err
                if kind == batching.UPSERT and not is_store_error(exc):
                    try:
                        failed.extend(self._split_upsert(pending, err, budget, err))
                        stop = None
                    except _SplitStopped as stopped:
                        stop = stopped.error
                if stop is not None:
                    for _, rest in groups[n:]:
                        for op in rest:
                            if not op.done:
                                op.error, op.done = stop, True
                    return
                continue
            for op in pending:
                op.done = True

    def _split_upsert(
        self,
        ops: list[batching.Op],
        err: Exception,
        budget: list[int],
        original: Exception,
    ) -> list[batching.Op]:
        """Commit the halves of a failed upsert group in order, down to
        single operations; return the operations that failed. ``budget``
        holds the extra commits the batch may still make: once it is spent,
        the operations not committed yet fail with ``original``, the
        group's first error. A store error
        raises :class:`_SplitStopped`. Replaying an upsert is safe: a
        ``merge_insert`` on ``id`` gives the same rows when applied again."""
        if len(ops) == 1:
            ops[0].error, ops[0].done = err, True
            return list(ops)
        mid = len(ops) // 2
        failed: list[batching.Op] = []
        for half in (ops[:mid], ops[mid:]):
            if budget[0] <= 0:
                for op in half:
                    op.error, op.done = original, True
                failed.extend(half)
                continue
            budget[0] -= 1
            metrics.vector_store_split_commits_total.labels(store=self.name).inc()
            try:
                self._commit_group(batching.UPSERT, half, split=True)
            except BaseException as exc:
                sub = batching.as_error(exc)
                if is_store_error(exc):
                    raise _SplitStopped(sub) from exc
                failed.extend(self._split_upsert(half, sub, budget, original))
                continue
            for op in half:
                op.done = True
        return failed

    def _commit_group(
        self, kind: str, ops: list[batching.Op], *, split: bool = False
    ) -> None:
        if kind == batching.UPSERT:
            chunks = [c for op in ops for c in op.args]
            metrics.vector_store_commit_rows.labels(
                store=self.name, kind=batching.UPSERT
            ).observe(len(chunks))
            self._commit(
                kind, len(ops), self._upsert, chunks, rows=len(chunks), split=split
            )
        elif kind == batching.DELETE:
            self._commit(kind, len(ops), self._delete_many, ops)
        elif kind == batching.UPDATE:
            self._update_payloads(
                [(op, u) for op in ops for u in op.args], commit=self._commit
            )
        else:
            for op in ops:
                self._commit(kind, 1, self._set_metadata, op.args)

    async def _timed_search(self, kind: str, call):
        start = time.perf_counter()
        try:
            return await call
        finally:
            metrics.vector_store_search_duration_seconds.labels(
                store=self.name, kind=kind
            ).observe(time.perf_counter() - start)

    def _check_writable(self, ds: lance.LanceDataset) -> None:
        if self._write_checked:
            return
        recorded = (ds.schema.metadata or {}).get(COMMIT_METHOD_KEY.encode())
        value = recorded.decode() if recorded is not None else None
        if value != self.method:
            shown = "no commit method" if value is None else f"{value!r}"
            raise CommitMethodMismatch(
                f"Lance table {self.collection!r} records {shown} under "
                f"{COMMIT_METHOD_KEY!r}, but this server resolves the commit "
                f"method {self.method!r}; it writes only to tables that record "
                f"{self.method!r}. Writes are refused"
            )
        self._write_checked = True

    def _writable(self) -> lance.LanceDataset:
        with trace_operation(
            "vector_store.lance.open_table", {"vector_store.backend": self.name}
        ):
            ds = self._ds()
            self._check_writable(ds)
        return ds

    def _columns(self, ds: lance.LanceDataset) -> set[str]:
        return set(ds.schema.names)

    # --- filters ---------------------------------------------------------

    def _sql(self, node: Filter, ds: lance.LanceDataset) -> str:
        match node:
            case Eq(field=key, value=value):
                return self._eq(key, (value,))
            case AnyOf(field=key, values=values):
                return self._eq(key, tuple(values)) if values else "FALSE"
            case Range():
                parts = []
                for op, bound in (
                    (">", node.gt),
                    (">=", node.gte),
                    ("<", node.lt),
                    ("<=", node.lte),
                ):
                    if bound is not None:
                        lhs, rhs = _bound(node.field, bound)
                        parts.append(f"{lhs} {op} {rhs}")
                return "(" + " AND ".join(parts or ["TRUE"]) + ")"
            case TextMatch(field=key, text=text):
                return self._fts_ids(
                    ds,
                    MatchQuery(text, _text_column(key), operator=FullTextOperator.AND),
                )
            case Phrase(field=key, text=text):
                return self._fts_ids(ds, PhraseQuery(text, _text_column(key)))
            case IsEmpty(field=key):
                column = _column(key)
                if key in LIST_FIELDS:
                    return f"({column} IS NULL OR array_length({column}) = 0)"
                if key in TEXT_FIELDS:
                    return f"({column} IS NULL)"
                return f"({column} IS NULL OR {column} = 'null')"
            case And(children=children):
                return "(" + " AND ".join(self._sql(c, ds) for c in children) + ")"
            case Or(children=children):
                return "(" + " OR ".join(self._sql(c, ds) for c in children) + ")"
            case Not(child=Eq(field=key, value=value)) if key not in LIST_FIELDS:
                return self._not_in(key, (value,))
            case Not(child=AnyOf(field=key, values=values)) if key not in LIST_FIELDS:
                return self._not_in(key, tuple(values)) if values else "TRUE"
            case Not(child=child):
                # Null-safe (ADR-047 §2): an unknown inner result counts as
                # "no match", so rows missing the tested fields stay in.
                return f"(NOT COALESCE({self._sql(child, ds)}, FALSE))"
        raise TypeError(f"Unknown filter node: {node!r}")

    def _eq(self, key: str, values: tuple[Any, ...]) -> str:
        column = _column(key)
        if key in LIST_FIELDS:
            return (
                "("
                + " OR ".join(
                    f"array_has({column}, {_quote(_json(v))})" for v in values
                )
                + ")"
            )
        return f"{column} IN ({_in_literals(key, values)})"

    def _not_in(self, key: str, values: tuple[Any, ...]) -> str:
        """``Not`` over one ``Eq``/``AnyOf`` on a non-list column (ADR-047 §2).

        The per-field null guard has the truth table of ``NOT COALESCE(..)``
        here, as only one field is tested, and a BTREE answers it whole, so
        ``count_rows`` and the search prefilter read no column data.
        """
        column = _column(key)
        return f"({column} IS NULL OR {column} NOT IN ({_in_literals(key, values)}))"

    def _fts_ids(self, ds: lance.LanceDataset, query: Any) -> str:
        rows = ds.to_table(columns=["id", "_score"], full_text_query=query).column("id")
        ids = rows.to_pylist()
        if not ids:
            return "FALSE"
        return "id IN (" + ", ".join(_quote(i) for i in ids) + ")"

    def _where(self, node: Filter | None, ds: lance.LanceDataset) -> str | None:
        return None if node is None else self._sql(node, ds)

    # --- records ---------------------------------------------------------

    def _row(self, chunk: ChunkRecord, columns: set[str]) -> dict[str, Any]:
        payload = dict(chunk.payload)
        row: dict[str, Any] = {
            "id": encode_id(chunk.id),
            "dense": list(chunk.dense) if chunk.dense is not None else None,
            "sparse_indices": list(chunk.sparse.indices) if chunk.sparse else None,
            "sparse_values": list(chunk.sparse.values) if chunk.sparse else None,
            "keyword": keyword_tokens(chunk.sparse, self._params()),
        }
        if "image" in columns:
            row["image"] = list(chunk.image) if chunk.image is not None else None
        elif chunk.image is not None:
            raise ValueError(
                f"Lance table {self.collection!r} has no image column; "
                "the image model is not confirmed for it"
            )
        for field in TYPED_FIELDS:
            row[field] = _typed_value(field, payload.get(field))
        # The whole payload except ``excerpt`` (PAYLOAD_FORMAT); a typed key
        # set to None is absent, as its column is null.
        stored: dict[str, Any] = {}
        _apply(stored, payload)
        row["payload"] = _json(stored)
        return row

    def _record(
        self, row: dict[str, Any], *, with_vectors: bool, fields: Sequence[str] | None
    ) -> ChunkRecord:
        payload = json.loads(row["payload"]) if row.get("payload") else {}
        if row.get(EXCERPT) is not None:
            payload[EXCERPT] = row[EXCERPT]
        if fields is not None:
            payload = {k: payload[k] for k in fields if k in payload}
        sparse = None
        dense = image = None
        if with_vectors:
            if row.get("sparse_indices") is not None:
                sparse = SparseVector(
                    tuple(row["sparse_indices"]), tuple(row["sparse_values"])
                )
            if row.get("dense") is not None:
                dense = tuple(row["dense"])
            if row.get("image") is not None:
                image = tuple(row["image"])
        return ChunkRecord(
            id=decode_id(row["id"]),
            payload=payload,
            dense=dense,
            sparse=sparse,
            image=image,
        )

    def _read_columns(
        self,
        ds: lance.LanceDataset,
        *,
        with_vectors: bool,
        fields: Sequence[str] | None,
    ) -> list[str]:
        names = self._columns(ds)
        cols = ["id"]
        # ``payload`` holds every key but ``excerpt`` (PAYLOAD_FORMAT); the
        # ``excerpt`` column is read only when ``fields`` asks for it (Q-1 A).
        if fields is None or any(f != EXCERPT for f in fields):
            cols.append("payload")
        if fields is None or EXCERPT in fields:
            cols.append(EXCERPT)
        if with_vectors:
            cols += [
                c
                for c in ("dense", "sparse_indices", "sparse_values", "image")
                if c in names
            ]
        return cols

    # --- lifecycle -------------------------------------------------------

    async def ensure_ready(self) -> None:
        self._params()
        await self._run_exclusive(self._ensure_ready)

    def _open_existing(self) -> lance.LanceDataset | None:
        """The table, or None only when Lance reports it as not found.

        Any other error opening it (permission, login, network, a corrupt
        manifest) propagates instead of being taken for "missing".
        """
        try:
            return self._ds()
        except ValueError as exc:
            if is_dataset_not_found(exc):
                return None
            raise

    def _check_widths(self, ds: lance.LanceDataset) -> None:
        for column, expected in (
            ("dense", self.dense_dimension),
            ("image", self.image_dimension),
        ):
            if expected is None or column not in ds.schema.names:
                continue
            width = ds.schema.field(column).type.list_size
            if width != expected:
                raise DimensionMismatch(
                    f"Lance table {self.collection!r} has a {column!r} width of "
                    f"{width}, but the configured model gives {expected}"
                )

    def _run_probe(self) -> None:
        """Probe an s3:// storage. With ``auto``, storage that ignores or does
        not support conditional writes selects ``postgres`` when a version
        store is set; an unclear answer still chooses nothing."""
        if self._probe is None:
            return
        try:
            self.probe_outcome = str(getattr(self._probe(), "value", "honours"))
        except probe_mod.ProbeFailed as exc:
            self.probe_outcome = exc.outcome.value
            if (
                self.commit_mode != "auto"
                or exc.outcome is probe_mod.ProbeOutcome.UNCLEAR
            ):
                raise
            if self.commit_store is None:
                raise ValueError(
                    f"{exc}. No version store is set: set LANCE_VERSION_STORE_DSN "
                    "(or a PostgreSQL DATABASE_URL)"
                ) from exc
            self.method = COMMIT_METHOD_POSTGRES

    def _recorded(self, ds: lance.LanceDataset, key: str) -> str | None:
        value = (ds.schema.metadata or {}).get(key.encode())
        return value.decode() if value is not None else None

    def _open_postgres(self, *, retire: bool = True) -> lance.LanceDataset | None:
        """Open the location's live ``postgres`` table, or None when there is
        none (no registry row, a row that never committed, or a removed
        folder, whose row is then retired unless ``retire`` is False)."""
        ns = self._namespace()
        live = ns.live_table_id()
        if live is None:
            return None
        self.table_id = live
        # One HEAD on the newest manifest first: the folder is listed only
        # when it is missing, and only a complete, empty listing retires the
        # table. A check that cannot finish raises StorageListingInconclusive
        # before anything is retired, registered or created.
        newest = ns.newest_manifest_exists(live)
        if newest is None:
            return None
        if not newest and not ns.manifests_exist(live):
            if not retire:
                return None
            # The folder was removed: a new table goes into the empty prefix,
            # the old rows stay under the retired id.
            logger.warning(
                "Lance table %r: no manifest under its location; its table id "
                "is retired and a new table is created",
                self.collection,
            )
            ns.retire(live)
            self.table_id = None
            return None
        ds = self._ds()
        ns.repair_latest(live)
        self._check_table_id(ds)
        return ds

    def _check_table_id(
        self, ds: lance.LanceDataset, retired: list[str] | None = None
    ) -> None:
        recorded = self._recorded(ds, TABLE_ID_KEY)
        if recorded != self.table_id:
            repair = ""
            if retired:
                # The row to restore by hand: the folder's own id when it is
                # retired here, else the most recently retired one.
                target = recorded if recorded in retired else retired[0]
                repair = (
                    f". Its most recently retired table id is {retired[0]!r}; "
                    f"if the folder is the table of retired id {target!r}, "
                    "restore it with `UPDATE lance_tables SET retired_at = NULL "
                    f"WHERE table_id = '{target}' AND retired_at IS NOT NULL` "
                    "and restart"
                )
            raise CommitMethodMismatch(
                f"Lance table {self.collection!r} records table id {recorded!r} "
                f"under {TABLE_ID_KEY!r}, but the version store registers "
                f"{self.table_id!r} for its location: the folder belongs to "
                f"another table{repair}"
            )

    def _restore_retired(
        self, ds: lance.LanceDataset, retired: list[str], *, retire: bool
    ) -> lance.LanceDataset | None:
        """Restore a table whose row was retired by mistake, or None.

        Only the most recently retired row, only when the folder's schema
        records its id and its newest recorded manifest exists. The restore
        is one conditional ``UPDATE``; when another server restored the row
        or registered a live one first, the live row is read again and
        opened as usual. Nothing is deleted.
        """
        if not retired or self._recorded(ds, TABLE_ID_KEY) != retired[0]:
            return None
        ns = self._namespace()
        if not ns.newest_manifest_exists(retired[0]):
            return None
        if ns.restore(retired[0]):
            logger.warning(
                "Lance table %r: table id %s was retired although its manifests "
                "exist; it is restored",
                self.collection,
                retired[0],
            )
        if ns.live_table_id() is None:
            return None
        self.method = COMMIT_METHOD_POSTGRES
        return self._open_postgres(retire=retire)

    def _resolve_existing(self, *, retire: bool = True) -> lance.LanceDataset | None:
        """The existing table and its method; None when there is none.

        With ``retire=False`` (the index build) a removed folder's registry
        row is left as it is: nothing is declared, registered or retired.
        """
        if self.commit_store is not None:
            self.commit_store.check_tables()
            if self.commit_store.live_table_id() is not None:
                # A registry row for the location means ``postgres``.
                if self.commit_mode == "auto":
                    self.method = COMMIT_METHOD_POSTGRES
                if self.method == COMMIT_METHOD_POSTGRES:
                    ds = self._open_postgres(retire=retire)
                    if ds is not None or self.table_id is not None:
                        return ds
        elif self.commit_mode == COMMIT_METHOD_POSTGRES:
            raise lance_options.no_version_store_error()
        method = self.method
        self.method = COMMIT_METHOD_CONDITIONAL
        try:
            ds = self._open_existing()
        finally:
            self.method = method
        if ds is None:
            return None
        recorded = self._recorded(ds, COMMIT_METHOD_KEY)
        if recorded == COMMIT_METHOD_POSTGRES:
            # Never used by URI: that could miss claimed versions.
            if self.commit_store is None:
                raise ValueError(
                    f"Lance table {self.collection!r} records the commit method "
                    "'postgres', and no version store is set: set "
                    "LANCE_VERSION_STORE_DSN (or a PostgreSQL DATABASE_URL)"
                )
            if self.commit_mode != COMMIT_METHOD_CONDITIONAL:
                # No live registry row (or another one) for this folder. A
                # row retired by mistake is restored (not by the index build,
                # which changes no registry row).
                retired = self.commit_store.retired_table_ids()
                if retire:
                    restored = self._restore_retired(ds, retired, retire=retire)
                    if restored is not None:
                        return restored
                self.table_id = None
                self._check_table_id(ds, retired)
        elif self.commit_mode == COMMIT_METHOD_POSTGRES:
            # Opened by URI, without a table id: every read would fail later.
            shown = "no commit method" if recorded is None else f"{recorded!r}"
            raise CommitMethodMismatch(
                f"Lance table {self.collection!r} records {shown} under "
                f"{COMMIT_METHOD_KEY!r}, but this server resolves the commit "
                f"method {COMMIT_METHOD_POSTGRES!r}; it uses only tables that "
                f"record {COMMIT_METHOD_POSTGRES!r}. Startup is refused"
            )
        if self.commit_mode == "auto" and recorded in (
            COMMIT_METHOD_CONDITIONAL,
            COMMIT_METHOD_POSTGRES,
        ):
            self.method = recorded
        return ds

    def _ensure_ready(self) -> None:
        ds = self._resolve_existing()
        # LANCE_COMMIT=conditional always probes an s3:// table; auto only
        # before creating one. An existing table follows its recorded method.
        if self.commit_mode == "conditional" or (
            ds is None and self.commit_mode == "auto"
        ):
            self._run_probe()
        if ds is not None:
            check_primary_key(ds, self.collection)
            check_payload_format(ds, self.collection)
            self._check_widths(ds)
            self._indexes_at_start(ds)
            if self.image_dimension is not None and "image" not in ds.schema.names:
                self._check_writable(ds)
                ds.add_columns(
                    pa.schema(
                        [
                            pa.field(
                                "image",
                                pa.list_(pa.float32(), self.image_dimension),
                                nullable=True,
                            )
                        ]
                    )
                )
            return
        if self.dense_dimension is None:
            raise ValueError(
                f"Lance table {self.collection!r} does not exist and no dense "
                "dimension was given to create it"
            )
        if self.method == COMMIT_METHOD_POSTGRES:
            ds = self._create_postgres()
        else:
            ds = self._create_conditional()
        check_primary_key(ds, self.collection)
        check_payload_format(ds, self.collection)
        self._check_widths(ds)
        self._indexes_at_start(ds)

    def _create_postgres(self) -> lance.LanceDataset:
        """Create the table through the commit store. When another server
        claimed version 1 first, its table is opened instead."""
        ns = self._namespace()
        self.table_id = self.table_id or ns.register()
        schema = _schema(
            self.dense_dimension or 0,
            self.image_dimension,
            COMMIT_METHOD_POSTGRES,
            self.table_id,
        )
        try:
            return lance.write_dataset(
                schema.empty_table(),
                namespace_client=ns,
                table_id=[self.table_id],
                schema=schema,
                mode="create",
                session=self.session,
                storage_options=self.storage_options or None,
            )
        except (OSError, ValueError):
            existing = self._open_postgres() if ns.has_versions(self.table_id) else None
            if existing is None:
                raise
            self._check_writable(existing)
            return existing

    def _create_conditional(self) -> lance.LanceDataset:
        schema = _schema(self.dense_dimension or 0, self.image_dimension)
        # The commit method is in the schema metadata of the creation commit.
        # mode="create" never overwrites: when another server created the
        # table first, its version 1 wins and this one opens it instead.
        try:
            return lance.write_dataset(
                schema.empty_table(),
                self.uri,
                schema=schema,
                mode="create",
                session=self.session,
                storage_options=self.storage_options or None,
            )
        except OSError:
            existing = self._open_existing()
            if existing is None:
                raise
            self._check_writable(existing)
            return existing

    def missing_indexes(self, ds: lance.LanceDataset) -> list[str]:
        """The columns of ``_SCALAR_INDEXES`` that have no index yet."""
        have = {
            name
            for idx in ds.describe_indices()
            if len(idx.field_names) == 1
            for name in idx.field_names
        }
        return [f for f, _kind, _opts in _SCALAR_INDEXES if f not in have]

    def _indexes_at_start(self, ds: lance.LanceDataset) -> None:
        """Index an empty table at start; only warn about a table with rows.

        Building an index on a large table takes more memory than the server
        has, so that is the ``vector-store build-index`` command's job.
        """
        if ds.count_rows() == 0:
            self._ensure_indexes(ds)
            return
        missing = self.missing_indexes(ds)
        if missing:
            logger.warning(
                "Lance table %r holds rows and lacks the indexes on %s; the "
                "server builds none and searches scan. Run "
                "'nextcloud-mcp-server vector-store build-index' to build them",
                self.collection,
                ", ".join(missing),
            )

    def _ensure_indexes(self, ds: lance.LanceDataset) -> None:
        """Create the scalar and full-text indexes the table lacks.

        Runs under the write lock (``ensure_ready``) on an empty table, or in
        the ``vector-store build-index`` command. The vector index is a
        separate build (``build_vector_index``) and is never created here.
        """
        attempts = 2 * len(_SCALAR_INDEXES) + 2
        for attempt in range(attempts):
            try:
                self._create_missing_indexes(ds)
                return
            except Exception as exc:
                # Another store creating the same index commits first:
                # reopen, and create only what is still missing.
                if type(exc).__name__ != "CommitConflictError" or (
                    attempt == attempts - 1
                ):
                    raise
                ds = self._ds()

    def _create_missing_indexes(self, ds: lance.LanceDataset) -> None:
        names = set(self.missing_indexes(ds))
        missing = [(f, kind, opts) for f, kind, opts in _SCALAR_INDEXES if f in names]
        if not missing:
            return
        self._check_writable(ds)
        for field, kind, opts in missing:
            ds.create_scalar_index(field, kind, **opts)

    @property
    def preload_done(self) -> bool:
        """True once the preload finished, failed or reached its limit."""
        return self.preload_state != "pending"

    # Fit priority and preload order (ADR-047 §13): the vector index, then
    # ``keyword`` (both used by every hybrid search), then the full-text
    # indexes only ``search_exact`` uses.
    _PRELOAD_ORDER: tuple[tuple[str, str], ...] = (
        ("dense", "IVF"),
        ("keyword", "INVERTED"),
        ("excerpt", "INVERTED"),
        ("file_path", "INVERTED"),
    )

    def _preload(self) -> tuple[list[str], list[str]]:
        """Warm the search indexes that fit, in priority order; return
        (loaded, missing), where missing holds the failed and the skipped.

        Each index is warmed on its own: a failure is logged and the next
        index is still loaded. Holds ``_warm_lock`` so no watcher cycle warms
        an index next to it.
        """
        with self._warm_lock:
            return self._preload_locked()

    def _preload_locked(self) -> tuple[list[str], list[str]]:
        ds = self._ds()
        loaded: list[str] = []
        failed: list[str] = []
        skipped: list[str] = []
        for fit in self._plan_warmups(ds, self._current_preload_indexes(ds)):
            if not fit.accepted:
                self._skip_too_large(fit)
                skipped.append(fit.label)
                continue
            if fit.estimate is None:
                logger.info("Lance index %s: size unknown, warming it", fit.label)
            try:
                self._prewarm(ds, fit.field, fit.want, fit.idx)
            except Exception as exc:  # noqa: BLE001 -- logged, next index
                first = (str(exc).splitlines() or [""])[0]
                logger.warning(
                    "Lance index preload of %s failed: %s: %s",
                    fit.label,
                    type(exc).__name__,
                    first,
                )
                failed.append(fit.label)
            else:
                loaded.append(fit.label)
        logger.info(
            "Lance index preload: loaded %s; skipped (too large) %s; failed %s",
            ", ".join(loaded) or "none",
            ", ".join(skipped) or "none",
            ", ".join(failed) or "none",
        )
        self._log_cache_size()
        return loaded, failed + skipped

    def _prewarm(self, ds: lance.LanceDataset, field: str, want: str, idx: Any):
        """Warm one index, record its identity and measure its cache weight."""
        name = idx.name
        before = int(self.session.index_cache_size_bytes())
        if want == "IVF":
            ds.prewarm_index(name)
        else:
            ds.prewarm_index(name, with_position=field == "excerpt")
        growth = max(int(self.session.index_cache_size_bytes()) - before, 0)
        self._warmed[field] = _index_identity(idx)
        if growth > 0:
            self._cache_growth[field] = growth
            size = _index_disk_size(idx)
            if size:
                self._cache_ratio[field] = max(growth / size, 1.0)

    def _estimate(
        self, ds: lance.LanceDataset, field: str, want: str, idx: Any
    ) -> int | None:
        """The cache weight an index is expected to take (ADR-047 §13).

        A vector index: the stats estimate of the narrow-filter rule. Else,
        or when its stats cannot be read or lack a field: disk size times the
        ratio this process measured for the field, else the kind's default;
        with no disk size, the growth last measured for the field.
        """
        if want == "IVF":
            try:
                stats_estimate = self._index_info(ds, idx)[1]
            except Exception:  # noqa: BLE001 -- unreadable stats: disk size
                logger.debug(
                    "Lance index stats unreadable for %s; estimating from disk size",
                    idx.name,
                    exc_info=True,
                )
                stats_estimate = None
            if stats_estimate is not None:
                return stats_estimate
            default = lance_options.DEFAULT_VECTOR_INDEX_CACHE_RATIO
        else:
            default = lance_options.DEFAULT_TEXT_INDEX_CACHE_RATIO
        size = _index_disk_size(idx)
        if size is None:
            return self._cache_growth.get(field)
        return int(size * self._cache_ratio.get(field, default))

    def _plan_warmups(self, ds: lance.LanceDataset, current: list[tuple]) -> list[_Fit]:
        """The one fit rule of the preload and the watcher (ADR-047 §13).

        Greedy in priority order: an index is accepted when its estimate plus
        the estimates of the indexes accepted before it is at most
        ``LANCE_INDEX_CACHE_SIZE_BYTES``; a skipped index adds nothing. An
        index of unknown size is accepted and adds nothing.
        """
        cap = self._index_cache_size_bytes
        total = 0
        plan: list[_Fit] = []
        for field, want, idx in current:
            estimate = self._estimate(ds, field, want, idx)
            accepted = estimate is None or total + estimate <= cap
            plan.append(_Fit(field, want, idx, estimate, total, accepted))
            if accepted and estimate is not None:
                total += estimate
        return plan

    def _skip_too_large(self, fit: _Fit) -> None:
        """Record a skipped index (not retried until it changes), log one
        WARNING and count it."""
        self._warmed[fit.field] = _index_identity(fit.idx)
        logger.warning(
            "Lance index %s not warmed: estimated %d bytes plus %d bytes of the "
            "indexes accepted before it exceeds LANCE_INDEX_CACHE_SIZE_BYTES=%d",
            fit.label,
            fit.estimate,
            fit.total,
            self._index_cache_size_bytes,
        )
        metrics.vector_store_index_warmups_total.labels(
            store=self.name, result="skipped_too_large"
        ).inc()

    def _current_preload_indexes(self, ds: lance.LanceDataset) -> list[tuple]:
        found: dict[tuple[str, str], Any] = {}
        for idx in ds.describe_indices():
            if len(idx.field_names) != 1:
                continue
            kind = str(idx.index_type).upper()
            for field, want in self._PRELOAD_ORDER:
                if idx.field_names[0] == field and want in kind:
                    found.setdefault((field, want), idx)
        return [
            (field, want, found[(field, want)])
            for field, want in self._PRELOAD_ORDER
            if (field, want) in found
        ]

    def watch_indexes_once(self) -> list[str]:
        """One watcher cycle: warm each new or changed preload index that fits
        the cache; return the labels it loaded. Never searches, never changes
        ``preload_state``, and does not log the 90% cache WARNING. While the
        startup preload still runs, the cycle does nothing: the next one sees
        what the preload warmed."""
        if not self._warm_lock.acquire(blocking=False):
            return []
        try:
            return self._watch_indexes_locked()
        finally:
            self._warm_lock.release()

    def _watch_indexes_locked(self) -> list[str]:
        ds = self._ds()
        current = self._current_preload_indexes(ds)
        changed = [
            c for c in current if self._warmed.get(c[0]) != _index_identity(c[2])
        ]
        if not changed:
            return []
        # Only the current indexes count, the unchanged ones at their place in
        # the priority order: replaced versions' entries are pushed out by the
        # LRU as the new index loads.
        changed_fields = {c[0] for c in changed}
        loaded: list[str] = []
        counter = metrics.vector_store_index_warmups_total
        for fit in self._plan_warmups(ds, current):
            if fit.field not in changed_fields:
                continue
            field, want, idx, label = fit.field, fit.want, fit.idx, fit.label
            if not fit.accepted:
                self._skip_too_large(fit)
                continue
            if fit.estimate is None:
                logger.info("Lance index %s: size unknown, warming it", label)
            try:
                self._prewarm(ds, field, want, idx)
                if want == "IVF":
                    self._index_partitions(ds, idx)
            except Exception as exc:  # noqa: BLE001 -- logged, retried on change
                self._warmed[field] = _index_identity(idx)
                first = (str(exc).splitlines() or [""])[0]
                logger.warning(
                    "Lance index warm-up of %s failed: %s: %s",
                    label,
                    type(exc).__name__,
                    first,
                )
                counter.labels(store=self.name, result="failed").inc()
            else:
                loaded.append(label)
                counter.labels(store=self.name, result="done").inc()
        if loaded:
            logger.info("Lance index warm-up: loaded %s", ", ".join(loaded))
        return loaded

    def start_index_watcher(self, interval_seconds: float) -> threading.Thread | None:
        """Run ``watch_indexes_once`` every ``interval_seconds`` in one daemon
        thread (API server only); 0 starts nothing."""
        if interval_seconds <= 0:
            return None
        stop = self._watch_stop

        def loop() -> None:
            while not stop.wait(interval_seconds):
                try:
                    self.watch_indexes_once()
                except Exception as exc:  # noqa: BLE001 -- next cycle
                    logger.warning(
                        "Lance index watcher cycle failed: %s: %s",
                        type(exc).__name__,
                        (str(exc).splitlines() or [""])[0],
                    )

        thread = threading.Thread(target=loop, name="lance-index-watch", daemon=True)
        thread.start()
        return thread

    def _log_cache_size(self) -> None:
        """Log the index cache's size (Lance's own count) against its cap."""
        cap = self._index_cache_size_bytes
        size = int(self.session.index_cache_size_bytes())
        logger.info(
            "Lance index cache after preload: %d of %d bytes "
            "(LANCE_INDEX_CACHE_SIZE_BYTES; Lance's count, above the real memory)",
            size,
            cap,
        )
        if size >= 0.9 * cap:
            logger.warning(
                "Lance index cache holds %d bytes, at least 90%% of "
                "LANCE_INDEX_CACHE_SIZE_BYTES=%d: indexes may be evicted and "
                "read again; raise LANCE_INDEX_CACHE_SIZE_BYTES",
                size,
                cap,
            )

    def start_preload(self, timeout_seconds: float) -> threading.Thread:
        """Start the preload in the background and return its watcher thread.

        ``prewarm_index`` blocks and cannot be cancelled, so it runs in a
        worker thread, and a second thread waits for it up to the time limit:
        the limit stops the wait, not the work. Callers do not wait, so the
        server already answers (``/health/ready`` says "not ready" while
        ``preload_state`` is "pending") and requests run with a cold cache.
        A preload still running after the limit is only logged when it ends.
        Either way the store becomes ready, with a cold cache if need be.
        """
        done = threading.Event()
        result: dict[str, Any] = {}

        def work() -> None:
            try:
                result["loaded"], result["missing"] = self._preload()
                result["error"] = None
            except BaseException as exc:  # noqa: BLE001 -- logged below
                result["error"] = exc
            finally:
                done.set()
                if self.preload_state == "timed_out":
                    if result.get("error") is None:
                        logger.info("Lance index preload finished late")
                    else:
                        logger.warning(
                            "Lance index preload failed late: %s", result["error"]
                        )

        def watch() -> None:
            if not done.wait(timeout_seconds):
                self.preload_state = "timed_out"
                logger.warning(
                    "Lance index preload reached LANCE_PRELOAD_TIMEOUT_SECONDS=%s; "
                    "ready with a cold cache",
                    timeout_seconds,
                )
            elif result.get("error") is not None:
                self.preload_state = "failed"
                logger.warning(
                    "Lance index preload failed; ready with a cold cache: %s",
                    result["error"],
                )
            elif result.get("missing") and not result.get("loaded"):
                self.preload_state = "failed"
                logger.warning(
                    "Lance index preload loaded no index; ready with a cold cache"
                )
            elif result.get("missing"):
                self.preload_state = "partial"
            else:
                self.preload_state = "done"

        threading.Thread(target=work, name="lance-preload", daemon=True).start()
        watcher = threading.Thread(
            target=watch, name="lance-preload-watch", daemon=True
        )
        watcher.start()
        return watcher

    async def preload(self, timeout_seconds: float) -> None:
        """Run the preload and wait until it finished, failed or timed out."""
        watcher = self.start_preload(timeout_seconds)
        await anyio.to_thread.run_sync(watcher.join)

    def build_vector_index(self) -> None:
        """Build the dense vector index from the LANCE_VECTOR_INDEX_* settings."""
        ds = self._writable()
        partitions = self.vector_index_partitions
        if lance_options.is_auto(partitions):
            partitions = lance_options.auto_partitions(ds.count_rows())
        kwargs: dict[str, Any] = {
            "num_partitions": int(partitions),
            "metric": "cosine",
            "replace": True,
        }
        if self.vector_index_type.endswith(("PQ", "RQ")):
            kwargs["num_bits"] = self.vector_index_num_bits
        if self.vector_index_type.endswith("PQ") and self.dense_dimension:
            kwargs["num_sub_vectors"] = max(
                d
                for d in range(1, self.dense_dimension + 1)
                if self.dense_dimension % d == 0
                and d <= max(1, self.dense_dimension // 8)
            )
        kwargs["sample_rate"] = self.vector_index_sample_rate
        # The commands' stall watchdog counts these events as progress.
        kwargs["progress_callback"] = build_watchdog.progress_callback
        ds.create_index("dense", self.vector_index_type, **kwargs)

    # --- writes ----------------------------------------------------------

    @store_call("upsert")
    async def upsert_chunks(self, chunks: Sequence[ChunkRecord]) -> None:
        if not chunks:
            return
        id_docs = {encode_id(c.id): str(c.payload.get("doc_id")) for c in chunks}
        await self._submit(
            batching.Op(
                batching.UPSERT,
                list(chunks),
                rows=len(chunks),
                ids=frozenset(id_docs),
                docs=frozenset(id_docs.values()),
                id_docs=id_docs,
            )
        )

    def _upsert(self, chunks: list[ChunkRecord]) -> Any:
        ds = self._writable()
        columns = self._columns(ds)
        # The last record of an id in one call wins.
        rows = {encode_id(c.id): self._row(c, columns) for c in chunks}
        schema = ds.schema
        table = pa.Table.from_pylist(list(rows.values()), schema=_without_meta(schema))
        return (
            ds.merge_insert("id")
            .when_matched_update_all()
            .when_not_matched_insert_all()
            .retry_timeout(self.write_retry_timeout)
            .execute(table)
        )

    async def write_document(
        self,
        upserts: Sequence[Sequence[ChunkRecord]],
        cleanup: Filter | None,
        *,
        attributes: dict[str, Any] | None = None,
    ) -> DocumentWriteResult:
        """A document's upsert calls and its cleanup delete, queued together
        (ADR-047 §8): one writer batch when they fit in one.

        ``upserts`` are the chunk slices (one op each, as ``upsert_chunks``
        builds it); ``cleanup`` is the delete's filter (as ``delete_where``)
        or None. The delete follows every upsert: when one fails, it is not
        committed. Raises the first failed upsert's error; the delete's own
        outcome is in the result. Opens the ``vector_store.upsert`` and
        ``vector_store.delete`` spans of the two calls it replaces, as
        siblings under the current span (``attributes`` go on the upsert's).
        """
        ups: list[batching.Op] = []
        for chunks in upserts:
            if not chunks:
                continue
            id_docs = {encode_id(c.id): str(c.payload.get("doc_id")) for c in chunks}
            ups.append(
                batching.Op(
                    batching.UPSERT,
                    list(chunks),
                    rows=len(chunks),
                    ids=frozenset(id_docs),
                    docs=frozenset(id_docs.values()),
                    id_docs=id_docs,
                )
            )
        delete: batching.Op | None = None
        if cleanup is not None:
            _check_filter(cleanup)
            scope = batching.doc_scope(cleanup)
            delete = batching.Op(
                batching.DELETE,
                ("filter", cleanup),
                rows=1,
                docs=scope or frozenset(),
                doc_scoped=scope is not None,
                barrier=scope is None,
                follows=tuple(ups),
            )
        ops = ups + ([delete] if delete is not None else [])
        if not ops:
            return DocumentWriteResult(delete="none")
        with sibling_store_spans(self) as spans:
            up_span = spans.open("upsert", attributes) if ups else None
            del_span = spans.open("delete") if delete is not None else None
            for op in ups:
                op.trace_ctx = spans.context(up_span)
            if delete is not None:
                delete.trace_ctx = spans.context(del_span)
            try:
                await self._submit_many(ops)
            except BaseException as exc:
                spans.fail(up_span, exc)
                spans.fail(del_span, exc)
                raise
            up_error = next((op.error for op in ups if op.error is not None), None)
            if up_error is not None:
                spans.fail(up_span, up_error)
            if delete is not None and delete.error is not None:
                spans.fail(del_span, delete.error)
        if up_error is not None:
            raise up_error
        if delete is None:
            return DocumentWriteResult(delete="none")
        if delete.error is not None:
            return DocumentWriteResult(
                delete="failed", error=batching.as_error(delete.error)
            )
        return DocumentWriteResult(delete="done")

    @store_call("delete")
    async def delete_documents(self, doc_ids: Sequence[Any]) -> None:
        if doc_ids:
            await self.delete_where(AnyOf("doc_id", tuple(doc_ids)))

    @store_call("delete")
    async def delete_where(self, filter: Filter) -> None:
        _check_filter(filter)
        scope = batching.doc_scope(filter)
        await self._submit(
            batching.Op(
                batching.DELETE,
                ("filter", filter),
                rows=1,
                docs=scope or frozenset(),
                doc_scoped=scope is not None,
                barrier=scope is None,
            )
        )

    @store_call("delete")
    async def delete_chunks(self, ids: Sequence[ChunkId]) -> None:
        if not ids:
            return
        encoded = frozenset(encode_id(i) for i in ids)
        await self._submit(
            batching.Op(batching.DELETE, ("ids", encoded), rows=len(ids), ids=encoded)
        )

    def _delete_many(self, ops: list[batching.Op]) -> Any:
        """One ``delete`` for a group: its predicates, built now against
        the version the group is applied to."""
        ds = self._writable()
        parts = []
        ids = sorted(i for op in ops if op.args[0] == "ids" for i in op.args[1])
        if ids:
            parts.append("id IN (" + ", ".join(_quote(i) for i in ids) + ")")
        parts += [self._sql(op.args[1], ds) for op in ops if op.args[0] == "filter"]
        # Idempotent: a repeat matches nothing and removes nothing more.
        return ds.delete(
            " OR ".join(f"({p})" for p in parts),
            retry_timeout=self.write_retry_timeout,
        )

    @store_call("update_payloads")
    async def update_payloads(self, updates: Sequence[PayloadUpdate]) -> None:
        if not updates:
            return
        ids: set[str] = set()
        docs: set[str] = set()
        scoped = barrier = False
        rows = 0
        for update in updates:
            _check_changes(update.changes)
            if update.ids is not None:
                ids.update(encode_id(i) for i in update.ids)
                rows += len(update.ids)
                continue
            assert update.filter is not None
            _check_filter(update.filter)
            rows += 1
            scope = batching.doc_scope(update.filter)
            if scope is None:
                barrier = True
            else:
                docs |= scope
                scoped = True
        await self._submit(
            batching.Op(
                batching.UPDATE,
                list(updates),
                rows=rows,
                ids=frozenset(ids),
                docs=frozenset(docs),
                doc_scoped=scoped,
                barrier=barrier,
            )
        )

    def _update_payloads(
        self,
        updates: list[tuple[Any, PayloadUpdate]],
        commit: Callable[..., Any],
    ) -> None:
        """Id-selected updates are grouped by their set of changed fields
        (one ``merge_insert`` each, matched rows only); filter-selected ones
        form groups (``_joins``, ``_update_filters``).

        Order rule: the result equals applying the updates one by one, so a
        later update of a row always wins. An id-selected update joins the
        latest earlier group of its field set only when no step after that
        group could touch the same rows: no filter-selected update (it may
        match any row) and no other group holding one of its ids. Otherwise
        it starts a new group. Steps run in the order they were created, and
        within a group a later update of the same row wins.

        ``updates`` pairs each update with the operation that queued it;
        ``commit(kind, operations, fn, *args)`` makes each step's commit.
        """
        self._writable()
        steps, owners = _payload_steps(updates)
        for step, who in zip(steps, owners, strict=True):
            if step[0] == "filters" and _excerpt_only(step[1]):
                # Only ``excerpt``, which ``payload`` does not hold: no
                # read-derived value, so it stays one update(where=...).
                commit(
                    batching.UPDATE,
                    len(who),
                    self._update_where,
                    self._ds(),
                    step[1][0],
                )
                continue
            fn = self._update_filters if step[0] == "filters" else self._update_ids
            self._read_derived(commit, len(who), fn, *step[1:])

    def _read_derived(
        self, commit: Callable[..., Any], operations: int, fn, *args
    ) -> None:
        """Run one update step, whose write may hold values read before.

        ``fn`` reads the step's rows at the handle's version and returns a
        :class:`_PayloadWrite` (or ``None``: nothing to write). The rows are
        written in pieces (:meth:`_pieces`), each one matched-only
        ``merge_insert`` and one Lance commit (``commit``), all before the
        next step starts.

        Such a write runs with ``conflict_retries(0)``: Lance would replay
        the values it holds on the newer version and overwrite a concurrent
        commit. After a commit conflict on any piece, the pieces before it
        stay committed; the step opens the latest version, reads and
        computes again (filters included), skips the rows that already hold
        their values and commits the rest, at most ``write_conflict_rounds``
        rounds in all; then the conflict is raised to its callers.

        Race check: a step counts a race when another commit landed between
        its read and a piece that has later pieces (a version other than
        ``read_version + pieces committed``): the later pieces hold values
        read before it. A filter group also counts one after its last piece:
        a row that commit added may match. The step then runs again on the
        latest version, writing only the rows that do not hold their values
        yet, until its pieces land on its read version or no row is left. Race rounds and conflict rounds count
        against the one limit."""
        rounds = max(1, self.write_conflict_rounds)
        for attempt in range(1, rounds + 1):
            ds = self._ds()
            read_version = ds.version
            planned = fn(ds, *args)
            if planned is None:
                return
            try:
                raced = self._commit_pieces(
                    commit, operations, ds, read_version, planned, attempt
                )
            except BaseException as exc:
                if attempt == rounds or not is_commit_conflict(exc):
                    raise
                logger.info(
                    "Lance commit conflict on a payload update; reading "
                    "again (round %d of %d)",
                    attempt + 1,
                    rounds,
                )
                continue
            if not raced:
                return
            if attempt == rounds:
                raise WriteRaceError(
                    "Other commits kept landing on a filter-selected payload "
                    f"update; gave up after {rounds} commits "
                    "(LANCE_WRITE_CONFLICT_ROUNDS)"
                )

    def _commit_pieces(
        self,
        commit: Callable[..., Any],
        operations: int,
        ds: Any,
        read_version: int,
        planned: _PayloadWrite,
        attempt: int,
    ) -> bool:
        """Commit a step's pieces in order (see :meth:`_read_derived`).
        Returns ``True`` on a race: the handle is not at ``read_version``
        plus the pieces committed so far."""
        mode, pieces = self._pieces(planned)
        for number, piece in enumerate(pieces, start=1):
            commit(
                batching.UPDATE,
                operations,
                self._write_piece,
                ds,
                piece,
                mode,
                planned,
                rows=piece.num_rows,
                piece=number,
                round=attempt,
            )
            # The handle holds the new version: read + pieces so far unless
            # another commit landed in between (Lance rebased onto it). Then
            # the later pieces' values may be stale: read again before
            # writing them. After the last piece only a filter group cares
            # (a row that commit added may match).
            if ds.version != read_version + number and (
                number < len(pieces) or planned.race_check
            ):
                return True
        return False

    def _pieces(
        self, planned: _PayloadWrite
    ) -> tuple[Literal["auto", "rewrite_rows"], list[pa.Table]]:
        """Split a step's rows into pieces of at most
        ``payload_rewrite_max_rows`` rows, filled with whole documents in a
        stable order (``doc_type``, ``doc_id``, then ``id``); a document
        above the limit gets pieces of its own, in ``id`` order. Returns the
        write mode and the pieces: ``rewrite_rows`` when the step changes an
        indexed field and needs at most ``PAYLOAD_PIECES_MAX`` pieces, else
        one in-place piece (ADR-047 §11)."""
        table = planned.table
        limit = self.payload_rewrite_max_rows
        if limit <= 0 or INDEXED_PAYLOAD_FIELDS.isdisjoint(planned.changed):
            return self._payload_write_mode(planned.changed, 1), [table]
        ids = table.column("id").to_pylist()
        docs: dict[tuple[str, str], list[int]] = {}
        for n, doc in enumerate(planned.docs):
            docs.setdefault(doc, []).append(n)
        pieces: list[list[int]] = []
        current: list[int] = []
        for doc in sorted(docs):
            rows = sorted(docs[doc], key=lambda n: ids[n])
            if len(rows) > limit:
                if current:
                    pieces.append(current)
                    current = []
                pieces.extend(rows[i : i + limit] for i in range(0, len(rows), limit))
                continue
            if len(current) + len(rows) > limit:
                pieces.append(current)
                current = []
            current.extend(rows)
        if current:
            pieces.append(current)
        mode = self._payload_write_mode(planned.changed, len(pieces))
        if mode == "auto":
            return mode, [table]
        return mode, [table.take(rows) for rows in pieces]

    def _write_piece(
        self,
        ds: lance.LanceDataset,
        table: pa.Table,
        mode: Literal["auto", "rewrite_rows"],
        planned: _PayloadWrite,
    ) -> Any:
        """One piece: a single matched-only ``merge_insert`` on ``id``, one
        Lance commit that deletes and writes its rows at once (never a
        separate delete and insert). An id deleted meanwhile is not created
        again."""
        builder = ds.merge_insert("id").when_matched_update_all().write_mode(mode)
        if planned.replayable:
            builder = builder.retry_timeout(self.write_retry_timeout)
        else:
            # Values come from a read: never replayed (_read_derived).
            builder = builder.conflict_retries(0)
        returned = builder.execute(table)
        _notify_list_indexes(planned.changed, mode)
        return returned

    def _update_ids(
        self,
        ds: lance.LanceDataset,
        fieldset: frozenset[str],
        rows: dict[str, dict[str, Any]],
    ) -> _PayloadWrite | None:
        """Read the rows of one id-selected group and compute their new
        values; rows that already hold them are left out, so a repeat after
        a conflict writes only the rest."""
        typed_keys = sorted(k for k in fieldset if k in TYPED_FIELDS)
        # Every key but ``excerpt`` is in ``payload``: a read-modify-write.
        loose_keys = sorted(k for k in fieldset if k != EXCERPT)
        schema_fields = [ds.schema.field("id")]
        schema_fields += [ds.schema.field(k) for k in typed_keys]
        if not loose_keys:
            # ``excerpt`` alone: nothing read, Lance may replay it.
            source: dict[str, list[Any]] = {"id": list(rows)}
            for key in typed_keys:
                source[key] = [_typed_value(key, rows[i][key]) for i in rows]
            table = pa.Table.from_pydict(source, schema=pa.schema(schema_fields))
            return _PayloadWrite(
                table, fieldset, [("", i) for i in rows], replayable=True
            )
        where = "id IN (" + ", ".join(_quote(i) for i in rows) + ")"
        stored = ds.to_table(columns=["id", *typed_keys, "payload"], filter=where)
        out: list[dict[str, Any]] = []
        docs: list[tuple[str, str]] = []
        for scanned in stored.to_pylist():
            row_id = scanned["id"]
            changes = rows[row_id]
            payload = json.loads(scanned["payload"]) if scanned["payload"] else {}
            before = dict(payload)
            _apply(payload, {k: changes[k] for k in loose_keys})
            row = {"id": row_id}
            for key in typed_keys:
                row[key] = _typed_value(key, changes[key])
            if payload == before and all(row[k] == scanned[k] for k in typed_keys):
                continue  # already holds its values
            row["payload"] = _json(payload)
            out.append(row)
            docs.append(_doc_key(before, row_id))
        if not out:
            return None
        schema_fields.append(ds.schema.field("payload"))
        table = pa.Table.from_pylist(out, schema=pa.schema(schema_fields))
        return _PayloadWrite(table, fieldset, docs)

    def _update_filters(
        self, ds: lance.LanceDataset, updates: list[PayloadUpdate]
    ) -> _PayloadWrite | None:
        """One group of filter-selected updates (``_joins``): one scan of
        the rows any filter matches, the updates applied in order per row in
        memory. No filter of the group reads a field the group changes, so
        each filter's matches at the read version are its matches when its
        turn comes. Only rows whose values change are returned, with the
        race check of ``_read_derived`` asked for."""
        changed = {k for u in updates for k in u.changes}
        typed_keys = sorted(k for k in changed if k in TYPED_FIELDS)
        loose = any(k != EXCERPT for k in changed)
        columns = ["id", *typed_keys] + (["payload"] if loose else [])
        # One scan for the whole group: each filter is a boolean column of
        # it, so the number of scans does not grow with the group. NULL in
        # such a column means "no match", as in a WHERE clause.
        sql = []
        for update in updates:
            assert update.filter is not None
            sql.append(self._sql(update.filter, ds))
        flags = [f"_group_match_{i}" for i in range(len(sql))]
        table = ds.to_table(
            columns={
                **{c: c for c in columns},
                **dict(zip(flags, sql, strict=True)),
            },
            filter=" OR ".join(f"({q})" for q in sql),
        )
        if not table.num_rows:
            return None
        rows = []
        docs: list[tuple[str, str]] = []
        for scanned in table.to_pylist():
            row = {c: scanned[c] for c in columns}
            before = dict(row)
            payload = json.loads(row["payload"] or "{}") if loose else {}
            stored = dict(payload)
            for update, flag in zip(updates, flags, strict=True):
                if scanned[flag] is not True:
                    continue
                for key, value in update.changes.items():
                    if key in TYPED_FIELDS:
                        row[key] = _typed_value(key, value)
                _apply(payload, update.changes)
            if payload == stored and all(row[k] == before[k] for k in typed_keys):
                continue  # already holds the group's values
            if loose:
                row["payload"] = _json(payload)
            rows.append(row)
            docs.append(_doc_key(stored, row["id"]))
        if not rows:
            return None
        schema = pa.schema([ds.schema.field(c) for c in columns])
        return _PayloadWrite(
            pa.Table.from_pylist(rows, schema=schema),
            frozenset(changed),
            docs,
            race_check=True,
        )

    def _payload_write_mode(
        self, changed: Iterable[str], pieces: int
    ) -> Literal["auto", "rewrite_rows"]:
        """``rewrite_rows`` for a step that changes an indexed column and
        splits into at most ``PAYLOAD_PIECES_MAX`` pieces of at most
        ``payload_rewrite_max_rows`` rows, else ``auto``.

        On pylance 15.0.0 a partial-schema ``merge_insert`` on the indexed
        ``id`` patches the columns in place, and every fragment it touches
        leaves each index over a patched column, however few of its rows
        changed. ``rewrite_rows`` deletes the matched rows and writes them
        whole into a new fragment (Lance fills in the columns the source
        lacks), so the indexes miss only those rows. Larger steps keep the
        in-place patch as one commit: rewriting them piece by piece takes
        longer than the patch plus one list-index update (ADR-047 §11)."""
        if (
            self.payload_rewrite_max_rows > 0
            and 0 < pieces <= PAYLOAD_PIECES_MAX
            and not INDEXED_PAYLOAD_FIELDS.isdisjoint(changed)
        ):
            return "rewrite_rows"
        return "auto"

    def _update_where(self, ds: lance.LanceDataset, update: PayloadUpdate) -> None:
        """A single filter update of ``excerpt`` alone: no read-derived
        values, so it keeps Lance's own conflict retries."""
        assert update.filter is not None
        where = self._sql(update.filter, ds)
        ds.update(
            {k: _literal(k, v) for k, v in update.changes.items()},
            where=where,
            retry_timeout=self.write_retry_timeout,
        )

    # --- reads -----------------------------------------------------------

    @store_call("get_chunks")
    async def get_chunks(
        self,
        ids: Sequence[ChunkId],
        *,
        with_vectors: bool = False,
        fields: Sequence[str] | None = None,
    ) -> list[ChunkRecord]:
        if not ids:
            return []
        return await self._run(self._get, list(ids), with_vectors, fields)

    def _get(self, ids, with_vectors, fields) -> list[ChunkRecord]:
        ds = self._ds()
        where = "id IN (" + ", ".join(_quote(encode_id(i)) for i in ids) + ")"
        table = ds.to_table(
            columns=self._read_columns(ds, with_vectors=with_vectors, fields=fields),
            filter=where,
        )
        found = {
            r["id"]: self._record(r, with_vectors=with_vectors, fields=fields)
            for r in table.to_pylist()
        }
        return [found[k] for k in (encode_id(i) for i in ids) if k in found]

    @store_call("list_chunks")
    async def list_chunks(
        self,
        filter: Filter | None = None,
        cursor: ChunkId | None = None,
        limit: int = 100,
        *,
        with_vectors: bool = False,
        fields: Sequence[str] | None = None,
    ) -> ChunkPage:
        return await self._run(self._list, filter, cursor, limit, with_vectors, fields)

    def _list(self, filter, cursor, limit, with_vectors, fields) -> ChunkPage:
        ds = self._ds()
        full_text, filter = _split_full_text(filter)
        parts = []
        if filter is not None:
            parts.append(self._sql(filter, ds))
        if cursor is not None:
            parts.append(f"id >= {_quote(encode_id(cursor))}")
        columns = self._read_columns(ds, with_vectors=with_vectors, fields=fields)
        where = " AND ".join(parts) or None

        def scan(**full_text_scan: Any) -> list[dict[str, Any]]:
            # Lance sorts by id and stops after limit + 1 rows (one to tell
            # whether a next page exists), instead of every match in Python.
            return (
                ds.scanner(
                    columns=columns,
                    filter=where,
                    order_by=["id"],
                    limit=limit + 1,
                    **full_text_scan,
                )
                .to_table()
                .to_pylist()
            )

        if full_text is None:
            rows = scan()
        else:
            # A phrase or word filter under the top-level And runs as Lance's
            # own full-text query, the rest as its filter. An Or of several
            # leaves runs one scan per leaf, merged by id here: workaround for
            # lance-format/lance#11258 (seen on pylance 15.0.0), where one
            # BooleanQuery with a prefilter loses matches (see
            # _full_text_query). Return to one BooleanQuery scan once a
            # stable pylance release with the fix is pinned.
            merged: dict[Any, dict[str, Any]] = {}
            for leaf in _full_text_leaves(full_text):
                for row in scan(
                    full_text_query=_full_text_query(leaf),
                    prefilter=True,
                    # Rows only, no _score: keeps Lance from warning on every
                    # page.
                    disable_scoring_autoprojection=True,
                ):
                    merged.setdefault(row["id"], row)
            rows = [merged[k] for k in sorted(merged)][: limit + 1]
        page, rest = rows[:limit], rows[limit:]
        return ChunkPage(
            chunks=[
                self._record(r, with_vectors=with_vectors, fields=fields) for r in page
            ],
            next_cursor=decode_id(rest[0]["id"]) if rest else None,
        )

    async def iter_chunks(
        self,
        filter: Filter | None = None,
        *,
        fields: Sequence[str] | None = None,
        with_vectors: bool = False,
        batch_size: int = 1024,
    ) -> AsyncGenerator[list[ChunkRecord], None]:
        """Every matching chunk from one scan of one table version, in no
        order, one batch of at most ``batch_size`` per worker-thread call.

        ``list_chunks`` paging sorts all remaining matches on every page, so
        a full listing reads far more than the table; this reads it once.
        The version is opened at the start (a record may be older than the
        row by the time the caller sees it): for read-only listings. A filter
        with full-text nodes is not streamed: it pages ``list_chunks`` (the
        per-leaf workaround in ``_list``). A removed-file error in the middle
        of the stream is raised, not retried: a restart would yield rows
        twice. The reader is closed when the consumer stops early.
        """
        full_text, _ = _split_full_text(filter)
        if full_text is not None:
            cursor = None
            while True:
                page = await self.list_chunks(
                    filter,
                    cursor,
                    batch_size,
                    with_vectors=with_vectors,
                    fields=fields,
                )
                if page.chunks:
                    yield page.chunks
                cursor = page.next_cursor
                if cursor is None:
                    return
        reader = await self._run(
            self._open_reader, filter, with_vectors, fields, batch_size
        )
        try:
            while True:
                rows = await anyio.to_thread.run_sync(reader.read_next)
                if rows is None:
                    return
                for start in range(0, len(rows), batch_size):
                    yield [
                        self._record(r, with_vectors=with_vectors, fields=fields)
                        for r in rows[start : start + batch_size]
                    ]
        finally:
            reader.close()

    def _open_reader(self, filter, with_vectors, fields, batch_size) -> _BatchReader:
        ds = self._ds()
        columns = self._read_columns(ds, with_vectors=with_vectors, fields=fields)
        where = self._sql(filter, ds) if filter is not None else None
        scanner = ds.scanner(columns=columns, filter=where, batch_size=batch_size)
        return _BatchReader(scanner.to_reader())

    @store_call("count")
    async def count(self, filter: Filter | None = None, *, exact: bool = True) -> int:
        # count_rows is always exact; ``exact`` only matters to Qdrant.
        del exact
        return await self._run(self._count, filter)

    def _count(self, filter: Filter | None) -> int:
        ds = self._ds()
        where = self._where(filter, ds)
        return ds.count_rows(where) if where else ds.count_rows()

    # --- search ----------------------------------------------------------

    def _dense_ranking(
        self,
        ds: lance.LanceDataset,
        column: str,
        vector: Sequence[float],
        where: str | None,
        k: int,
    ) -> list[tuple[int, int, float]]:
        # No ``<column> IS NOT NULL``: it would read the whole vector column.
        # A row without a vector never matches: the flat KNN skips null
        # distances and the index holds no such row. ``allowed`` may count
        # such rows, which only raises the cap on ``k``.
        allowed = self._allowed_rows(ds, where)
        if allowed == 0:
            return []
        nearest: dict[str, Any] = {
            "column": column,
            "q": list(vector),
            "k": min(k, allowed),
            "metric": "cosine",
        }
        index = self._vector_index(ds, column)
        if index is None:
            nearest["use_index"] = False
        elif allowed > self.exact_scan_max_rows:
            nearest["use_index"] = True
            nearest["minimum_nprobes"] = self._nprobes(ds, index)
        else:
            # A narrow filter: a partial probe stops at k allowed rows and
            # misses the ones in the partitions it skipped, so probe every
            # partition, but only when the whole index stays in the cache.
            # Otherwise each probe reads from storage: scan exactly.
            partitions = self._narrow_filter_partitions(ds, index)
            nearest["use_index"] = partitions is not None
            if partitions is not None:
                nearest["minimum_nprobes"] = partitions
        if nearest["use_index"]:
            if self.search_candidates > 0:
                # Full vectors re-rank at least this many index candidates;
                # refine_factor=1 still re-ranks the k results when k is as
                # large. 0 turns the re-rank off (approximate distances).
                nearest["refine_factor"] = max(
                    1, math.ceil(self.search_candidates / nearest["k"])
                )
        # No ``id`` column: rankings key on the row id (valid for this ``ds``)
        # and ``_hits`` reads ``id`` once, for the final hits (ADR-047 §13).
        table = ds.to_table(
            columns=["_distance"],
            nearest=nearest,
            filter=where,
            prefilter=True,
            with_row_id=True,
            disable_scoring_autoprojection=True,
        )
        return [
            (r, r, 1.0 - float(d))
            for r, d in zip(
                table.column("_rowid").to_pylist(),
                table.column("_distance").to_pylist(),
                strict=True,
            )
        ]

    def _allowed_rows(self, ds: lance.LanceDataset, where: str | None) -> int:
        """``count_rows(where)`` on ``ds``, cached by (version, filter SQL)."""
        key = (ds.version, where)
        with self._allowed_counts_lock:
            known = self._allowed_counts.get(key)
            if known is not None:
                self._allowed_counts.move_to_end(key)
                return known
        allowed = ds.count_rows(where) if where else ds.count_rows()
        with self._allowed_counts_lock:
            self._allowed_counts[key] = allowed
            while len(self._allowed_counts) > _ALLOWED_COUNT_CACHE_SIZE:
                self._allowed_counts.popitem(last=False)
        return allowed

    def _vector_index(self, ds: lance.LanceDataset, column: str) -> Any | None:
        for idx in ds.describe_indices():
            if column in idx.field_names and "IVF" in str(idx.index_type).upper():
                return idx
        return None

    def _nprobes(self, ds: lance.LanceDataset, index: Any) -> int:
        """LANCE_NPROBES, or for ``auto`` ceil(partitions / 5) of the built index."""
        if not lance_options.is_auto(self.nprobes):
            return int(self.nprobes)
        return lance_options.auto_nprobes(self._index_partitions(ds, index))

    def _index_partitions(self, ds: lance.LanceDataset, index: Any) -> int:
        """The partition count of the built index (not of the setting)."""
        return self._index_info(ds, index)[0]

    def _index_info(self, ds: lance.LanceDataset, index: Any) -> tuple[int, int | None]:
        """Partition count and cache estimate of the built index, read once.

        Cached by index name and segment UUIDs, so a rebuilt or merged index
        is read afresh and a search makes no extra storage read. The
        estimate is ``None`` when the stats lack a field it needs.
        """
        key = (index.name, *(str(getattr(s, "uuid", "")) for s in index.segments))
        known = self._index_info_by_key.get(key)
        if known is None:
            stats = ds.stats.index_stats(index.name)
            partitions = max(int(s["num_partitions"]) for s in stats["segments"])
            known = (partitions, estimate_index_cache_bytes(stats))
            self._index_info_by_key[key] = known
            self._log_narrow_filter_method(index.name, known[1])
        return known

    def _narrow_filter_partitions(
        self, ds: lance.LanceDataset, index: Any
    ) -> int | None:
        """Every partition when the index fits the cache, else ``None``.

        Depends only on the index stats and the cap, never on what the
        cache holds now, so concurrent searches all choose the same way.
        """
        try:
            partitions, estimate = self._index_info(ds, index)
        except Exception:  # noqa: BLE001 - unreadable stats: exact scan
            logger.debug(
                "Lance index stats unreadable for %s", index.name, exc_info=True
            )
            return None
        if estimate is None or estimate > self._index_cache_size_bytes:
            return None
        return partitions

    def _log_narrow_filter_method(self, name: str, estimate: int | None) -> None:
        cap = self._index_cache_size_bytes
        if estimate is not None and estimate <= cap:
            logger.info(
                "Lance vector index %s: cache estimate %d of %d bytes "
                "(LANCE_INDEX_CACHE_SIZE_BYTES); narrow filters probe every partition",
                name,
                estimate,
                cap,
            )
        else:
            logger.info(
                "Lance vector index %s: cache estimate %s of %d bytes does not "
                "fit LANCE_INDEX_CACHE_SIZE_BYTES; narrow filters scan exactly "
                "(raise LANCE_INDEX_CACHE_SIZE_BYTES to probe every partition)",
                name,
                "unknown" if estimate is None else str(estimate),
                cap,
            )

    def _keyword_ranking(
        self, ds: lance.LanceDataset, sparse: SparseVector, where: str | None, k: int
    ) -> list[tuple[int, int, float]]:
        text = keyword_tokens(sparse, self._params())
        if not text:
            return []
        table = ds.to_table(
            columns=["_score"],
            full_text_query=MatchQuery(text, "keyword"),
            filter=where,
            prefilter=True,
            limit=k,
            with_row_id=True,
            disable_scoring_autoprojection=True,
        )
        rows = table.column("_rowid").to_pylist()
        return list(
            zip(
                rows,
                rows,
                (float(s) for s in table.column("_score").to_pylist()),
                strict=True,
            )
        )

    def _hits(
        self, ds: lance.LanceDataset, ranked: list[tuple[int, int, float]]
    ) -> list[SearchHit]:
        """Fetch ranked rows by row id on the ``ds`` that ranked them (a row
        id is valid for that version only), reading ``id``, ``payload`` and
        ``excerpt``. The scan does not keep the order of the row ids, so the
        rows are put back in rank order here; a missing row is dropped. The
        rankings carry the row id only; ``id`` is read here, once."""
        if not ranked:
            return []
        where = "_rowid IN (" + ", ".join(str(int(r)) for _, r, _ in ranked) + ")"
        table = ds.to_table(
            columns=["id", "payload", EXCERPT], filter=where, with_row_id=True
        )
        rows = {r["_rowid"]: r for r in table.to_pylist()}
        hits = []
        for _, r, s in ranked:
            row = rows.get(r)
            if row is None:
                continue
            record = self._record(row, with_vectors=False, fields=None)
            hits.append(
                SearchHit(id=decode_id(row["id"]), score=s, payload=record.payload)
            )
        return hits

    def _finish(self, ds, request: SearchRequest, rank, depth: int) -> SearchResult:
        """Threshold, limit and client-side grouping of a ranking function."""
        while True:
            ranked = rank(depth)
            if request.score_threshold is not None:
                ranked = [
                    (i, r, s) for i, r, s in ranked if s >= request.score_threshold
                ]
            if not request.group_by_document:
                return SearchResult(hits=self._hits(ds, ranked[: request.limit]))
            hits = self._hits(ds, ranked)
            groups: dict[Any, list[SearchHit]] = {}
            for hit in hits:
                # doc_id is not unique across types (ADR-047 §13).
                doc = (hit.payload.get("doc_type"), hit.payload.get("doc_id"))
                bucket = groups.get(doc)
                if bucket is None:
                    if len(groups) >= request.limit:
                        continue
                    bucket = groups[doc] = []
                if len(bucket) < request.group_size:
                    bucket.append(hit)
            exhausted = len(ranked) < depth
            if len(groups) >= request.limit or exhausted:
                return SearchResult(
                    hits=[h for g in groups.values() for h in g], groups=groups
                )
            depth *= 2

    @store_call("search", search_kind="dense")
    async def search_dense(
        self, vector: Sequence[float], request: SearchRequest
    ) -> SearchResult:
        return await self._timed_search(
            "dense", self._run(self._search_dense, list(vector), request)
        )

    def _search_dense(self, vector, request: SearchRequest) -> SearchResult:
        ds = self._ds()
        where = self._where(request.filter, ds)
        depth = (
            request.limit
            * max(request.group_size, 1)
            * (4 if request.group_by_document else 1)
        )
        return self._finish(
            ds,
            request,
            lambda k: self._dense_ranking(ds, "dense", vector, where, k),
            depth,
        )

    @store_call("search", search_kind="keyword")
    async def search_keyword(
        self, sparse: SparseVector, request: SearchRequest
    ) -> SearchResult:
        return await self._timed_search(
            "keyword", self._run(self._search_keyword, sparse, request)
        )

    def _search_keyword(self, sparse, request: SearchRequest) -> SearchResult:
        ds = self._ds()
        where = self._where(request.filter, ds)
        depth = (
            request.limit
            * max(request.group_size, 1)
            * (4 if request.group_by_document else 1)
        )
        return self._finish(
            ds, request, lambda k: self._keyword_ranking(ds, sparse, where, k), depth
        )

    @store_call("search", search_kind="hybrid")
    async def search_hybrid(
        self,
        request: SearchRequest,
        *,
        dense: Sequence[float] | None,
        sparse: SparseVector,
        fusion: Fusion = Fusion.RRF,
        k: int = 60,
        image: Sequence[float] | None = None,
        image_filter: Filter | None = None,
        image_score_threshold: float | None = None,
        prefetch_limit: int | None = None,
    ) -> SearchResult:
        if fusion not in self.capabilities.fusions:
            raise UnsupportedByStore(f"search_hybrid(fusion={fusion})", self.name)
        if image is not None:
            raise UnsupportedByStore("search_hybrid(image)", self.name)
        return await self._timed_search(
            "hybrid",
            self._run(self._search_hybrid, request, dense, sparse, k, prefetch_limit),
        )

    def _search_hybrid(self, request, dense, sparse, k, prefetch_limit) -> SearchResult:
        ds = self._ds()
        where = self._where(request.filter, ds)

        def fused(depth: int) -> list[tuple[int, int, float]]:
            # The dense ranking runs in one extra thread while the keyword
            # ranking runs here, both on the same ``ds`` (one version). The
            # thread cannot be cancelled, so it is always joined before an
            # error of either ranking is raised: never a one-sided fusion.
            box: dict[str, Any] = {}
            worker: threading.Thread | None = None
            if dense is not None:
                ctx = contextvars.copy_context()

                def run_dense() -> None:
                    try:
                        box["dense"] = ctx.run(
                            self._dense_ranking, ds, "dense", dense, where, depth
                        )
                    except BaseException as exc:  # re-raised by the caller
                        box["error"] = exc

                worker = threading.Thread(
                    target=run_dense, name="lance-dense-ranking", daemon=True
                )
                worker.start()
            try:
                keyword = self._keyword_ranking(ds, sparse, where, depth)
            finally:
                if worker is not None:
                    worker.join()
            if "error" in box:
                raise box["error"]
            rankings = [keyword] if dense is None else [box["dense"], keyword]
            # Both rankings ran on the same ``ds``, so a row id is one row:
            # fusion keys on it. Ties are ordered by row id.
            scores: dict[int, float] = {}
            for ranking in rankings:
                for rank, (_, row_id, _score) in enumerate(ranking):
                    scores[row_id] = scores.get(row_id, 0.0) + 1.0 / (k + rank + 1)
            return [
                (r, r, s)
                for r, s in sorted(scores.items(), key=lambda kv: (-kv[1], kv[0]))
            ]

        depth = prefetch_limit or request.limit * 2
        if request.group_by_document:
            depth *= max(request.group_size, 1) * 2
        return self._finish(ds, request, fused, depth)

    @store_call("search", search_kind="exact")
    async def search_exact(
        self,
        query: str,
        request: SearchRequest,
        cursor: ChunkId | None = None,
        *,
        fields: Sequence[str] | None = None,
    ) -> ChunkPage:
        if request.group_by_document:
            raise ValueError("search_exact does not group; the caller dedups the pages")
        match = Or((Phrase("excerpt", query), TextMatch("file_path", query)))
        node = match if request.filter is None else And((request.filter, match))
        return await self._timed_search(
            "exact",
            self.list_chunks(node, cursor=cursor, limit=request.limit, fields=fields),
        )

    # --- metadata and stats ----------------------------------------------

    async def get_collection_metadata(self) -> dict[str, Any] | None:
        return await self._run(self._get_metadata)

    def blocking_metadata_read(self) -> dict[str, Any] | None:
        """The blocking read behind :meth:`get_collection_metadata`, for a
        caller that runs it in a thread it can abandon (the status endpoint:
        ``_run`` waits for its thread, so a cancel scope cannot bound it)."""
        return self._get_metadata()

    def _get_metadata(self) -> dict[str, Any] | None:
        raw = (self._ds().schema.metadata or {}).get(_METADATA_KEY.encode())
        return json.loads(raw) if raw else None

    async def set_collection_metadata(self, metadata: dict[str, Any]) -> None:
        await self._submit(
            batching.Op(batching.METADATA, dict(metadata), rows=1, barrier=True)
        )

    def _set_metadata(self, metadata: dict[str, Any]) -> None:
        ds = self._writable()
        current = {
            k.decode(): v.decode() for k, v in (ds.schema.metadata or {}).items()
        }
        current[_METADATA_KEY] = _json(
            {
                "embedding_identity": metadata.get("embedding_identity"),
                "chunking_config": metadata.get("chunking_config"),
            }
        )
        ds.update_schema_metadata(current, replace=True)

    async def stats(self) -> StoreStats:
        return await self._run(self._stats)

    def _stats(self) -> StoreStats:
        ds = self._ds()
        return StoreStats(
            chunks=ds.count_rows(),
            extra={"version": ds.version, "fragments": len(ds.get_fragments())},
        )


def _check_changes(changes: dict[str, Any]) -> None:
    for key in changes:
        if key in _RESERVED or key == "payload":
            raise ValueError(f"{key!r} is not a payload field")


def _follow_error(op: batching.Op) -> BaseException | None:
    """The error of the first op ``op`` follows that failed, or one when a
    followed op is not done yet (a guard: arrival order and ``plan``
    commit it first)."""
    for followed in op.follows:
        if followed.error is not None:
            return followed.error
        if not followed.done:
            return RuntimeError("Lance write: a followed operation is not committed")
    return None


def _check_filter(node: Filter) -> None:
    """Raise what ``_sql`` would for ``node``, with no read: unknown nodes
    and untyped fields fail before the operation is queued."""
    match node:
        case Eq(field=key) | AnyOf(field=key) | IsEmpty(field=key):
            _column(key)
        case Range():
            for bound in (node.gt, node.gte, node.lt, node.lte):
                if bound is not None:
                    _bound(node.field, bound)
            _column(node.field)
        case TextMatch(field=key) | Phrase(field=key):
            _text_column(key)
        case And(children=children) | Or(children=children):
            for child in children:
                _check_filter(child)
        case Not(child=child):
            _check_filter(child)
        case _:
            raise TypeError(f"Unknown filter node: {node!r}")


def _text_column(field: str) -> str:
    if field not in TEXT_FIELDS:
        raise UnsupportedByStore(f"text match on field {field!r}", "lance")
    return field


def _payload_steps(
    updates: list[tuple[Any, PayloadUpdate]],
) -> tuple[list[tuple[Any, ...]], list[set[int]]]:
    """The ordered steps of :meth:`LanceVectorStore._update_payloads` and,
    per step, the operations that queued its updates (order rule there)."""
    # Each step: ("filter", update) or ("ids", fieldset, {id: changes}).
    steps: list[tuple[Any, ...]] = []
    owners: list[set[int]] = []
    for owner, update in updates:
        _check_changes(update.changes)
        if update.ids is None:
            if steps and steps[-1][0] == "filters" and _joins(steps[-1][1], update):
                steps[-1][1].append(update)
                owners[-1].add(id(owner))
            else:
                steps.append(("filters", [update]))
                owners.append({id(owner)})
            continue
        fieldset = frozenset(update.changes)
        ids = [encode_id(i) for i in update.ids]
        target = _joinable_group(steps, fieldset, set(ids))
        if target is None:
            target = {}
            steps.append(("ids", fieldset, target))
            owners.append(set())
        owners[next(n for n, s in enumerate(steps) if s[-1] is target)].add(id(owner))
        for row_id in ids:
            target[row_id] = dict(update.changes)
    return steps, owners


def _excerpt_only(group: list[PayloadUpdate]) -> bool:
    """A filter group of one update that changes only ``excerpt``."""
    return len(group) == 1 and set(group[0].changes) == {EXCERPT}


def _joinable_group(
    steps: list[tuple[Any, ...]], fieldset: frozenset[str], ids: set[str]
) -> dict[str, dict[str, Any]] | None:
    """The latest group of ``fieldset`` an update of ``ids`` may join without
    moving ahead of a step that could touch the same rows, else None."""
    for step in reversed(steps):
        if step[0] == "filters":
            return None
        if step[1] == fieldset:
            return step[2]
        if ids & step[2].keys():
            return None
    return None


def filter_fields(node: Filter) -> frozenset[str]:
    """The fields a filter reads: the ``field`` of each of its nodes,
    through ``And``, ``Or`` and ``Not``."""
    if isinstance(node, And | Or):
        return frozenset().union(*(filter_fields(c) for c in node.children))
    if isinstance(node, Not):
        return filter_fields(node.child)
    return frozenset({node.field})  # type: ignore[union-attr]


def _joins(group: list[PayloadUpdate], update: PayloadUpdate) -> bool:
    """Whether a filter-selected ``update`` may join ``group``: its filter
    reads no field the group changes, it changes no field a filter of the
    group reads, and its own filter reads no field it changes (such an
    update is alone in its group). Then a repeated pass over the group's
    rows gives the same rows as one pass."""
    assert update.filter is not None
    reads = filter_fields(update.filter)
    changes = set(update.changes)
    if reads & changes:
        return False
    if any(filter_fields(u.filter) & set(u.changes) for u in group if u.filter):
        return False
    group_changes = {k for u in group for k in u.changes}
    group_reads = frozenset().union(
        *(filter_fields(u.filter) for u in group if u.filter is not None)
    )
    return not (reads & group_changes) and not (changes & group_reads)


def _without_meta(schema: pa.Schema) -> pa.Schema:
    return schema.remove_metadata()


__all__ = [
    "COMMIT_METHOD",
    "COMMIT_METHOD_CONDITIONAL",
    "COMMIT_METHOD_KEY",
    "LANCE_CAPABILITIES",
    "LIST_FIELDS",
    "TYPED_FIELDS",
    "PRIMARY_KEY_METADATA",
    "VECTOR_INDEX_TYPES",
    "CommitMethodMismatch",
    "LanceVectorStore",
    "PAYLOAD_FORMAT",
    "PAYLOAD_FORMAT_KEY",
    "PayloadFormatMismatch",
    "check_payload_format",
    "PrimaryKeyMissing",
    "check_primary_key",
    "decode_id",
    "encode_id",
]
