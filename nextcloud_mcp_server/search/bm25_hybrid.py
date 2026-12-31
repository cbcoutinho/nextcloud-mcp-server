"""BM25 hybrid search algorithm: dense + sparse prefetches merged by the
store's native fusion (RRF or DBSF), through the ``VectorStore`` protocol."""

import logging
from collections.abc import Iterable
from typing import Any

import anyio

from nextcloud_mcp_server.config import get_settings
from nextcloud_mcp_server.observability.metrics import (
    record_embedding_tokens,
    record_image_search,
    record_qdrant_operation,
)
from nextcloud_mcp_server.observability.tracing import trace_operation
from nextcloud_mcp_server.providers import get_bm25_service, get_provider
from nextcloud_mcp_server.search.access_filter import build_base_filter_conditions
from nextcloud_mcp_server.search.algorithms import (
    SearchAlgorithm,
    SearchResult,
    build_search_result_from_point,
    query_embedding_budget,
)
from nextcloud_mcp_server.vector.store.factory import (
    get_vector_store,
    image_search_ready,
)
from nextcloud_mcp_server.vector.store.protocol import VectorStore
from nextcloud_mcp_server.vector.store.types import (
    Filter,
    Fusion,
    SearchRequest,
    SparseVector,
    all_of,
)

logger = logging.getLogger(__name__)

# Result granularity (ADR-027 follow-up, Deck #83). "chunk" is the historical
# behaviour and stays the default everywhere; "document" collapses each document
# to its single best-scoring chunk via Qdrant's native grouping.
# The only fusion modes Qdrant is asked for. Exported so every surface derives
# its metric label from the SAME bounded set — a caller-supplied fusion string
# that reached a Prometheus label would mint a permanent time series per distinct
# value, which is a cardinality-explosion vector rather than a cosmetic issue.
VALID_FUSIONS = ("rrf", "dbsf")

GRANULARITY_CHUNK = "chunk"
GRANULARITY_DOCUMENT = "document"
VALID_GRANULARITIES = (GRANULARITY_CHUNK, GRANULARITY_DOCUMENT)

# Extra prefetch depth applied on top of the usual budget when grouping. Chunks
# concentrate hard in the head of the ranking — one document can legitimately own
# a double-digit run of consecutive chunks — so filling N *distinct* documents
# needs materially more candidates than filling N chunks. Measured on a
# 550k-chunk corpus: a 400-chunk prefetch yielded ~300 distinct documents.
DOCUMENT_PREFETCH_FACTOR = 4

# Ceiling on the per-branch prefetch when grouping. The multipliers compound —
# the tool layer over-fetches 2x for verification headroom, _run_qdrant_query
# doubles again for dedup, and DOCUMENT_PREFETCH_FACTOR stacks on top — so an
# uncapped limit=100 asks Qdrant for 1600 candidates per branch, per doc_type.
# Measured on a 550k-chunk collection, same query and result count:
#
#   chunk    limit=100 (prefetch  400)   412 ms
#   document limit=100 (prefetch 1600)  4275 ms
#   document limit=100 (prefetch  800)   302 ms   <- identical 200 groups
#
# The extra depth past ~800 buys no additional documents and costs ~10x
# latency, so cap it. Only bites above limit=50; below that the computed
# budget is already under the ceiling.
MAX_DOCUMENT_PREFETCH = 800


def search_method_label(fusion: str) -> str:
    """The bounded ``search_method`` / metric label for a hybrid search.

    Clamps an unrecognised ``fusion`` to the default rather than interpolating
    it, so a caller-controlled string can never become a metric label. Callers
    that also CONSTRUCT the algorithm still pass the raw value, which continues
    to raise on an invalid mode — this only bounds what gets reported, it does
    not make a bad request succeed.
    """
    safe = fusion if fusion in VALID_FUSIONS else VALID_FUSIONS[0]
    return f"bm25_hybrid_{safe}"


def _backend(store: Any) -> str:
    """The store's name for the ``vector_store.backend`` span attribute."""
    name = getattr(store, "name", None)
    return name if isinstance(name, str) else "unknown"


class BM25HybridSearchAlgorithm(SearchAlgorithm):
    """
    Hybrid search combining dense semantic vectors with BM25 sparse vectors.

    Uses Qdrant's native Reciprocal Rank Fusion (RRF) to automatically merge
    results from both dense (semantic) and sparse (BM25 keyword) searches.
    This provides the best of both worlds: semantic understanding for conceptual
    queries and precise keyword matching for specific terms, acronyms, and codes.

    The fusion happens efficiently in the database using the prefetch mechanism,
    eliminating the need for application-layer result merging.

    The collection may hold a mix of hybrid documents (dense + sparse) and
    keyword-only documents (sparse only, ``keyword-index`` tag). The dense
    prefetch simply never returns keyword-only points (they carry no dense
    vector); they surface via the sparse prefetch and are merged by fusion — so a
    single unified query covers both without any mode branch.
    """

    def __init__(
        self, score_threshold: float = 0.0, fusion: str = "rrf", *, dense: bool = True
    ):
        """
        Initialize BM25 hybrid search algorithm.

        Args:
            score_threshold: Minimum fusion score (default: 0.0 = no cut).
                           NOT a 0-1 relevance scale for either algorithm: RRF
                           scores are a rank artifact peaking around
                           2/VECTOR_SEARCH_RRF_K (~0.033 at the default k=60),
                           and DBSF sums normalized per-retriever scores so it
                           is unbounded above 1.0. Leave at 0.0 and cut by rank
                           via ``limit``.
            fusion: Fusion algorithm to use: "rrf" (Reciprocal Rank Fusion, default)
                   or "dbsf" (Distribution-Based Score Fusion).
            dense: ``False`` runs the BM25 (sparse) prefetch alone and never
                   embeds the query — the ``bm25`` algorithm, which must keep
                   working while the embedding service is down.

        Raises:
            ValueError: If fusion is not "rrf" or "dbsf"
        """
        if fusion not in VALID_FUSIONS:
            raise ValueError(
                f"Invalid fusion algorithm '{fusion}'. Must be 'rrf' or 'dbsf'"
            )

        # super() sets the per-instance query_embedding / query_token_count
        # side-channel; this adds the cache key for it.
        super().__init__()
        self.score_threshold = score_threshold
        self.fusion = Fusion.RRF if fusion == "rrf" else Fusion.DBSF
        self.fusion_name = fusion
        self.dense = dense
        # ``_embedded_query`` is the query string whose dense embedding is held
        # in ``query_embedding`` — repeated search() calls on this per-request
        # instance (the doc_types loop) reuse it instead of re-embedding.
        self._embedded_query: str | None = None
        # Same reuse for the query's image-space embedding (ADR-042 §6).
        self._image_query: str | None = None
        self._image_embedding: list[float] | None = None

    @property
    def name(self) -> str:
        return "bm25_hybrid"

    @property
    def requires_vector_db(self) -> bool:
        return True

    async def _embed_query_dense(self, query: str, settings: Any) -> list | None:
        """Embed the query for the dense prefetch.

        Cached per query on this (per-request) instance: nc_semantic_search calls
        search() once per doc_type with the same query, so re-embedding each time
        would make N redundant API calls and bill the query's tokens N times
        (Deck #67). Reuse the first call's embedding + token count so the query is
        embedded — and metered — exactly once.
        """
        with trace_operation("search.get_provider"):
            provider = get_provider()
        with trace_operation("search.dense_embedding"):
            if self.query_embedding is not None and self._embedded_query == query:
                return self.query_embedding
            with query_embedding_budget(settings.search_embedding_timeout_seconds):
                dense_embedding, query_tokens = await provider.embed_with_usage(query)
            # Store for reuse by callers (e.g. the PCA projection in
            # vector/visualization.py) and for the usage-metering hook in
            # server/semantic.py (token count).
            self.query_embedding = dense_embedding
            self.query_token_count = query_tokens
            self._embedded_query = query
            # Export query-embedding token cost to Prometheus (operation=query),
            # mirroring the per-search billing record in server/semantic.py.
            record_embedding_tokens(
                settings.get_embedding_provider_family(), "query", query_tokens
            )
        logger.debug("Generated dense embedding (dimension=%s)", len(dense_embedding))
        return dense_embedding

    def _uses_image_prefetch(self) -> bool:
        """Whether this search adds the image prefetch (ADR-042 §6).

        Hybrid only, and RRF only: the prefetch's score floor truncates its
        list before fusion, which skews DBSF's per-prefetch normalisation.
        """
        if not (self.dense and image_search_ready()):
            return False
        if self.fusion is not Fusion.RRF:
            logger.debug("image prefetch skipped: fusion=%s", self.fusion_name)
            return False
        return True

    async def _embed_query_image(self, query: str, settings: Any) -> list[float] | None:
        """The query embedded into the image model's space, or None.

        Never fails the search: an image-side error leaves it text-only, with a
        warning, because text results don't depend on it.
        """
        if self._image_query == query:
            return self._image_embedding  # None if it failed: don't retry it
        try:
            with (
                trace_operation("search.image_embedding"),
                query_embedding_budget(settings.search_embedding_timeout_seconds),
            ):
                vec = await get_provider().embed_for_image_space(query)
        except Exception:
            logger.warning(
                "image query embedding failed; searching text only", exc_info=True
            )
            vec = None
        # Cached either way, so the per-doc_type loop doesn't pay a failing
        # (possibly timing-out) call once per doc_type.
        self._image_query, self._image_embedding = query, vec
        return vec

    async def _embed_queries(
        self, query: str, settings: Any
    ) -> tuple[list | None, list[float] | None]:
        """``(dense, image)`` query embeddings; either may be None.

        The image one runs alongside the dense one when the image prefetch is
        on. A dense failure is re-raised outside the task group, so callers see
        the dense error itself rather than an ExceptionGroup wrapping it.
        """
        if not self.dense:
            return None, None
        if not self._uses_image_prefetch():
            return await self._embed_query_dense(query, settings), None
        image: list[float] | None = None
        dense: list | None = None
        dense_error: Exception | None = None

        async def _image() -> None:
            nonlocal image
            image = await self._embed_query_image(query, settings)

        async with anyio.create_task_group() as tg:
            tg.start_soon(_image)
            try:
                dense = await self._embed_query_dense(query, settings)
            # Not swallowed: held so it is re-raised after the group exits.
            except Exception as e:  # noqa: BLE001
                dense_error = e
                tg.cancel_scope.cancel()
        if dense_error is not None:
            raise dense_error
        return dense, image

    async def _run_qdrant_query(
        self,
        store: VectorStore,
        settings: Any,
        *,
        sparse_query: SparseVector,
        dense_embedding: list | None,
        query_filter: Filter | None,
        limit: int,
        score_threshold: float,
        granularity: str = GRANULARITY_CHUNK,
        image_embedding: list | None = None,
        image_filter: Filter | None = None,
    ) -> list[Any]:
        """Run the hybrid query on the store: dense + sparse prefetches merged
        by native fusion (RRF or DBSF), and return the flat list of hits.

        Keyword-only documents (``keyword-index`` tag) carry no dense vector, so
        the dense prefetch never returns them; they surface via the sparse
        prefetch and are merged in by fusion. No mode branch is needed for that.

        ``granularity="document"`` runs the same prefetch + fusion through the
        store's grouping so each document contributes exactly one row (its best
        chunk) instead of competing for slots chunk-by-chunk. The prefetch is
        deepened by ``DOCUMENT_PREFETCH_FACTOR`` because filling N distinct
        documents needs more candidates than filling N chunks.

        RRF carries the explicit ranking constant ``VECTOR_SEARCH_RRF_K``: the
        plain Qdrant ``FusionQuery(fusion=RRF)`` hardcodes k=2, giving
        ``score = 1/(rank + 2)``, so one retriever's top hit beats a point both
        retrievers rank 3rd. The fused score is a rank artifact, not a
        calibrated relevance measure. DBSF normalises score distributions and
        has no such constant.
        """
        grouped = granularity == GRANULARITY_DOCUMENT
        # Every prefetch gets the same depth, 2x the limit (grouping deepens it
        # further, bounded by MAX_DOCUMENT_PREFETCH so the compounding
        # multipliers can't produce a pathological query at a high ``limit``).
        # This is the prefetch depth only -- the grouped request's own ``limit``
        # must stay exact; see below.
        prefetch_limit = limit * 2
        if grouped:
            prefetch_limit = min(
                prefetch_limit * DOCUMENT_PREFETCH_FACTOR, MAX_DOCUMENT_PREFETCH
            )
        request = SearchRequest(
            filter=query_filter,
            # Grouped: groups, not chunks -- and deliberately NOT ``limit * 2``.
            # The chunk path over-fetches 2x because chunks from one document
            # collapse during dedup, so it needs spares; ``group_size=1``
            # already yields one row per document. Asking for more groups than
            # the prefetch can fill makes Qdrant widen its grouping search and
            # REORDER the head, so this must track ``limit`` exactly.
            limit=limit if grouped else limit * 2,
            score_threshold=score_threshold,
            # doc_id is the per-document key. Caveat: it is NOT unique across
            # doc_types (a note 42 and a file 42 share an id), so a cross-app
            # grouped search can collapse two such documents into one group.
            # The tool layer's per-doc_type loop is unaffected.
            group_by_document=grouped,
            group_size=1,
        )
        with trace_operation(
            "vector_store.search",
            attributes={
                "vector_store.backend": _backend(store),
                "vector_store.search.kind": "hybrid",
                # Must track what is actually requested: the grouped request
                # asks for exactly ``limit`` groups while the chunk request
                # over-fetches 2x.
                "query.limit": request.limit,
                "query.fusion": self.fusion_name,
                "query.granularity": granularity,
            },
        ):
            result = await store.search_hybrid(
                request,
                dense=dense_embedding,
                sparse=sparse_query,
                fusion=self.fusion,
                k=settings.vector_search_rrf_k,
                # ADR-042 §6: images, behind a cosine floor so a query no image
                # matches contributes nothing (RRF itself cannot abstain).
                image=image_embedding,
                image_filter=image_filter,
                image_score_threshold=(
                    settings.image_search_score_threshold
                    if image_embedding is not None
                    else None
                ),
                prefetch_limit=prefetch_limit,
            )
        if grouped and result.groups is not None:
            # Grouping is a retrieval concern, not a result-shape concern: every
            # stage downstream works on a flat list. Each group flattens to its
            # best hit (hits are best-first); empty groups are skipped.
            return [hits[0] for hits in result.groups.values() if hits]
        return list(result.hits)

    async def search(
        self,
        query: str,
        user_id: str,
        limit: int = 10,
        doc_type: str | None = None,
        *,
        accessible_owners: list[str] | None = None,
        modified_after: int | None = None,
        modified_before: int | None = None,
        path_prefix: str | None = None,
        path_prefixes: Iterable[str] | None = None,
        path_prefix_folder_ids: list[str] | None = None,
        shared_root_ids: list[str] | None = None,
        granularity: str = GRANULARITY_CHUNK,
        **kwargs: Any,
    ) -> list[SearchResult]:
        """
        Execute hybrid search using dense + sparse vectors with native RRF fusion.

        Returns unverified results from Qdrant. Access verification is
        performed separately at the server tool layer via
        ``nextcloud_mcp_server.search.verification.verify_search_results``
        (see ADR-019).

        Deduplicates by (doc_id, doc_type, chunk_start_offset, chunk_end_offset)
        to show multiple chunks from the same document while avoiding duplicate chunks.

        Args:
            query: Natural language or keyword search query
            user_id: User ID for filtering
            limit: Maximum results to return
            doc_type: Optional document type filter
            accessible_owners: Owner UIDs the user can read (self + share
                senders), pre-computed by the caller from the OCS Sharing API.
                Defaults to ``[user_id]`` (self-only) when ``None``.
            modified_after: Inclusive lower bound on ``modified_at`` (Unix
                seconds, UTC); ``None`` ⇒ open-ended (ADR-027).
            modified_before: Inclusive upper bound on ``modified_at`` (Unix
                seconds, UTC); ``None`` ⇒ open-ended (ADR-027).
            path_prefix: Deprecated single folder filter; folded into
                ``path_prefixes`` (ADR-027 Phase 2).
            path_prefixes: Folder/path filters on ``file_path`` (files only),
                OR-ed together; ``None``/empty ⇒ no path filter (ADR-027
                Phase 2).
            granularity: ``"chunk"`` (default) returns the best-matching
                passages, so one document may occupy several rows. ``"document"``
                returns one row per document — its best chunk — which is the
                right shape for "which files mention X". Note this changes what
                ``limit`` counts (documents, not chunks); it does NOT deepen
                recall, since a document whose best chunk misses the prefetch is
                absent either way.
            **kwargs: Additional parameters (score_threshold override)

        Returns:
            List of unverified SearchResult objects ranked by RRF fusion score

        Raises:
            MCPError: If vector sync is not enabled or search fails
        """
        if granularity not in VALID_GRANULARITIES:
            # Validated here rather than only at the tool boundary so every
            # surface (MCP tool, /api/v1) gets the same contract, and an
            # unrecognised value fails loudly instead of silently falling back
            # to chunk granularity.
            raise ValueError(
                f"Invalid granularity {granularity!r}. "
                f"Must be one of {VALID_GRANULARITIES}"
            )

        settings = get_settings()
        score_threshold = kwargs.get("score_threshold", self.score_threshold)

        # Self-describing label reused across every log line below and the result
        # metadata: "bm25_hybrid_<fusion>" when the query fuses dense + sparse
        # prefetches (keyword-only documents simply contribute via the sparse
        # side), "bm25" when it runs the sparse prefetch alone.
        method_label = f"bm25_hybrid_{self.fusion_name}" if self.dense else "bm25"

        logger.info(
            "%s: query='%s', user=%s, limit=%s, score_threshold=%s, doc_type=%s",
            method_label,
            query,
            user_id,
            limit,
            score_threshold,
            doc_type,
        )

        # Dense query embedding (fused with the sparse prefetch below), and the
        # image-space one alongside it when the image prefetch runs.
        dense_embedding, image_embedding = await self._embed_queries(query, settings)

        # Generate sparse embedding for BM25 keyword search
        with trace_operation("search.get_bm25_service"):
            bm25_service = await get_bm25_service()
        with trace_operation("search.sparse_embedding_bm25"):
            sparse_embedding = await bm25_service.encode_async(query)
        logger.debug(
            "Generated sparse embedding (%s non-zero terms)",
            len(sparse_embedding["indices"]),
        )

        # Build Qdrant filter (placeholder + ACL + doc_type + modified_at range).
        # Shared with the dense-only SemanticSearchAlgorithm via the common
        # ADR-027 helper so every search surface applies one filter contract.
        filter_args: dict[str, Any] = {
            "user_id": user_id,
            "accessible_owners": accessible_owners,
            "doc_type": doc_type,
            "modified_after": modified_after,
            "modified_before": modified_before,
            "path_prefix": path_prefix,
            "path_prefixes": path_prefixes,
            "path_prefix_folder_ids": path_prefix_folder_ids,
            "shared_root_ids": shared_root_ids,
        }
        query_filter = all_of(*build_base_filter_conditions(**filter_args))
        # The image prefetch keeps every other condition (ACL included).
        image_filter = (
            all_of(
                *build_base_filter_conditions(**filter_args, include_image_points=True)
            )
            if image_embedding is not None
            else None
        )

        # Execute hybrid search through the configured store (ADR-047)
        with trace_operation("search.get_vector_store") as span:
            store = await get_vector_store()
            if span is not None:
                span.set_attribute("vector_store.backend", _backend(store))

        sparse_query = SparseVector(
            indices=tuple(sparse_embedding["indices"]),
            values=tuple(sparse_embedding["values"]),
        )
        try:
            points = await self._run_qdrant_query(
                store,
                settings,
                sparse_query=sparse_query,
                dense_embedding=dense_embedding,
                query_filter=query_filter,
                limit=limit,
                score_threshold=score_threshold,
                granularity=granularity,
                image_embedding=image_embedding,
                image_filter=image_filter,
            )
            record_qdrant_operation("search", "success")
        except Exception:
            record_qdrant_operation("search", "error")
            raise

        logger.info(
            "Qdrant %s returned %s results (before deduplication)",
            method_label,
            len(points),
        )

        if points:
            # Log top 3 scores to help with threshold tuning. Neither algorithm
            # is on a 0-1 relevance scale: RRF peaks near 2/VECTOR_SEARCH_RRF_K
            # (~0.033 at k=60) and DBSF is unbounded above 1.0.
            top_scores = [p.score for p in points[:3]]
            logger.debug("Top 3 %s scores: %s", method_label, top_scores)

        # Deduplicate by (doc_id, doc_type, chunk_start, chunk_end)
        # This allows multiple chunks from same doc, but removes duplicate chunks
        with trace_operation(
            "search.deduplicate",
            attributes={"dedupe.num_points": len(points)},
        ):
            seen_chunks: set[tuple[str, str, Any, Any]] = set()
            results: list[SearchResult] = []
            # Reuse the label already computed for the logs above so the two
            # never drift (and to avoid the duplicate expression).
            metadata_extras = {"search_method": method_label}

            for point in points:
                sr = build_search_result_from_point(
                    point, metadata_extras=metadata_extras
                )
                if sr is None:
                    continue

                chunk_key = (
                    sr.id,
                    sr.doc_type,
                    sr.chunk_start_offset,
                    sr.chunk_end_offset,
                )
                if chunk_key in seen_chunks:
                    continue
                seen_chunks.add(chunk_key)

                results.append(sr)
                if len(results) >= limit:
                    break

        # Log the count only — NOT titles. These results are unverified: with
        # owner-level share expansion the candidate set can include other users'
        # documents that verify-on-read will drop, so titles must not be logged
        # until after verification (the verifying callers log verified titles).
        logger.info("Returning %s unverified results after deduplication", len(results))
        if image_embedding is not None:
            # A floor that is too high shows up as hits flat at zero (§6).
            record_image_search(
                settings.image_embedding_model or "unknown",
                sum((r.metadata or {}).get("match") == "image" for r in results),
            )

        return results
