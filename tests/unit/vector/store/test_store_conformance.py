"""Conformance suite for ``VectorStore`` implementations (ADR-047).

Every test runs once per store in ``STORES``: Qdrant in local in-memory mode
and Lance on a temporary local folder. Both pass the same tests; Lance's
capability differences are asserted rather than skipped.
"""

import tempfile
from collections.abc import AsyncIterator

import pytest
from hypothesis import HealthCheck, given, settings
from hypothesis import strategies as st

from nextcloud_mcp_server.vector.store import (
    And,
    AnyOf,
    ChunkRecord,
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
            "acl_principals": [],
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
            "acl_principals": [],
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
            "acl_principals": ["bob"],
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
            "acl_principals": ["bob"],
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
            "acl_principals": [],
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
    return Or((Eq("user_id", user), AnyOf("acl_principals", (user,))))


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


async def _lance_store(tmp_path) -> AsyncIterator[VectorStore]:
    from nextcloud_mcp_server.vector.store.lance import Bm25Params, LanceVectorStore

    yield LanceVectorStore(
        str(tmp_path),
        "conformance",
        bm25_params=Bm25Params(k=1.2, b=0.75, avg_len=256.0),
        dense_dimension=DIM,
        image_dimension=DIM,
    )


STORES = {"qdrant": _qdrant_store, "lance": _lance_store}


@pytest.fixture(params=sorted(STORES))
async def store(request, tmp_path) -> AsyncIterator[VectorStore]:
    factory = STORES[request.param]
    stores = factory(tmp_path) if request.param == "lance" else factory()
    async for s in stores:
        await s.ensure_ready()
        await s.upsert_chunks(_ROWS)
        yield s


def _ids(result) -> set:
    return {h.id for h in result.hits}


async def test_store_satisfies_protocol(store):
    assert isinstance(store, VectorStore)
    await store.ensure_ready()  # idempotent on an existing collection
    assert await store.count() == len(_ROWS)


async def test_count_without_exact_still_gives_the_exact_figure(store):
    """``exact=False`` may estimate on a large index; on a small one both
    stores give the exact figure."""
    assert await store.count(TEXT_ONLY, exact=False) == await store.count(TEXT_ONLY)
    assert await store.count(exact=False) == len(_ROWS)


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
        (IsEmpty("acl_principals"), {1, 2, 5}),
        (all_of(Eq("user_id", "alice"), Eq("chunk_index", 0)), {1, 3}),
        (Or((Eq("doc_id", "3"), Eq("chunk_index", 1))), {2, 4, 5}),
        (Not(Eq("doc_id", "1")), {3, 4, 5}),
        # Rows without vector_kind (every text chunk) stay in the result.
        (TEXT_ONLY, {1, 2, 3, 5}),
        # Negations around more than one condition, on rows that lack
        # vector_kind (every row but 4): only a matching row is dropped.
        (Not(Or((Eq("vector_kind", "image"), Eq("doc_id", "3")))), {1, 2, 3}),
        (Not(And((Eq("vector_kind", "image"), Eq("doc_id", "2")))), {1, 2, 3, 5}),
        (Not(And((Eq("vector_kind", "image"), Eq("doc_id", "1")))), {1, 2, 3, 4, 5}),
        (Not(Not(Eq("vector_kind", "image"))), {4}),
        (Not(Not(Not(Eq("vector_kind", "image")))), {1, 2, 3, 5}),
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
    # Keyed by (doc_type, doc_id); these fixture rows carry no doc_type.
    assert set(result.groups) == {(None, "1"), (None, "2"), (None, "3")}
    assert all(len(hits) == 1 for hits in result.groups.values())
    assert result.groups[(None, "1")][0].id == 1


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
    assert len(grouped.groups[(None, "1")]) == 1


async def test_hybrid_image_score_threshold(store):
    if not store.capabilities.image_search:
        # Lance stores image vectors but does not search them.
        with pytest.raises(UnsupportedByStore, match="image"):
            await store.search_hybrid(
                SearchRequest(),
                dense=None,
                sparse=SparseVector((1,), (1.0,)),
                image=(1.0, 0.0, 0.0, 0.0),
            )
        return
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


def _chunk_ids(page) -> set:
    return {c.id for c in page.chunks}


async def test_exact_search_phrase_and_file_path(store):
    request = SearchRequest(filter=TEXT_ONLY, limit=100)
    # Whole words: "art" matches doc 3's text and doc 2's path, never "party".
    page = await store.search_exact("art", request)
    assert {c.payload["doc_id"] for c in page.chunks} == {"2", "3"}
    assert _chunk_ids(await store.search_exact("party starts", request)) == {1}
    assert _chunk_ids(await store.search_exact("starts party", request)) == set()
    assert _chunk_ids(await store.search_exact("plan garden", request)) == {1, 2}


async def test_exact_search_pages_with_a_cursor_in_id_order(store):
    # "party" or "plan" matches chunks 1 and 2 (doc 1); "notes" chunk 5 and
    # every /Notes/ path: 1, 2, 5. Page through them one chunk at a time.
    request = SearchRequest(filter=TEXT_ONLY, limit=1)
    seen, cursor, pages = [], None, 0
    while True:
        page = await store.search_exact("notes", request, cursor)
        pages += 1
        seen.extend(c.id for c in page.chunks)
        if page.next_cursor is None:
            break
        cursor = page.next_cursor
    assert seen == [1, 2, 5]
    assert pages >= 3


async def test_exact_search_refuses_grouping(store):
    with pytest.raises(ValueError, match="does not group"):
        await store.search_exact("art", SearchRequest(limit=10, group_by_document=True))


async def test_fields_projection(store):
    [full] = await store.get_chunks([1])
    assert "excerpt" in full.payload and "user_id" in full.payload
    [projected] = await store.get_chunks([1], fields=["doc_id", "chunk_index"])
    assert projected.payload == {"doc_id": "1", "chunk_index": 0}

    page = await store.list_chunks(Eq("doc_id", "1"), fields=["chunk_index"])
    assert [c.payload for c in page.chunks] == [{"chunk_index": 0}, {"chunk_index": 1}]
    assert "excerpt" in (await store.list_chunks(Eq("doc_id", "1"))).chunks[0].payload

    exact = await store.search_exact(
        "party starts", SearchRequest(limit=10), fields=["excerpt"]
    )
    assert [c.payload for c in exact.chunks] == [
        {"excerpt": "the party starts at noon"}
    ]


async def test_store_metadata_is_not_a_chunk(store):
    """The store's own metadata never shows up as a chunk (ADR-047)."""
    await store.set_collection_metadata(
        {"embedding_identity": "model-x", "chunking_config": {"size": 10}}
    )
    assert (await store.get_collection_metadata()) is not None
    assert await store.count() == len(_ROWS)
    assert (await store.stats()).chunks == len(_ROWS)
    page = await store.list_chunks(limit=100)
    assert _chunk_ids(page) == {r.id for r in _ROWS}
    request = SearchRequest(limit=100)
    near_metadata = (1.0, 0.0, 0.0, 0.0)
    assert len((await store.search_dense(near_metadata, request)).hits) == 4
    hybrid = await store.search_hybrid(
        request, dense=near_metadata, sparse=SparseVector((1,), (1.0,))
    )
    assert all(isinstance(h.id, int) for h in hybrid.hits)
    assert all(
        isinstance(h.id, int)
        for h in (
            await store.search_dense(
                near_metadata, SearchRequest(limit=100, group_by_document=True)
            )
        ).hits
    )


# --- writes -----------------------------------------------------------------


async def test_delete_document_is_gone_on_next_search(store):
    await store.delete_documents(["1"])
    request = SearchRequest(filter=TEXT_ONLY, limit=10)
    result = await store.search_dense((1.0, 0.0, 0.0, 0.0), request)
    assert {h.payload["doc_id"] for h in result.hits} == {"2", "3"}
    await store.delete_where(Eq("doc_id", "3"))
    assert await store.count(Eq("doc_id", "3")) == 0


async def test_delete_chunks_by_id_keeps_the_others(store):
    await store.delete_chunks([1, 2])
    assert [c.id for c in await store.get_chunks([1, 2, 3])] == [3]
    # Ids already gone are ignored: a repeat removes nothing more.
    await store.delete_chunks([1, 2])
    assert [c.id for c in await store.get_chunks([1, 2, 3])] == [3]


async def test_permission_change_visible_on_next_search(store):
    bob = SearchRequest(filter=all_of(access("bob"), TEXT_ONLY), limit=10)
    assert _ids(await store.search_dense((0.0, 0.0, 1.0, 0.0), bob)) == {3}

    await store.update_payloads(
        [
            PayloadUpdate({"acl_principals": []}, filter=Eq("doc_id", "2")),
            PayloadUpdate({"acl_principals": ["bob"]}, ids=(5,)),
        ]
    )
    assert _ids(await store.search_dense((0.0, 0.0, 1.0, 0.0), bob)) == {5}


async def test_collection_metadata_round_trip(store):
    assert await store.get_collection_metadata() is None
    metadata = {"embedding_identity": "test-model:4", "chunking_config": {"size": 8}}
    await store.set_collection_metadata(metadata)
    assert await store.get_collection_metadata() == metadata


async def test_capabilities_by_store(store):
    caps = store.capabilities
    if store.name == "lance":
        assert caps.keyword_ranking == KeywordRanking.FULL_TEXT
        assert Fusion.DBSF not in caps.fusions
        assert caps.grouping == Grouping.CLIENT
        assert caps.image_search is False
    else:
        assert caps.keyword_ranking == KeywordRanking.SPARSE_BM25
        assert caps.grouping == Grouping.NATIVE
        assert caps.image_search is True


async def test_stats_counts_chunks(store):
    assert (await store.stats()).chunks == len(_ROWS)


# --- null-safe negation: Qdrant and Lance agree ------------------------------

# Invented rows that each lack some of the filtered fields.
_SPARSE_ROWS = [
    ChunkRecord(
        id=100 + n,
        payload={"doc_id": f"d{n}", **fields},
        dense=(1.0, float(n), 0.0, 0.0),
        sparse=SparseVector((n + 1,), (1.0,)),
    )
    for n, fields in enumerate(
        [
            {},
            {"is_placeholder": True},
            {"dead_letter": True},
            {"is_placeholder": True, "dead_letter": True},
            {"is_placeholder": False, "dead_letter": False},
            {"is_placeholder": False, "chunk_index": 2},
            {"dead_letter": True, "chunk_index": 0, "doc_type": "note"},
            {"doc_type": "file", "chunk_index": 5},
        ]
    )
]
_ALL_SPARSE = {r.id for r in _SPARSE_ROWS}


async def test_negation_of_several_conditions_on_missing_fields(store):
    await store.upsert_chunks(_SPARSE_ROWS)
    flags = (Eq("is_placeholder", True), Eq("dead_letter", True))
    cases = [
        # Drops every row with either flag set, keeps rows lacking both.
        (Not(Or(flags)), {100, 104, 105, 107}),
        (Not(And(flags)), _ALL_SPARSE - {103}),
        (Not(Not(Eq("dead_letter", True))), {102, 103, 106}),
    ]
    for node, expected in cases:
        scoped = And(
            (AnyOf("doc_id", tuple(r.payload["doc_id"] for r in _SPARSE_ROWS)), node)
        )
        page = await store.list_chunks(scoped, limit=100)
        assert {c.id for c in page.chunks} == expected, node
        assert await store.count(scoped) == len(expected), node


_leaf = st.one_of(
    st.builds(Eq, st.sampled_from(["is_placeholder", "dead_letter"]), st.booleans()),
    st.builds(Eq, st.just("doc_type"), st.sampled_from(["note", "file", "other"])),
    st.builds(
        AnyOf,
        st.just("doc_type"),
        st.lists(st.sampled_from(["note", "file"]), min_size=1, max_size=2).map(tuple),
    ),
    st.builds(Range, st.just("chunk_index"), gte=st.integers(0, 6)),
    st.builds(Range, st.just("chunk_index"), lt=st.integers(0, 6)),
)
_filters = st.recursive(
    _leaf,
    lambda inner: st.one_of(
        st.builds(Not, inner),
        st.lists(inner, min_size=1, max_size=3).map(lambda c: And(tuple(c))),
        st.lists(inner, min_size=1, max_size=3).map(lambda c: Or(tuple(c))),
    ),
    max_leaves=6,
)
_pair: dict[str, VectorStore] = {}


async def _both_stores() -> dict[str, VectorStore]:
    """One Qdrant and one Lance store with ``_SPARSE_ROWS``, built once."""
    if not _pair:
        from qdrant_client import AsyncQdrantClient

        from nextcloud_mcp_server.vector.store.lance import (
            Bm25Params,
            LanceVectorStore,
        )
        from nextcloud_mcp_server.vector.store.qdrant import QdrantVectorStore

        stores: dict[str, VectorStore] = {
            "qdrant": QdrantVectorStore(
                AsyncQdrantClient(location=":memory:"), "agree", dense_dimension=DIM
            ),
            "lance": LanceVectorStore(
                tempfile.mkdtemp(prefix="lance-agree-"),
                "agree",
                bm25_params=Bm25Params(k=1.2, b=0.75, avg_len=256.0),
                dense_dimension=DIM,
            ),
        }
        for s in stores.values():
            await s.ensure_ready()
            await s.upsert_chunks(_SPARSE_ROWS)
        _pair.update(stores)
    return _pair


@settings(max_examples=60, suppress_health_check=[HealthCheck.too_slow])
@given(_filters)
async def test_generated_filters_match_on_qdrant_and_lance(node):
    stores = await _both_stores()
    found = {
        name: {c.id for c in (await s.list_chunks(node, limit=100)).chunks}
        for name, s in stores.items()
    }
    assert found["lance"] == found["qdrant"], node
    assert await stores["lance"].count(node) == len(found["qdrant"])


# --- several doc_types in one query (ADR-047 §13) -----------------------------

_TYPES = ("note", "file", "deck_card", "calendar")


def _typed_rows() -> list[ChunkRecord]:
    """Invented chunks of four types, all matching the same query; a note and a
    file share ``doc_id`` "42"."""
    rows = []
    for n, doc_type in enumerate(_TYPES):
        for j in range(2):
            rows.append(
                ChunkRecord(
                    id=100 + n * 10 + j,
                    payload={
                        "doc_id": "42" if j == 0 and n < 2 else f"{doc_type}-{j}",
                        "doc_type": doc_type,
                        "user_id": "dana",
                        "acl_principals": [],
                        "excerpt": f"lantern festival {doc_type} {j}",
                        "file_path": f"/Typed/{doc_type}-{j}.md",
                        "chunk_index": 0,
                    },
                    dense=(0.0, 0.0, 0.0, 1.0 - 0.1 * n - 0.01 * j),
                    sparse=SparseVector((9,), (1.0 - 0.1 * n,)),
                )
            )
    return rows


def _two_types() -> Filter:
    return all_of(Eq("user_id", "dana"), AnyOf("doc_type", ("note", "file")))


@pytest.mark.parametrize("kind", ["dense", "keyword", "hybrid"])
async def test_several_doc_types_return_only_those_types(store, kind):
    await store.upsert_chunks(_typed_rows())
    request = SearchRequest(filter=_two_types(), limit=50)
    dense, sparse = (0.0, 0.0, 0.0, 1.0), SparseVector((9,), (1.0,))
    if kind == "dense":
        result = await store.search_dense(dense, request)
    elif kind == "keyword":
        result = await store.search_keyword(sparse, request)
    else:
        result = await store.search_hybrid(request, dense=dense, sparse=sparse)
    types = {h.payload["doc_type"] for h in result.hits}
    assert types == {"note", "file"}
    assert len(result.hits) == 4


@pytest.mark.parametrize("kind", ["dense", "hybrid"])
async def test_grouping_keeps_same_doc_id_of_two_types_apart(store, kind):
    await store.upsert_chunks(_typed_rows())
    request = SearchRequest(filter=_two_types(), limit=10, group_by_document=True)
    dense, sparse = (0.0, 0.0, 0.0, 1.0), SparseVector((9,), (1.0,))
    if kind == "dense":
        result = await store.search_dense(dense, request)
    else:
        result = await store.search_hybrid(request, dense=dense, sparse=sparse)
    assert result.groups is not None
    assert ("note", "42") in result.groups
    assert ("file", "42") in result.groups
    assert len(result.groups) == 4


async def test_a_weak_lone_note_is_ranked_across_types_not_pinned(store):
    """Q-1, relevance only: in one hybrid query over two types, a note that
    matches weakly ranks below every better file; a per-type RRF merge would
    have given it the top fused score of its own ranking."""
    files = [
        ChunkRecord(
            id=200 + i,
            payload={
                "doc_id": f"f{i}",
                "doc_type": "file",
                "user_id": "dana",
                "excerpt": f"kite file {i}",
            },
            dense=(0.0, 0.0, 0.1 * (i % 3), 1.0),
            sparse=SparseVector((9,), (1.0 - 0.01 * i,)),
        )
        for i in range(12)
    ]
    note = ChunkRecord(
        id=300,
        payload={
            "doc_id": "n1",
            "doc_type": "note",
            "user_id": "dana",
            "excerpt": "kite note",
        },
        dense=(1.0, 0.0, 0.0, 0.05),
        sparse=SparseVector((9, 8), (0.05, 1.0)),
    )
    await store.upsert_chunks([*files, note])
    request = SearchRequest(filter=_two_types(), limit=10)
    result = await store.search_hybrid(
        request, dense=(0.0, 0.0, 0.0, 1.0), sparse=SparseVector((9,), (1.0,))
    )
    assert len(result.hits) == 10
    assert {h.payload["doc_type"] for h in result.hits} == {"file"}
