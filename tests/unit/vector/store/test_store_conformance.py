"""Conformance suite for ``VectorStore`` implementations (ADR-047).

Every test runs once per store in ``STORES``. Today that is Qdrant in local
in-memory mode; the Lance store (Part 2) joins as a second parameter and must
pass the same tests, asserting its capability differences rather than
skipping them.
"""

from collections.abc import AsyncIterator

import pytest

from nextcloud_mcp_server.vector.store import (
    AnyOf,
    ChunkRecord,
    Eq,
    Filter,
    Fusion,
    IsEmpty,
    Not,
    Or,
    PayloadUpdate,
    Phrase,
    Range,
    SearchRequest,
    SparseVector,
    TextMatch,
    UnsupportedByStore,
    VectorStore,
    all_of,
)

pytestmark = [
    pytest.mark.unit,
    # Local mode builds no payload indexes and says so; the server does.
    pytest.mark.filterwarnings("ignore:Payload indexes have no effect:UserWarning"),
]

DIM = 4

# Invented fixture data. Two text chunks of doc 1 (alice), one text chunk of
# doc 2 (alice, shared with bob) plus its image chunk, one text chunk of doc 3
# (carol). Text chunks carry no vector_kind, as in production.
_ROWS = [
    ChunkRecord(
        id=1,
        payload={
            "doc_id": "1",
            "user_id": "alice",
            "shared_with": [],
            "excerpt": "the party starts at noon",
            "file_path": "/Notes/garden plan.md",
            "chunk_index": 0,
        },
        dense=(1.0, 0.0, 0.0, 0.0),
        sparse=SparseVector((1,), (1.0,)),
    ),
    ChunkRecord(
        id=2,
        payload={
            "doc_id": "1",
            "user_id": "alice",
            "shared_with": [],
            "excerpt": "more details on the party",
            "file_path": "/Notes/garden plan.md",
            "chunk_index": 1,
        },
        dense=(0.9, 0.1, 0.0, 0.0),
        sparse=SparseVector((1, 5), (0.5, 0.5)),
    ),
    ChunkRecord(
        id=3,
        payload={
            "doc_id": "2",
            "user_id": "alice",
            "shared_with": ["bob"],
            "excerpt": "a modern museum of fine paintings",
            "file_path": "/Docs/art museum.md",
            "chunk_index": 0,
        },
        dense=(0.0, 1.0, 0.0, 0.0),
        sparse=SparseVector((2,), (1.0,)),
    ),
    ChunkRecord(
        id=4,
        payload={
            "doc_id": "2",
            "user_id": "alice",
            "shared_with": ["bob"],
            "vector_kind": "image",
            "excerpt": "",
            "file_path": "/Docs/art museum.md",
            "chunk_index": 1,
        },
        image=(1.0, 0.0, 0.0, 0.0),
    ),
    ChunkRecord(
        id=5,
        payload={
            "doc_id": "3",
            "user_id": "carol",
            "shared_with": [],
            "excerpt": "notes on art history",
            "file_path": "/Notes/reading.md",
            "chunk_index": 0,
        },
        dense=(0.0, 0.0, 1.0, 0.0),
        sparse=SparseVector((3,), (1.0,)),
    ),
]

TEXT_ONLY = Not(Eq("vector_kind", "image"))


def access(user: str) -> Filter:
    """What ``user`` may read: their own chunks or chunks shared with them."""
    return Or((Eq("user_id", user), AnyOf("shared_with", (user,))))


async def _qdrant_store() -> AsyncIterator[VectorStore]:
    from qdrant_client import AsyncQdrantClient

    from nextcloud_mcp_server.vector.store.qdrant import QdrantVectorStore

    client = AsyncQdrantClient(location=":memory:")
    store = QdrantVectorStore(
        client, "conformance", dense_dimension=DIM, image_dimension=DIM
    )
    try:
        yield store
    finally:
        await client.close()


STORES = {"qdrant": _qdrant_store}


@pytest.fixture(params=sorted(STORES))
async def store(request) -> AsyncIterator[VectorStore]:
    async for s in STORES[request.param]():
        await s.ensure_ready()
        await s.upsert_chunks(_ROWS)
        yield s


def _ids(result) -> set:
    return {h.id for h in result.hits}


async def test_store_satisfies_protocol(store):
    assert isinstance(store, VectorStore)
    await store.ensure_ready()  # idempotent on an existing collection
    assert await store.count() == len(_ROWS)


# --- reads ------------------------------------------------------------------


async def test_get_chunks_returns_payload_and_vectors(store):
    [chunk] = await store.get_chunks([3], with_vectors=True)
    assert chunk.payload["doc_id"] == "2"
    assert chunk.dense == pytest.approx((0.0, 1.0, 0.0, 0.0))
    assert chunk.sparse is not None
    assert list(chunk.sparse.indices) == [2]


async def test_list_chunks_pages_in_stable_id_order(store):
    seen, cursor = [], None
    while True:
        page = await store.list_chunks(cursor=cursor, limit=2)
        seen += [c.id for c in page.chunks]
        if page.next_cursor is None:
            break
        cursor = page.next_cursor
    assert seen == sorted(r.id for r in _ROWS)


# --- filters ----------------------------------------------------------------


@pytest.mark.parametrize(
    ("node", "expected"),
    [
        (Eq("doc_id", "1"), {1, 2}),
        (AnyOf("doc_id", ("2", "3")), {3, 4, 5}),
        (Range("chunk_index", gte=1), {2, 4}),
        (TextMatch("file_path", "garden plan"), {1, 2}),
        (Phrase("excerpt", "on the party"), {2}),
        (IsEmpty("shared_with"), {1, 2, 5}),
        (all_of(Eq("user_id", "alice"), Eq("chunk_index", 0)), {1, 3}),
        (Or((Eq("doc_id", "3"), Eq("chunk_index", 1))), {2, 4, 5}),
        (Not(Eq("doc_id", "1")), {3, 4, 5}),
        # Rows without vector_kind (every text chunk) stay in the result.
        (TEXT_ONLY, {1, 2, 3, 5}),
    ],
)
async def test_filter_kinds(store, node, expected):
    assert await store.count(node) == len(expected)
    page = await store.list_chunks(node, limit=100)
    assert {c.id for c in page.chunks} == expected


@pytest.mark.parametrize(
    ("user", "expected_docs"),
    [("alice", {"1", "2"}), ("bob", {"2"}), ("mallory", set())],
)
async def test_access_rules(store, user, expected_docs):
    request = SearchRequest(filter=all_of(access(user), TEXT_ONLY), limit=10)
    result = await store.search_dense((0.5, 0.5, 0.5, 0.0), request)
    assert {h.payload["doc_id"] for h in result.hits} == expected_docs


# --- search -----------------------------------------------------------------


async def test_dense_search_ranks_and_thresholds(store):
    request = SearchRequest(filter=TEXT_ONLY, limit=10)
    result = await store.search_dense((1.0, 0.0, 0.0, 0.0), request)
    assert [h.id for h in result.hits][:2] == [1, 2]

    floor = SearchRequest(filter=TEXT_ONLY, limit=10, score_threshold=0.9)
    assert _ids(await store.search_dense((1.0, 0.0, 0.0, 0.0), floor)) == {1, 2}


async def test_dense_search_groups_by_document(store):
    request = SearchRequest(
        filter=TEXT_ONLY, limit=10, group_by_document=True, group_size=1
    )
    result = await store.search_dense((1.0, 0.0, 0.0, 0.0), request)
    assert result.groups is not None
    assert set(result.groups) == {"1", "2", "3"}
    assert all(len(hits) == 1 for hits in result.groups.values())
    assert result.groups["1"][0].id == 1


async def test_keyword_search(store):
    request = SearchRequest(filter=TEXT_ONLY, limit=10)
    result = await store.search_keyword(SparseVector((1,), (1.0,)), request)
    assert [h.id for h in result.hits] == [1, 2]


@pytest.mark.parametrize("fusion", [Fusion.RRF, Fusion.DBSF])
async def test_hybrid_search(store, fusion):
    if fusion not in store.capabilities.fusions:
        with pytest.raises(UnsupportedByStore):
            await store.search_hybrid(
                SearchRequest(),
                dense=None,
                sparse=SparseVector((1,), (1.0,)),
                fusion=fusion,
            )
        return
    request = SearchRequest(filter=TEXT_ONLY, limit=10)
    result = await store.search_hybrid(
        request,
        dense=(1.0, 0.0, 0.0, 0.0),
        sparse=SparseVector((1,), (1.0,)),
        fusion=fusion,
        k=60,
    )
    assert result.hits[0].id == 1
    assert 4 not in _ids(result)


async def test_hybrid_fused_threshold_and_grouping(store):
    dense, sparse = (1.0, 0.0, 0.0, 0.0), SparseVector((1,), (1.0,))
    everything = await store.search_hybrid(
        SearchRequest(filter=TEXT_ONLY, limit=10), dense=dense, sparse=sparse, k=60
    )
    top = everything.hits[0].score
    # Only the chunk ranked first by both retrievers reaches its own fused score.
    capped = await store.search_hybrid(
        SearchRequest(filter=TEXT_ONLY, limit=10, score_threshold=top),
        dense=dense,
        sparse=sparse,
        k=60,
    )
    assert _ids(capped) == {1}

    grouped = await store.search_hybrid(
        SearchRequest(filter=TEXT_ONLY, limit=10, group_by_document=True),
        dense=dense,
        sparse=sparse,
        k=60,
    )
    assert grouped.groups is not None
    assert len(grouped.groups["1"]) == 1


async def test_hybrid_image_score_threshold(store):
    request = SearchRequest(filter=all_of(access("alice"), TEXT_ONLY), limit=10)
    kwargs = {
        "dense": (0.0, 1.0, 0.0, 0.0),
        "sparse": SparseVector((2,), (1.0,)),
        "image_filter": access("alice"),
    }
    matching = await store.search_hybrid(
        request, image=(1.0, 0.0, 0.0, 0.0), image_score_threshold=0.5, **kwargs
    )
    assert 4 in _ids(matching)
    # An image query below the cosine floor contributes nothing.
    below = await store.search_hybrid(
        request, image=(0.0, 0.0, 0.0, 1.0), image_score_threshold=0.5, **kwargs
    )
    assert 4 not in _ids(below)


async def test_exact_search_phrase_and_file_path(store):
    request = SearchRequest(filter=TEXT_ONLY, limit=100)
    # Whole words: "art" matches doc 3's text and doc 2's path, never "party".
    assert {
        h.payload["doc_id"] for h in (await store.search_exact("art", request)).hits
    } == {
        "2",
        "3",
    }
    assert _ids(await store.search_exact("party starts", request)) == {1}
    assert _ids(await store.search_exact("starts party", request)) == set()
    assert _ids(await store.search_exact("plan garden", request)) == {1, 2}


# --- writes -----------------------------------------------------------------


async def test_delete_document_is_gone_on_next_search(store):
    await store.delete_documents(["1"])
    request = SearchRequest(filter=TEXT_ONLY, limit=10)
    result = await store.search_dense((1.0, 0.0, 0.0, 0.0), request)
    assert {h.payload["doc_id"] for h in result.hits} == {"2", "3"}
    await store.delete_where(Eq("doc_id", "3"))
    assert await store.count(Eq("doc_id", "3")) == 0


async def test_permission_change_visible_on_next_search(store):
    bob = SearchRequest(filter=all_of(access("bob"), TEXT_ONLY), limit=10)
    assert _ids(await store.search_dense((0.0, 0.0, 1.0, 0.0), bob)) == {3}

    await store.update_payloads(
        [
            PayloadUpdate({"shared_with": []}, filter=Eq("doc_id", "2")),
            PayloadUpdate({"shared_with": ["bob"]}, ids=(5,)),
        ]
    )
    assert _ids(await store.search_dense((0.0, 0.0, 1.0, 0.0), bob)) == {5}


async def test_collection_metadata_round_trip(store):
    assert await store.get_collection_metadata() is None
    metadata = {"embedding_identity": "test-model:4", "chunking_config": {"size": 8}}
    await store.set_collection_metadata(metadata)
    assert await store.get_collection_metadata() == metadata


async def test_stats_counts_chunks(store):
    assert (await store.stats()).chunks == len(_ROWS)
