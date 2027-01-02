"""ADR-047 Part 1d: counts, billing, provisioning and backfill on the store.

The billing meter (``record_storage_stock``) must give the same events after
the move onto the store as before it, on Qdrant and on Lance; the gauges keep
their ``exact`` choices; ``ensure_ready`` repairs missing payload indexes; and
the legacy ``doc_id`` backfill makes one batched write per scroll page.
"""

import json
import os
import subprocess
import sys
from datetime import date, datetime, timezone
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from qdrant_client import AsyncQdrantClient, models
from qdrant_client.http.exceptions import UnexpectedResponse

from nextcloud_mcp_server.vector import metrics_publisher as mp
from nextcloud_mcp_server.vector import payload_keys
from nextcloud_mcp_server.vector.dead_letter import DEAD_LETTER_KEY
from nextcloud_mcp_server.vector.store import ChunkRecord, SparseVector
from nextcloud_mcp_server.vector.store.factory import set_vector_store_override
from nextcloud_mcp_server.vector.store.qdrant import QdrantVectorStore
from nextcloud_mcp_server.vector.store.qdrant import client as qclient
from nextcloud_mcp_server.vector.store.types import ChunkPage, Eq, StoreStats
from tests.unit.vector._iter_chunks import iter_chunks_over

pytestmark = [
    pytest.mark.unit,
    pytest.mark.filterwarnings("ignore:Payload indexes have no effect:UserWarning"),
]

DIM = 2
READING_DATE = date(2026, 3, 14)
# The ids the code before Part 1d produced for READING_DATE:
# uuid5(NAMESPACE_DNS, "chunks_stored:<mode>:2026-03-14").
EXPECTED_EVENTS = [
    (
        "chunks_stored",
        3,
        "hybrid",
        datetime(2026, 3, 14, tzinfo=timezone.utc),
        "18bf57ca-a0bf-5f7e-b734-7031422eb352",
    ),
    (
        "chunks_stored",
        2,
        "keyword",
        datetime(2026, 3, 14, tzinfo=timezone.utc),
        "021ff3c3-9982-5971-85f5-3a3764cef3cd",
    ),
]


def _row(point_id: int, *, dense=True, image=False, **payload) -> ChunkRecord:
    return ChunkRecord(
        id=point_id,
        dense=(1.0, 0.0) if dense else None,
        sparse=SparseVector((1,), (1.0,)),
        image=(0.0, 1.0) if image else None,
        payload={"doc_type": "file", "is_placeholder": False, **payload},
    )


HYBRID = {payload_keys.INDEX_MODE: payload_keys.INDEX_MODE_HYBRID}
KEYWORD = {payload_keys.INDEX_MODE: payload_keys.INDEX_MODE_KEYWORD}

CONTENT = [
    # Three hybrid chunks over two documents.
    _row(1, doc_id="1", chunk_index=0, **HYBRID),
    _row(2, doc_id="1", chunk_index=1, **HYBRID),
    _row(3, doc_id="2", chunk_index=0, **HYBRID),
    # Two keyword-only chunks.
    _row(4, dense=False, doc_id="3", chunk_index=0, **KEYWORD),
    _row(5, dense=False, doc_id="3", chunk_index=1, **KEYWORD),
    # A placeholder.
    _row(6, doc_id="4", is_placeholder=True),
    # An image point of document 1.
    _row(
        7,
        dense=False,
        image=True,
        doc_id="1",
        **HYBRID,
        **{payload_keys.VECTOR_KIND: payload_keys.VECTOR_KIND_IMAGE},
    ),
    # A dead-letter marker.
    _row(8, doc_id="5", is_placeholder=True, **{DEAD_LETTER_KEY: True}),
]


class _UsageStore:
    def __init__(self) -> None:
        self.events: list = []
        # The real settings always carry ``vector_backend``; a test that reads
        # from Lance sets ``settings.vector_backend = "lance"``.
        self.settings = SimpleNamespace(
            usage_metering_enabled=True, vector_backend="qdrant"
        )

    async def record_usage_events(self, events, *, enabled: bool) -> None:
        assert enabled is True
        self.events.extend(events)


@pytest.fixture
def usage(monkeypatch) -> _UsageStore:
    recorder = _UsageStore()
    monkeypatch.setattr(mp.UsageEventStore, "shared", AsyncMock(return_value=recorder))
    monkeypatch.setattr(mp, "get_settings", lambda: recorder.settings)
    return recorder


@pytest.fixture
def override():
    yield set_vector_store_override
    set_vector_store_override(None)


def _as_tuples(events) -> list:
    return [
        (e.metric, e.value, e.metadata["index_mode"], e.occurred_at, e.event_id)
        for e in events
    ]


async def _fill(store) -> None:
    await store.ensure_ready()
    await store.upsert_chunks(CONTENT)
    await store.set_collection_metadata(
        {"embedding_identity": "model-x", "dimension": DIM}
    )


# --- billing: the same events before and after, on both stores -------------


async def test_storage_stock_events_on_qdrant(usage, override) -> None:
    client = AsyncQdrantClient(location=":memory:")
    try:
        store = QdrantVectorStore(client, "c", dense_dimension=DIM, image_dimension=DIM)
        await _fill(store)
        # The doc_id backfill sentinel, as get_qdrant_client writes it.
        await client.upsert(
            "c",
            points=[
                models.PointStruct(
                    id=qclient.DOC_ID_BACKFILL_SENTINEL_ID,
                    vector={"dense": [1e-9, 0.0]},
                    payload={"doc_id_backfill_complete": True},
                )
            ],
        )
        override(store)
        await mp.record_storage_stock(on_date=READING_DATE)
    finally:
        await client.close()
    assert _as_tuples(usage.events) == EXPECTED_EVENTS
    assert {e.metadata["vector_backend"] for e in usage.events} == {"qdrant"}


async def test_storage_stock_events_on_lance(usage, override, tmp_path) -> None:
    from nextcloud_mcp_server.vector.store.lance import (  # noqa: PLC0415
        Bm25Params,
        LanceVectorStore,
    )

    store = LanceVectorStore(
        str(tmp_path),
        "c",
        bm25_params=Bm25Params(k=1.2, b=0.75, avg_len=256.0),
        dense_dimension=DIM,
        image_dimension=DIM,
    )
    await _fill(store)
    usage.settings.vector_backend = "lance"
    override(store)
    await mp.record_storage_stock(on_date=READING_DATE)
    assert _as_tuples(usage.events) == EXPECTED_EVENTS
    assert {e.metadata["vector_backend"] for e in usage.events} == {"lance"}


# --- billing rules with a fake store ----------------------------------------


class _CountingStore:
    """Answers ``count`` by filter: the hybrid filter names INDEX_MODE."""

    def __init__(self, *, total: int, hybrid: int, error: Exception | None = None):
        self.total, self.hybrid, self.error = total, hybrid, error
        self.calls: list = []

    async def count(self, filter=None, *, exact=True):
        self.calls.append((filter, exact))
        if self.error is not None:
            raise self.error
        return self.hybrid if payload_keys.INDEX_MODE in repr(filter) else self.total


async def test_storage_stock_counts_only_exactly(usage, override) -> None:
    store = _CountingStore(total=10, hybrid=4)
    override(store)
    await mp.record_storage_stock(on_date=READING_DATE)
    assert store.calls
    assert all(exact is True for _, exact in store.calls)


async def test_storage_stock_empty_index_writes_nothing(usage, override) -> None:
    override(_CountingStore(total=0, hybrid=0))
    await mp.record_storage_stock(on_date=READING_DATE)
    assert usage.events == []


async def test_storage_stock_skips_an_unused_mode(usage, override) -> None:
    override(_CountingStore(total=5, hybrid=5))
    await mp.record_storage_stock(on_date=READING_DATE)
    assert [(e.metadata["index_mode"], e.value) for e in usage.events] == [
        ("hybrid", 5)
    ]


async def test_storage_stock_never_negative(usage, override) -> None:
    override(_CountingStore(total=3, hybrid=7))
    await mp.record_storage_stock(on_date=READING_DATE)
    assert [(e.metadata["index_mode"], e.value) for e in usage.events] == [
        ("hybrid", 7)
    ]


async def test_storage_stock_failure_warns_and_returns(
    usage, override, monkeypatch
) -> None:
    warnings = []
    monkeypatch.setattr(mp.logger, "warning", lambda msg, *a: warnings.append(msg))
    override(_CountingStore(total=1, hybrid=1, error=RuntimeError("down")))
    await mp.record_storage_stock(on_date=READING_DATE)
    assert usage.events == []
    assert warnings == ["Failed to record storage-stock usage events: %s"]


# --- gauges -----------------------------------------------------------------


class _GaugeStore(_CountingStore):
    async def stats(self) -> StoreStats:
        return StoreStats(chunks=1, extra={"points_count": 9})


async def test_publish_gauges_exact_choices(monkeypatch, override) -> None:
    store = _GaugeStore(total=4, hybrid=2)
    override(store)
    monkeypatch.setattr(mp, "image_vector_ready", lambda: True)
    monkeypatch.setattr(
        mp,
        "get_provider",
        lambda: SimpleNamespace(get_dimension=lambda: DIM),
    )
    monkeypatch.setattr(
        mp, "get_ingest_pending", AsyncMock(side_effect=RuntimeError("n/a"))
    )
    vectors = []
    monkeypatch.setattr(mp, "update_vector_sync_qdrant_vectors", vectors.append)

    await mp.publish_vector_sync_metrics(None, None)

    dead_letter = Eq(DEAD_LETTER_KEY, True)
    dead = [exact for flt, exact in store.calls if flt == dead_letter]
    others = [exact for flt, exact in store.calls if flt != dead_letter]
    assert dead == [True]
    # indexed (2) + hybrid (1) + image (4) counts, all approximate.
    assert len(others) == 7
    assert not any(others)
    assert vectors == [9]


async def test_qdrant_vectors_gauge_keeps_the_raw_figure() -> None:
    """The figure the code before Part 1d read: ``vectors_count`` or else
    ``points_count`` from ``get_collection``, marker points included."""
    client = AsyncQdrantClient(location=":memory:")
    try:
        store = QdrantVectorStore(client, "c", dense_dimension=DIM)
        await store.ensure_ready()
        await store.upsert_chunks([_row(1, doc_id="1"), _row(2, doc_id="2")])
        await store.set_collection_metadata({"embedding_identity": "model-x"})
        await client.upsert(
            "c",
            points=[
                models.PointStruct(
                    id=qclient.DOC_ID_BACKFILL_SENTINEL_ID,
                    vector={"dense": [1e-9, 0.0]},
                    payload={"doc_id_backfill_complete": True},
                )
            ],
        )
        info = await client.get_collection("c")
        before = getattr(info, "vectors_count", None)
        if before is None:
            before = info.points_count or 0
        assert await mp._store_vector_count(store) == before == 4
    finally:
        await client.close()


async def test_vector_count_falls_back_to_chunks() -> None:
    store = SimpleNamespace(stats=AsyncMock(return_value=StoreStats(chunks=5)))
    assert await mp._store_vector_count(store) == 5


async def test_density_snapshot_reads_through_iter_chunks() -> None:
    calls = []
    payload = {
        "total_chunks": 2,
        payload_keys.SOURCE_BYTES: 1_000_000,
        "doc_type": "file",
    }
    pages = [
        ChunkPage([ChunkRecord(id=1, payload=payload)] * 2, next_cursor="a"),
        # The last page ends exactly at the cap: still not truncated.
        ChunkPage([ChunkRecord(id=3, payload=payload)], next_cursor=None),
    ]

    class _Store:
        async def list_chunks(self, filter=None, cursor=None, limit=100, **kw):
            calls.append((cursor, limit, kw))
            return pages[len(calls) - 1]

        def iter_chunks(self, *args, **kwargs):
            return iter_chunks_over(self.list_chunks)(*args, **kwargs)

    per_type, uncovered, truncated, totals = await mp.compute_chunk_density_snapshot(
        _Store(), max_documents=3
    )
    assert truncated is False
    assert uncovered == {}
    assert totals == {"file": 3_000_000}
    assert [c[0] for c in calls] == [None, "a"]
    for _, limit, kw in calls:
        assert limit == 1000
        assert kw == {
            "fields": ["total_chunks", payload_keys.SOURCE_BYTES, "doc_type"],
            "with_vectors": False,
        }
    assert per_type["file"][1] == pytest.approx(6.0)


# --- count(exact) on the Qdrant store ----------------------------------------


async def test_qdrant_count_forwards_exact() -> None:
    client = AsyncMock()
    client.count.return_value = SimpleNamespace(count=3)
    store = QdrantVectorStore(client, "c", dense_dimension=DIM)
    assert await store.count(Eq("doc_id", "1"), exact=False) == 3
    assert client.count.await_args.kwargs["exact"] is False
    await store.count(Eq("doc_id", "1"))
    assert client.count.await_args.kwargs["exact"] is True


# --- ensure_ready repairs payload indexes -----------------------------------


def _forbidden() -> UnexpectedResponse:
    return UnexpectedResponse(403, "Forbidden", b"forbidden", None)


def _schema_without_doc_id() -> dict:
    return {
        field: SimpleNamespace(data_type=schema, params=None)
        for field, schema in qclient._PAYLOAD_INDEX_FIELDS.items()
        if field != "doc_id"
    }


async def test_ensure_ready_recreates_a_missing_index() -> None:
    client = AsyncMock()
    client.get_collection.return_value = SimpleNamespace(
        payload_schema=_schema_without_doc_id()
    )
    store = QdrantVectorStore(client, "c", exact_match_index=False)

    await store.ensure_ready()

    created = [
        call.kwargs["field_name"]
        for call in client.create_payload_index.await_args_list
    ]
    assert created == ["doc_id"]
    client.create_collection.assert_not_awaited()
    # The existence probe's payload_schema is reused: one request, no more.
    client.get_collection.assert_awaited_once_with("c")


async def test_ensure_ready_works_when_collection_exists_is_forbidden() -> None:
    """A collection-scoped Qdrant Cloud key gets 403 on ``collection_exists``
    but may call ``get_collection``: ``ensure_ready`` must not need the
    former."""
    client = AsyncMock()
    client.collection_exists.side_effect = _forbidden()
    client.get_collection.return_value = SimpleNamespace(
        payload_schema=_schema_without_doc_id()
    )
    store = QdrantVectorStore(client, "c", exact_match_index=False)

    await store.ensure_ready()

    created = [
        call.kwargs["field_name"]
        for call in client.create_payload_index.await_args_list
    ]
    assert created == ["doc_id"]
    client.create_collection.assert_not_awaited()


async def test_ensure_ready_raises_a_forbidden_get_collection() -> None:
    client = AsyncMock()
    client.get_collection.side_effect = _forbidden()
    store = QdrantVectorStore(client, "c", dense_dimension=DIM)

    with pytest.raises(UnexpectedResponse) as excinfo:
        await store.ensure_ready()

    assert excinfo.value.status_code == 403
    client.create_collection.assert_not_awaited()
    client.create_payload_index.assert_not_awaited()


async def test_ensure_ready_creates_a_collection_on_404() -> None:
    client = AsyncMock()
    client.get_collection.side_effect = UnexpectedResponse(
        404, "Not Found", b"not found", None
    )
    store = QdrantVectorStore(client, "c", dense_dimension=DIM)

    await store.ensure_ready()

    client.create_collection.assert_awaited_once()


# --- doc_id backfill: one batched write per page ----------------------------


class _BackfillClient:
    def __init__(self, pages) -> None:
        self.pages = list(pages)
        self.batches: list = []
        self.other_writes: list = []

    async def retrieve(self, **kwargs):
        return []

    async def scroll(self, **kwargs):
        return self.pages.pop(0)

    async def batch_update_points(self, **kwargs):
        self.batches.append(kwargs)

    async def set_payload(self, **kwargs):
        self.other_writes.append(("set_payload", kwargs))

    async def upsert(self, **kwargs):
        pass


def _point(point_id, doc_id):
    return SimpleNamespace(id=point_id, payload={"doc_id": doc_id})


async def test_backfill_makes_one_batched_write_per_page() -> None:
    legacy_page = [
        _point(1, 10),
        _point(2, 10),
        _point(3, 11),
        _point(4, 12),
        _point(5, "13"),
        _point(6, True),
    ]
    clean_page = [_point(7, "14"), _point(8, "15")]
    client = _BackfillClient([(legacy_page, "next"), (clean_page, None)])

    await qclient._backfill_doc_id_to_string(client, "c", DIM)

    assert client.other_writes == []
    assert len(client.batches) == 1
    (batch,) = client.batches
    assert batch["wait"] is True
    ops = {
        json.dumps(op.set_payload.payload): sorted(op.set_payload.points)
        for op in batch["update_operations"]
    }
    assert ops == {
        json.dumps({"doc_id": "10"}): [1, 2],
        json.dumps({"doc_id": "11"}): [3],
        json.dumps({"doc_id": "12"}): [4],
    }
    assert all(
        isinstance(op, models.SetPayloadOperation) for op in batch["update_operations"]
    )


# --- image_vector_ready on Lance does not import the Qdrant store -----------


def test_lance_image_vector_ready_imports_no_qdrant_store(tmp_path) -> None:
    script = (
        "import sys\n"
        "from nextcloud_mcp_server.vector.store import factory\n"
        "import nextcloud_mcp_server.vector.store.lance as lance\n"
        "before = {m for m in sys.modules if m.startswith("
        "'nextcloud_mcp_server.vector.store.qdrant')}\n"
        "lance._image_vector_ready = True\n"
        "first = factory.image_vector_ready()\n"
        "lance._image_vector_ready = False\n"
        "second = factory.image_vector_ready()\n"
        "after = {m for m in sys.modules if m.startswith("
        "'nextcloud_mcp_server.vector.store.qdrant')}\n"
        "print(first, second, sorted(after - before))\n"
    )
    env = {**os.environ, "VECTOR_BACKEND": "lance", "LANCE_TABLE_URI": str(tmp_path)}
    out = subprocess.run(
        [sys.executable, "-c", script],
        env=env,
        capture_output=True,
        text=True,
        check=True,
        timeout=120,
    )
    assert out.stdout.strip().splitlines()[-1] == "True False []"
