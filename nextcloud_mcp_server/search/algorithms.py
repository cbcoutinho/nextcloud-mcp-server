"""Base interfaces and data structures for search algorithms."""

import logging
from abc import ABC, abstractmethod
from collections.abc import Generator, Iterable, Mapping, Sequence
from contextlib import contextmanager
from dataclasses import dataclass
from typing import Any, Protocol, runtime_checkable

import anyio

from nextcloud_mcp_server.search.access_filter import build_ownership_filter
from nextcloud_mcp_server.vector import payload_keys
from nextcloud_mcp_server.vector.payload_keys import placeholder_filter
from nextcloud_mcp_server.vector.store.factory import get_vector_store
from nextcloud_mcp_server.vector.store.types import ChunkId, all_of

logger = logging.getLogger(__name__)


class QueryEmbeddingUnavailable(RuntimeError):
    """The search query could not be embedded within the search budget.

    Raised instead of waiting: the embedding provider's own timeout (120 s) and
    retries are sized for ingest, where riding out a GPU cold start is right,
    but a search that waits that long has outlived its caller. The HTTP API maps
    this to a 503 with ``code: "embedding_unavailable"``; keyword search
    (``algorithm: "bm25"``) does not embed and still works.
    """


@contextmanager
def query_embedding_budget(seconds: float) -> Generator[None]:
    """Bound the query-embedding call in the block to ``seconds``, failing fast.

    Any failure in the block (the limit, a gateway 5xx after the provider's
    retries, a misconfigured provider) becomes
    :class:`QueryEmbeddingUnavailable`, so every search surface reports one
    condition the same way. That deliberately includes programming errors
    raised by the provider: they surface as a 503 too, with the original
    exception chained as ``__cause__`` and logged by the API handler.
    Cancellation is a ``BaseException`` and passes through untouched.
    """
    try:
        with anyio.fail_after(seconds):
            yield
    except Exception as exc:
        raise QueryEmbeddingUnavailable(
            f"The search query could not be embedded ({type(exc).__name__}; "
            f"search limit {seconds:g}s). Keyword search (algorithm "
            '"bm25") does not need the embedding service.'
        ) from exc


@runtime_checkable
class NextcloudClientProtocol(Protocol):
    """Protocol for Nextcloud client supporting multi-document search.

    This protocol defines the interface that search algorithms need from a
    Nextcloud client to access documents across different apps (Notes, Files,
    Calendar, etc.). The client provides access to app-specific sub-clients
    that handle the actual API calls.

    Document types (e.g., "note", "file", "calendar") are NOT 1:1 with apps.
    For example, the Notes app specializes in markdown files, while Files/WebDAV
    handles multiple file types. The abstraction is at the document type level.

    Search algorithms query Qdrant to determine which document types are actually
    indexed before attempting to access them, enabling graceful cross-app search.
    """

    username: str

    # App-specific clients that search algorithms dispatch to
    @property
    def notes(self) -> Any:
        """Notes client for accessing note documents."""
        ...

    @property
    def webdav(self) -> Any:
        """WebDAV client for accessing file documents."""
        ...

    @property
    def calendar(self) -> Any:
        """Calendar client for accessing event/task documents."""
        ...

    @property
    def contacts(self) -> Any:
        """Contacts client for accessing contact card documents."""
        ...

    @property
    def deck(self) -> Any:
        """Deck client for accessing deck card documents."""
        ...

    @property
    def cookbook(self) -> Any:
        """Cookbook client for accessing recipe documents."""
        ...

    @property
    def tables(self) -> Any:
        """Tables client for accessing table row documents."""
        ...

    @property
    def news(self) -> Any:
        """News client for accessing news item documents."""
        ...

    @property
    def mail(self) -> Any:
        """Mail client for accessing mail message documents."""
        ...

    @property
    def collectives(self) -> Any:
        """Collectives client for accessing collective page documents."""
        ...

    # Top-level client helper (not a sub-client) used by verify-on-read to
    # gate file results on current vector-index tag membership.
    async def find_files_by_tag(
        self, tag_name: str, mime_type_filter: str | Sequence[str] | None = None
    ) -> list[dict]:
        """Return files carrying ``tag_name`` (folders expanded by MIME)."""
        ...


async def get_indexed_doc_types(
    user_id: str, accessible_owners: list[str] | None = None
) -> set[str]:
    """Query Qdrant to get actually-indexed document types for a user.

    This enables search algorithms to check which document types are available
    before attempting to search/verify them, allowing graceful cross-app search.

    Args:
        user_id: User ID to filter by.
        accessible_owners: Owner UIDs the user may read (self + share senders),
            as computed by ``access_filter.list_accessible_owners``. When
            provided, doc-type discovery is ACL-aware and matches the same
            ownership scope as the actual search (so a share recipient discovers
            cross-user doc_types). When ``None`` (the default), discovery is
            **self-only** — a recipient won't see doc_types that exist only in
            another owner's shared content. Pass the expanded set for cross-user
            discovery.

    Returns:
        Set of document type strings (e.g., {"note", "file", "calendar"})

    Example:
        >>> types = await get_indexed_doc_types("alice")
        >>> if "note" in types:
        ...     # Search notes
    """

    store = await get_vector_store()

    # Use one id-ordered page to sample documents and extract doc_types
    # Note: This could be optimized with a facet/aggregation query if Qdrant adds support
    try:
        page = await store.list_chunks(
            all_of(
                placeholder_filter(),  # Exclude placeholders from doc_type discovery
                # ACL-aware ownership scope (owner_id IN owners OR legacy
                # user_id == user_id), matching the real search filter.
                build_ownership_filter(user_id, accessible_owners),
            ),
            limit=1000,  # Sample size to discover types
            fields=["doc_type"],
        )

        doc_types: set[str] = {
            str(chunk.payload.get("doc_type"))
            for chunk in page.chunks
            if chunk.payload and chunk.payload.get("doc_type")
        }

        logger.debug("Found indexed document types for user %s: %s", user_id, doc_types)
        return doc_types

    except Exception as e:
        logger.warning("Failed to query Qdrant for doc_types: %s", e)
        return set()


@dataclass
class SearchResult:
    """A single search result with metadata and score.

    Attributes:
        id: Document ID — always a string. Producers stringify their native
            ID before writing to Qdrant so the keyword payload index on
            ``doc_id`` matches every point regardless of source doc_type.
            Public response models (e.g. ``SemanticSearchResult``) re-narrow
            this back to ``int`` at the MCP boundary via ``int(r.id)`` —
            see ``server/semantic.py`` for the narrowing site.
        doc_type: Document type (note, file, calendar, contact, etc.)
        title: Document title
        excerpt: Content excerpt showing match context
        score: Ranking score (≥ 0.0, higher is better). Meaningful only for
            ordering within one result set — NOT a calibrated relevance measure,
            and not comparable across queries.
            - RRF fusion: a rank artifact, ~``2/VECTOR_SEARCH_RRF_K`` at best
              (about 0.033 at the default k=60). Bounded by [0.0, 1.0] in
              principle, but nowhere near 1.0 in practice.
            - DBSF fusion: can exceed 1.0 (sum of normalized scores)
        metadata: Additional algorithm-specific metadata
        chunk_start_offset: Character position where chunk starts (None if not available)
        chunk_end_offset: Character position where chunk ends (None if not available)
        page_number: First (or only) page for PDF documents (None for other doc types)
        page_end: Last page for packed multi-page chunks; equals page_number for
            single-page chunks (None for other doc types)
        page_count: Total number of pages in PDF document (None for other doc types)
        chunk_index: Zero-based index of this chunk in the document
        total_chunks: Total number of chunks in the document
        point_id: Qdrant point ID for batch vector retrieval (None if not from Qdrant)
        user_id: User whose scan indexed the document (None if unknown)
        owner_id: Owner of the document (None if unknown)
        unverified: Set by a verifier that could not check access
    """

    id: str
    doc_type: str
    title: str
    excerpt: str
    score: float
    # Cross-encoder relevance, when the optional rerank stage ran; None
    # otherwise. Deliberately a SEPARATE field rather than an overwrite of
    # ``score``:
    #   * ``score_threshold`` is applied inside Qdrant against the retrieval
    #     score, so overwriting would leave the filter and the returned value
    #     referring to different quantities;
    #   * the two are on incomparable scales — ``score`` is a rank artifact
    #     bounded by ``2/VECTOR_SEARCH_RRF_K`` (~0.033 at k=60) while a
    #     cross-encoder score spans [0, 1] — so conditionally changing which of
    #     them a field holds, based on a server flag, would leave no consumer
    #     able to interpret it. NB a cross-encoder score is better SEPARATED
    #     (23x on medians, AUC 0.839 vs 0.765 on a 60-query labelled set) but is
    #     NOT calibrated: [0.6, 0.8) was relevant only ~50-72% of the time.
    #     Neither field is a probability, and neither may be shown as one;
    #   * ``__post_init__`` rejects negatives, and clamping a negative
    #     cross-encoder score to 0.0 would collapse the tail into a tie and
    #     silently leave it in retrieval order behind a reranked head.
    # Consumers that want reranked order sort on this when present.
    rerank_score: float | None = None
    metadata: dict[str, Any] | None = None
    chunk_start_offset: int | None = None
    chunk_end_offset: int | None = None
    page_number: int | None = None
    page_end: int | None = None
    page_count: int | None = None
    chunk_index: int = 0
    total_chunks: int = 1
    point_id: str | None = None
    user_id: str | None = None
    owner_id: str | None = None
    unverified: bool = False

    def __post_init__(self):
        """Validate score is non-negative.

        Note: Different fusion methods produce different score ranges:
        - RRF (Reciprocal Rank Fusion): 1/(rank + k) summed over the prefetches
          that returned the point, so the practical ceiling is ~2/k — about
          0.033 at the default VECTOR_SEARCH_RRF_K=60, not anywhere near 1.0.
        - DBSF (Distribution-Based Score Fusion): Unbounded (can exceed 1.0)
          DBSF sums normalized scores from multiple systems, so scores can be
          1.5, 2.0, etc. when multiple systems agree a document is highly relevant.
        """
        if self.score < 0.0:
            raise ValueError(f"Score must be non-negative, got {self.score}")


class ScoredHit(Protocol):
    """A scored chunk: a protocol ``SearchHit``, or anything with the same
    read-only ``id``, ``score`` and ``payload``."""

    @property
    def id(self) -> ChunkId: ...

    @property
    def score(self) -> float: ...

    @property
    def payload(self) -> Mapping[str, Any] | None: ...


def build_search_result_from_point(
    point: ScoredHit,
    *,
    metadata_extras: dict[str, Any] | None = None,
) -> SearchResult | None:
    """Construct a SearchResult from a scored hit's payload.

    Returns ``None`` when the payload is missing — callers should skip the
    point. The defensive ``str()`` coercion on ``doc_id`` covers legacy int
    payloads until the startup backfill has run everywhere (see
    ``vector/store/qdrant/client.py:_backfill_doc_id_to_string``).

    Args:
        point: A protocol ``SearchHit`` (or any :class:`ScoredHit`).
        metadata_extras: Algorithm-specific metadata merged into the result's
            ``metadata`` dict (e.g., ``{"search_method": "bm25_hybrid_rrf"}``).

    Returns:
        A populated ``SearchResult``, or ``None`` if ``point.payload`` is
        missing.
    """
    if point.payload is None:
        return None

    raw_doc_id = point.payload.get("doc_id")
    if raw_doc_id is None:
        logger.warning("Skipping point %s: missing doc_id in payload", point.id)
        return None
    doc_id = str(raw_doc_id)
    doc_type = point.payload.get("doc_type", "note")

    # Caller-supplied metadata is merged first; payload-derived common fields
    # (chunk_index, total_chunks) win in case of key collisions so they always
    # reflect the actual point.
    metadata: dict[str, Any] = dict(metadata_extras) if metadata_extras else {}
    metadata["chunk_index"] = point.payload.get("chunk_index")
    metadata["total_chunks"] = point.payload.get("total_chunks")
    # ADR-042: an image hit matched the file's picture, not a text passage, so
    # it has no excerpt. Marked so a renderer can show a thumbnail instead.
    if point.payload.get(payload_keys.VECTOR_KIND) == payload_keys.VECTOR_KIND_IMAGE:
        metadata["match"] = "image"

    # File-specific metadata for PDF viewer
    if doc_type == "file" and (path := point.payload.get("file_path")):
        metadata["path"] = path

    # Deck-card metadata for frontend URL construction and verify-on-read
    # (ADR-019) — both board_id and stack_id are required to call
    # deck.get_card without an O(boards × stacks) iteration fallback.
    if doc_type == "deck_card":
        if board_id := point.payload.get("board_id"):
            metadata["board_id"] = board_id
        if stack_id := point.payload.get("stack_id"):
            metadata["stack_id"] = stack_id

    # The collective a page belongs to: the Collectives API needs it for the
    # verify-on-read check, and the page link is built from it.
    if doc_type == "collective_page" and (
        collective_id := point.payload.get("collective_id")
    ):
        metadata["collective_id"] = collective_id

    return SearchResult(
        id=doc_id,
        doc_type=doc_type,
        title=point.payload.get("title", "Untitled"),
        excerpt=point.payload.get("excerpt", ""),
        score=point.score,
        metadata=metadata,
        chunk_start_offset=point.payload.get("chunk_start_offset"),
        chunk_end_offset=point.payload.get("chunk_end_offset"),
        page_number=point.payload.get("page_number"),
        page_end=point.payload.get("page_end"),
        page_count=point.payload.get("page_count"),
        chunk_index=point.payload.get("chunk_index", 0),
        total_chunks=point.payload.get("total_chunks", 1),
        point_id=str(point.id),
        user_id=point.payload.get("user_id"),
        owner_id=point.payload.get("owner_id"),
    )


class SearchAlgorithm(ABC):
    """Abstract base class for search algorithms.

    All search algorithms must implement the search() method with consistent
    interface, allowing them to be used interchangeably.

    Attributes:
        query_embedding: The query embedding generated during the last search.
            Available after search() completes for algorithms that use embeddings.
            Can be reused by callers to avoid redundant embedding generation.
        query_token_count: Token count of the query embedding request from the
            last search (provider-reported, or estimated). Set by algorithms
            that embed the query so the usage-metering hook can bill
            ``tokens_embedded`` by tokens (Deck #67). The instance is
            per-request, so this side-channel is concurrency-safe.
    """

    # Class-level defaults are a safety net; __init__ shadows them per instance.
    query_embedding: list[float] | None = None
    query_token_count: int | None = None

    def __init__(self) -> None:
        # Set the query-embedding side-channel as instance attributes so
        # concurrent SearchAlgorithm instances never share it through the
        # class-level defaults above — per-request isolation by construction,
        # not just by the convention that each subclass redeclares them.
        # Subclasses with their own __init__ should call super().__init__().
        self.query_embedding: list[float] | None = None
        self.query_token_count: int | None = None

    @abstractmethod
    async def search(
        self,
        query: str,
        user_id: str,
        limit: int = 10,
        doc_type: str | None = None,
        *,
        doc_types: Sequence[str] | None = None,
        accessible_owners: list[str] | None = None,
        modified_after: int | None = None,
        modified_before: int | None = None,
        path_prefix: str | None = None,
        path_prefixes: Iterable[str] | None = None,
        **kwargs: Any,
    ) -> list[SearchResult]:
        """Execute search with the given parameters.

        Args:
            query: Search query string
            user_id: User ID for multi-tenant filtering
            limit: Maximum number of results to return
            doc_type: Optional document type filter (note, file, calendar, etc.)
            doc_types: Optional list of document types, merged with
                ``doc_type``. Two or more types become one ``AnyOf`` filter, so
                the store ranks once across all of them (ADR-047 §13).
            accessible_owners: Owner UIDs the user is allowed to read (self plus
                the owners of content shared with them), pre-computed from the
                OCS Sharing API by the caller. Declared explicitly — rather than
                buried in ``**kwargs`` — so a misspelled keyword is a type error
                instead of a silent fall back to self-only scope. ``None`` means
                self-only (``[user_id]``).
            modified_after: Optional inclusive lower bound on the document's
                ``modified_at`` payload field (Unix seconds, UTC). Declared
                explicitly for the same discoverability/type-safety reason as
                ``accessible_owners`` (ADR-027). ``None`` ⇒ open-ended.
            modified_before: Optional inclusive upper bound on ``modified_at``
                (Unix seconds, UTC). ``None`` ⇒ open-ended.
            path_prefix: Deprecated single folder/path filter; folded into
                ``path_prefixes``. Kept for backward compatibility.
            path_prefixes: Optional folder/path filters on the ``file_path``
                payload field (ADR-027 Phase 2), OR-ed together. Only
                ``doc_type == "file"`` points carry ``file_path``, so any
                non-empty value implicitly restricts results to files. ``None``
                or empty ⇒ no path filter.
            **kwargs: Algorithm-specific parameters

        Returns:
            List of SearchResult objects ranked by relevance

        Raises:
            MCPError: If search fails or configuration is invalid
        """
        pass

    @property
    @abstractmethod
    def name(self) -> str:
        """Return algorithm name for identification."""
        pass

    @property
    def supports_scoring(self) -> bool:
        """Whether this algorithm provides meaningful relevance scores.

        Default: True. Override if algorithm doesn't support scoring.
        """
        return True

    @property
    def requires_vector_db(self) -> bool:
        """Whether this algorithm requires vector database.

        Default: False. Override for semantic search.
        """
        return False
