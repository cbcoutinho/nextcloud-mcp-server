"""Several doc_types on Qdrant (ADR-047 §14): one ungrouped query, one grouped
query per type (``query_points_groups`` groups on one payload field)."""

from unittest.mock import patch

import pytest
from qdrant_client import AsyncQdrantClient

from nextcloud_mcp_server.search.access_filter import build_base_filter_conditions
from nextcloud_mcp_server.vector.store import (
    AnyOf,
    ChunkRecord,
    Eq,
    SearchRequest,
    SparseVector,
    all_of,
)
from nextcloud_mcp_server.vector.store.qdrant import QdrantVectorStore

pytestmark = [
    pytest.mark.unit,
    pytest.mark.filterwarnings("ignore:Payload indexes have no effect:UserWarning"),
]


def _row(i: int, doc_type: str, doc_id: str) -> ChunkRecord:
    return ChunkRecord(
        id=i,
        payload={"doc_id": doc_id, "doc_type": doc_type, "user_id": "dana"},
        dense=(1.0, 0.1 * i, 0.0, 0.0),
        sparse=SparseVector((1,), (1.0,)),
    )


@pytest.fixture
async def store():
    client = AsyncQdrantClient(location=":memory:")
    s = QdrantVectorStore(client, "types", dense_dimension=4)
    await s.ensure_ready()
    await s.upsert_chunks(
        [_row(1, "note", "42"), _row(2, "file", "42"), _row(3, "deck_card", "7")]
    )
    try:
        yield s
    finally:
        await client.close()


def _filter():
    return all_of(Eq("user_id", "dana"), AnyOf("doc_type", ("note", "file")))


async def test_grouped_request_runs_one_grouped_query_per_type(store):
    calls = []
    real = store.client.query_points_groups

    async def spy(**kwargs):
        calls.append(kwargs["query_filter"])
        return await real(**kwargs)

    request = SearchRequest(filter=_filter(), limit=10, group_by_document=True)
    with patch.object(store.client, "query_points_groups", side_effect=spy):
        result = await store.search_dense((1.0, 0.0, 0.0, 0.0), request)

    assert len(calls) == 2
    assert result.groups is not None
    assert set(result.groups) == {("note", "42"), ("file", "42")}
    # Merged by score, best first.
    scores = [hits[0].score for hits in result.groups.values()]
    assert scores == sorted(scores, reverse=True)


async def test_ungrouped_request_is_one_query(store):
    calls = []
    real = store.client.query_points

    async def spy(**kwargs):
        calls.append(kwargs)
        return await real(**kwargs)

    request = SearchRequest(filter=_filter(), limit=10)
    with patch.object(store.client, "query_points", side_effect=spy):
        result = await store.search_dense((1.0, 0.0, 0.0, 0.0), request)

    assert len(calls) == 1
    assert {h.payload["doc_type"] for h in result.hits} == {"note", "file"}


def test_filter_builder_uses_anyof_for_several_types_and_eq_for_one():
    several = build_base_filter_conditions("dana", doc_types=["note", "", "file"])
    assert AnyOf("doc_type", ("note", "file")) in several
    one = build_base_filter_conditions("dana", doc_types=["note"])
    assert Eq("doc_type", "note") in one
    single = build_base_filter_conditions("dana", doc_type="file")
    assert Eq("doc_type", "file") in single
