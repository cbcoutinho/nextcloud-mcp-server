"""Dense and exact search on the ``VectorStore`` protocol (ADR-047 Part 1b).

The algorithms get their store from the neutral factory; these tests put a
recording fake or an in-memory Qdrant store in its place.
"""

from __future__ import annotations

from types import SimpleNamespace
from typing import Any

import pytest
from qdrant_client import AsyncQdrantClient

from nextcloud_mcp_server.search import exact, semantic
from nextcloud_mcp_server.search.exact import ExactMatchAlgorithm
from nextcloud_mcp_server.search.semantic import SemanticSearchAlgorithm
from nextcloud_mcp_server.vector import payload_keys
from nextcloud_mcp_server.vector.payload_keys import ACL_HASH
from nextcloud_mcp_server.vector.store.qdrant import QdrantVectorStore
from nextcloud_mcp_server.vector.store.types import (
    And,
    AnyOf,
    ChunkRecord,
    SearchRequest,
    SearchResult,
)

pytestmark = pytest.mark.unit

DIM = 2


class _Provider:
    async def embed(self, text: str) -> list[float]:
        return [1.0, 0.0]


class _RecordingStore:
    """Records the dense requests; returns no hits."""

    def __init__(self) -> None:
        self.calls: list[tuple[list[float], SearchRequest]] = []

    async def search_dense(self, vector: Any, request: SearchRequest) -> SearchResult:
        self.calls.append((list(vector), request))
        return SearchResult(hits=[])


def _settings(*, acl_prefilter: bool = False) -> SimpleNamespace:
    return SimpleNamespace(
        acl_prefilter_enabled=acl_prefilter, search_embedding_timeout_seconds=5.0
    )


def _patch_semantic(mocker, store: Any, *, acl_prefilter: bool = False) -> None:
    mocker.patch.object(semantic, "get_vector_store", return_value=store)
    mocker.patch.object(semantic, "get_provider", return_value=_Provider())
    mocker.patch.object(
        semantic, "get_settings", return_value=_settings(acl_prefilter=acl_prefilter)
    )


def _acl_nodes(request: SearchRequest) -> list[AnyOf]:
    assert isinstance(request.filter, And)
    return [
        c
        for c in request.filter.children
        if isinstance(c, AnyOf) and c.field == ACL_HASH
    ]


# --- AC-15: the dense request is the one sent today --------------------------


async def test_dense_search_asks_for_twice_the_limit_with_instance_threshold(mocker):
    store = _RecordingStore()
    _patch_semantic(mocker, store)

    await SemanticSearchAlgorithm(score_threshold=0.4).search("q", "alice", limit=5)

    [(vector, request)] = store.calls
    assert vector == [1.0, 0.0]
    assert request.limit == 10
    assert request.score_threshold == pytest.approx(0.4)
    assert not request.group_by_document
    assert _acl_nodes(request) == []


async def test_dense_search_per_call_threshold_overrides_the_instance(mocker):
    store = _RecordingStore()
    _patch_semantic(mocker, store)

    await SemanticSearchAlgorithm(score_threshold=0.4).search(
        "q", "alice", limit=3, score_threshold=0.8
    )

    [(_, request)] = store.calls
    assert request.limit == 6
    assert request.score_threshold == pytest.approx(0.8)


async def test_acl_hash_filter_only_when_the_prefilter_is_on(mocker):
    store = _RecordingStore()
    _patch_semantic(mocker, store, acl_prefilter=True)

    await SemanticSearchAlgorithm().search("q", "alice", limit=2)

    [(_, request)] = store.calls
    [acl] = _acl_nodes(request)
    assert acl.values == tuple(sorted(acl.values))
    assert acl.values


# --- AC-4 (dense and exact): an image point stays out of text results -------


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
    }
    await s.upsert_chunks(
        [
            ChunkRecord(
                id=1,
                dense=(1.0, 0.0),
                payload={**base, "excerpt": "the holiday report text"},
            ),
            ChunkRecord(
                id=2,
                dense=(1.0, 0.0),
                payload={
                    **base,
                    payload_keys.VECTOR_KIND: payload_keys.VECTOR_KIND_IMAGE,
                },
            ),
        ]
    )
    yield s
    await client.close()


async def test_dense_search_leaves_out_the_image_point(mocker, store):
    _patch_semantic(mocker, store)

    results = await SemanticSearchAlgorithm().search("holiday", "alice", limit=10)

    assert len(results) == 1
    assert results[0].metadata.get("match") != "image"


async def test_exact_search_leaves_out_the_image_point(mocker, store):
    mocker.patch.object(exact, "get_vector_store", return_value=store)
    spy = mocker.spy(store, "search_exact")

    # "Holiday" is in both points' file path; only the text point may match.
    results = await ExactMatchAlgorithm().search("Holiday", "alice")

    assert len(results) == 1
    assert results[0].metadata.get("match") != "image"
    assert spy.await_count == 1


# --- AC-8: exact search follows the store's cursor ---------------------------


async def test_exact_search_follows_next_cursor_across_pages(mocker):
    client = AsyncQdrantClient(location=":memory:")
    s = QdrantVectorStore(client, "pages", dense_dimension=DIM)
    await s.ensure_ready()
    chunks = []
    for i in range(1, 8):
        doc = str((i + 1) // 2)  # two chunks per document, one for the last
        chunks.append(
            ChunkRecord(
                id=i,
                dense=(1.0, 0.0),
                payload={
                    "user_id": "alice",
                    "doc_id": doc,
                    "doc_type": "note",
                    "is_placeholder": False,
                    "title": f"Note {doc}",
                    "chunk_index": (i + 1) % 2,
                    "excerpt": "the art of notes" if i != 7 else "a party",
                },
            )
        )
    await s.upsert_chunks(chunks)
    mocker.patch.object(exact, "get_vector_store", return_value=s)
    mocker.patch.object(exact, "_SCROLL_PAGE", 2)
    spy = mocker.spy(s, "search_exact")

    results = await ExactMatchAlgorithm().search("art", "alice")

    # Chunk 7 holds only "party": no whole-word match for "art".
    assert sorted(r.id for r in results) == ["1", "2", "3"]
    assert all(r.chunk_index == 0 for r in results)
    cursors = [call.kwargs["cursor"] for call in spy.await_args_list]
    assert cursors[0] is None
    assert len(cursors) == 3 and all(c is not None for c in cursors[1:])
    await client.close()
