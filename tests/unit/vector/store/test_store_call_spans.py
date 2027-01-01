"""Store-call spans shared by both stores (Deck card #2891, AC-1/5/6/9/10).

The ``vector_store.<operation>`` spans come from one decorator on every
store, so a document write gives the same span names on Lance and on a
Qdrant-like store. All data is invented.
"""

from __future__ import annotations

from types import SimpleNamespace

import pytest
from opentelemetry.sdk.trace import TracerProvider
from opentelemetry.sdk.trace.export import SimpleSpanProcessor
from opentelemetry.sdk.trace.export.in_memory_span_exporter import InMemorySpanExporter

from nextcloud_mcp_server.observability import tracing
from nextcloud_mcp_server.observability.tracing import trace_operation
from nextcloud_mcp_server.vector import processor
from nextcloud_mcp_server.vector.dead_letter import clear_dead_letter
from nextcloud_mcp_server.vector.sharing_state import claim_existing_index
from nextcloud_mcp_server.vector.store import ChunkRecord, SparseVector
from nextcloud_mcp_server.vector.store.factory import set_vector_store_override
from nextcloud_mcp_server.vector.store.lance import Bm25Params, LanceVectorStore
from nextcloud_mcp_server.vector.store.spans import (
    backend_name,
    delete_purpose,
    store_call,
)
from tests.unit._leak_patterns import assert_no_leak

pytestmark = pytest.mark.unit

DIM = 4
INVENTED_NAME = "Invented minutes - 2031.pdf"
INVENTED_USER = "invented-user-9"
DOC = "4711"


class RecordingQdrantLikeStore:
    """A Qdrant-named store double with the shared span decorator."""

    name = "qdrant"

    def __init__(self) -> None:
        self.calls: list[str] = []

    @store_call("upsert")
    async def upsert_chunks(self, chunks) -> None:
        self.calls.append("upsert")

    @store_call("delete")
    async def delete_where(self, filter) -> None:
        self.calls.append("delete_where")

    @store_call("delete")
    async def delete_chunks(self, ids) -> None:
        self.calls.append("delete_chunks")


def _chunk(i: int) -> ChunkRecord:
    return ChunkRecord(
        id=i,
        payload={
            "doc_id": DOC,
            "doc_type": "file",
            "user_id": INVENTED_USER,
            "title": INVENTED_NAME,
            "chunk_index": i,
            "excerpt": f"invented text {i}",
        },
        dense=(1.0, float(i), 0.0, 0.0),
        sparse=SparseVector((i,), (1.0,)),
    )


@pytest.fixture
def exporter(monkeypatch) -> InMemorySpanExporter:
    exporter = InMemorySpanExporter()
    provider = TracerProvider()
    provider.add_span_processor(SimpleSpanProcessor(exporter))
    monkeypatch.setattr(tracing, "_tracer", provider.get_tracer(__name__))
    return exporter


@pytest.fixture
async def lance_store(tmp_path):
    s = LanceVectorStore(
        str(tmp_path),
        "chunks",
        dense_dimension=DIM,
        image_dimension=DIM,
        bm25_params=Bm25Params(k=1.2, b=0.75, avg_len=256.0),
    )
    await s.ensure_ready()
    return s


@pytest.fixture
def override():
    yield set_vector_store_override
    set_vector_store_override(None)


async def _index_one_document(store) -> None:
    task = SimpleNamespace(doc_id=DOC, doc_type="file", user_id=INVENTED_USER)
    with trace_operation("vector_sync.process_document"):
        await processor.write_document_points(
            store,
            task,
            [_chunk(i) for i in range(3)],
            kept_chunks=3,
            content_type="application/pdf",
            image_written=False,
        )


def _under_document(exporter) -> list:
    spans = exporter.get_finished_spans()
    root = next(s for s in spans if s.name == "vector_sync.process_document")
    return [
        s
        for s in spans
        if s.context.trace_id == root.context.trace_id and s is not root
    ]


def _neutral_names(spans) -> set[str]:
    """Span names that are not a store's own subspans."""
    return {
        s.name
        for s in spans
        if s.name.startswith(("vector_store.", "vector_sync."))
        and ".lance." not in s.name
        and ".qdrant." not in s.name
    }


def _assert_store_names_only_on_own_store(spans, backend: str) -> None:
    other = {"lance": "qdrant", "qdrant": "lance"}[backend]
    for span in spans:
        assert other not in span.name, span.name


def _assert_clean(spans) -> None:
    for span in spans:
        texts = [span.name, str(span.status.description or "")]
        texts += [f"{k}={v}" for k, v in (span.attributes or {}).items()]
        for text in texts:
            assert_no_leak(text, INVENTED_NAME, INVENTED_USER)


async def test_same_span_names_on_lance_and_qdrant_like_store(
    lance_store, exporter, override
):
    """AC-1, AC-9, AC-10."""
    override(lance_store)
    await _index_one_document(lance_store)
    lance_spans = _under_document(exporter)
    exporter.clear()

    qdrant = RecordingQdrantLikeStore()
    override(qdrant)
    await _index_one_document(qdrant)
    qdrant_spans = _under_document(exporter)

    assert _neutral_names(lance_spans) == _neutral_names(qdrant_spans)
    assert {"vector_store.upsert", "vector_store.delete"} <= _neutral_names(lance_spans)
    for spans, backend in ((lance_spans, "lance"), (qdrant_spans, "qdrant")):
        store_spans = [s for s in spans if s.name in _neutral_names(spans)]
        assert store_spans
        for span in store_spans:
            if span.name.startswith("vector_store."):
                assert span.attributes["vector_store.backend"] == backend
        _assert_store_names_only_on_own_store(spans, backend)
        _assert_clean(spans)

    purposes = {
        s.attributes["vector_store.purpose"]
        for s in qdrant_spans
        if s.name == "vector_store.delete"
    }
    assert purposes == {"placeholder", "prune"}
    assert qdrant.calls == ["delete_where", "upsert", "delete_where"]


async def test_cleanup_delete_is_covered_by_queue_and_commit_wait(
    lance_store, exporter, override
):
    """AC-5 for the cleanup delete, AC-6 for its purpose."""
    override(lance_store)
    await _index_one_document(lance_store)
    spans = _under_document(exporter)
    (delete,) = [s for s in spans if s.name == "vector_store.delete"]
    assert delete.attributes["vector_store.purpose"] == "cleanup"
    children = sorted(
        (s for s in spans if s.parent and s.parent.span_id == delete.context.span_id),
        key=lambda s: s.start_time,
    )
    assert [s.name for s in children] == [
        "vector_store.lance.queue_wait",
        "vector_store.lance.commit_wait",
    ]
    queue, commit = children
    assert queue.end_time == commit.start_time
    covered = commit.end_time - queue.start_time
    assert covered >= 0.95 * (delete.end_time - delete.start_time)


async def test_marker_clear_and_claim_spans_in_document_trace(
    lance_store, exporter, override
):
    """AC-6, AC-9, AC-10."""
    override(lance_store)
    await lance_store.upsert_chunks([_chunk(0)])
    exporter.clear()
    with trace_operation("vector_sync.process_document"):
        await clear_dead_letter(DOC, "file")
        await claim_existing_index(DOC, "file", "invented-etag", INVENTED_USER)
    spans = _under_document(exporter)
    names = {s.name for s in spans}
    assert {"vector_sync.clear_dead_letter", "vector_sync.claim_existing_index"} <= (
        names
    )
    (clear,) = [s for s in spans if s.name == "vector_sync.clear_dead_letter"]
    marker = [
        s
        for s in spans
        if s.name == "vector_store.delete"
        and s.parent
        and s.parent.span_id == clear.context.span_id
    ]
    assert [s.attributes["vector_store.purpose"] for s in marker] == ["marker"]
    _assert_store_names_only_on_own_store(spans, "lance")
    _assert_clean(spans)


async def test_nested_store_calls_open_one_span(exporter):
    class Store:
        name = "qdrant"

        @store_call("delete")
        async def delete_documents(self, ids) -> None:
            await self.delete_where(ids)

        @store_call("delete")
        async def delete_where(self, filter) -> None:
            return None

    with delete_purpose("prune"):
        await Store().delete_documents(["1"])
    (span,) = exporter.get_finished_spans()
    assert span.name == "vector_store.delete"
    assert span.attributes["vector_store.purpose"] == "prune"


async def test_failed_call_records_type_only(exporter):
    class Store:
        name = "qdrant"

        @store_call("count")
        async def count(self) -> int:
            raise RuntimeError(f"invented failure for {INVENTED_USER}")

    with pytest.raises(RuntimeError):
        await Store().count()
    (span,) = exporter.get_finished_spans()
    assert span.status.description == "RuntimeError"
    assert not span.events


def test_backend_name_is_always_a_string():
    assert backend_name(SimpleNamespace(name="lance")) == "lance"
    assert backend_name(SimpleNamespace(name=3)) == "unknown"
    assert backend_name(object()) == "unknown"


def test_unknown_delete_purpose_is_refused():
    with pytest.raises(ValueError), delete_purpose("invented"):
        pass


async def test_pca_retrieve_vectors_carries_the_backend(exporter, override):
    """AC-11: ``search.pca_retrieve_vectors`` on a recording store."""
    from nextcloud_mcp_server.vector.visualization import (  # noqa: PLC0415
        compute_pca_coordinates,
    )

    class Store:
        name = "lance"

        @store_call("get_chunks")
        async def get_chunks(self, ids, **kwargs):
            return []

    override(Store())
    results = [SimpleNamespace(point_id=i) for i in (1, 2)]
    await compute_pca_coordinates(results, [0.0] * DIM)
    spans = {s.name: s for s in exporter.get_finished_spans()}
    pca = spans["search.pca_retrieve_vectors"]
    assert pca.attributes["vector_store.backend"] == "lance"
    get = spans["vector_store.get_chunks"]
    assert get.parent.span_id == pca.context.span_id
    assert get.attributes["vector_store.backend"] == "lance"


def _children(spans, parent) -> list:
    return sorted(
        (s for s in spans if s.parent and s.parent.span_id == parent.context.span_id),
        key=lambda s: s.start_time,
    )


async def test_document_write_upsert_and_delete_wait_for_one_batch(
    lance_store, exporter, override
):
    """Deck card #2921: sibling upsert and cleanup delete spans, one batch."""
    override(lance_store)
    await _index_one_document(lance_store)
    spans = _under_document(exporter)
    root = next(
        s
        for s in exporter.get_finished_spans()
        if s.name == "vector_sync.process_document"
    )
    (upsert,) = [s for s in spans if s.name == "vector_store.upsert"]
    (delete,) = [s for s in spans if s.name == "vector_store.delete"]
    assert not [s for s in spans if s.name == "vector_store.write_document"]
    assert upsert.parent.span_id == root.context.span_id
    assert delete.parent.span_id == root.context.span_id
    for key in (
        "vector_store.backend",
        "vector_store.point_count",
        "vector_store.batch_size",
        "vector_store.batches",
    ):
        assert key in upsert.attributes
    assert upsert.attributes["vector_store.point_count"] == 3
    assert delete.attributes["vector_store.purpose"] == "cleanup"
    links = set()
    for parent in (upsert, delete):
        children = _children(spans, parent)
        assert [s.name for s in children] == [
            "vector_store.lance.queue_wait",
            "vector_store.lance.commit_wait",
        ]
        queue, commit = children
        assert queue.end_time == commit.start_time
        covered = commit.end_time - queue.start_time
        assert covered >= 0.95 * (parent.end_time - parent.start_time)
        links |= {link.context.span_id for link in commit.links}
    batches = [
        s for s in exporter.get_finished_spans() if s.name == "vector_store.lance.batch"
    ]
    assert len(links) == 1
    assert links == {b.context.span_id for b in batches}
    _assert_clean(spans)


async def test_a_failed_document_upsert_fails_both_spans_with_the_type(
    lance_store, exporter, override
):
    """Deck card #2921: a failed upsert stops the delete; both spans fail."""
    override(lance_store)
    task = SimpleNamespace(doc_id=DOC, doc_type="file", user_id=INVENTED_USER)
    bad = ChunkRecord(
        id=9,
        payload=_chunk(9).payload,
        dense=(1.0, 2.0),  # the wrong dimension
        sparse=SparseVector((9,), (1.0,)),
    )
    with pytest.raises(Exception):  # noqa: B017,PT011 -- any Lance error
        with trace_operation("vector_sync.process_document"):
            await processor.write_document_points(
                lance_store,
                task,
                [bad],
                kept_chunks=1,
                content_type="application/pdf",
                image_written=False,
            )
    spans = _under_document(exporter)
    for name in ("vector_store.upsert", "vector_store.delete"):
        (span,) = [s for s in spans if s.name == name]
        assert span.status.status_code.name == "ERROR"
        description = span.status.description or ""
        assert description and " " not in description
        assert DOC not in description
    _assert_clean(spans)
    for span in spans:
        for value in (span.attributes or {}).values():
            assert DOC not in str(value)
