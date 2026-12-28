"""Unit tests for BM25 hybrid search algorithm."""

from unittest.mock import AsyncMock, MagicMock

import anyio
import pytest
from qdrant_client import models

from nextcloud_mcp_server.search import bm25_hybrid
from nextcloud_mcp_server.search.algorithms import QueryEmbeddingUnavailable
from nextcloud_mcp_server.search.bm25_hybrid import (
    DOCUMENT_PREFETCH_FACTOR,
    MAX_DOCUMENT_PREFETCH,
    BM25HybridSearchAlgorithm,
)
from nextcloud_mcp_server.vector.store.qdrant import QdrantVectorStore
from nextcloud_mcp_server.vector.store.types import Fusion


@pytest.mark.unit
def test_bm25_hybrid_initialization_default():
    """Test BM25HybridSearchAlgorithm initializes with default RRF fusion."""
    algo = BM25HybridSearchAlgorithm()

    assert algo.score_threshold == 0.0
    assert algo.fusion == Fusion.RRF
    assert algo.fusion_name == "rrf"
    assert algo.name == "bm25_hybrid"


@pytest.mark.unit
def test_bm25_hybrid_initialization_with_rrf():
    """Test BM25HybridSearchAlgorithm initializes with explicit RRF fusion."""
    algo = BM25HybridSearchAlgorithm(score_threshold=0.5, fusion="rrf")

    assert algo.score_threshold == 0.5
    assert algo.fusion == Fusion.RRF
    assert algo.fusion_name == "rrf"


@pytest.mark.unit
def test_bm25_hybrid_initialization_with_dbsf():
    """Test BM25HybridSearchAlgorithm initializes with DBSF fusion."""
    algo = BM25HybridSearchAlgorithm(score_threshold=0.7, fusion="dbsf")

    assert algo.score_threshold == 0.7
    assert algo.fusion == Fusion.DBSF
    assert algo.fusion_name == "dbsf"


@pytest.mark.unit
def test_bm25_hybrid_invalid_fusion_raises_error():
    """Test BM25HybridSearchAlgorithm raises ValueError for invalid fusion."""
    with pytest.raises(ValueError) as exc_info:
        BM25HybridSearchAlgorithm(fusion="invalid")

    assert "Invalid fusion algorithm 'invalid'" in str(exc_info.value)
    assert "Must be 'rrf' or 'dbsf'" in str(exc_info.value)


@pytest.mark.unit
def test_bm25_hybrid_requires_vector_db():
    """Test BM25HybridSearchAlgorithm reports it requires vector database."""
    algo = BM25HybridSearchAlgorithm()
    assert algo.requires_vector_db is True


def _make_search_deps(monkeypatch):
    """Stub the embedding / BM25 / Qdrant / settings deps of ``search()`` and
    return ``(embed, qdrant)`` mocks. One builder serves both modes: the
    keyword-only (``dense=False``) tests assert the embed mock is never used."""
    embed = AsyncMock(return_value=([0.1, 0.2, 0.3], 7))
    svc = MagicMock()
    svc.embed_with_usage = embed
    monkeypatch.setattr(
        "nextcloud_mcp_server.search.bm25_hybrid.get_provider", lambda: svc
    )

    bm25 = MagicMock()
    bm25.encode_async = AsyncMock(return_value={"indices": [1], "values": [0.5]})
    monkeypatch.setattr(
        "nextcloud_mcp_server.search.bm25_hybrid.get_bm25_service",
        AsyncMock(return_value=bm25),
    )

    qdrant = MagicMock()
    empty = MagicMock()
    empty.points = []
    qdrant.query_points = AsyncMock(return_value=empty)
    monkeypatch.setattr(
        "nextcloud_mcp_server.search.bm25_hybrid.get_vector_store",
        AsyncMock(return_value=QdrantVectorStore(qdrant, "test_collection")),
    )

    settings = MagicMock()
    settings.get_collection_name.return_value = "test_collection"
    settings.get_embedding_provider_family.return_value = "mistral"
    # Must be a real int: search() builds models.Rrf(k=...), a pydantic-validated
    # int field. An unconfigured MagicMock does NOT raise here — pydantic coerces
    # it via MagicMock.__int__, which returns 1 — so these tests would silently
    # exercise k=1 (the most degenerate ranking constant) instead of the
    # configured default. Pin it explicitly.
    settings.vector_search_rrf_k = 60
    # Also a real number: anyio.fail_after() rejects a MagicMock deadline.
    settings.search_embedding_timeout_seconds = 10.0
    monkeypatch.setattr(
        "nextcloud_mcp_server.search.bm25_hybrid.get_settings", lambda: settings
    )
    monkeypatch.setattr(
        "nextcloud_mcp_server.search.bm25_hybrid.build_base_filter_conditions",
        lambda **kwargs: [],
    )
    return embed, qdrant


@pytest.fixture
def patched_search(monkeypatch):
    """Hybrid-mode deps; returns the embed mock so tests can assert how often the
    query was embedded."""
    embed, _ = _make_search_deps(monkeypatch)
    return embed


@pytest.mark.unit
async def test_query_embedded_and_metered_once_across_doc_types(patched_search):
    """nc_semantic_search calls search() once per doc_type on one instance with
    the same query; the dense embedding (and its billed token count) must be
    computed exactly once, not once per type."""
    embed = patched_search
    algo = BM25HybridSearchAlgorithm()

    for dtype in ("note", "file", "deck_card"):
        await algo.search(query="hello", user_id="alice", doc_type=dtype)

    assert embed.await_count == 1  # embedded once, not 3×
    assert (
        algo.query_token_count == 7
    )  # single query's token count, not summed/overwritten
    assert algo.query_embedding == [0.1, 0.2, 0.3]


@pytest.mark.unit
async def test_different_query_invalidates_cache(patched_search):
    """A different query string re-embeds (and re-meters)."""
    embed = patched_search
    algo = BM25HybridSearchAlgorithm()

    await algo.search(query="hello", user_id="alice")
    await algo.search(query="world", user_id="alice")

    assert embed.await_count == 2


@pytest.mark.unit
async def test_hybrid_query_uses_dense_prefetch_and_fusion(patched_search, monkeypatch):
    """Regression guard: hybrid mode still fuses a dense + sparse prefetch."""
    qdrant = MagicMock()
    empty = MagicMock()
    empty.points = []
    qdrant.query_points = AsyncMock(return_value=empty)
    monkeypatch.setattr(
        "nextcloud_mcp_server.search.bm25_hybrid.get_vector_store",
        AsyncMock(return_value=QdrantVectorStore(qdrant, "test_collection")),
    )

    algo = BM25HybridSearchAlgorithm()
    await algo.search(query="hello", user_id="alice")

    kwargs = qdrant.query_points.await_args.kwargs
    assert "prefetch" in kwargs and len(kwargs["prefetch"]) == 2
    # RRF now goes out as RrfQuery so the ranking constant is explicit rather
    # than Qdrant's k=2 default (see TestFusionRankingConstant).
    assert isinstance(kwargs["query"], models.RrfQuery)
    # Pin the k that actually reaches Qdrant, not just the query type. Rrf.k is
    # a pydantic int field, so a stubbed-but-unset settings attribute coerces
    # silently (MagicMock.__int__ -> 1) rather than raising; without this
    # assertion the test would still pass while exercising k=1.
    assert kwargs["query"].rrf.k == 60


@pytest.mark.unit
async def test_search_method_label_is_always_bm25_hybrid(patched_search, monkeypatch):
    """Hybrid results are tagged search_method='bm25_hybrid_<fusion>' — the
    query fuses dense + sparse; keyword-only documents do not change the label.
    (Only the request-level ``bm25`` algorithm, ``dense=False``, reports
    ``bm25``.)"""
    captured: dict = {}

    def fake_build(point, metadata_extras):
        captured.update(metadata_extras)
        return MagicMock()

    monkeypatch.setattr(
        "nextcloud_mcp_server.search.bm25_hybrid.build_search_result_from_point",
        fake_build,
    )
    response = MagicMock()
    response.points = [MagicMock(score=3.2)]
    qdrant = MagicMock()
    qdrant.query_points = AsyncMock(return_value=response)
    monkeypatch.setattr(
        "nextcloud_mcp_server.search.bm25_hybrid.get_vector_store",
        AsyncMock(return_value=QdrantVectorStore(qdrant, "test_collection")),
    )

    algo = BM25HybridSearchAlgorithm()
    results = await algo.search(query="invoice", user_id="alice", limit=5)

    assert results
    assert captured["search_method"] == "bm25_hybrid_rrf"


class TestFusionRankingConstant:
    """RRF must use an explicit ranking constant, not Qdrant's k=2 default.

    Qdrant's plain ``FusionQuery(fusion=RRF)`` scores 1/(rank+2), so adjacent
    ranks differ by 33% and a point ranked top by ONE retriever (0.5) beats a
    point ranked 3rd by BOTH (0.2+0.2=0.4) — inverting the purpose of fusion.
    """

    @staticmethod
    async def _fusion_query(monkeypatch, fusion: str, k: int):
        _, qdrant = _make_search_deps(monkeypatch)
        bm25_hybrid.get_settings().vector_search_rrf_k = k
        await BM25HybridSearchAlgorithm(fusion=fusion).search(
            query="hello", user_id="alice"
        )
        return qdrant.query_points.await_args.kwargs["query"]

    @pytest.mark.unit
    async def test_rrf_carries_the_configured_k(self, monkeypatch):
        query = await self._fusion_query(monkeypatch, "rrf", 60)

        assert isinstance(query, models.RrfQuery)
        assert query.rrf.k == 60

    @pytest.mark.unit
    async def test_rrf_k_is_configurable(self, monkeypatch):
        query = await self._fusion_query(monkeypatch, "rrf", 17)

        assert query.rrf.k == 17

    @pytest.mark.unit
    async def test_dbsf_keeps_plain_fusion_query(self, monkeypatch):
        # DBSF normalises score distributions rather than ranks, so it has no
        # ranking constant to set.
        query = await self._fusion_query(monkeypatch, "dbsf", 60)

        assert isinstance(query, models.FusionQuery)
        assert query.fusion == models.Fusion.DBSF


class TestGranularity:
    """`granularity="document"` routes through Qdrant's native grouping.

    The point of the mode is that one document occupies one result row instead
    of competing chunk-by-chunk, so these assert the *query shape* sent to
    Qdrant — group_by/group_size/prefetch depth — not just that a call happened.
    """

    @pytest.mark.unit
    async def test_chunk_granularity_is_the_default_and_ungrouped(
        self, patched_search, monkeypatch
    ):
        qdrant = MagicMock()
        empty = MagicMock()
        empty.points = []
        qdrant.query_points = AsyncMock(return_value=empty)
        qdrant.query_points_groups = AsyncMock()
        monkeypatch.setattr(
            "nextcloud_mcp_server.search.bm25_hybrid.get_vector_store",
            AsyncMock(return_value=QdrantVectorStore(qdrant, "test_collection")),
        )

        await BM25HybridSearchAlgorithm().search(query="hello", user_id="alice")

        qdrant.query_points.assert_awaited_once()
        qdrant.query_points_groups.assert_not_awaited()

    @pytest.mark.unit
    async def test_document_granularity_groups_by_doc_id(
        self, patched_search, monkeypatch
    ):
        qdrant = MagicMock()
        grouped = MagicMock()
        grouped.groups = []
        qdrant.query_points = AsyncMock()
        qdrant.query_points_groups = AsyncMock(return_value=grouped)
        monkeypatch.setattr(
            "nextcloud_mcp_server.search.bm25_hybrid.get_vector_store",
            AsyncMock(return_value=QdrantVectorStore(qdrant, "test_collection")),
        )

        await BM25HybridSearchAlgorithm().search(
            query="hello", user_id="alice", limit=10, granularity="document"
        )

        qdrant.query_points.assert_not_awaited()
        kwargs = qdrant.query_points_groups.await_args.kwargs
        assert kwargs["group_by"] == "doc_id"
        # One row per document — extra hits would reintroduce the very
        # concentration this mode removes.
        assert kwargs["group_size"] == 1
        # limit counts groups (documents), and is EXACT — see
        # test_grouped_limit_is_not_over_requested.
        assert kwargs["limit"] == 10
        # Fusion is unchanged: still the explicit-k RRF query.
        assert isinstance(kwargs["query"], models.RrfQuery)

    @pytest.mark.unit
    async def test_grouped_limit_is_not_over_requested(
        self, patched_search, monkeypatch
    ):
        """Regression: the grouped branch must ask for exactly ``limit`` groups.

        The chunk path over-fetches 2x because chunks from one document collapse
        during dedup and it needs spares. ``group_size=1`` already returns one
        row per document, so spares buy nothing here — and asking for more
        groups than the prefetch can fill makes Qdrant widen its grouping search
        and reorder the head, measurably degrading the top of the result set
        rather than merely appending weaker tail entries.

        The chunk path keeps its 2x, so this pins the asymmetry rather than the
        constant.
        """
        qdrant = MagicMock()
        grouped = MagicMock()
        grouped.groups = []
        qdrant.query_points_groups = AsyncMock(return_value=grouped)
        qdrant.query_points = AsyncMock()
        monkeypatch.setattr(
            "nextcloud_mcp_server.search.bm25_hybrid.get_vector_store",
            AsyncMock(return_value=QdrantVectorStore(qdrant, "test_collection")),
        )

        await BM25HybridSearchAlgorithm().search(
            query="hello", user_id="alice", limit=37, granularity="document"
        )
        assert qdrant.query_points_groups.await_args.kwargs["limit"] == 37

        await BM25HybridSearchAlgorithm().search(
            query="hello", user_id="alice", limit=37, granularity="chunk"
        )
        assert qdrant.query_points.await_args.kwargs["limit"] == 74

    @pytest.mark.unit
    async def test_document_granularity_deepens_the_prefetch(
        self, patched_search, monkeypatch
    ):
        """Filling N distinct documents needs more candidates than N chunks."""
        qdrant = MagicMock()
        grouped = MagicMock()
        grouped.groups = []
        qdrant.query_points_groups = AsyncMock(return_value=grouped)
        monkeypatch.setattr(
            "nextcloud_mcp_server.search.bm25_hybrid.get_vector_store",
            AsyncMock(return_value=QdrantVectorStore(qdrant, "test_collection")),
        )

        await BM25HybridSearchAlgorithm().search(
            query="hello", user_id="alice", limit=10, granularity="document"
        )

        prefetch = qdrant.query_points_groups.await_args.kwargs["prefetch"]
        assert len(prefetch) == 2, "still dense + sparse"
        # 10 * 2 (over-fetch) * DOCUMENT_PREFETCH_FACTOR
        assert [p.limit for p in prefetch] == [80, 80]

    @pytest.mark.unit
    async def test_document_prefetch_is_capped(self, patched_search, monkeypatch):
        """The multipliers compound (tool 2x * dedup 2x * factor 4x), so an
        uncapped limit=100 would ask Qdrant for 1600 candidates per branch and
        measured ~10x the latency for identical results. Cap it."""
        qdrant = MagicMock()
        grouped = MagicMock()
        grouped.groups = []
        qdrant.query_points_groups = AsyncMock(return_value=grouped)
        monkeypatch.setattr(
            "nextcloud_mcp_server.search.bm25_hybrid.get_vector_store",
            AsyncMock(return_value=QdrantVectorStore(qdrant, "test_collection")),
        )

        # The tool layer passes limit*2, so limit=200 is the real high-end call.
        await BM25HybridSearchAlgorithm().search(
            query="hello", user_id="alice", limit=200, granularity="document"
        )

        prefetch = qdrant.query_points_groups.await_args.kwargs["prefetch"]
        uncapped = 200 * 2 * DOCUMENT_PREFETCH_FACTOR
        assert uncapped > MAX_DOCUMENT_PREFETCH, "fixture no longer exercises the cap"
        assert [p.limit for p in prefetch] == [
            MAX_DOCUMENT_PREFETCH,
            MAX_DOCUMENT_PREFETCH,
        ]

    @pytest.mark.unit
    async def test_groups_are_flattened_to_best_chunk_per_document(
        self, patched_search, monkeypatch
    ):
        """Each group collapses to its top hit, preserving the flat result shape
        every downstream stage (dedup, verification, context) already expects."""
        best = MagicMock(score=0.9)
        worse = MagicMock(score=0.1)
        group = MagicMock()
        group.hits = [best, worse]
        empty_group = MagicMock()
        empty_group.hits = []

        grouped = MagicMock()
        grouped.groups = [group, empty_group]
        qdrant = MagicMock()
        qdrant.query_points_groups = AsyncMock(return_value=grouped)
        monkeypatch.setattr(
            "nextcloud_mcp_server.search.bm25_hybrid.get_vector_store",
            AsyncMock(return_value=QdrantVectorStore(qdrant, "test_collection")),
        )

        captured = []

        def fake_build(point, metadata_extras):
            captured.append(point)
            return None  # skip SearchResult construction; we only assert routing

        monkeypatch.setattr(
            "nextcloud_mcp_server.search.bm25_hybrid.build_search_result_from_point",
            fake_build,
        )

        await BM25HybridSearchAlgorithm().search(
            query="hello", user_id="alice", granularity="document"
        )

        # Only the best hit of the non-empty group; the empty group is skipped
        # rather than raising an IndexError.
        assert [h.score for h in captured] == [0.9]

    @pytest.mark.unit
    async def test_invalid_granularity_raises(self, patched_search):
        """Fails loudly rather than silently degrading to chunk granularity."""
        # Constructed outside the raises block so only one call inside it can
        # throw (python:S5778) — otherwise a constructor regression would pass
        # as if it were the validation firing.
        algo = BM25HybridSearchAlgorithm()

        with pytest.raises(ValueError, match="Invalid granularity"):
            await algo.search(query="hello", user_id="alice", granularity="documnet")


@pytest.mark.unit
async def test_keyword_only_never_embeds_and_queries_sparse_alone(monkeypatch):
    """``dense=False`` (the ``bm25`` algorithm) must not touch the embedding
    service at all — it is what still works while that service is down."""
    embed, qdrant = _make_search_deps(monkeypatch)
    algo = BM25HybridSearchAlgorithm(dense=False)

    await algo.search(query="hello", user_id="alice")

    embed.assert_not_awaited()
    prefetch = qdrant.query_points.await_args.kwargs["prefetch"]
    assert [p.using for p in prefetch] == ["sparse"]
    assert algo.query_embedding is None


@pytest.mark.unit
async def test_hybrid_queries_dense_and_sparse(monkeypatch):
    """The default still fuses both prefetches."""
    _, qdrant = _make_search_deps(monkeypatch)

    await BM25HybridSearchAlgorithm().search(query="hello", user_id="alice")

    prefetch = qdrant.query_points.await_args.kwargs["prefetch"]
    assert [p.using for p in prefetch] == ["dense", "sparse"]


@pytest.mark.unit
async def test_hung_query_embedding_fails_fast(monkeypatch):
    """An embedding call that never answers must not hold the search: it is
    cut at ``search_embedding_timeout_seconds`` and reported as unavailable,
    before Qdrant is queried."""
    embed, qdrant = _make_search_deps(monkeypatch)
    # The patched get_settings() returns the stub _make_search_deps built.
    bm25_hybrid.get_settings().search_embedding_timeout_seconds = 0.05

    async def _hang(*_args, **_kwargs):
        await anyio.sleep(60)

    embed.side_effect = _hang

    with anyio.fail_after(5):
        with pytest.raises(QueryEmbeddingUnavailable, match=r"TimeoutError.*0\.05s"):
            await BM25HybridSearchAlgorithm().search(query="hello", user_id="alice")
    qdrant.query_points.assert_not_awaited()


@pytest.mark.unit
async def test_failing_query_embedding_is_reported_as_unavailable(monkeypatch):
    """A gateway error (here: what the provider raises once its retries give
    up) becomes the same condition as a timeout, with the cause chained."""
    embed, _ = _make_search_deps(monkeypatch)
    boom = RuntimeError("502 Bad Gateway")
    embed.side_effect = boom

    with pytest.raises(QueryEmbeddingUnavailable) as exc_info:
        await BM25HybridSearchAlgorithm().search(query="hello", user_id="alice")
    assert exc_info.value.__cause__ is boom
