"""The primary-key metadata on the Lance table's ``id`` (ADR-047 §8).

Every table lives in a pytest ``tmp_path``; all data is invented.
"""

from types import SimpleNamespace

import lance
import pyarrow as pa
import pytest

from nextcloud_mcp_server.vector.store import ChunkRecord, PayloadUpdate, SparseVector
from nextcloud_mcp_server.vector.store.lance import (
    PRIMARY_KEY_METADATA,
    Bm25Params,
    LanceVectorStore,
    PrimaryKeyMissing,
)
from nextcloud_mcp_server.vector.store.lance.store import _schema

pytestmark = pytest.mark.unit

DIM = 4
PARAMS = Bm25Params(k=1.2, b=0.75, avg_len=256.0)


def _store(path) -> LanceVectorStore:
    return LanceVectorStore(
        str(path), "chunks", bm25_params=PARAMS, dense_dimension=DIM
    )


def _chunk(i: int) -> ChunkRecord:
    return ChunkRecord(
        id=i,
        payload={"doc_id": f"d{i}", "user_id": "alice", "excerpt": f"note {i}"},
        dense=(1.0, float(i), 0.0, 0.0),
        sparse=SparseVector((i,), (1.0,)),
    )


def _without_primary_key(schema: pa.Schema) -> pa.Schema:
    i = schema.get_field_index("id")
    return schema.set(i, schema.field("id").remove_metadata())


def _ids(uri: str) -> list[str]:
    return sorted(lance.dataset(uri).to_table(columns=["id"])["id"].to_pylist())


def _upsert_from_two_stale_handles(store: LanceVectorStore, chunks) -> None:
    """Two writers that both read the same version, then insert the same ids
    one after the other: the second commits on top of the first."""
    first, second = lance.dataset(store.uri), lance.dataset(store.uri)
    assert first.version == second.version
    for handle in (first, second):
        store._writable = lambda h=handle: h  # type: ignore[method-assign]
        store._upsert(chunks)


async def test_created_table_marks_id_as_primary_key(tmp_path):
    store = _store(tmp_path)
    await store.ensure_ready()
    field = lance.dataset(store.uri).schema.field("id")
    assert field.metadata[PRIMARY_KEY_METADATA.encode()] == b"true"


async def test_ensure_ready_refuses_a_table_without_the_primary_key(tmp_path):
    store = _store(tmp_path)
    schema = _without_primary_key(_schema(DIM, None))
    lance.write_dataset(schema.empty_table(), store.uri, schema=schema)

    with pytest.raises(PrimaryKeyMissing) as exc:
        await _store(tmp_path).ensure_ready()
    assert PRIMARY_KEY_METADATA in str(exc.value)
    assert "'chunks'" in str(exc.value)


async def test_same_new_ids_from_two_stale_handles_are_stored_once(tmp_path):
    store = _store(tmp_path)
    await store.ensure_ready()
    chunks = [_chunk(i) for i in range(1, 6)]

    _upsert_from_two_stale_handles(store, chunks)

    assert _ids(store.uri) == [f"i:{i:020d}" for i in range(1, 6)]


async def test_without_the_primary_key_the_same_new_ids_are_doubled(tmp_path):
    # Why the metadata is needed: the same steps on a table without it store
    # every id twice, and Lance reports no error.
    store = _store(tmp_path)
    schema = _without_primary_key(_schema(DIM, None))
    lance.write_dataset(schema.empty_table(), store.uri, schema=schema)
    chunks = [_chunk(i) for i in range(1, 6)]

    _upsert_from_two_stale_handles(store, chunks)

    assert _ids(store.uri) == sorted(2 * [f"i:{i:020d}" for i in range(1, 6)])


def test_lance_store_reports_its_upsert_batch_rows(tmp_path):
    store = LanceVectorStore(
        str(tmp_path),
        "chunks",
        bm25_params=PARAMS,
        dense_dimension=DIM,
        write_batch_max_rows=1000,
    )
    assert store.capabilities.upsert_batch_rows == 1000


async def test_grouped_placeholders_insert_new_and_replace_existing(
    tmp_path, monkeypatch
):
    from nextcloud_mcp_server.vector import placeholder  # noqa: PLC0415
    from nextcloud_mcp_server.vector.store import factory  # noqa: PLC0415

    store = _store(tmp_path)
    await store.ensure_ready()
    monkeypatch.setattr(factory, "_override", store)
    monkeypatch.setattr(
        placeholder, "get_provider", lambda: SimpleNamespace(get_dimension=lambda: DIM)
    )

    def group(doc_ids, modified_at):
        return [
            placeholder.Placeholder(
                doc_id=d, doc_type="note", user_id="alice", modified_at=modified_at
            )
            for d in doc_ids
        ]

    await placeholder.write_placeholder_points(group(["n1", "n2", "n3"], 1))
    first = _version(store)
    await placeholder.write_placeholder_points(group(["n2", "n3", "n4", "n5"], 2))

    assert _version(store) == first + 1  # one commit for the whole group
    ids = [placeholder._generate_placeholder_id("note", f"n{i}") for i in range(1, 6)]
    got = {c.payload["doc_id"]: c.payload for c in await store.get_chunks(ids)}
    assert sorted(got) == ["n1", "n2", "n3", "n4", "n5"]
    assert {d: p["modified_at"] for d, p in got.items()} == {
        "n1": 1,
        "n2": 2,
        "n3": 2,
        "n4": 2,
        "n5": 2,
    }
    assert await store.count() == 5


async def test_matched_only_payload_merge_inserts_no_unknown_id(tmp_path):
    store = _store(tmp_path)
    await store.ensure_ready()
    await store.upsert_chunks([_chunk(1), _chunk(2)])

    # A JSON key outside the typed columns: the read-modify-write merge.
    await store.update_payloads([PayloadUpdate({"invented_key": "v"}, ids=(1, 2, 99))])

    assert await store.count() == 2
    got = {c.id: c.payload for c in await store.get_chunks([1, 2, 99])}
    assert sorted(got) == [1, 2]
    assert all(p["invented_key"] == "v" for p in got.values())


def _version(store: LanceVectorStore) -> int:
    return lance.dataset(store.uri).version
