"""Lance store behaviour beyond the conformance suite (ADR-047).

Every table lives in a pytest ``tmp_path``; all data is invented.
"""

import asyncio
import dataclasses
import json
import tempfile
import threading
import uuid
from collections import Counter
from types import SimpleNamespace

import anyio
import lance
import pyarrow as pa
import pytest
from fastembed.sparse.bm25 import Bm25
from hypothesis import HealthCheck, given, settings
from hypothesis import strategies as st

from nextcloud_mcp_server.providers.bm25 import ScriptStemmer
from nextcloud_mcp_server.vector import payload_keys, processor
from nextcloud_mcp_server.vector import placeholder as placeholder_mod
from nextcloud_mcp_server.vector.placeholder import _generate_placeholder_id
from nextcloud_mcp_server.vector.store import (
    ChunkRecord,
    Eq,
    Fusion,
    IsEmpty,
    PayloadUpdate,
    SearchRequest,
    SparseVector,
    UnsupportedByStore,
)
from nextcloud_mcp_server.vector.store.lance import (
    COMMIT_METHOD_CONDITIONAL,
    COMMIT_METHOD_KEY,
    Bm25Params,
    Bm25ParamsUnavailable,
    CommitMethodMismatch,
    LanceVectorStore,
    bm25_params_of,
    keyword_tokens,
    recover_counts,
)
from nextcloud_mcp_server.vector.store.lance.store import encode_id
from nextcloud_mcp_server.vector.store.lance.writer import doc_scope

pytestmark = pytest.mark.unit

DIM = 4
PARAMS = Bm25Params(k=1.2, b=0.75, avg_len=256.0)


def _store(path, **kwargs) -> LanceVectorStore:
    kwargs.setdefault("bm25_params", PARAMS)
    return LanceVectorStore(
        str(path), "chunks", dense_dimension=DIM, image_dimension=DIM, **kwargs
    )


def _chunk(i, **payload) -> ChunkRecord:
    base = {
        "doc_id": str(i),
        "user_id": "alice",
        "excerpt": f"text number {i}",
        "file_path": f"/Notes/n{i}.md",
        "etag": f"e{i}",
        "acl_principals": ["user:alice"],
    }
    base.update(payload)
    n = i if isinstance(i, int) else len(i)
    return ChunkRecord(
        id=i,
        payload=base,
        dense=(1.0, float(n), 0.0, 0.0),
        sparse=SparseVector((n,), (1.0,)),
    )


@pytest.fixture
async def store(tmp_path):
    s = _store(tmp_path)
    await s.ensure_ready()
    return s


def _version(store) -> int:
    return lance.dataset(store.uri).version


# --- commit method (AC-26, AC-27) ----------------------------------------------


async def test_commit_method_is_in_the_first_version(store):
    first = lance.dataset(store.uri, version=1)
    assert first.schema.metadata[COMMIT_METHOD_KEY.encode()] == b"conditional"
    assert COMMIT_METHOD_CONDITIONAL == "conditional"


def _rewrite_metadata(store, value):
    ds = lance.dataset(store.uri)
    meta = {k.decode(): v.decode() for k, v in (ds.schema.metadata or {}).items()}
    if value is None:
        meta.pop(COMMIT_METHOD_KEY)
    else:
        meta[COMMIT_METHOD_KEY] = value
    ds.update_schema_metadata(meta, replace=True)


_WRITES = {
    "upsert_chunks": lambda s: s.upsert_chunks([_chunk(9)]),
    "update_payloads": lambda s: s.update_payloads(
        [PayloadUpdate({"etag": "x"}, ids=(1,))]
    ),
    "delete_documents": lambda s: s.delete_documents(["1"]),
    "delete_where": lambda s: s.delete_where(Eq("doc_id", "1")),
    "delete_chunks": lambda s: s.delete_chunks([1]),
    "set_collection_metadata": lambda s: s.set_collection_metadata(
        {"embedding_identity": "m", "chunking_config": {}}
    ),
}


@pytest.mark.parametrize("recorded", [None, "external"])
@pytest.mark.parametrize("write", sorted(_WRITES))
async def test_writes_refused_without_the_conditional_method(tmp_path, recorded, write):
    seed = _store(tmp_path)
    await seed.ensure_ready()
    await seed.upsert_chunks([_chunk(1)])
    _rewrite_metadata(seed, recorded)

    store = _store(tmp_path)  # a fresh process: nothing checked yet
    with pytest.raises(CommitMethodMismatch) as exc:
        await _WRITES[write](store)
    message = str(exc.value)
    assert "conditional" in message
    assert ("no commit method" if recorded is None else "'external'") in message
    # Reads still answer.
    assert [c.id for c in await store.get_chunks([1])] == [1]
    hits = await store.search_dense((1.0, 1.0, 0.0, 0.0), SearchRequest(limit=5))
    assert [h.id for h in hits.hits] == [1]


# --- versions per call (AC-30) ------------------------------------------------


async def test_each_call_adds_the_expected_versions(store):
    v = _version(store)
    await store.upsert_chunks([_chunk(i) for i in range(1, 101)])
    assert _version(store) == v + 1
    v += 1
    await store.delete_where(Eq("doc_id", "100"))
    assert _version(store) == v + 1
    v += 1
    await store.update_payloads(
        [
            PayloadUpdate({"etag": "a"}, ids=(1,)),
            PayloadUpdate({"file_path": "/x.md"}, ids=(2,)),
            PayloadUpdate({"etag": "b"}, ids=(3,)),
            PayloadUpdate({"index_mode": "full"}, filter=Eq("doc_id", "4")),
        ]
    )
    # Two field sets among the id-selected updates, plus one filter update.
    assert _version(store) == v + 3


# --- upsert and delete (AC-10) ------------------------------------------------


async def test_upsert_twice_keeps_one_row_with_the_second_payload(store):
    await store.upsert_chunks([_chunk(1, etag="first"), _chunk("a-b", etag="first")])
    await store.upsert_chunks([_chunk(1, etag="second"), _chunk("a-b", etag="second")])
    assert await store.count() == 2
    chunks = await store.get_chunks([1, "a-b"])
    assert [(c.id, c.payload["etag"]) for c in chunks] == [
        (1, "second"),
        ("a-b", "second"),
    ]


async def test_repeated_delete_removes_nothing_more(store):
    await store.upsert_chunks([_chunk(i) for i in range(1, 4)])
    await store.delete_where(Eq("doc_id", "1"))
    await store.delete_where(Eq("doc_id", "1"))
    await store.delete_chunks([2])
    await store.delete_chunks([2])
    assert [c.id for c in (await store.list_chunks()).chunks] == [3]


# --- update_payloads (AC-11, AC-33, AC-34, AC-35) -------------------------------


async def test_mixed_field_updates_touch_only_their_fields(store):
    await store.upsert_chunks([_chunk(1), _chunk(2)])
    before = {c.id: c for c in await store.get_chunks([1, 2], with_vectors=True)}
    await store.update_payloads(
        [
            PayloadUpdate({"file_path": "/Moved/one.md"}, ids=(1,)),
            PayloadUpdate({"etag": "new-2"}, ids=(2,)),
            PayloadUpdate({"file_path": "/Moved/one-again.md"}, ids=(1,)),
        ]
    )
    after = {c.id: c for c in await store.get_chunks([1, 2], with_vectors=True)}
    assert after[1].payload["file_path"] == "/Moved/one-again.md"  # later wins
    assert after[1].payload["etag"] == "e1"
    assert after[2].payload["etag"] == "new-2"
    assert after[2].payload["file_path"] == "/Notes/n2.md"
    for i in (1, 2):
        assert after[i].payload["excerpt"] == before[i].payload["excerpt"]
        assert after[i].dense == before[i].dense
        assert after[i].sparse == before[i].sparse


async def test_update_and_concurrent_rewrite_keep_both(store):
    await store.upsert_chunks([_chunk(1), _chunk(2)])
    rewrite = [
        ChunkRecord(
            id=c.id,
            payload={**c.payload, "excerpt": "rewritten text"},
            dense=(0.0, 0.0, 1.0, 0.0),
            sparse=c.sparse,
        )
        for c in await store.get_chunks([1, 2])
    ]
    # Both calls in flight at once; the rewrite reaches the table first.
    await asyncio.gather(
        store.upsert_chunks(rewrite),
        store.update_payloads(
            [PayloadUpdate({"etag": "fresh", "status": "done"}, ids=(1, 2))]
        ),
    )
    for c in await store.get_chunks([1, 2], with_vectors=True):
        assert c.payload["excerpt"] == "rewritten text"
        assert c.dense == pytest.approx((0.0, 0.0, 1.0, 0.0))
        assert (c.payload["etag"], c.payload["status"]) == ("fresh", "done")


async def test_update_after_rewrite_keeps_text_and_vectors(store):
    await store.upsert_chunks([_chunk(1)])
    await store.upsert_chunks(
        [ChunkRecord(1, {**_chunk(1).payload, "excerpt": "new"}, dense=(0, 0, 1.0, 0))]
    )
    await store.update_payloads([PayloadUpdate({"etag": "fresh"}, ids=(1,))])
    [c] = await store.get_chunks([1], with_vectors=True)
    assert (c.payload["excerpt"], c.payload["etag"]) == ("new", "fresh")
    assert c.dense == pytest.approx((0.0, 0.0, 1.0, 0.0))


async def test_updates_never_insert(store):
    await store.upsert_chunks([_chunk(1)])
    await store.delete_chunks([1])
    await store.upsert_chunks([_chunk(2)])
    await store.update_payloads(
        [
            PayloadUpdate({"etag": "ghost"}, ids=(1,)),
            PayloadUpdate({"etag": "ghost"}, filter=Eq("doc_id", "nobody")),
            PayloadUpdate({"status": "ghost"}, ids=(1,)),
        ]
    )
    assert await store.count() == 1
    assert await store.get_chunks([1]) == []


async def test_filter_update_changes_only_matching_rows(store):
    await store.upsert_chunks([_chunk(1, pipeline_tier="slow"), _chunk(2), _chunk(3)])
    await store.set_collection_metadata(
        {"embedding_identity": "m", "chunking_config": {"size": 8}}
    )
    principals = ["user:o'brien", "group:a b"]
    await store.update_payloads(
        [
            PayloadUpdate({"pipeline_tier": "fast"}, filter=IsEmpty("pipeline_tier")),
            PayloadUpdate(
                {"acl_principals": principals, "file_path": "/it's here.md"},
                filter=Eq("doc_id", "2"),
            ),
        ]
    )
    rows = {c.id: c.payload for c in await store.get_chunks([1, 2, 3])}
    assert rows[1]["pipeline_tier"] == "slow"
    assert rows[2]["pipeline_tier"] == rows[3]["pipeline_tier"] == "fast"
    assert rows[2]["acl_principals"] == principals
    assert rows[2]["file_path"] == "/it's here.md"
    assert rows[3]["acl_principals"] == ["user:alice"]
    # The collection metadata is no row and is left alone.
    assert await store.count() == 3
    assert (await store.get_collection_metadata())["chunking_config"] == {"size": 8}


async def test_later_update_of_a_row_wins_across_groups(store):
    await store.upsert_chunks([_chunk(1), _chunk(2)])
    await store.update_payloads(
        [
            PayloadUpdate({"etag": "a"}, ids=(1,)),
            PayloadUpdate({"etag": "b", "index_mode": "x"}, ids=(1,)),
            PayloadUpdate({"etag": "c"}, ids=(1,)),
        ]
    )
    [c] = await store.get_chunks([1])
    assert (c.payload["etag"], c.payload["index_mode"]) == ("c", "x")


async def test_id_update_does_not_move_ahead_of_a_filter_update(store):
    await store.upsert_chunks([_chunk(1), _chunk(2)])
    await store.update_payloads(
        [
            PayloadUpdate({"etag": "a"}, ids=(1,)),
            PayloadUpdate({"etag": "f"}, filter=Eq("doc_id", "1")),
            PayloadUpdate({"etag": "c"}, ids=(1,)),
            # Selects by a value an earlier update of this call wrote.
            PayloadUpdate({"index_mode": "seen"}, filter=Eq("etag", "c")),
        ]
    )
    [c] = await store.get_chunks([1])
    assert (c.payload["etag"], c.payload["index_mode"]) == ("c", "seen")


_FIELDS = {
    "etag": ("e-a", "e-b"),
    "index_mode": ("full", None),  # None: null column, key gone from payload
    "status": ("new", "o'ld"),  # kept in the JSON column
}
_change = st.dictionaries(
    st.sampled_from(sorted(_FIELDS)), st.integers(0, 1), min_size=1, max_size=2
).map(lambda d: {k: _FIELDS[k][v] for k, v in d.items()})
_update = st.one_of(
    st.builds(
        lambda ch, ids: PayloadUpdate(ch, ids=tuple(ids)),
        _change,
        st.lists(st.sampled_from([1, 2, 9]), min_size=1, max_size=2, unique=True),
    ),
    st.builds(
        lambda ch, field, value: PayloadUpdate(ch, filter=Eq(field, value)),
        _change,
        st.sampled_from(["etag", "index_mode", "doc_id"]),
        st.sampled_from(["e-a", "e-b", "full", "1", "2"]),
    ),
)
_ordering_pair: list[LanceVectorStore] = []


async def _two_stores() -> list[LanceVectorStore]:
    if not _ordering_pair:
        for name in ("batched", "one-by-one"):
            s = _store(tempfile.mkdtemp(prefix=f"lance-{name}-"))
            await s.ensure_ready()
            _ordering_pair.append(s)
    return _ordering_pair


@settings(max_examples=80, suppress_health_check=[HealthCheck.too_slow])
@given(st.lists(_update, min_size=1, max_size=5))
async def test_one_call_equals_applying_the_updates_one_by_one(updates):
    batched, single = await _two_stores()
    for s in (batched, single):
        await s.upsert_chunks([_chunk(1), _chunk(2), _chunk(3)])
    await batched.update_payloads(updates)
    for update in updates:
        await single.update_payloads([update])
    got = [c.payload for c in await batched.get_chunks([1, 2, 3, 9])]
    want = [c.payload for c in await single.get_chunks([1, 2, 3, 9])]
    assert got == want
    # The stored ``payload`` JSON and the typed columns agree too.
    columns = ["id", "payload", "etag", "index_mode"]
    got_rows, want_rows = (
        sorted(lance.dataset(s.uri).to_table(columns=columns).to_pylist(), key=str)
        for s in (batched, single)
    )
    assert got_rows == want_rows
    for row in got_rows:
        payload = json.loads(row["payload"])
        for key in ("etag", "index_mode"):
            column = None if row[key] is None else json.loads(row[key])
            assert payload.get(key) == column


# --- the write lock -------------------------------------------------------------


async def test_search_and_read_do_not_wait_for_a_held_write(store):
    await store.upsert_chunks([_chunk(1), _chunk(2)])
    request = SearchRequest(limit=5)
    started, release = threading.Event(), threading.Event()

    def hold(kind, operations):  # the writer's commit, held open
        started.set()
        release.wait(30)

    store._before_commit = hold
    async with anyio.create_task_group() as tg:
        tg.start_soon(store.upsert_chunks, [_chunk(3)])
        await anyio.to_thread.run_sync(started.wait, 10)
        try:
            with anyio.fail_after(10):
                hits = await store.search_dense((1.0, 1.0, 0.0, 0.0), request)
                await store.search_keyword(SparseVector((1,), (1.0,)), request)
                assert await store.count() == 2
                assert len(await store.get_chunks([1, 2])) == 2
            assert {h.id for h in hits.hits} == {1, 2}
        finally:
            release.set()
    assert await store.count() == 3


# --- typed fields (AC-2) --------------------------------------------------------


async def test_filter_on_an_untyped_field_names_it(store):
    with pytest.raises(UnsupportedByStore, match="shared_with"):
        await store.count(Eq("shared_with", "bob"))


# --- exact search (AC-3) --------------------------------------------------------


async def test_exact_search_finds_rows_added_after_the_index(store):
    ds = lance.dataset(store.uri)
    assert any(i.field_names == ["excerpt"] for i in ds.describe_indices())
    await store.upsert_chunks(
        [
            _chunk(1, excerpt="The Running of the river", file_path="/a/b.md"),
            _chunk(2, excerpt="runs the river", file_path="/Trips/river walk.md"),
        ]
    )
    request = SearchRequest(limit=10)
    # Phrase, no stemming: "running of the" matches, "run" does not.
    assert [
        c.id for c in (await store.search_exact("running of the", request)).chunks
    ] == [1]
    assert (await store.search_exact("run", request)).chunks == []
    # file_path needs every query word, in any order.
    assert [c.id for c in (await store.search_exact("walk trips", request)).chunks] == [
        2
    ]


# --- keyword search and counts (AC-4, AC-28, AC-29) -----------------------------


@pytest.fixture(scope="module")
def encoder():
    """FastEmbed's real BM25 model, built offline (a local model folder and
    explicit stop words), stemming English and Russian per script."""
    model = Bm25(
        "Qdrant/bm25",
        specific_model_path=tempfile.mkdtemp(),
        stemmer=ScriptStemmer(("english", "russian")),
        stopwords={"the", "and", "a", "of", "и", "в"},
    )
    return SimpleNamespace(model=SimpleNamespace(model=model))


def _sparse(encoder, text) -> SparseVector:
    emb = encoder.model.model.raw_embed([text])[0]
    return SparseVector(tuple(emb.indices.tolist()), tuple(emb.values.tolist()))


def _token_counts(encoder, text) -> Counter:
    model = encoder.model.model
    from fastembed.common.utils import remove_non_alphanumeric

    tokens = model._stem(model.tokenizer.tokenize(remove_non_alphanumeric(text)))
    return Counter(model.compute_token_id(t) for t in tokens)


_TEXTS = [
    "the gardens and the garden gardening",
    "сады и сад в саду садами",
    " ".join(["river"] * 7 + ["boats", "boat"] * 40 + ["harbour"] * 3),
    " ".join(["лодки"] * 30 + ["река"] * 90 + ["мост"]),
]


@pytest.mark.parametrize("text", _TEXTS)
def test_recovered_counts_equal_the_encoders_counts(encoder, text):
    params = bm25_params_of(encoder)
    sparse = _sparse(encoder, text)
    expected = _token_counts(encoder, text)
    assert (
        dict(zip(sparse.indices, recover_counts(sparse, params), strict=True))
        == expected
    )
    tokens = Counter(keyword_tokens(sparse, params).split())
    assert tokens == {f"t{i}": c for i, c in expected.items()}


def test_unreadable_encoder_settings_fail_clearly():
    with pytest.raises(Bm25ParamsUnavailable, match="'k'"):
        bm25_params_of(SimpleNamespace(model=SimpleNamespace(model=object())))


async def test_ensure_ready_fails_without_encoder_settings(tmp_path):
    store = _store(tmp_path, bm25_params=None)
    with pytest.raises(RuntimeError, match="k, b and avg_len"):
        await store.ensure_ready()


async def test_collision_write_succeeds_with_whole_counts(store):
    # Two words folded into one term id: the weights no longer add up to the
    # chunk length, so the raw recovered counts are not whole numbers.
    k, b, avg = PARAMS.k, PARAMS.b, PARAMS.avg_len
    norm = k * (1 - b + b * 10 / avg)

    def weight(c):
        return c * (k + 1) / (c + norm)

    sparse = SparseVector((11, 12), (weight(3), weight(2)))  # 5 of 10 tokens lost
    raw = [v / (k + 1 - v) for v in sparse.values]
    big_k = k * (1 - b) / (1 - k * b * sum(raw) / avg)
    assert any(abs(r * big_k - round(r * big_k)) > 0.05 for r in raw)

    await store.upsert_chunks([ChunkRecord(1, {"doc_id": "1"}, sparse=sparse)])
    column = lance.dataset(store.uri).to_table(columns=["keyword"]).column(0)[0]
    counts = Counter(column.as_py().split())
    assert set(counts) == {"t11", "t12"} and min(counts.values()) >= 1
    hits = await store.search_keyword(SparseVector((11,), (1.0,)), SearchRequest())
    assert [h.id for h in hits.hits] == [1]


async def test_keyword_search_finds_stemmed_forms_in_two_languages(tmp_path, encoder):
    store = _store(tmp_path, bm25_params=bm25_params_of(encoder))
    await store.ensure_ready()
    texts = {1: "we planted the gardens", 2: "мы гуляли по садам", 3: "a quiet street"}
    await store.upsert_chunks(
        [
            ChunkRecord(i, {"doc_id": str(i)}, sparse=_sparse(encoder, t))
            for i, t in texts.items()
        ]
    )
    for query, expected in (("garden", 1), ("сады", 2)):
        hits = await store.search_keyword(_sparse(encoder, query), SearchRequest())
        assert [h.id for h in hits.hits] == [expected]


async def test_repeated_query_word_counts_more(store):
    await store.upsert_chunks(
        [
            ChunkRecord(1, {"doc_id": "1"}, sparse=SparseVector((1, 2), (1.0, 1.0))),
            ChunkRecord(2, {"doc_id": "2"}, sparse=SparseVector((1, 3), (1.0, 1.0))),
        ]
    )
    once = keyword_tokens(SparseVector((2,), (1.0,)), PARAMS).split()
    many = keyword_tokens(SparseVector((2,), (2.1,)), PARAMS).split()
    assert len(many) > len(once)


async def test_placeholder_without_sparse_has_an_empty_keyword(store):
    await store.upsert_chunks([ChunkRecord(1, {"doc_id": "1", "is_placeholder": True})])
    column = lance.dataset(store.uri).to_table(columns=["keyword"]).column(0)
    assert column.to_pylist() == [""]


# --- search method (AC-5) -------------------------------------------------------


def _capture_nearest(monkeypatch) -> list[dict]:
    """Record the ``nearest`` argument of every dense scan."""
    seen: list[dict] = []
    original = lance.LanceDataset.to_table

    def to_table(self, *args, **kwargs):
        if kwargs.get("nearest") is not None:
            seen.append(dict(kwargs["nearest"]))
        return original(self, *args, **kwargs)

    monkeypatch.setattr(lance.LanceDataset, "to_table", to_table)
    return seen


async def test_search_method_follows_the_filtered_row_count(tmp_path, monkeypatch):
    seen = _capture_nearest(monkeypatch)
    store = _store(
        tmp_path,
        exact_scan_max_rows=50,
        nprobes=3,
        vector_index_type="IVF_FLAT",
        vector_index_partitions=4,
        search_candidates=12,
    )
    await store.ensure_ready()
    rows = [
        ChunkRecord(
            i,
            {"doc_id": str(i), "doc_type": "note" if i < 500 else "file"},
            dense=(1.0, (i % 17) / 17, (i % 5) / 5, 0.1),
        )
        for i in range(600)
    ]
    await store.upsert_chunks(rows)
    await asyncio.to_thread(store.build_vector_index)
    # A row the index has not seen (added after the build).
    await store.upsert_chunks(
        [
            ChunkRecord(
                "late", {"doc_id": "late", "doc_type": "rare"}, dense=(0, 0, 0, 1.0)
            )
        ]
    )

    narrow = SearchRequest(filter=Eq("doc_type", "rare"), limit=3)
    hits = await store.search_dense((0.0, 0.0, 0.0, 1.0), narrow)
    assert [h.id for h in hits.hits] == ["late"]
    assert seen[-1]["use_index"] is False
    assert "refine_factor" not in seen[-1]

    wide = SearchRequest(filter=Eq("doc_type", "note"), limit=3)
    await store.search_dense((1.0, 0.5, 0.5, 0.1), wide)
    assert seen[-1]["use_index"] is True
    assert seen[-1]["minimum_nprobes"] == 3
    # LANCE_SEARCH_CANDIDATES=12 with k=3: full vectors re-rank 4 * 3.
    assert seen[-1]["refine_factor"] == 4
    assert not hasattr(store, "last_vector_query")

    # k as large as the setting still re-ranks with full vectors.
    store.search_candidates = 3
    await store.search_dense((1.0, 0.5, 0.5, 0.1), wide)
    assert seen[-1]["refine_factor"] == 1
    # 0 turns the re-rank off.
    store.search_candidates = 0
    await store.search_dense((1.0, 0.5, 0.5, 0.1), wide)
    assert "refine_factor" not in seen[-1]


def test_provisional_search_and_index_defaults():
    from nextcloud_mcp_server import lance_settings  # noqa: PLC0415
    from nextcloud_mcp_server.config import Settings  # noqa: PLC0415

    assert lance_settings.DEFAULT_SEARCH_CANDIDATES == 40
    assert Settings.lance_search_candidates == 40
    assert Settings.lance_vector_index_partitions == "auto"
    assert Settings.lance_nprobes == "auto"
    assert Settings.lance_index_cache_size_bytes == 512 * 1024 * 1024
    assert lance_settings.DEFAULT_INDEX_CACHE_SIZE_BYTES == 512 * 1024 * 1024
    store = LanceVectorStore("/nowhere", "chunks", bm25_params=PARAMS)
    assert store.nprobes == "auto"
    assert store.vector_index_partitions == "auto"
    assert store.search_candidates == 40


# --- images (AC-6) --------------------------------------------------------------


async def test_image_vector_round_trips_but_is_not_searched(store):
    chunk = ChunkRecord(
        7, {"doc_id": "7", "vector_kind": "image"}, image=(0.25, 0.5, 0.75, 1.0)
    )
    await store.upsert_chunks([chunk])
    [back] = await store.get_chunks([7], with_vectors=True)
    assert back.image == pytest.approx(chunk.image)
    assert back.payload == chunk.payload
    with pytest.raises(UnsupportedByStore, match="image"):
        await store.search_hybrid(
            SearchRequest(),
            dense=None,
            sparse=SparseVector((1,), (1.0,)),
            image=(1, 0, 0, 0),
        )
    with pytest.raises(UnsupportedByStore, match="dbsf"):
        await store.search_hybrid(
            SearchRequest(),
            dense=None,
            sparse=SparseVector((1,), (1.0,)),
            fusion=Fusion.DBSF,
        )


async def test_image_column_added_to_an_older_table(tmp_path):
    old = LanceVectorStore(
        str(tmp_path), "chunks", bm25_params=PARAMS, dense_dimension=DIM
    )
    await old.ensure_ready()
    assert "image" not in lance.dataset(old.uri).schema.names
    await _store(tmp_path).ensure_ready()
    field = lance.dataset(old.uri).schema.field("image")
    assert field.nullable and field.type == pa.list_(pa.float32(), DIM)


async def test_concurrent_first_calls_build_one_store(monkeypatch):
    import anyio

    import nextcloud_mcp_server.vector.store.lance as lance_pkg

    built: list[object] = []

    async def create(*, preload=True):
        await anyio.sleep(0.01)  # both callers are waiting here at once
        store = object()
        built.append(store)
        lance_pkg._store = store  # ty: ignore[invalid-assignment]
        return store

    monkeypatch.setattr(lance_pkg, "_store", None)
    monkeypatch.setattr(lance_pkg, "_create_store", create)
    got: list[object] = []

    async def call():
        got.append(await lance_pkg.get_lance_store())

    async with anyio.create_task_group() as tg:
        tg.start_soon(call)
        tg.start_soon(call)
    assert len(built) == 1
    assert got == [built[0], built[0]]


async def test_unreadable_table_is_not_taken_for_missing(tmp_path):
    table = tmp_path / "chunks.lance"
    table.mkdir()
    junk = table / "_versions"
    junk.write_text("not a manifest")
    with pytest.raises(Exception):  # noqa: B017 -- any open error, never a new table
        await _store(tmp_path).ensure_ready()
    assert junk.read_text() == "not a manifest"


@pytest.mark.parametrize("bad", [float("inf"), float("nan")])
def test_range_bound_must_be_finite(bad):
    from nextcloud_mcp_server.vector.store.lance.store import _bound

    with pytest.raises(ValueError, match="finite"):
        _bound("chunk_index", bad)


# --- two-commit document write (Deck card #2825, ADR-047 §8) -------------------

_GARDEN = "Garden plan - spring.md"


def _uid(name: str) -> str:
    return str(uuid.uuid5(uuid.NAMESPACE_DNS, name))


def _doc_chunks(doc, n, *, doc_type="note", etag="old", user="alice"):
    return [
        ChunkRecord(
            id=_uid(f"{doc_type}:{doc}:chunk:{i}"),
            payload={
                "doc_id": doc,
                "doc_type": doc_type,
                "user_id": user,
                "chunk_index": i,
                "etag": etag,
                "excerpt": f"{_GARDEN} part {i} ({etag})",
            },
            dense=(1.0, float(i), 0.0, 0.0),
            sparse=SparseVector((i + 1,), (1.0,)),
        )
        for i in range(n)
    ]


def _image_point(doc, user="alice"):
    return ChunkRecord(
        id=payload_keys.image_point_id(doc),
        payload={
            "doc_id": doc,
            "doc_type": "file",
            "user_id": user,
            "vector_kind": "image",
            "etag": "old",
        },
        image=(0.25, 0.5, 0.75, 1.0),
    )


def _placeholder(doc, *, doc_type="note", user="alice", point_id=None):
    return ChunkRecord(
        id=point_id or _generate_placeholder_id(doc_type, doc),
        payload={
            "doc_id": doc,
            "doc_type": doc_type,
            "user_id": user,
            "is_placeholder": True,
        },
        dense=(0.0, 0.0, 0.0, 0.0),
    )


def _task(doc, doc_type="note", user="alice"):
    return SimpleNamespace(doc_id=doc, doc_type=doc_type, user_id=user)


def _rows(store) -> list[dict]:
    rows = lance.dataset(store.uri).to_table().to_pylist()
    return sorted(rows, key=lambda r: r["id"])


def _versions(store) -> int:
    return len(lance.dataset(store.uri).versions())


def _legacy(store) -> None:
    store.capabilities = dataclasses.replace(
        store.capabilities, combined_cleanup_delete=False
    )


@pytest.fixture
def image_vectors_on(monkeypatch):
    monkeypatch.setattr(processor, "image_vector_ready", lambda: True)


@pytest.fixture
async def two_stores(tmp_path, monkeypatch):
    """A store on the new path and one on today's four-call sequence."""
    new, old = _store(tmp_path / "new"), _store(tmp_path / "old")
    await new.ensure_ready()
    await old.ensure_ready()
    _legacy(old)

    async def _old_store():
        return old

    monkeypatch.setattr(placeholder_mod, "get_vector_store", _old_store)
    return new, old


_CASES = {
    # A re-index from 4 chunks to 2.
    "shrink": dict(
        start=_doc_chunks("g1", 4),
        points=_doc_chunks("g1", 2, etag="new"),
        task=_task("g1"),
        content_type="text/markdown",
        image_written=False,
    ),
    # An image file whose new content gets no image vector.
    "image_lost": dict(
        start=[*_doc_chunks("g2", 1, doc_type="file"), _image_point("g2")],
        points=_doc_chunks("g2", 1, doc_type="file", etag="new"),
        task=_task("g2", "file"),
        content_type="image/png",
        image_written=False,
    ),
    # A document with a pending placeholder of this user.
    "placeholder": dict(
        start=[_placeholder("g3"), *_doc_chunks("g3", 2)],
        points=_doc_chunks("g3", 2, etag="new"),
        task=_task("g3"),
        content_type="text/markdown",
        image_written=False,
    ),
}


async def _write(store, case) -> None:
    points = case["points"]
    await processor.write_document_points(
        store,
        case["task"],
        list(points),
        kept_chunks=sum(1 for p in points if "chunk_index" in p.payload),
        content_type=case["content_type"],
        image_written=case["image_written"],
    )


@pytest.mark.parametrize("name", sorted(_CASES))
async def test_document_write_is_two_commits_with_todays_rows(
    two_stores, image_vectors_on, name
):
    new, old = two_stores
    case = _CASES[name]
    other = [*_doc_chunks("other", 3), _placeholder("other")]
    for s in (new, old):
        await s.upsert_chunks([*case["start"], *other])
    before = _versions(new)
    await _write(new, case)
    assert _versions(new) == before + 2
    await _write(old, case)
    assert _rows(new) == _rows(old)


async def test_document_write_leaves_other_users_and_documents(store, image_vectors_on):
    """An image-only write (kept_chunks == 0) keeps the old chunks."""
    bobs = _placeholder("g4", doc_type="file", user="bob", point_id=_uid("bob-ph"))
    other = [
        *_doc_chunks("other", 2, doc_type="file"),
        _image_point("other"),
        _placeholder("other", doc_type="file"),
    ]
    await store.upsert_chunks(
        [
            _placeholder("g4", doc_type="file"),
            bobs,
            *_doc_chunks("g4", 3, doc_type="file"),
            *other,
        ]
    )
    image = _image_point("g4")
    await processor.write_document_points(
        store,
        _task("g4", "file"),
        [image],
        kept_chunks=0,
        content_type="image/png",
        image_written=True,
    )
    ids = {r["id"] for r in _rows(store)}
    want = {
        encode_id(c.id) for c in [bobs, *_doc_chunks("g4", 3, doc_type="file"), *other]
    }
    assert ids == want | {encode_id(image.id)}
    assert encode_id(_generate_placeholder_id("file", "g4")) not in ids


async def test_document_write_opens_the_table_once_per_commit(store):
    await store.upsert_chunks([_placeholder("g5"), *_doc_chunks("g5", 4)])
    opens: list[str] = []
    real = store._ds

    def counted():
        opens.append("open")
        return real()

    commits: list[tuple[str, int]] = []
    store._before_commit = lambda kind, n: commits.append((kind, len(opens)))
    store._ds = counted
    await processor.write_document_points(
        store,
        _task("g5"),
        _doc_chunks("g5", 2, etag="new"),
        kept_chunks=2,
        content_type="text/markdown",
        image_written=False,
    )
    assert [k for k, _ in commits] == ["upsert", "delete"]
    assert len(opens) == 2


async def test_failed_cleanup_leaves_leftovers_the_next_index_removes(store):
    old = _doc_chunks("g6", 4)
    await store.upsert_chunks([_placeholder("g6"), *old])
    real = store._delete_many
    calls = []

    def fail_once(ops):
        calls.append(ops)
        if len(calls) == 1:
            raise OSError("object store unavailable")
        return real(ops)

    store._delete_many = fail_once
    new = _doc_chunks("g6", 2, etag="new")

    async def index():
        await processor.write_document_points(
            store,
            _task("g6"),
            list(new),
            kept_chunks=2,
            content_type="text/markdown",
            image_written=False,
        )

    await index()
    ids = {r["id"] for r in _rows(store)}
    leftovers = {encode_id(c.id) for c in [_placeholder("g6"), *old[2:]]}
    assert leftovers <= ids
    back = await store.get_chunks([c.id for c in new])
    assert {c.payload["etag"] for c in back} == {"new"}
    await index()
    assert not leftovers & {r["id"] for r in _rows(store)}
    assert {r["id"] for r in _rows(store)} == {encode_id(c.id) for c in new}


def _table_of(rows: int):
    """Documents of 5 rows (4 chunks and an image point)."""
    return [
        record
        for d in range(rows // 5)
        for record in [
            *_doc_chunks(f"s{d}", 4, doc_type="file"),
            _image_point(f"s{d}"),
        ]
    ]


async def _cleanup_read_iops(path, rows: int) -> int:
    store = _store(path)
    await store.ensure_ready()
    records = _table_of(rows)
    for start in range(0, len(records), 10_000):
        await store.upsert_chunks(records[start : start + 10_000])
    store._ds().optimize.optimize_indices()
    used = []
    real = store._writable

    def recording():
        ds = real()
        used.append(ds)
        return ds

    store._writable = recording
    stats = []
    for doc in ("s1", "s2"):  # the first one warms the session up
        used.clear()
        selection = processor.cleanup_selection(
            _task(doc, "file"), kept_chunks=2, drop_image=True
        )
        await store.delete_where(selection)
        [ds] = used
        stats.append(ds.io_stats_incremental().read_iops)
    return stats[-1]


async def test_cleanup_delete_reads_do_not_grow_with_the_table(tmp_path):
    small = await _cleanup_read_iops(tmp_path / "small", 4_000)
    large = await _cleanup_read_iops(tmp_path / "large", 40_000)
    assert large <= small + 3


def _marker(doc, *, terminal: bool, doc_type="file"):
    from nextcloud_mcp_server.vector.dead_letter import (  # noqa: PLC0415
        _generate_dead_letter_id,
    )

    return ChunkRecord(
        id=_generate_dead_letter_id(doc_type, doc),
        payload={
            "doc_id": doc,
            "doc_type": doc_type,
            "is_placeholder": True,
            "dead_letter": terminal,
            "attempts": 3 if terminal else 1,
            "etag": "old",
        },
        dense=(0.0, 0.0, 0.0, 0.0),
    )


async def _index_with_marker(store, doc) -> None:
    await processor.write_document_points(
        store,
        _task(doc, "file"),
        _doc_chunks(doc, 2, doc_type="file", etag="new"),
        kept_chunks=2,
        content_type="text/markdown",
        image_written=False,
        clear_marker=True,
    )


@pytest.mark.parametrize("terminal", [True, False])
async def test_document_write_clears_its_marker_in_two_commits(store, terminal):
    """The marker goes in the cleanup delete: no third commit, and only
    this document's marker (of either kind) is removed."""
    mine = _marker("g7", terminal=terminal)
    others = [
        _marker("other", terminal=terminal),
        _placeholder("g7", doc_type="file", user="bob", point_id=_uid("bob-ph")),
        *_doc_chunks("other", 2, doc_type="file"),
    ]
    await store.upsert_chunks([mine, _placeholder("g7", doc_type="file"), *others])
    before = _versions(store)
    await _index_with_marker(store, "g7")
    assert _versions(store) == before + 2
    ids = {r["id"] for r in _rows(store)}
    assert encode_id(mine.id) not in ids
    assert {encode_id(c.id) for c in others} <= ids


@pytest.mark.parametrize("terminal", [True, False])
async def test_a_failed_upsert_keeps_the_marker(store, terminal):
    mine = _marker("g8", terminal=terminal)
    await store.upsert_chunks([mine, _placeholder("g8", doc_type="file")])

    def down(_chunks):
        raise OSError("object store unavailable")

    store._upsert = down
    with pytest.raises(OSError):
        await _index_with_marker(store, "g8")
    assert encode_id(mine.id) in {r["id"] for r in _rows(store)}


def test_cleanup_selection_without_marker_is_unchanged():
    task = _task("g9", "file")
    plain = processor.cleanup_selection(task, kept_chunks=2, drop_image=False)
    marked = processor.cleanup_selection(
        task, kept_chunks=2, drop_image=False, clear_marker=True
    )
    assert marked.children[: len(plain.children)] == plain.children
    assert len(marked.children) == len(plain.children) + 1
    assert doc_scope(marked) == frozenset({"g9"})
