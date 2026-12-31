"""Store-neutral types of the vector store protocol (ADR-047).

Nothing here imports a store client library, so the protocol stays importable
on a core install without the ``semantic`` extra
(``tests/unit/test_core_import_boundary.py``).
"""

from __future__ import annotations

import enum
from collections.abc import Sequence
from dataclasses import dataclass, field
from datetime import datetime
from typing import Any, Protocol, runtime_checkable

ChunkId = str | int
Scalar = str | int | float | bool


# --- Chunk records ----------------------------------------------------------


@dataclass(frozen=True)
class SparseVector:
    """A sparse (BM25) vector: parallel lists of term indices and weights."""

    indices: tuple[int, ...]
    values: tuple[float, ...]


@dataclass(frozen=True)
class ChunkRecord:
    """One stored chunk: its id, its vectors and its payload."""

    id: ChunkId
    payload: dict[str, Any]
    dense: tuple[float, ...] | None = None
    sparse: SparseVector | None = None
    image: tuple[float, ...] | None = None


@dataclass(frozen=True)
class ChunkPage:
    """One page of ``list_chunks``; ``next_cursor`` is None on the last page."""

    chunks: list[ChunkRecord]
    next_cursor: ChunkId | None


# --- Filter tree --------------------------------------------------------------
#
# Negation semantics: ``Not(x)`` is true for a row where the field ``x`` tests
# is missing or null. That is what Qdrant's ``must_not`` does, and every store
# must keep it (a SQL store generates ``field IS NULL OR field != value``).


@dataclass(frozen=True)
class Eq:
    """``field`` equals ``value``; on a list field, the list contains it."""

    field: str
    value: Scalar


@dataclass(frozen=True)
class AnyOf:
    """``field`` equals one of ``values``; on a list field, any element does."""

    field: str
    values: tuple[Scalar, ...]


@dataclass(frozen=True)
class Range:
    """Numeric or datetime range; every bound is optional."""

    field: str
    gt: float | datetime | None = None
    gte: float | datetime | None = None
    lt: float | datetime | None = None
    lte: float | datetime | None = None


@dataclass(frozen=True)
class TextMatch:
    """Every word of ``text`` appears as a whole word in ``field`` (any order)."""

    field: str
    text: str


@dataclass(frozen=True)
class Phrase:
    """The words of ``text`` appear consecutively, as whole words, in ``field``."""

    field: str
    text: str


@dataclass(frozen=True)
class IsEmpty:
    """``field`` is missing, null or an empty list."""

    field: str


@dataclass(frozen=True)
class And:
    children: tuple[Filter, ...]


@dataclass(frozen=True)
class Or:
    children: tuple[Filter, ...]


@dataclass(frozen=True)
class Not:
    """True where ``child`` is false, including rows missing the tested field."""

    child: Filter


Filter = Eq | AnyOf | Range | TextMatch | Phrase | IsEmpty | And | Or | Not


def all_of(*children: Filter) -> And:
    return And(tuple(children))


def any_of(*children: Filter) -> Or:
    return Or(tuple(children))


# --- Capabilities ---------------------------------------------------------


class Fusion(enum.StrEnum):
    RRF = "rrf"
    DBSF = "dbsf"


class KeywordRanking(enum.StrEnum):
    SPARSE_BM25 = "sparse_bm25"
    FULL_TEXT = "full_text"


class Grouping(enum.StrEnum):
    NATIVE = "native"
    CLIENT = "client"


class ReadAfterWrite(enum.StrEnum):
    IMMEDIATE = "immediate"
    AFTER_REFRESH = "after_refresh"


DEFAULT_UPSERT_BATCH_ROWS = 100
"""Chunks per ``upsert_chunks`` call unless the store asks for another size."""


@dataclass(frozen=True)
class Capabilities:
    keyword_ranking: KeywordRanking
    fusions: frozenset[Fusion]
    image_vectors: bool
    grouping: Grouping
    read_after_write: ReadAfterWrite
    # The store can search image vectors (it may store them without that).
    image_search: bool = True
    # How many chunks one ``upsert_chunks`` call should hold (ADR-047 §4).
    # The processor splits a document's chunks into calls of this size.
    upsert_batch_rows: int = DEFAULT_UPSERT_BATCH_ROWS
    # A document write may upsert first and then clean up with one
    # ``delete_where`` of an ``Or`` (ADR-047 §8). A store whose commits are
    # slow states it, so a document write costs two commits, not four. A
    # store stating it provides ``write_document(upserts, cleanup)``
    # (:class:`DocumentWriter`), which queues the upserts and the delete
    # together; the document write calls it without checking.
    combined_cleanup_delete: bool = False


@dataclass(frozen=True)
class DocumentWriteResult:
    """The cleanup delete's outcome of ``write_document``: ``done``,
    ``failed`` (with ``error``) or ``none`` (no cleanup was given)."""

    delete: str
    error: Exception | None = None


@runtime_checkable
class DocumentWriter(Protocol):
    """A store that states ``combined_cleanup_delete`` (ADR-047 §8)."""

    async def write_document(
        self,
        upserts: Sequence[Sequence[ChunkRecord]],
        cleanup: Filter | None,
        *,
        attributes: dict[str, Any] | None = None,
    ) -> DocumentWriteResult: ...


class UnsupportedByStore(Exception):
    """An operation the store does not support. Never an empty result."""

    def __init__(self, operation: str, store: str) -> None:
        self.operation = operation
        self.store = store
        super().__init__(
            f"Operation {operation!r} is not supported by the {store!r} vector store"
        )


# --- Search ---------------------------------------------------------------


@dataclass(frozen=True)
class SearchRequest:
    """Options shared by every search method.

    ``score_threshold`` applies to the score the method returns: the cosine
    score for dense search, the fused score for hybrid search. The image
    cosine floor of hybrid search is ``image_score_threshold``, separate.
    ``group_by_document`` returns at most ``group_size`` hits per document,
    keyed by ``(doc_type, doc_id)`` (``doc_id`` is not unique across types),
    and ``limit`` counts documents rather than chunks. Qdrant groups on one
    payload field, so with a top-level ``AnyOf("doc_type", ...)`` of two or
    more types it runs one grouped query per type and merges them by score.
    """

    filter: Filter | None = None
    limit: int = 10
    score_threshold: float | None = None
    group_by_document: bool = False
    group_size: int = 1


@dataclass(frozen=True)
class SearchHit:
    id: ChunkId
    score: float
    payload: dict[str, Any] = field(default_factory=dict)


@dataclass(frozen=True)
class SearchResult:
    """Hits ranked best first. When grouped, ``groups`` maps each document's
    ``(doc_type, doc_id)`` to its hits (in rank order) and ``hits`` is their
    flattening."""

    hits: list[SearchHit]
    groups: dict[Any, list[SearchHit]] | None = None


# --- Writes and stats -----------------------------------------------------


@dataclass(frozen=True)
class PayloadUpdate:
    """Set ``changes`` on the chunks selected by ``ids`` or by ``filter``."""

    changes: dict[str, Any]
    ids: tuple[ChunkId, ...] | None = None
    filter: Filter | None = None

    def __post_init__(self) -> None:
        if (self.ids is None) == (self.filter is None):
            raise ValueError("PayloadUpdate needs exactly one of ids or filter")


@dataclass(frozen=True)
class StoreStats:
    """Store-specific numbers for metrics; ``extra`` holds store-only ones."""

    chunks: int
    extra: dict[str, Any] = field(default_factory=dict)
