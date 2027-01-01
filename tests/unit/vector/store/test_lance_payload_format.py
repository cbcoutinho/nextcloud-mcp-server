"""The Lance ``payload`` layout (ADR-047 §8 "Payload format", "Hits by row
id"): the whole payload as JSON except ``excerpt``, hits fetched by row id
in rank order, typed-key updates kept in step with ``payload``.

Every table lives in a pytest ``tmp_path``; all data is invented.
"""

import json

import lance
import pytest
from lance.dataset import MergeInsertBuilder

from nextcloud_mcp_server.vector.store import (
    ChunkRecord,
    Eq,
    PayloadUpdate,
    SearchRequest,
    SparseVector,
)
from nextcloud_mcp_server.vector.store.lance import (
    PAYLOAD_FORMAT,
    PAYLOAD_FORMAT_KEY,
    Bm25Params,
    LanceVectorStore,
    PayloadFormatMismatch,
)
from nextcloud_mcp_server.vector.store.lance.store import (
    LIST_FIELDS,
    TYPED_FIELDS,
    encode_id,
)

pytestmark = pytest.mark.unit

DIM = 4
PARAMS = Bm25Params(k=1.2, b=0.75, avg_len=256.0)
QUERY = (0.0, 1.0, 0.0, 0.0)
SPARSE = SparseVector((0,), (1.0,))

# A warm hybrid search of 20 rows on this local table measured 17 reads
# (row counts, both rankings and the one row-id fetch of 3 columns). The
# bound leaves room for Lance's own variation while catching a return to a
# fetch of every typed column, which reads each column on its own.
MAX_HYBRID_READ_IOPS = 40


def _store(path) -> LanceVectorStore:
    return LanceVectorStore(
        str(path),
        "chunks",
        dense_dimension=DIM,
        image_dimension=DIM,
        bm25_params=PARAMS,
    )


def _payload(i: int, *, excerpt: bool = True) -> dict:
    payload = {
        "doc_id": f"doc-{i % 5}",
        "user_id": "alice",
        "chunk_index": i,  # typed int
        "is_placeholder": i % 2 == 0,  # typed bool
        "acl_principals": ["user:alice", f"group:g{i % 3}"],  # typed list
        "modified_at": f"2026-01-{i % 28 + 1:02d}T10:00:00+00:00",  # datetime text
        "file_path": f"/Notes/n{i}.md",
        "colour": f"c{i}",  # untyped string
        "size": i * 10,  # untyped int
        "flag": i % 3 == 0,  # untyped bool
        "tags": ["a", str(i)],  # untyped list
        "seen_at": "2026-02-03T04:05:06+00:00",  # untyped datetime text
    }
    if excerpt:
        payload["excerpt"] = f"text number {i}"
    return payload


def _chunk(i: int, **kwargs) -> ChunkRecord:
    # dense ranks a larger i higher: rank order is the reverse of storage.
    return ChunkRecord(
        id=i,
        payload=_payload(i, **kwargs),
        dense=(1.0, float(i), 0.0, 0.0),
        sparse=SPARSE,
    )


@pytest.fixture
async def store(tmp_path):
    s = _store(tmp_path)
    await s.ensure_ready()
    await s.upsert_chunks(
        [_chunk(i) for i in range(1, 20)] + [_chunk(20, excerpt=False)]
    )
    return s


def _stored(store) -> dict[str, dict]:
    rows = lance.dataset(store.uri).to_table(columns=["id", "payload", *TYPED_FIELDS])
    return {r["id"]: r for r in rows.to_pylist()}


def _check_columns_agree(store) -> None:
    """Every typed column but ``excerpt`` equals the ``payload`` JSON."""
    for row in _stored(store).values():
        payload = json.loads(row["payload"])
        assert "excerpt" not in payload
        for field in TYPED_FIELDS:
            if field == "excerpt":
                continue
            column = row[field]
            if field in LIST_FIELDS and column is not None:
                column = [json.loads(v) for v in column]
            elif field != "file_path" and column is not None:
                column = json.loads(column)
            assert column == payload.get(field), (row["id"], field)


# --- AC-6: payload-format marker -------------------------------------------


async def test_a_new_table_records_the_payload_format(store):
    meta = lance.dataset(store.uri, version=1).schema.metadata
    assert meta[PAYLOAD_FORMAT_KEY.encode()] == PAYLOAD_FORMAT.encode()
    await store.set_collection_metadata({"embedding_identity": "m"})
    meta = lance.dataset(store.uri).schema.metadata
    assert meta[PAYLOAD_FORMAT_KEY.encode()] == PAYLOAD_FORMAT.encode()
    assert await store.get_collection_metadata() == {
        "embedding_identity": "m",
        "chunking_config": None,
    }


@pytest.mark.parametrize("value", [None, "json-v0"], ids=["missing", "other"])
async def test_a_table_without_the_payload_format_is_refused(tmp_path, value):
    await _store(tmp_path).ensure_ready()
    ds = lance.dataset(_store(tmp_path).uri)
    meta = {k.decode(): v.decode() for k, v in (ds.schema.metadata or {}).items()}
    meta.pop(PAYLOAD_FORMAT_KEY)
    if value is not None:
        meta[PAYLOAD_FORMAT_KEY] = value
    ds.update_schema_metadata(meta, replace=True)
    with pytest.raises(PayloadFormatMismatch, match=PAYLOAD_FORMAT_KEY):
        await _store(tmp_path).ensure_ready()


# --- AC-2: round trip -------------------------------------------------------


async def test_payloads_round_trip_through_every_read(store):
    written = {i: _payload(i, excerpt=i != 20) for i in range(1, 21)}
    stored = _stored(store)
    for i, payload in written.items():
        expected = {k: v for k, v in payload.items() if k != "excerpt"}
        assert json.loads(stored[encode_id(i)]["payload"]) == expected

    got = await store.get_chunks(list(range(20, 0, -1)))
    assert [c.id for c in got] == list(range(20, 0, -1))
    assert all(c.payload == written[c.id] for c in got)
    assert "excerpt" not in got[0].payload

    page = await store.list_chunks(limit=100)
    assert {c.id: c.payload for c in page.chunks} == written
    for fields in (["excerpt", "chunk_index", "colour"], ["chunk_index", "colour"]):
        page = await store.list_chunks(limit=100, fields=fields)
        assert {c.id: c.payload for c in page.chunks} == {
            i: {k: p[k] for k in fields if k in p} for i, p in written.items()
        }

    for group in (False, True):
        request = SearchRequest(limit=20, group_by_document=group, group_size=4)
        for result in (
            await store.search_dense(QUERY, request),
            await store.search_keyword(SPARSE, request),
            await store.search_hybrid(request, dense=QUERY, sparse=SPARSE),
        ):
            assert result.hits
            assert all(h.payload == written[h.id] for h in result.hits)


async def test_fields_without_excerpt_do_not_read_it(store, monkeypatch):
    columns: list = []
    original = lance.LanceDataset.to_table

    def spy(self, *args, **kwargs):
        columns.append(kwargs.get("columns"))
        return original(self, *args, **kwargs)

    monkeypatch.setattr(lance.LanceDataset, "to_table", spy)
    await store.get_chunks([1, 2], fields=["chunk_index"])
    assert columns == [["id", "payload"]]


# --- AC-1: hits by row id, rank order, read bound --------------------------


async def test_hybrid_hits_are_fetched_by_row_id_in_rank_order(store, monkeypatch):
    request = SearchRequest(limit=20)
    await store.search_hybrid(request, dense=QUERY, sparse=SPARSE)  # warm
    calls: list[dict] = []
    opened: list[lance.LanceDataset] = []
    original_to_table = lance.LanceDataset.to_table
    original_ds = store._ds

    def to_table(self, *args, **kwargs):
        calls.append(kwargs)
        return original_to_table(self, *args, **kwargs)

    def take_rows(self, *args, **kwargs):
        raise AssertionError("_take_rows is private API")

    def ds():
        handle = original_ds()
        handle.io_stats_snapshot()  # start the counters at this search
        opened.append(handle)
        return handle

    monkeypatch.setattr(lance.LanceDataset, "to_table", to_table)
    monkeypatch.setattr(lance.LanceDataset, "_take_rows", take_rows, raising=False)
    monkeypatch.setattr(store, "_ds", ds)
    result = await store.search_hybrid(request, dense=QUERY, sparse=SPARSE)
    reads = opened[0].io_stats_snapshot().read_iops
    monkeypatch.undo()

    # Hits come in rank order (scores never rise), which is not the storage
    # order 1..20: the fetch put the rows back in rank order.
    ids = [h.id for h in result.hits]
    assert sorted(ids) == list(range(1, 21))
    assert ids != sorted(ids)
    scores = [h.score for h in result.hits]
    assert scores == sorted(scores, reverse=True)
    fetches = [c for c in calls if "_rowid IN" in str(c.get("filter"))]
    assert len(fetches) == 1
    assert fetches[0]["columns"] == ["id", "payload", "excerpt"]
    assert not any(str(c.get("filter", "")).startswith("id IN") for c in calls)
    assert len(opened) == 1  # ranked and fetched on one dataset version
    print(f"warm hybrid search read_iops: {reads}")
    assert reads <= MAX_HYBRID_READ_IOPS, reads


# --- AC-8: a commit between ranking and fetch ------------------------------


async def test_a_commit_between_ranking_and_fetch_keeps_the_ranked_rows(
    store, tmp_path
):
    other = _store(tmp_path)
    await other.ensure_ready()
    original = store._dense_ranking

    def ranking(*args, **kwargs):
        ranked = original(*args, **kwargs)
        # Rewrites ranked rows (new row ids at a newer version) and adds one.
        changed = [_chunk(i) for i in (20, 19, 18)]
        for c in changed:
            c.payload["colour"] = "changed"
        other._upsert([*changed, _chunk(21)])
        return ranked

    store._dense_ranking = ranking  # type: ignore[method-assign]
    result = await store.search_dense(QUERY, SearchRequest(limit=5))
    assert [h.id for h in result.hits] == [20, 19, 18, 17, 16]
    for hit in result.hits:
        assert hit.payload == _payload(hit.id, excerpt=hit.id != 20)


# --- AC-3, AC-7: typed-key updates ------------------------------------------


async def test_updates_keep_typed_columns_and_payload_in_step(store):
    await store.update_payloads(
        [
            PayloadUpdate(changes={"user_id": "bob"}, ids=(1, 2)),
            PayloadUpdate(changes={"colour": "red", "chunk_index": 99}, ids=(3,)),
            PayloadUpdate(changes={"etag": "e-new"}, filter=Eq("doc_id", "doc-1")),
            PayloadUpdate(
                changes={"index_mode": "fast", "size": 0},
                filter=Eq("doc_id", "doc-2"),
            ),
            PayloadUpdate(changes={"modified_at": None}, ids=(4,)),
            PayloadUpdate(changes={"owner_id": None}, filter=Eq("doc_id", "doc-3")),
        ]
    )
    _check_columns_agree(store)
    assert {c.id for c in (await store.list_chunks(Eq("user_id", "bob"))).chunks} == {
        1,
        2,
    }
    assert {c.id for c in (await store.list_chunks(Eq("etag", "e-new"))).chunks} == {
        1,
        6,
        11,
        16,
    }
    assert {
        c.id for c in (await store.list_chunks(Eq("index_mode", "fast"))).chunks
    } == {2, 7, 12, 17}
    [three, four] = await store.get_chunks([3, 4])
    assert three.payload["chunk_index"] == 99
    assert three.payload["colour"] == "red"
    assert "modified_at" not in four.payload


@pytest.mark.parametrize(
    "update",
    [
        PayloadUpdate(changes={"acl_principals": ["user:bob"]}, ids=(1, 6)),
        PayloadUpdate(
            changes={"acl_principals": ["user:bob"]}, filter=Eq("doc_id", "doc-1")
        ),
    ],
    ids=["id-selected", "filter-selected"],
)
async def test_an_acl_update_leaves_the_excerpt_files_alone(store, update, monkeypatch):
    def excerpt_files() -> set[str]:
        ds = lance.dataset(store.uri)
        excerpt = ds.schema.get_field_index("excerpt")
        field_id = ds.lance_schema.field("excerpt").id() if excerpt >= 0 else None
        return {
            f.path
            for fragment in ds.get_fragments()
            for f in fragment.metadata.data_files()
            if field_id in f.field_ids()
        }

    # Lance patches the given columns in place for rows its ``id`` index
    # covers; rows appended since the last index update are rewritten whole.
    # The in-place path (above LANCE_PAYLOAD_REWRITE_MAX_ROWS); the row
    # rewrite is covered in test_lance_payload_rewrite.py.
    store.payload_rewrite_max_rows = 0
    lance.dataset(store.uri).optimize.optimize_indices()
    before = excerpt_files()
    assert before
    columns: list = []
    sources: list = []
    original_to_table = lance.LanceDataset.to_table
    original_execute = MergeInsertBuilder.execute

    def to_table(self, *args, **kwargs):
        columns.append(kwargs.get("columns"))
        return original_to_table(self, *args, **kwargs)

    def execute(self, data, *args, **kwargs):
        sources.append(data.column_names)
        return original_execute(self, data, *args, **kwargs)

    monkeypatch.setattr(lance.LanceDataset, "to_table", to_table)
    monkeypatch.setattr(MergeInsertBuilder, "execute", execute)
    await store.update_payloads([update])
    monkeypatch.undo()

    assert columns and not any("excerpt" in (c or []) for c in columns)
    assert sources and all(
        sorted(s) == ["acl_principals", "id", "payload"] for s in sources
    )
    assert excerpt_files() == before
    for i in (1, 6):
        row = _stored(store)[encode_id(i)]
        assert row["acl_principals"] == [json.dumps("user:bob")]
        assert json.loads(row["payload"])["acl_principals"] == ["user:bob"]
    _check_columns_agree(store)
