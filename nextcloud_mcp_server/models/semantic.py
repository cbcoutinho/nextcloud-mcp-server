"""Pydantic models for semantic search responses."""

from typing import Literal

from pydantic import BaseModel, Field

from .base import BaseResponse


class SemanticSearchResult(BaseModel):
    """Model for semantic search results with additional metadata."""

    id: int = Field(
        description=(
            "Document ID. Numeric for all currently indexed types (notes, files, "
            "deck cards, news items). The internal SearchResult.id is stringified "
            "for Qdrant's keyword-indexed doc_id payload; the MCP response narrows "
            "back to int via int(r.id). A future doc_type with non-numeric ids "
            "would surface here as a TypeError at the narrowing boundary, "
            "forcing a deliberate widening of this field rather than a silent "
            "API change."
        )
    )
    doc_type: str = Field(
        description="Document type (note, calendar_event, deck_card, etc.)"
    )
    title: str = Field(description="Document title")
    category: str = Field(
        default="", description="Document category (notes) or location (calendar)"
    )
    path: str | None = Field(
        default=None, description="Where the file is, for `doc_type` `file`"
    )
    excerpt: str = Field(description="Excerpt from matching chunk")
    match: Literal["text", "image"] = Field(
        default="text",
        description=(
            "What matched: a text passage, or (`image`) the file's picture, "
            "when image embeddings are on (ADR-042). An image match has no "
            "excerpt; view it with nc_webdav_view_image."
        ),
    )
    score: float = Field(
        description=(
            "Ranking score (≥ 0.0, higher is better). Orders results within "
            "one response; it is NOT a calibrated relevance measure and is not "
            "comparable across queries. RRF scores are a rank artifact peaking "
            "near 2/VECTOR_SEARCH_RRF_K (~0.033 at the default k=60); DBSF sums "
            "normalized per-retriever scores and is unbounded above 1.0. Filter "
            "by rank via `limit` rather than by an absolute score."
        )
    )
    rerank_score: float | None = Field(
        default=None,
        description=(
            "Cross-encoder relevance, present only when the optional rerank "
            "stage ran (see the response's `reranked` flag). It is what the "
            "results are ordered by when present, and it separates relevant "
            "from irrelevant far better than `score` does. "
            "It is NOT a calibrated probability and NOT comparable across "
            "queries. Measured on a 60-query labelled set, documents scoring "
            "in [0.6, 0.8) were actually relevant only about 50-72% of the "
            "time, so rendering this value to a user as a percentage overstates "
            "it. Use it to rank and to compare candidates WITHIN one response. "
            "`score` is left untouched so `score_threshold`, which filters on "
            "the retrieval score, keeps referring to the same quantity."
        ),
    )
    relevance: float = Field(
        description=(
            "Relevance in [0, 1], present on EVERY result so a caller never has "
            "to branch on which signal produced the ordering. Read "
            "`relevance_source` before rendering it: only "
            "`cross_encoder_calibrated` is a probability that may be shown as a "
            "percentage. `fusion_ordinal` orders results honestly but is NOT a "
            "probability, and `uncalibrated` means no fitted mapping applied. "
            "Comparable across queries within one source; a high value means "
            "'best of what was retrieved', never 'the answer is here' — search "
            "cannot abstain, so an unanswerable query still returns a top "
            "result. See ADR-034."
        )
    )
    relevance_source: str = Field(
        description=(
            "Which mapping produced `relevance`: `cross_encoder_calibrated` (a "
            "calibrated probability), `fusion_ordinal` (monotone, not a "
            "probability), or `uncalibrated` (no fitted curve for this signal — "
            "e.g. DBSF fusion, dense-only cosine, or a reranker model we ship "
            "no fit for). Present so a client can decide how much to read into "
            "the number rather than guessing from its magnitude."
        )
    )
    chunk_index: int = Field(description="Index of matching chunk in document")
    total_chunks: int = Field(description="Total number of chunks in document")
    chunk_start_offset: int | None = Field(
        default=None, description="Character position where chunk starts in document"
    )
    chunk_end_offset: int | None = Field(
        default=None, description="Character position where chunk ends in document"
    )
    page_number: int | None = Field(
        default=None, description="First (or only) page for PDF documents"
    )
    page_end: int | None = Field(
        default=None,
        description="Last page for packed multi-page chunks; equals page_number "
        "for single-page chunks",
    )
    page_count: int | None = Field(
        default=None, description="Total number of pages in PDF document"
    )
    url: str | None = Field(
        default=None,
        description=(
            "Deep link that opens this exact chunk in the Astrolabe UI. Offer "
            "it to the user alongside a quotation from `excerpt` so they can "
            "read the passage in place and check it in context. None when the "
            "server has no browser-reachable Nextcloud base URL configured, or "
            "when this chunk carries no character offsets."
        ),
    )
    file_url: str | None = Field(
        default=None,
        description=(
            "Link that opens the underlying file itself in Nextcloud, for "
            "results whose `doc_type` is `file`. Complements `url`, which "
            "opens the matched passage in Astrolabe's chunk viewer: offer this "
            "one when the user wants the document rather than the quotation. "
            "None for every other doc_type (a note or deck card is not a file "
            "— follow `url`), and when the server has no browser-reachable "
            "Nextcloud base URL configured."
        ),
    )
    app_url: str | None = Field(
        default=None,
        description=(
            "Link that opens the item itself in its Nextcloud app, for results "
            "whose `doc_type` is `collective_page` (the page in Collectives). "
            "Offer it when the user wants the page rather than the quotation. "
            "None for every other doc_type, and when the server has no "
            "browser-reachable Nextcloud base URL configured."
        ),
    )
    # Context expansion fields (optional, populated when include_context=True)
    has_context_expansion: bool = Field(
        default=False, description="Whether context expansion was performed"
    )
    marked_text: str | None = Field(
        default=None,
        description="Full text with position markers around matched chunk",
    )
    before_context: str | None = Field(
        default=None, description="Text before the matched chunk"
    )
    after_context: str | None = Field(
        default=None, description="Text after the matched chunk"
    )
    has_before_truncation: bool | None = Field(
        default=None, description="Whether before_context was truncated"
    )
    has_after_truncation: bool | None = Field(
        default=None, description="Whether after_context was truncated"
    )


class SemanticSearchResponse(BaseResponse):
    """Response model for semantic search across all indexed Nextcloud apps."""

    results: list[SemanticSearchResult] = Field(
        description="Semantic search results with similarity scores"
    )
    query: str = Field(description="The search query used")
    total_found: int = Field(
        description=(
            "Number of results returned, except for search_method 'exact', "
            "where it is every matching indexed document (page with offset)"
        )
    )
    search_method: str = Field(
        default="semantic",
        description=(
            "Search method used, e.g. 'bm25_hybrid_<fusion>' (dense + BM25 sparse "
            "fused). Keyword-only documents contribute via the sparse side of the "
            "same fused query. 'bm25' means the query ran on BM25 alone and the "
            "embedding service was not used. 'semantic' is dense-only; 'exact' "
            "is the unranked exhaustive phrase match."
        ),
    )
    truncated: bool | None = Field(
        default=None,
        description=(
            "search_method 'exact' only: true when the match stopped at its "
            "cap (20,000 documents or 200,000 chunks per doc type), so "
            "total_found is a floor. None for ranked searches."
        ),
    )
    granularity: str = Field(
        default="chunk",
        description=(
            "Result granularity actually applied: 'chunk' (each row is a "
            "passage; one document may occupy several rows) or 'document' "
            "(each row is a distinct document, represented by its "
            "best-matching chunk). Echoed so a stored or forwarded response "
            "is self-describing without its originating request."
        ),
    )
    reranked: bool = Field(
        default=False,
        description=(
            "Whether a cross-encoder actually reordered these results. False "
            "when reranking was not requested AND when it was requested but "
            "degraded to retrieval order (reranker unavailable, timed out, or "
            "in a failure cooldown) — reranking never fails a search, so this "
            "flag is the only way to tell the two orderings apart. When true, "
            "results carry `rerank_score` and are ordered by it."
        ),
    )
    rerank_model: str | None = Field(
        default=None,
        description=(
            "The model that produced the ordering, when `reranked` is true. "
            "Present so a stored response records which reranker ranked it — "
            "scores from different cross-encoders are not comparable."
        ),
    )
    verified_chunk_count: int = Field(
        default=0,
        description=(
            "Number of result rows that passed verify-on-read access checks "
            "(ADR-019). Equals len(verified_results) before trimming to "
            "limit. Counts rows, which are passages at granularity='chunk' "
            "and distinct documents at granularity='document' — so it equals "
            "the document count only in the latter. See "
            "dropped_document_count, which is always sized in documents."
        ),
    )
    dropped_document_count: int = Field(
        default=0,
        description=(
            "Number of unique (doc_id, doc_type) pairs dropped as ghost "
            "records during verify-on-read (ADR-019). A short result page "
            "(len(results) < limit) combined with a non-zero "
            "dropped_document_count indicates ghost density rather than "
            "scarcity of relevant content. Note: this counter is sized in "
            "unique documents while verified_chunk_count is sized in "
            "chunks — a single document can contribute multiple chunks, "
            "so subtracting dropped_document_count from "
            "verified_chunk_count is NOT a meaningful operation."
        ),
    )
    consent_excluded_doc_types: list[str] | None = Field(
        default=None,
        description=(
            "Requested doc_types that the Astrolabe consent allow-set removed "
            "before searching (the source is disabled by the admin or the "
            "user, or this Astrolabe predates the type). Set only when "
            "doc_types was passed explicitly and some were removed; None "
            "otherwise. Results are not affected by this field."
        ),
    )


class VectorSyncStatusResponse(BaseResponse):
    """Response for vector sync status.

    Provides information about the current state of vector sync,
    including how many documents are indexed and how many are pending.

    Attributes:
        indexed_documents: Distinct documents indexed in the vector database
        indexed_chunks: Total indexed chunks (vector points); ~N per document
        indexed_count: DEPRECATED alias of indexed_chunks
        pending_count: Number of documents in processing queue
        status: Current sync status ("idle" or "syncing")
        enabled: Whether vector sync is enabled
    """

    indexed_documents: int = Field(
        default=0, description="Distinct documents indexed in the vector database"
    )
    indexed_chunks: int = Field(
        default=0, description="Total indexed chunks (vector points); ~N per document"
    )
    indexed_count: int = Field(
        default=0,
        description=(
            "DEPRECATED alias of indexed_chunks (the chunk/point count). Use "
            "indexed_documents for the distinct-document count."
        ),
    )
    pending_count: int = Field(
        default=0, description="Number of documents pending processing"
    )
    status: str = Field(
        default="disabled",
        description='Sync status: "idle", "syncing", or "disabled"',
    )
    enabled: bool = Field(default=False, description="Whether vector sync is enabled")
    ingest_queue: str | None = Field(
        default=None,
        description='Ingest queue backend: "memory" or "postgres" (Deck #183)',
    )
    job_counts: dict[str, int] | None = Field(
        default=None,
        description=(
            "Per-status ingest job counts (todo/doing/failed/…) on the postgres "
            "queue backend; None on the in-memory backend"
        ),
    )
    job_counts_by_queue: dict[str, dict[str, int]] | None = Field(
        default=None,
        description=(
            "Per-tier-queue ingest job counts {queue: {status: count}} on the "
            "postgres backend (Deck #323), so an operator can see whether work is "
            "backed up on ingest-fast vs waiting on ingest-structured/ingest-ocr; "
            "None on the in-memory backend"
        ),
    )
    hybrid_chunks: int = Field(
        default=0,
        description=(
            "Chunks indexed in hybrid mode (dense + sparse). These carry a dense "
            "vector and so drive the vector-RAM footprint; keyword-index chunks "
            "(indexed_chunks - hybrid_chunks) are sparse-only and cost no dense RAM."
        ),
    )
    image_pending: int = Field(
        default=0,
        description=(
            "Queued image files that will get an image embedding (ADR-042). Tag a "
            "folder and read this to see the paid-call volume before it is spent."
        ),
    )
    image_embedded: int = Field(
        default=0, description="Files with an image embedding (ADR-042)"
    )
    image_skipped: int = Field(
        default=0,
        description=(
            "Image files permanently skipped: over IMAGE_EMBEDDING_MAX_SOURCE_BYTES, "
            "undecodable, or rejected by the image model (ADR-042)"
        ),
    )
    consent_excluded_doc_types: list[str] | None = Field(
        default=None,
        description=(
            "Doc types this server indexes that the caller's Astrolabe consent "
            "allow-set excludes, so they are neither indexed nor searched for "
            "this user (sorted). [] when the allow-set excludes none; None when "
            "there is no restriction (no Astrolabe capability, or the lookup "
            "failed)."
        ),
    )
    estimated_vector_bytes: int = Field(
        default=0,
        description=(
            "Estimated dense-vector RAM footprint in bytes "
            "(hybrid_chunks * embedding_dim * 4 * hnsw_overhead) — the real "
            "hybrid-search cost driver, which source-byte billing does not capture."
        ),
    )


__all__ = [
    "SemanticSearchResult",
    "SemanticSearchResponse",
    "VectorSyncStatusResponse",
]
