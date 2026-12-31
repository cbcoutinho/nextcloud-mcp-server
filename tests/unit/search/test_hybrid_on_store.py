"""Hybrid and keyword search on the ``VectorStore`` protocol (ADR-047 Part 1b).

``BM25HybridSearchAlgorithm`` gets its store from the neutral factory. These
tests put a recording fake, a fake that lacks DBSF, or an in-memory Qdrant
store in its place.
"""

from __future__ import annotations

from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from mcp.shared.exceptions import MCPError
from qdrant_client import AsyncQdrantClient
from starlette.applications import Starlette
from starlette.routing import Route
from starlette.testclient import TestClient

from nextcloud_mcp_server.search import bm25_hybrid
from nextcloud_mcp_server.search.bm25_hybrid import (
    DOCUMENT_PREFETCH_FACTOR,
    BM25HybridSearchAlgorithm,
)
from nextcloud_mcp_server.vector import payload_keys
from nextcloud_mcp_server.vector.store import UnsupportedByStore
from nextcloud_mcp_server.vector.store.factory import set_vector_store_override
from nextcloud_mcp_server.vector.store.qdrant import QdrantVectorStore
from nextcloud_mcp_server.vector.store.types import (
    ChunkRecord,
    Fusion,
    SearchRequest,
    SearchResult,
    SparseVector,
)

pytestmark = pytest.mark.unit

DIM = 2


def _settings(rrf_k: int = 60) -> SimpleNamespace:
    return SimpleNamespace(
        get_embedding_provider_family=lambda: "test",
        vector_search_rrf_k=rrf_k,
        search_embedding_timeout_seconds=5.0,
        image_search_score_threshold=0.5,
        image_embedding_model="test-image",
    )


def _patch_deps(monkeypatch, *, rrf_k: int = 60) -> None:
    provider = MagicMock()
    provider.embed_with_usage = AsyncMock(return_value=([1.0, 0.0], 3))
    bm25 = MagicMock()
    bm25.encode_async = AsyncMock(return_value={"indices": [1], "values": [1.0]})
    monkeypatch.setattr(bm25_hybrid, "get_provider", lambda: provider)
    monkeypatch.setattr(bm25_hybrid, "get_bm25_service", AsyncMock(return_value=bm25))
    monkeypatch.setattr(bm25_hybrid, "get_settings", lambda: _settings(rrf_k))
    monkeypatch.setattr(bm25_hybrid, "image_search_ready", lambda: False)


@pytest.fixture(autouse=True)
def _reset_override():
    yield
    set_vector_store_override(None)


class _RecordingStore:
    """Records the hybrid calls; returns no hits."""

    name = "recording"

    def __init__(self) -> None:
        self.calls: list[tuple[SearchRequest, dict[str, Any]]] = []

    async def search_hybrid(self, request: SearchRequest, **kwargs: Any):
        self.calls.append((request, kwargs))
        return SearchResult(hits=[], groups={} if request.group_by_document else None)


class _NoDbsfStore(_RecordingStore):
    """A store that declares RRF only and refuses DBSF, as the protocol says."""

    name = "fake"
    fusions = frozenset({Fusion.RRF})

    async def search_hybrid(self, request: SearchRequest, **kwargs: Any):
        fusion = kwargs["fusion"]
        if fusion not in self.fusions:
            raise UnsupportedByStore(f"search_hybrid(fusion={fusion})", self.name)
        return await super().search_hybrid(request, **kwargs)


# --- AC-9: the hybrid request is the one sent today --------------------------


async def test_chunk_request_asks_for_twice_the_limit_and_one_depth(monkeypatch):
    _patch_deps(monkeypatch, rrf_k=17)
    store = _RecordingStore()
    set_vector_store_override(store)

    await BM25HybridSearchAlgorithm(score_threshold=0.01).search("q", "alice", limit=7)

    [(request, kwargs)] = store.calls
    assert request.limit == 14
    assert not request.group_by_document
    assert request.score_threshold == pytest.approx(0.01)
    # One depth for every ranking (dense, sparse and image alike).
    assert kwargs["prefetch_limit"] == 14
    assert kwargs["fusion"] is Fusion.RRF
    assert kwargs["k"] == 17
    assert kwargs["dense"] == [1.0, 0.0]
    assert kwargs["sparse"] == SparseVector(indices=(1,), values=(1.0,))
    assert kwargs["image"] is None


async def test_grouped_request_asks_for_limit_groups_of_one(monkeypatch):
    _patch_deps(monkeypatch)
    store = _RecordingStore()
    set_vector_store_override(store)

    await BM25HybridSearchAlgorithm().search(
        "q", "alice", limit=10, granularity="document", score_threshold=0.2
    )

    [(request, kwargs)] = store.calls
    assert request.group_by_document
    assert request.group_size == 1
    assert request.limit == 10
    assert request.score_threshold == pytest.approx(0.2)
    assert kwargs["prefetch_limit"] == 10 * 2 * DOCUMENT_PREFETCH_FACTOR


async def test_keyword_only_sends_no_dense_vector(monkeypatch):
    _patch_deps(monkeypatch)
    store = _RecordingStore()
    set_vector_store_override(store)

    await BM25HybridSearchAlgorithm(dense=False).search("q", "alice", limit=3)

    [(request, kwargs)] = store.calls
    assert kwargs["dense"] is None
    assert kwargs["prefetch_limit"] == 6
    assert request.limit == 6


# --- AC-7: a store without DBSF, put in place through the factory ------------


async def test_dbsf_on_a_store_without_it_raises_not_an_empty_list(monkeypatch):
    _patch_deps(monkeypatch)
    set_vector_store_override(_NoDbsfStore())

    with pytest.raises(UnsupportedByStore) as exc_info:
        await BM25HybridSearchAlgorithm(fusion="dbsf").search("q", "alice")

    assert exc_info.value.operation == "search_hybrid(fusion=dbsf)"
    assert exc_info.value.store == "fake"


async def test_rrf_on_the_same_store_still_runs(monkeypatch):
    _patch_deps(monkeypatch)
    store = _NoDbsfStore()
    set_vector_store_override(store)

    assert await BM25HybridSearchAlgorithm(fusion="rrf").search("q", "alice") == []
    assert len(store.calls) == 1


@pytest.mark.parametrize("path", ["/api/v1/search", "/api/v1/vector-viz/search"])
@pytest.mark.usefixtures("provisioned_searcher")
def test_rest_answers_422_for_dbsf_on_the_fake_store(monkeypatch, path: str):
    from nextcloud_mcp_server.api.visualization import (  # noqa: PLC0415
        unified_search,
        vector_search,
    )

    _patch_deps(monkeypatch)
    set_vector_store_override(_NoDbsfStore())
    settings = MagicMock()
    settings.vector_sync_enabled = True
    app = Starlette(
        routes=[
            Route("/api/v1/search", unified_search, methods=["POST"]),
            Route("/api/v1/vector-viz/search", vector_search, methods=["POST"]),
        ]
    )
    app.state.oauth_context = {"config": {"nextcloud_host": "http://nc.invalid"}}

    with (
        patch(
            "nextcloud_mcp_server.api.visualization.get_settings",
            return_value=settings,
        ),
        patch(
            "nextcloud_mcp_server.api.visualization.validate_token_and_get_user",
            new=AsyncMock(return_value=("alice", {})),
        ),
        patch(
            "nextcloud_mcp_server.api.visualization.search_scope_refusal",
            new=AsyncMock(return_value=None),
        ),
    ):
        resp = TestClient(app).post(
            path,
            json={"query": "garden plan", "algorithm": "hybrid", "fusion": "dbsf"},
        )

    assert resp.status_code == 422
    assert resp.json() == {
        "error": "unsupported_by_store",
        "operation": "search_hybrid(fusion=dbsf)",
        "store": "fake",
    }


def test_mcp_tool_raises_an_error_naming_operation_and_store(monkeypatch):
    from tests.unit.server.test_semantic_search_metrics import _run  # noqa: PLC0415

    _patch_deps(monkeypatch)
    set_vector_store_override(_NoDbsfStore())
    # The tool runs the real algorithm; only its store is the fake.
    algo = BM25HybridSearchAlgorithm(fusion="dbsf")
    _, err = _run(search_side_effect=algo.search, algorithm="hybrid", fusion="dbsf")

    assert isinstance(err, MCPError)
    assert "search_hybrid(fusion=dbsf)" in str(err)
    assert "'fake'" in str(err)
    assert "Search failed" not in str(err)


# --- AC-4 (keyword, hybrid RRF and DBSF): no image point in text results -----


@pytest.fixture
async def store():
    client = AsyncQdrantClient(location=":memory:")
    s = QdrantVectorStore(client, "c", dense_dimension=DIM)
    await s.ensure_ready()
    base = {
        "user_id": "alice",
        "owner_id": "alice",
        "doc_id": "42",
        "doc_type": "file",
        "is_placeholder": False,
        "title": "Holiday report",
        "file_path": "/Docs/Holiday report.pdf",
        "chunk_index": 0,
        "total_chunks": 1,
        "chunk_start_offset": 0,
        "chunk_end_offset": 10,
    }
    sparse = SparseVector(indices=(1,), values=(1.0,))
    await s.upsert_chunks(
        [
            ChunkRecord(
                id=1,
                dense=(1.0, 0.0),
                sparse=sparse,
                payload={**base, "excerpt": "the holiday report text"},
            ),
            # Same document, same vectors: only the image exclusion keeps it out.
            ChunkRecord(
                id=2,
                dense=(1.0, 0.0),
                sparse=sparse,
                payload={
                    **base,
                    "chunk_start_offset": None,
                    "chunk_end_offset": None,
                    payload_keys.VECTOR_KIND: payload_keys.VECTOR_KIND_IMAGE,
                },
            ),
        ]
    )
    set_vector_store_override(s)
    yield s
    await client.close()


@pytest.mark.parametrize(
    "algo",
    [
        pytest.param(lambda: BM25HybridSearchAlgorithm(dense=False), id="keyword"),
        pytest.param(lambda: BM25HybridSearchAlgorithm(fusion="rrf"), id="rrf"),
        pytest.param(lambda: BM25HybridSearchAlgorithm(fusion="dbsf"), id="dbsf"),
    ],
)
@pytest.mark.parametrize("granularity", ["chunk", "document"])
async def test_text_paths_leave_out_the_image_point(
    monkeypatch, store, algo, granularity
):
    _patch_deps(monkeypatch)

    results = await algo().search("holiday", "alice", limit=10, granularity=granularity)

    assert len(results) == 1
    assert results[0].metadata.get("match") != "image"


async def test_the_fixture_would_return_the_image_point_unfiltered(store):
    """Guard on the fixture: without the exclusion both points come back, so
    the tests above fail if the exclusion is dropped."""
    result = await store.search_keyword(
        SparseVector(indices=(1,), values=(1.0,)), SearchRequest(limit=10)
    )
    assert sorted(h.id for h in result.hits) == [1, 2]


# --- AC-4 (document viewer): its chunk pages leave out the image point -------


async def test_document_viewer_chunk_page_leaves_out_the_image_point(mocker):
    from nextcloud_mcp_server.apps.document_viewer import (  # noqa: PLC0415
        tools as dv,
    )

    client = AsyncQdrantClient(location=":memory:")
    s = QdrantVectorStore(client, "c", dense_dimension=DIM)
    await s.ensure_ready()
    base = {"doc_type": "file", "doc_id": "7", "is_placeholder": False}
    await s.upsert_chunks(
        [
            ChunkRecord(
                id=1,
                dense=(1.0, 0.0),
                payload={**base, "chunk_index": 0, "excerpt": "page text"},
            ),
            # In the page's chunk_index range: only the exclusion keeps it out.
            ChunkRecord(
                id=2,
                dense=(1.0, 0.0),
                payload={
                    **base,
                    "chunk_index": 1,
                    payload_keys.VECTOR_KIND: payload_keys.VECTOR_KIND_IMAGE,
                },
            ),
        ]
    )
    mocker.patch.object(dv, "get_vector_store", return_value=s)
    mocker.patch.object(
        dv, "get_settings", return_value=SimpleNamespace(vector_sync_enabled=True)
    )
    try:
        first, chunks, next_start = await dv._chunk_page(7, 0)
    finally:
        await client.close()

    assert [c["index"] for c in chunks] == [0]
    assert payload_keys.VECTOR_KIND not in first
    assert next_start is None


# --- AC-4 (chunk context): its cached-chunk reads leave out the image point --


async def test_chunk_context_reads_leave_out_the_image_point(mocker):
    from nextcloud_mcp_server.search import context  # noqa: PLC0415

    client = AsyncQdrantClient(location=":memory:")
    s = QdrantVectorStore(client, "c", dense_dimension=DIM)
    await s.ensure_ready()
    base = {
        "user_id": "alice",
        "doc_type": "file",
        "doc_id": "7",
        "is_placeholder": False,
    }
    image = {payload_keys.VECTOR_KIND: payload_keys.VECTOR_KIND_IMAGE}
    await s.upsert_chunks(
        [
            ChunkRecord(
                id=1,
                dense=(1.0, 0.0),
                payload={**base, "chunk_index": 0, "excerpt": "page text"},
            ),
            # Same document, its own chunk_index: only the exclusion drops it.
            ChunkRecord(
                id=2,
                dense=(1.0, 0.0),
                payload={**base, **image, "chunk_index": 1, "excerpt": "img"},
            ),
        ]
    )
    mocker.patch.object(context, "get_vector_store", return_value=s)
    try:
        chunks = await context.indexed_chunks("alice", None, "7", "file", ["excerpt"])
        text = await context._get_chunk_by_index_from_qdrant("alice", "7", "file", 0)
        image_text = await context._get_chunk_by_index_from_qdrant(
            "alice", "7", "file", 1
        )
    finally:
        await client.close()

    assert [c["excerpt"] for c in chunks] == ["page text"]
    assert text == "page text"
    assert image_text is None


# --- Lance: text-only hybrid, DBSF refused over REST (ADR-047 Part 2) ---------


def _lance_store(tmp_path):
    from nextcloud_mcp_server.vector.store.lance import (  # noqa: PLC0415
        Bm25Params,
        LanceVectorStore,
    )

    return LanceVectorStore(
        str(tmp_path),
        "hybrid",
        bm25_params=Bm25Params(k=1.2, b=0.75, avg_len=256.0),
        dense_dimension=DIM,
        image_dimension=DIM,
    )


@pytest.mark.parametrize(("backend", "expected"), [("lance", False), ("qdrant", True)])
async def test_image_prefetch_needs_a_store_that_searches_images(
    monkeypatch, tmp_path, backend, expected
):
    from nextcloud_mcp_server.vector.store import factory  # noqa: PLC0415

    _patch_deps(monkeypatch)
    # The image model is confirmed in both cases; only the store differs.
    monkeypatch.setattr(factory, "image_vector_ready", lambda: True)
    monkeypatch.setattr(bm25_hybrid, "image_search_ready", factory.image_search_ready)
    if backend == "lance":
        store = _lance_store(tmp_path)
        await store.ensure_ready()
        await store.upsert_chunks(
            [
                ChunkRecord(
                    1,
                    {"doc_id": "1", "user_id": "alice", "excerpt": "x"},
                    dense=(1.0, 0.0),
                    sparse=SparseVector((1,), (1.0,)),
                )
            ]
        )
    else:
        store = QdrantVectorStore(
            AsyncQdrantClient(location=":memory:"),
            "hybrid",
            dense_dimension=DIM,
            image_dimension=DIM,
        )
    set_vector_store_override(store)

    algorithm = BM25HybridSearchAlgorithm(fusion="rrf")
    assert algorithm._uses_image_prefetch() is expected
    if backend == "lance":
        # The default RRF hybrid search on Lance runs text-only, no raise.
        assert isinstance(await algorithm.search("q", "alice"), list)


@pytest.mark.usefixtures("provisioned_searcher")
def test_rest_answers_422_for_dbsf_on_lance(monkeypatch, tmp_path):
    import asyncio  # noqa: PLC0415

    from nextcloud_mcp_server.api import visualization  # noqa: PLC0415

    _patch_deps(monkeypatch)
    store = _lance_store(tmp_path)
    asyncio.run(store.ensure_ready())
    set_vector_store_override(store)
    settings = MagicMock()
    settings.vector_sync_enabled = True
    app = Starlette(
        routes=[Route("/api/v1/search", visualization.unified_search, methods=["POST"])]
    )
    app.state.oauth_context = {"config": {"nextcloud_host": "http://nc.invalid"}}
    with (
        patch.object(visualization, "get_settings", return_value=settings),
        patch.object(
            visualization,
            "validate_token_and_get_user",
            new=AsyncMock(return_value=("alice", {})),
        ),
        patch.object(
            visualization, "search_scope_refusal", new=AsyncMock(return_value=None)
        ),
    ):
        resp = TestClient(app).post(
            "/api/v1/search",
            json={"query": "garden plan", "algorithm": "hybrid", "fusion": "dbsf"},
        )
    assert resp.status_code == 422
    assert resp.json() == {
        "error": "unsupported_by_store",
        "operation": "search_hybrid(fusion=dbsf)",
        "store": "lance",
    }


async def test_search_spans_carry_the_backend_and_kind(monkeypatch):
    """Deck card #2891: store-neutral search span names."""
    from opentelemetry.sdk.trace import TracerProvider
    from opentelemetry.sdk.trace.export import SimpleSpanProcessor
    from opentelemetry.sdk.trace.export.in_memory_span_exporter import (
        InMemorySpanExporter,
    )

    from nextcloud_mcp_server.observability import tracing

    exporter = InMemorySpanExporter()
    provider = TracerProvider()
    provider.add_span_processor(SimpleSpanProcessor(exporter))
    monkeypatch.setattr(tracing, "_tracer", provider.get_tracer(__name__))
    _patch_deps(monkeypatch)
    store = _RecordingStore()
    set_vector_store_override(store)

    await BM25HybridSearchAlgorithm().search("q", "alice", limit=3)

    spans = {s.name: s for s in exporter.get_finished_spans()}
    assert not [n for n in spans if "qdrant" in n]
    assert spans["vector_store.search"].attributes["vector_store.backend"] == (
        "recording"
    )
    assert spans["vector_store.search"].attributes["vector_store.search.kind"] == (
        "hybrid"
    )
    assert spans["search.get_vector_store"].attributes["vector_store.backend"] == (
        "recording"
    )
