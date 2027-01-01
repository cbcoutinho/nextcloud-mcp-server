"""The two SQL forms of a ``Not`` on Lance (ADR-047 §2).

A ``Not`` over one ``Eq``/``AnyOf`` on a non-list column renders as
``(col IS NULL OR col NOT IN (...))``, which a BTREE answers whole; every
other ``Not`` keeps ``(NOT COALESCE(<inner>, FALSE))``. Both forms keep rows
that lack the field and drop rows holding a listed value.

Every table lives in a pytest ``tmp_path``; all data is invented.
"""

import re

import pytest

from nextcloud_mcp_server.search.access_filter import build_base_filter_conditions
from nextcloud_mcp_server.vector import payload_keys
from nextcloud_mcp_server.vector.store import (
    And,
    AnyOf,
    ChunkRecord,
    Eq,
    Not,
    all_of,
)
from nextcloud_mcp_server.vector.store.lance import Bm25Params, LanceVectorStore

pytestmark = pytest.mark.unit

DIM = 4
FRAGMENTS = 3
ROWS_PER_FRAGMENT = 60
KINDS = (None, "image", "text", "audio")


def _store(path) -> LanceVectorStore:
    return LanceVectorStore(
        str(path),
        "chunks",
        dense_dimension=DIM,
        image_dimension=DIM,
        bm25_params=Bm25Params(k=1.2, b=0.75, avg_len=256.0),
    )


def _sql(node) -> str:
    # None of these nodes needs the dataset (no full-text leaf).
    return LanceVectorStore.__new__(LanceVectorStore)._sql(node, None)  # type: ignore[arg-type]


# --- AC-1: the SQL of each Not shape -----------------------------------------


def test_not_eq_on_scalar_field_uses_the_null_guard():
    assert _sql(Not(Eq("vector_kind", "image"))) == (
        "(`vector_kind` IS NULL OR `vector_kind` NOT IN ('\"image\"'))"
    )


def test_not_any_of_two_values_on_scalar_field():
    assert _sql(Not(AnyOf("doc_type", ("note", "file")))) == (
        "(`doc_type` IS NULL OR `doc_type` NOT IN ('\"note\"', '\"file\"'))"
    )


def test_not_any_of_no_values_is_true():
    assert _sql(Not(AnyOf("doc_type", ()))) == "TRUE"


def test_not_eq_on_list_field_keeps_coalesce():
    assert _sql(Not(Eq("acl_principals", "user:alice"))) == (
        "(NOT COALESCE((array_has(`acl_principals`, '\"user:alice\"')), FALSE))"
    )


def test_not_and_keeps_coalesce():
    node = Not(And((Eq("user_id", "alice"), Eq("doc_type", "note"))))
    assert _sql(node) == (
        "(NOT COALESCE((`user_id` IN ('\"alice\"') AND "
        "`doc_type` IN ('\"note\"')), FALSE))"
    )


def test_not_not_eq_rewrites_only_the_inner_not():
    assert _sql(Not(Not(Eq("vector_kind", "image")))) == (
        "(NOT COALESCE((`vector_kind` IS NULL OR "
        "`vector_kind` NOT IN ('\"image\"')), FALSE))"
    )


def test_not_eq_on_text_field_uses_plain_text_literals():
    # Q-1 A: text fields take the same form, with plain-text literals.
    assert _sql(Not(Eq("file_path", "/Notes/a'b.md"))) == (
        "(`file_path` IS NULL OR `file_path` NOT IN ('/Notes/a''b.md'))"
    )


# --- AC-2: same rows and counts as the old form ------------------------------


def _row(i: int) -> ChunkRecord:
    payload = {
        "doc_id": f"d{i}",
        "doc_type": "file",
        "is_placeholder": False,
        "user_id": "alice" if i % 3 else "bob",
        "acl_principals": ["user:alice"] if i % 3 else ["user:bob"],
    }
    kind = KINDS[i % len(KINDS)]
    if kind is not None:
        payload["vector_kind"] = kind
    return ChunkRecord(id=i, payload=payload, dense=(1.0, float(i), 0.0, 0.0))


async def _table(path, *, late: bool) -> LanceVectorStore:
    """Several indexed fragments; with ``late``, one more after indexing."""
    store = _store(path)
    await store.ensure_ready()
    for f in range(FRAGMENTS):
        first = f * ROWS_PER_FRAGMENT
        await store.upsert_chunks(
            [_row(i) for i in range(first, first + ROWS_PER_FRAGMENT)]
        )
    store._ds().optimize.optimize_indices()
    if late:
        first = FRAGMENTS * ROWS_PER_FRAGMENT
        await store.upsert_chunks([_row(i) for i in range(first, first + 30)])
        assert len(store._ds().get_fragments()) > FRAGMENTS
    return store


def _old_sql(values: tuple[str, ...]) -> str:
    inner = LanceVectorStore.__new__(LanceVectorStore)._eq("vector_kind", values)
    return f"(NOT COALESCE({inner}, FALSE))"


@pytest.mark.parametrize("values", [("image",), ("image", "audio")])
async def test_new_form_returns_the_rows_of_the_old_form(tmp_path, values):
    store = await _table(tmp_path, late=True)
    ds = store._ds()
    new = _sql(Not(AnyOf("vector_kind", values)))
    old = _old_sql(values)
    assert "COALESCE" not in new

    def ids(where: str) -> list[str]:
        return sorted(
            ds.to_table(columns=["id"], filter=where).column("id").to_pylist()
        )

    assert ids(new) == ids(old)
    assert ds.count_rows(new) == ds.count_rows(old)
    kept = {
        i
        for i in range(FRAGMENTS * ROWS_PER_FRAGMENT + 30)
        if KINDS[i % len(KINDS)] not in values
    }
    assert ds.count_rows(new) == len(kept)


async def test_image_exclusion_keeps_rows_without_vector_kind(tmp_path):
    store = await _table(tmp_path, late=True)
    page = await store.list_chunks(payload_keys.exclude_image_points(), limit=10_000)
    assert page.next_cursor is None
    got = {c.id for c in page.chunks}
    total = FRAGMENTS * ROWS_PER_FRAGMENT + 30
    assert got == {i for i in range(total) if KINDS[i % len(KINDS)] != "image"}
    # Rows inside and outside the indexes lack the field and stay in.
    assert 0 in got and FRAGMENTS * ROWS_PER_FRAGMENT in got


# --- AC-3: a BTREE answers the image exclusion of the access filter ----------


async def test_access_filter_plan_answers_vector_kind_from_its_index(tmp_path):
    store = await _table(tmp_path, late=False)
    ds = store._ds()
    node = all_of(
        *build_base_filter_conditions(user_id="alice", accessible_owners=["bob"])
    )
    where = store._sql(node, ds)
    # Plan text as pylance 15.0.0 prints it (the version pinned in uv.lock).
    plan = ds.scanner(columns=["id"], filter=where).explain_plan(verbose=True)
    index_query = re.search(r"ScalarIndexQuery: query=(.*)", plan)
    assert index_query and "vector_kind_idx" in index_query.group(1)
    refine = re.findall(r"refine_filter=([^\n]*)", plan)
    assert refine, plan
    assert not any("vector_kind" in r for r in refine), plan
