"""The Lance store's batching writer (ADR-047 §8 "Batched writes").

A slow fake commit holds a commit open: ``_before_commit`` runs in the
commit thread before each Lance commit, and the gate blocks there until the
test releases it. All data is invented.
"""

import tempfile
import threading
import time
from types import SimpleNamespace

import anyio
import pytest
from hypothesis import HealthCheck, given, settings
from hypothesis import strategies as st
from prometheus_client import REGISTRY

from nextcloud_mcp_server.observability import metrics
from nextcloud_mcp_server.vector.placeholder import _placeholder_selection
from nextcloud_mcp_server.vector.processor import cleanup_selection
from nextcloud_mcp_server.vector.store import (
    And,
    AnyOf,
    ChunkRecord,
    Eq,
    Or,
    PayloadUpdate,
    SearchRequest,
    SparseVector,
    UnsupportedByStore,
)
from nextcloud_mcp_server.vector.store.lance import Bm25Params, LanceVectorStore
from nextcloud_mcp_server.vector.store.lance.store import encode_id
from nextcloud_mcp_server.vector.store.lance.writer import (
    DELETE,
    UPSERT,
    Op,
    doc_scope,
    plan,
)

pytestmark = pytest.mark.unit

DIM = 4
PARAMS = Bm25Params(k=1.2, b=0.75, avg_len=256.0)


def _store(path, **kwargs) -> LanceVectorStore:
    return LanceVectorStore(
        str(path),
        "chunks",
        dense_dimension=DIM,
        image_dimension=DIM,
        bm25_params=PARAMS,
        **kwargs,
    )


def _chunk(i: int, doc: str, **payload) -> ChunkRecord:
    base = {"doc_id": doc, "user_id": "alice", "excerpt": f"text {i}", "etag": "e"}
    base.update(payload)
    return ChunkRecord(
        id=i,
        payload=base,
        dense=(1.0, float(i), 0.0, 0.0),
        sparse=SparseVector((i,), (1.0,)),
    )


class Gate:
    """Records each Lance commit; holds the first one open until released."""

    def __init__(self, store: LanceVectorStore, hold: bool = True):
        self.commits: list[tuple[str, int, float]] = []
        self.started = threading.Event()
        self.release = threading.Event()
        if not hold:
            self.release.set()
        self._held = False
        store._before_commit = self  # type: ignore[method-assign]

    def __call__(self, kind: str, operations: int) -> None:
        self.commits.append((kind, operations, time.perf_counter()))
        if not self._held:
            self._held = True
            self.started.set()
            if not self.release.wait(60):
                raise RuntimeError("gate never released")

    async def wait_started(self) -> None:
        with anyio.fail_after(30):
            await anyio.to_thread.run_sync(self.started.wait)

    def open(self) -> None:
        self.release.set()


@pytest.fixture
async def store(tmp_path):
    s = _store(tmp_path)
    await s.ensure_ready()
    return s


async def _settle() -> None:
    """Let started tasks queue their operations."""
    for _ in range(20):
        await anyio.sleep(0)


async def _ids(store) -> set:
    return {c.id for c in await store.get_chunks(list(range(1, 2000)))}


async def test_an_idle_store_commits_at_once(store):
    gate = Gate(store, hold=False)
    start = time.perf_counter()
    await store.upsert_chunks([_chunk(1, "d1")])
    assert len(gate.commits) == 1
    # No batching wait: the commit starts right after the call.
    assert gate.commits[0][2] - start < 0.5


async def test_calls_queued_behind_a_commit_share_few_batches(store):
    store.write_batch_max_rows = 30
    gate = Gate(store)
    returned: dict[int, int] = {}
    async with anyio.create_task_group() as tg:
        tg.start_soon(store.upsert_chunks, [_chunk(1000, "held")])
        await gate.wait_started()

        async def call(n: int) -> None:
            await store.upsert_chunks([_chunk(n, f"d{n}")])
            returned[n] = len(gate.commits)

        for n in range(1, 51):
            tg.start_soon(call, n)
        await _settle()
        assert not returned
        gate.open()
    later = gate.commits[1:]
    assert len(later) <= 2
    assert all(ops <= 30 for _, ops, _ in later)
    assert sum(ops for _, ops, _ in later) == 50
    # A caller returns only after the commit that holds it.
    assert all(returned[n] >= (2 if n <= 30 else 3) for n in returned)
    assert await _ids(store) == set(range(1, 51)) | {1000}


async def test_a_failed_commit_fails_its_callers_and_not_the_next_batch(store):
    real = store._delete_many

    def failing(ops):
        if any(encode_id(7) in op.ids for op in ops):
            raise OSError("invented storage failure")
        real(ops)

    store._delete_many = failing  # type: ignore[method-assign]
    await store.upsert_chunks([_chunk(7, "d7"), _chunk(8, "d8")])
    gate = Gate(store)
    errors: dict[str, BaseException | None] = {}

    async def run(name, call):
        try:
            await call
            errors[name] = None
        except OSError as exc:
            errors[name] = exc

    async with anyio.create_task_group() as tg:
        tg.start_soon(store.upsert_chunks, [_chunk(1, "held")])
        await gate.wait_started()
        tg.start_soon(run, "failing", store.delete_chunks([7]))
        await _settle()
        # Same document as the failing delete: after it in the batch.
        tg.start_soon(run, "after", store.upsert_chunks([_chunk(9, "d7")]))
        await _settle()
        gate.open()
    assert isinstance(errors["failing"], OSError)
    assert isinstance(errors["after"], OSError)
    await store.upsert_chunks([_chunk(10, "d10")])  # the writer goes on
    # Nothing failed was applied later.
    assert await _ids(store) == {1, 7, 8, 10}


async def test_reads_answer_while_a_commit_is_held(store):
    await store.upsert_chunks([_chunk(1, "d1"), _chunk(2, "d2")])
    gate = Gate(store)
    request = SearchRequest(limit=5)
    async with anyio.create_task_group() as tg:
        tg.start_soon(store.upsert_chunks, [_chunk(3, "d3")])
        await gate.wait_started()
        with anyio.fail_after(10):
            hits = await store.search_dense((1.0, 1.0, 0.0, 0.0), request)
            await store.search_keyword(SparseVector((1,), (1.0,)), request)
            assert await store.count() == 2
            assert len(await store.get_chunks([1, 2])) == 2
        assert {h.id for h in hits.hits} == {1, 2}
        gate.open()
    assert await store.count() == 3


async def test_bad_input_fails_at_once_and_the_batch_commits(store):
    gate = Gate(store)
    async with anyio.create_task_group() as tg:
        tg.start_soon(store.upsert_chunks, [_chunk(1, "held")])
        await gate.wait_started()
        tg.start_soon(store.upsert_chunks, [_chunk(2, "d2")])
        with anyio.fail_after(5):
            with pytest.raises(ValueError, match="'id'"):
                await store.update_payloads([PayloadUpdate({"id": "x"}, ids=(1,))])
            with pytest.raises(UnsupportedByStore, match="shared_with"):
                await store.delete_where(Eq("shared_with", "bob"))
        assert not gate.release.is_set()
        tg.start_soon(store.upsert_chunks, [_chunk(3, "d3")])
        await _settle()
        gate.open()
    assert await _ids(store) == {1, 2, 3}


def _sample(name: str, **labels) -> float:
    return REGISTRY.get_sample_value(name, labels) or 0.0


def _wrong_size(i: int) -> ChunkRecord:
    """Fails inside its commit: the dense vector has the wrong size."""
    return ChunkRecord(
        id=i,
        payload={"doc_id": f"d{i}"},
        dense=(1.0,),
        sparse=SparseVector((1,), (1.0,)),
    )


async def test_commit_metrics_count_lance_commits(store):
    gate = Gate(store)
    ok = {"store": "lance", "result": "success"}
    before = _sample("mcp_vector_store_commits_total", **ok)
    count_before = _sample("mcp_vector_store_commit_operations_count", store="lance")
    sum_before = _sample("mcp_vector_store_commit_operations_sum", store="lance")
    async with anyio.create_task_group() as tg:
        tg.start_soon(store.upsert_chunks, [_chunk(100, "held")])
        await gate.wait_started()
        for n in range(1, 11):
            tg.start_soon(store.upsert_chunks, [_chunk(n, f"d{n}")])
        await _settle()
        gate.open()
    # The held commit plus one commit of the 10 calls.
    assert _sample("mcp_vector_store_commits_total", **ok) - before == 2
    count = _sample("mcp_vector_store_commit_operations_count", store="lance")
    total = _sample("mcp_vector_store_commit_operations_sum", store="lance")
    assert (count - count_before, total - sum_before) == (2, 11)
    failed = {"store": "lance", "result": "failed"}
    failed_before = _sample("mcp_vector_store_commits_total", **failed)
    with pytest.raises(Exception):  # noqa: B017 - a dense of the wrong size
        await store.upsert_chunks([_wrong_size(5)])
    assert _sample("mcp_vector_store_commits_total", **failed) - failed_before == 1
    assert {s.name for s in metrics.vector_store_commit_operations.collect()} == {
        "mcp_vector_store_commit_operations"
    }
    labels = metrics.vector_store_commits_total._labelnames
    assert labels == ("store", "result")
    assert metrics.vector_store_commit_operations._labelnames == ("store",)


@pytest.mark.parametrize("barrier", ["delete_where", "metadata"])
async def test_nothing_moves_across_a_barrier(store, barrier):
    gate = Gate(store)
    async with anyio.create_task_group() as tg:
        tg.start_soon(store.upsert_chunks, [_chunk(1000, "held")])
        await gate.wait_started()
        tg.start_soon(store.upsert_chunks, [_chunk(1, "doc")])
        await _settle()
        if barrier == "delete_where":
            tg.start_soon(store.delete_where, Eq("user_id", "alice"))
        else:
            tg.start_soon(
                store.set_collection_metadata, {"embedding_identity": "invented"}
            )
        await _settle()
        tg.start_soon(store.upsert_chunks, [_chunk(2, "doc")])
        await _settle()
        gate.open()
    kinds = [k for k, _, _ in gate.commits[1:]]
    barrier_kind = "delete" if barrier == "delete_where" else "metadata"
    assert kinds == ["upsert", barrier_kind, "upsert"]
    if barrier == "delete_where":
        assert await _ids(store) == {2}
    else:
        assert await _ids(store) == {1, 2, 1000}


async def test_an_upsert_over_the_limit_is_a_batch_of_its_own(store):
    store.write_batch_max_rows = 5
    gate = Gate(store)
    big = [_chunk(n, "big") for n in range(10, 22)]
    async with anyio.create_task_group() as tg:
        tg.start_soon(store.upsert_chunks, [_chunk(1000, "held")])
        await gate.wait_started()
        tg.start_soon(store.upsert_chunks, [_chunk(1, "d1")])
        await _settle()
        tg.start_soon(store.upsert_chunks, big)
        await _settle()
        tg.start_soon(store.upsert_chunks, [_chunk(2, "d2")])
        await _settle()
        gate.open()
    assert [ops for _, ops, _ in gate.commits[1:]] == [1, 1, 1]
    assert await _ids(store) == {1, 2, 1000} | set(range(10, 22))


async def test_a_cancelled_caller_is_committed_all_the_same(store):
    gate = Gate(store)
    async with anyio.create_task_group() as tg:
        committing = anyio.CancelScope()
        queued = anyio.CancelScope()

        async def under(scope, chunks):
            with scope:
                await store.upsert_chunks(chunks)

        tg.start_soon(under, committing, [_chunk(1, "d1")])
        await gate.wait_started()
        tg.start_soon(under, queued, [_chunk(2, "d2")])
        await _settle()
        committing.cancel()
        queued.cancel()
        await _settle()
        gate.open()
    with anyio.fail_after(10):
        await store.upsert_chunks([_chunk(3, "d3")])
    assert await _ids(store) == {1, 2, 3}
    assert len(gate.commits) >= 2


async def test_placeholder_deletes_and_upserts_share_few_commits(store):
    docs = [f"doc{n}" for n in range(20)]
    await store.upsert_chunks(
        [
            _chunk(500 + n, d, is_placeholder=True, doc_type="file")
            for n, d in enumerate(docs)
        ]
    )
    gate = Gate(store)
    async with anyio.create_task_group() as tg:
        tg.start_soon(store.upsert_chunks, [_chunk(1000, "held")])
        await gate.wait_started()
        for n, d in enumerate(docs):
            tg.start_soon(
                store.delete_where, _placeholder_selection(d, "file", "alice")
            )
            await _settle()
            tg.start_soon(
                store.upsert_chunks, [_chunk(10 * n + 1, d), _chunk(10 * n + 2, d)]
            )
            await _settle()
        gate.open()
    later = gate.commits[1:]
    assert sum(ops for _, ops, _ in later) == 40
    assert len(later) <= 4
    want = {10 * n + k for n in range(20) for k in (1, 2)} | {1000}
    assert await _ids(store) == want


# --- order: a batch equals applying its operations one by one (AC-3) -----------

_DOCS = ("d1", "d2", "d3")
_ID_DOC = {i: _DOCS[i % 3] for i in range(1, 10)}
_ids_st = st.lists(
    st.sampled_from(sorted(_ID_DOC)), min_size=1, max_size=3, unique=True
)
_doc_st = st.sampled_from(_DOCS)


def _upsert(ids, etag):
    return ("upsert_chunks", [_chunk(i, _ID_DOC[i], etag=etag) for i in ids])


_op = st.one_of(
    st.builds(_upsert, _ids_st, st.sampled_from(["e-a", "e-b"])),
    st.builds(lambda ids: ("delete_chunks", ids), _ids_st),
    st.builds(lambda ds: ("delete_documents", ds), st.lists(_doc_st, min_size=1)),
    st.builds(
        lambda d, e: ("delete_where", And((Eq("doc_id", d), Eq("etag", e)))),
        _doc_st,
        st.sampled_from(["e-a", "e-b", "e"]),
    ),
    st.builds(
        lambda e: ("delete_where", Eq("etag", e)), st.sampled_from(["e-a", "e-b"])
    ),
    st.builds(
        lambda ids, e: (
            "update_payloads",
            [PayloadUpdate({"etag": e}, ids=tuple(ids))],
        ),
        _ids_st,
        st.sampled_from(["e-a", "e-b"]),
    ),
    st.builds(
        lambda d, e: (
            "update_payloads",
            [PayloadUpdate({"index_mode": e}, filter=AnyOf("doc_id", (d,)))],
        ),
        _doc_st,
        st.sampled_from(["full", "light"]),
    ),
    st.builds(
        lambda e: (
            "update_payloads",
            [PayloadUpdate({"index_mode": "seen"}, filter=Eq("etag", e))],
        ),
        st.sampled_from(["e-a", "e-b"]),
    ),
)
# An id-only and a document-only operation on the same document, either order.
_pair = st.builds(
    lambda i, flip: (
        [("delete_chunks", [i]), ("delete_documents", [_ID_DOC[i]])]
        if not flip
        else [
            (
                "update_payloads",
                [PayloadUpdate({"etag": "e-b"}, filter=Eq("doc_id", _ID_DOC[i]))],
            ),
            ("update_payloads", [PayloadUpdate({"etag": "e-a"}, ids=(i,))]),
        ]
    ),
    st.sampled_from(sorted(_ID_DOC)),
    st.booleans(),
)
_sequence = st.lists(
    st.one_of(_op.map(lambda o: [o]), _pair), min_size=1, max_size=5
).map(lambda parts: [o for part in parts for o in part])
_stores: list[LanceVectorStore] = []


async def _store_pair() -> list[LanceVectorStore]:
    if not _stores:
        for name in ("writer", "one-by-one"):
            s = _store(tempfile.mkdtemp(prefix=f"lance-{name}-"))
            await s.ensure_ready()
            _stores.append(s)
    return _stores


async def _apply(store, op):
    name, arg = op
    await getattr(store, name)(arg)


@settings(max_examples=40, deadline=None, suppress_health_check=[HealthCheck.too_slow])
@given(_sequence)
async def test_a_batch_equals_applying_its_operations_one_by_one(ops):
    batched, single = await _store_pair()
    every = list(_ID_DOC) + [1000]
    for s in (batched, single):
        await s.delete_chunks(every)
        await s.upsert_chunks([_chunk(i, d) for i, d in _ID_DOC.items()])
    for op in ops:
        await _apply(single, op)
    gate = Gate(batched)
    try:
        async with anyio.create_task_group() as tg:
            tg.start_soon(batched.upsert_chunks, [_chunk(1000, "held")])
            await gate.wait_started()
            for op in ops:
                tg.start_soon(_apply, batched, op)
                await _settle()
            gate.open()
    finally:
        gate.open()
        del batched._before_commit
    await batched.delete_chunks([1000])
    got = {c.id: c.payload for c in await batched.get_chunks(every)}
    want = {c.id: c.payload for c in await single.get_chunks(every)}
    assert got == want


class _Panic(BaseException):
    """Stands in for pyo3's PanicException, which is not an Exception."""


async def test_a_commit_raising_a_base_exception_fails_its_callers(store):
    real = store._upsert

    def panicking(chunks):
        if any(c.id == 2 for c in chunks):
            raise _Panic("invented panic")
        real(chunks)

    store._upsert = panicking  # type: ignore[method-assign]
    gate = Gate(store)
    errors: dict[str, BaseException | None] = {}

    async def run(name, call):
        try:
            await call
            errors[name] = None
        except Exception as exc:
            errors[name] = exc

    with anyio.fail_after(20):
        async with anyio.create_task_group() as tg:
            tg.start_soon(run, "a", store.upsert_chunks([_chunk(1, "d1")]))
            await gate.wait_started()
            # B and C share the second batch, whose commit panics.
            tg.start_soon(run, "b", store.upsert_chunks([_chunk(2, "d2")]))
            tg.start_soon(run, "c", store.upsert_chunks([_chunk(3, "d3")]))
            await _settle()
            gate.open()
        await store.upsert_chunks([_chunk(4, "d4")])  # the writer goes on
    assert errors["a"] is None
    for name in ("b", "c"):
        assert isinstance(errors[name], RuntimeError)
        assert isinstance(errors[name].__cause__, _Panic)
    assert await _ids(store) == {1, 4}


class _Gates:
    """Holds the first two Lance commits open, each until released."""

    def __init__(self, store: LanceVectorStore):
        self.commits = 0
        self.started = [threading.Event(), threading.Event()]
        self.release = [threading.Event(), threading.Event()]
        store._before_commit = self  # type: ignore[method-assign]

    def __call__(self, kind: str, operations: int) -> None:
        n, self.commits = self.commits, self.commits + 1
        if n < 2:
            self.started[n].set()
            if not self.release[n].wait(60):
                raise RuntimeError("gate never released")

    async def wait_started(self, n: int) -> None:
        with anyio.fail_after(30):
            await anyio.to_thread.run_sync(self.started[n].wait)


async def test_a_cancelled_write_is_not_left_in_the_queue(store):
    gates = _Gates(store)
    cancelled = anyio.CancelScope()

    async def cancellable():
        with cancelled:
            await store.upsert_chunks([_chunk(5, "d5")])

    async with anyio.create_task_group() as tg:
        tg.start_soon(store.upsert_chunks, [_chunk(1, "d1")])  # A
        await gates.wait_started(0)
        tg.start_soon(store.upsert_chunks, [_chunk(2, "d2")])  # B
        tg.start_soon(store.upsert_chunks, [_chunk(3, "d3")])  # C
        await _settle()
        gates.release[0].set()
        # B (or C) commits B and C together; E queues and is cancelled.
        await gates.wait_started(1)
        tg.start_soon(cancellable)  # E
        await _settle()
        cancelled.cancel()
        await _settle()
        gates.release[1].set()
    # No further write: E's operation must still have been committed.
    assert await _ids(store) == {1, 2, 3, 5}


# --- the combined cleanup delete of a document write (Deck card #2825) --------


def _cleanup(doc: str) -> Op:
    selection = cleanup_selection(
        SimpleNamespace(doc_id=doc, doc_type="file", user_id="alice"),
        kept_chunks=2,
        drop_image=True,
    )
    return Op(
        DELETE,
        ("filter", selection),
        rows=1,
        docs=doc_scope(selection) or frozenset(),
        doc_scoped=True,
    )


def _upsert_op(i: int, doc: str) -> Op:
    key = encode_id(i)
    return Op(
        UPSERT,
        [],
        rows=1,
        ids=frozenset({key}),
        docs=frozenset({doc}),
        id_docs={key: doc},
    )


def test_doc_scope_of_an_or():
    assert doc_scope(Or((Eq("doc_id", "a"), And((Eq("doc_id", "b"), Eq("x", 1)))))) == {
        "a",
        "b",
    }
    assert doc_scope(Or((Eq("doc_id", "a"), Eq("user_id", "alice")))) is None
    assert doc_scope(Or(())) is None
    assert doc_scope(_cleanup("a").args[1]) == {"a"}


def test_plan_groups_cleanup_deletes_and_keeps_document_order():
    a, b = _cleanup("A"), _cleanup("B")
    assert not a.barrier and a.doc_scoped
    assert plan([a, b]) == [(DELETE, [a, b])]
    up_a, up_b = _upsert_op(1, "A"), _upsert_op(2, "B")
    groups = plan([up_a, up_b, a, b])
    assert groups == [(UPSERT, [up_a, up_b]), (DELETE, [a, b])]
    # A scanner placeholder upsert for A after A's cleanup lands after it.
    ph = _upsert_op(3, "A")
    groups = plan([a, ph])
    assert groups == [(DELETE, [a]), (UPSERT, [ph])]
    # An id-delete of an unknown document keeps its order too.
    blind = Op(DELETE, ("ids", frozenset({"x"})), rows=1, ids=frozenset({"x"}))
    later = _upsert_op(4, "B")
    assert plan([a, blind, later])[:2] == [(DELETE, [a]), (DELETE, [blind])]


async def test_two_document_writes_share_one_commit_per_kind(store):
    """The upserts of two documents queued behind a running commit share
    one Lance commit, and their cleanup deletes queued the same way share
    one more."""
    docs = {"d1": 10, "d2": 20}
    await store.upsert_chunks(
        [
            _chunk(base + 5, d, doc_type="file", chunk_index=5)
            for d, base in docs.items()
        ]
    )
    gate = Gate(store)
    async with anyio.create_task_group() as tg:
        tg.start_soon(store.upsert_chunks, [_chunk(1000, "held")])
        await gate.wait_started()
        for d, base in docs.items():
            tg.start_soon(
                store.upsert_chunks,
                [_chunk(base + k, d, doc_type="file", chunk_index=k) for k in range(2)],
            )
        await _settle()
        gate.open()
    assert [(k, n) for k, n, _ in gate.commits[1:]] == [("upsert", 2)]

    gate = Gate(store)
    async with anyio.create_task_group() as tg:
        tg.start_soon(store.upsert_chunks, [_chunk(1001, "held")])
        await gate.wait_started()
        for d in docs:
            tg.start_soon(store.delete_where, _cleanup(d).args[1])
        await _settle()
        gate.open()
    assert [(k, n) for k, n, _ in gate.commits[1:]] == [("delete", 2)]
    assert await _ids(store) == {10, 11, 20, 21, 1000, 1001}
