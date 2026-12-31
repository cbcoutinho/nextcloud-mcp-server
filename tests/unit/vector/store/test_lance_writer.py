"""The Lance store's batching writer (ADR-047 §8 "Batched writes").

A slow fake commit holds a commit open: ``_before_commit`` runs in the
commit thread before each Lance commit, and the gate blocks there until the
test releases it. All data is invented.
"""

import functools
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
    Writer,
    doc_scope,
    plan,
    take_batch,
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


# --- one wait per document: write_document and submit_many (Deck card #2921) --


def _doc_chunk(i: int, doc: str, k: int, version: str = "v1", **payload):
    return _chunk(
        i,
        doc,
        doc_type="file",
        chunk_index=k,
        excerpt=f"{version} {k}",
        **payload,
    )


def _doc_cleanup(doc: str, kept: int):
    return cleanup_selection(
        SimpleNamespace(doc_id=doc, doc_type="file", user_id="alice"),
        kept_chunks=kept,
        drop_image=False,
    )


def _op(rows: int, kind: str = UPSERT, **kwargs) -> Op:
    kwargs.setdefault("may_wait", True)
    return Op(kind, None, rows=rows, **kwargs)


def test_take_batch_keeps_a_documents_delete_with_its_last_upsert():
    first, last = _op(3), _op(2)
    delete = _op(1, DELETE, follows=(first, last))
    other = _op(1)
    queue = [first, last, delete, other]
    # The upserts fill the batch to exactly max_rows: the delete joins it.
    assert take_batch(queue, 5) == [first, last, delete]
    assert queue == [other]
    # An upsert above max_rows still forms a batch of its own.
    big = _op(10)
    big_delete = _op(1, DELETE, follows=(big,))
    queue = [big, big_delete]
    assert take_batch(queue, 5) == [big]
    assert take_batch(queue, 5) == [big_delete]


async def test_a_document_that_fits_is_written_in_one_batch(store):
    await store.upsert_chunks([_doc_chunk(105, "d1", 5)])
    gate = Gate(store, hold=False)
    writer = store._writer
    batches: list[list[str]] = []
    observe = writer._observe
    groups: list[int] = []
    submit_many = writer.submit_many

    def counted_observe(batch, reason):
        batches.append([op.kind for op in batch])
        observe(batch, reason)

    async def counted_submit_many(ops):
        groups.append(len(ops))
        await submit_many(ops)

    writer._observe = counted_observe  # type: ignore[method-assign]
    writer.submit_many = counted_submit_many  # type: ignore[method-assign]
    before = sum(
        _sample("mcp_vector_store_batches_total", store="lance", reason=r)
        for r in ("unmarked", "min_rows", "max_wait", "all_waiting", "cancelled")
    )
    result = await store.write_document(
        [[_doc_chunk(100 + k, "d1", k) for k in range(2)]], _doc_cleanup("d1", 2)
    )
    after = sum(
        _sample("mcp_vector_store_batches_total", store="lance", reason=r)
        for r in ("unmarked", "min_rows", "max_wait", "all_waiting", "cancelled")
    )
    assert result.delete == "done"
    assert batches == [[UPSERT, DELETE]]
    assert groups == [2]
    assert after == before + 1
    assert [k for k, _, _ in gate.commits] == ["upsert", "delete"]
    assert await _ids(store) == {100, 101}


async def test_a_failed_upsert_stops_its_delete_in_the_same_batch(store):
    await store.upsert_chunks([_doc_chunk(105, "d1", 5)])
    with pytest.raises(Exception) as caught:
        await store.write_document([[_wrong_size(100)]], _doc_cleanup("d1", 1))
    assert not isinstance(caught.value, AssertionError)
    # The delete would have removed chunk 5: it was not committed.
    assert await _ids(store) == {105}


async def test_a_failed_upsert_in_its_own_batch_stops_the_next_batchs_delete(store):
    store.write_batch_max_rows = 2
    await store.upsert_chunks([_doc_chunk(105, "d1", 5)])
    gate = Gate(store, hold=False)
    big = [_doc_chunk(100, "d1", 0), _wrong_size(101), _doc_chunk(102, "d1", 2)]
    with pytest.raises(Exception) as caught:
        await store.write_document([big], _doc_cleanup("d1", 3))
    assert not isinstance(caught.value, AssertionError)
    assert "delete" not in [k for k, _, _ in gate.commits]
    assert 105 in await _ids(store)


async def test_a_split_upsert_whose_document_half_fails_stops_its_delete(store):
    await store.upsert_chunks([_doc_chunk(105, "d1", 5)])
    gate = Gate(store)
    outcome: dict[str, BaseException] = {}

    async def bad_write():
        try:
            await store.write_document([[_wrong_size(100)]], _doc_cleanup("d1", 1))
        except Exception as exc:  # noqa: BLE001 -- recorded for the assert
            outcome["d1"] = exc

    async with anyio.create_task_group() as tg:
        tg.start_soon(store.upsert_chunks, [_chunk(1000, "held")])
        await gate.wait_started()
        tg.start_soon(store.upsert_chunks, [_doc_chunk(200, "d2", 0)])
        await _settle()
        tg.start_soon(bad_write)
        await _settle()
        gate.open()
    assert "d1" in outcome
    # The other document's half committed; d1's delete did not.
    assert await _ids(store) == {105, 200, 1000}
    assert "delete" not in [k for k, _, _ in gate.commits]


async def test_two_versions_written_at_once_leave_the_last_queued(store):
    def version(name: str, n: int):
        return [[_doc_chunk(100 + k, "d1", k, version=name) for k in range(n)]]

    for order in (("a", "b"), ("b", "a")):
        sizes = {"a": 5, "b": 8}
        gate = Gate(store)
        async with anyio.create_task_group() as tg:
            tg.start_soon(store.upsert_chunks, [_chunk(1000, "held")])
            await gate.wait_started()
            for name in order:
                tg.start_soon(
                    store.write_document,
                    version(name, sizes[name]),
                    _doc_cleanup("d1", sizes[name]),
                )
                await _settle()
            gate.open()
        last = order[-1]
        chunks = await store.get_chunks([100 + k for k in range(10)])
        assert sorted(c.id for c in chunks) == [100 + k for k in range(sizes[last])]
        assert {c.payload["excerpt"].split()[0] for c in chunks} == {last}

    # Today's two awaited calls, forced into "upsert A, upsert B, delete A,
    # delete B", lose B's chunks from A's count on: the gap this closes.
    await store.upsert_chunks(version("a", 5)[0])
    await store.upsert_chunks(version("b", 8)[0])
    await store.delete_where(_doc_cleanup("d1", 5))
    await store.delete_where(_doc_cleanup("d1", 8))
    assert len(await store.get_chunks([100 + k for k in range(10)])) == 5


async def test_a_group_is_queued_together_and_admitted_as_a_whole(store):
    gate = Gate(store)
    writer = store._writer
    async with anyio.create_task_group() as tg:
        tg.start_soon(store.upsert_chunks, [_chunk(1000, "held")])
        await gate.wait_started()
        tg.start_soon(
            store.write_document,
            [[_doc_chunk(100, "d1", 0)], [_doc_chunk(101, "d1", 1)]],
            _doc_cleanup("d1", 2),
        )
        tg.start_soon(store.upsert_chunks, [_doc_chunk(102, "d1", 2)])
        await _settle()
        kinds = [(op.kind, op.rows) for op in writer._queue]
        gate.open()
    # The group's three ops are adjacent: the single upsert is not between.
    assert kinds in (
        [(UPSERT, 1), (UPSERT, 1), (DELETE, 1), (UPSERT, 1)],
        [(UPSERT, 1), (UPSERT, 1), (UPSERT, 1), (DELETE, 1)],
    )
    assert writer.queued_ops() == 0
    assert await _ids(store) == {100, 101, 102, 1000}


class _Held:
    """A bare writer whose commit records the ops and blocks until opened."""

    def __init__(self, limit: int | None = 100, max_rows: int = 10):
        self.committed: list[Op] = []
        self.started = threading.Event()
        self.release = threading.Event()
        self.writer = Writer(
            self.commit, lambda: max_rows, queue_max_rows=lambda: limit
        )

    def commit(self, batch: list[Op]) -> None:
        self.started.set()
        if not self.release.wait(60):
            raise RuntimeError("never released")
        for op in batch:
            self.committed.append(op)
            op.done = True

    async def wait_started(self) -> None:
        with anyio.fail_after(30):
            await anyio.to_thread.run_sync(self.started.wait)


def test_a_group_alone_is_admitted_into_an_empty_queue():
    held = _Held(limit=10)
    held.release.set()

    async def main():
        with anyio.fail_after(10):
            await held.writer.submit_many([_op(30), _op(30)])

    anyio.run(main)
    assert len(held.committed) == 2


async def _fill(held: _Held, tg) -> None:
    """One op committing (held), and 20 rows queued behind it."""
    tg.start_soon(held.writer.submit, _op(1))
    await held.wait_started()
    for _ in range(4):
        tg.start_soon(held.writer.submit, _op(5))
    await _settle()
    assert held.writer.queued_rows() == 20


async def test_admission_is_first_come_first_served():
    held = _Held()
    big = [_op(45), _op(45)]
    small_one, small_two = _op(5), _op(5)
    urgent = _op(5, may_wait=False)
    with anyio.fail_after(30):
        async with anyio.create_task_group() as tg:
            await _fill(held, tg)
            tg.start_soon(held.writer.submit_many, big)
            await _settle()
            # Each small op fits on its own, yet waits behind the group.
            tg.start_soon(held.writer.submit, small_one)
            await _settle()
            tg.start_soon(held.writer.submit_many, [small_two])
            await _settle()
            tg.start_soon(held.writer.submit, urgent)
            await _settle()
            queued = list(held.writer._queue)
            assert urgent in queued
            assert not any(op in queued for op in (*big, small_one, small_two))
            held.release.set()
    order = held.committed
    assert order.index(big[1]) < order.index(small_one) < order.index(small_two)
    assert held.writer.queued_ops() == 0


async def test_a_cancelled_waiting_group_gives_up_its_place():
    held = _Held()
    big = [_op(45), _op(45)]
    small_one, small_two = _op(5), _op(5)
    scope = anyio.CancelScope()

    async def waiting_group():
        with scope:
            await held.writer.submit_many(big)

    with anyio.fail_after(30):
        async with anyio.create_task_group() as tg:
            await _fill(held, tg)
            tg.start_soon(waiting_group)
            await _settle()
            tg.start_soon(held.writer.submit, small_one)
            await _settle()
            tg.start_soon(held.writer.submit, small_two)
            await _settle()
            scope.cancel()
            await _settle()
            queued = list(held.writer._queue)
            assert queued[-2:] == [small_one, small_two]
            held.release.set()
    assert not any(op in held.committed for op in big)
    assert not any(op.done for op in big)
    order = held.committed
    assert order.index(small_one) < order.index(small_two)
    assert held.writer.queued_ops() == 0


async def test_a_cancelled_group_is_committed_in_order(store):
    await store.upsert_chunks([_doc_chunk(105, "d1", 5)])
    gate = Gate(store)
    scope = anyio.CancelScope()

    async def cancellable():
        with scope:
            await store.write_document(
                [[_doc_chunk(100, "d1", 0)], [_doc_chunk(101, "d1", 1)]],
                _doc_cleanup("d1", 2),
            )

    async with anyio.create_task_group() as tg:
        tg.start_soon(store.upsert_chunks, [_chunk(1000, "held")])
        await gate.wait_started()
        tg.start_soon(cancellable)
        await _settle()
        scope.cancel()
        await _settle()
        gate.open()
    with anyio.fail_after(10):
        await store.upsert_chunks([_chunk(1001, "later")])
    kinds = [k for k, _, _ in gate.commits[1:]]
    assert kinds.index("upsert") < kinds.index("delete")
    assert await _ids(store) == {100, 101, 1000, 1001}
    assert store._writer.queued_ops() == 0


async def test_a_failed_cleanup_keeps_the_other_documents_rows(
    store, monkeypatch, caplog
):
    """A failed cleanup delete is logged and metered, not raised; another
    document of the same batch keeps its rows, and the document's next
    write removes the placeholder that stayed."""
    import logging

    from nextcloud_mcp_server.vector import processor

    # An invented placeholder row of d1, which d1's cleanup delete removes.
    await store.upsert_chunks([_doc_chunk(150, "d1", 0, is_placeholder=True)])
    task = SimpleNamespace(doc_id="d1", doc_type="file", user_id="alice")
    write = functools.partial(
        processor.write_document_points,
        store,
        task,
        [_doc_chunk(100, "d1", 0)],
        kept_chunks=1,
        content_type=None,
        image_written=True,
    )
    real_delete = store._delete_many

    def refused(ops):
        raise OSError("invented delete failure")

    monkeypatch.setattr(store, "_delete_many", refused)
    labels = {"operation": "delete", "status": "error"}
    before = REGISTRY.get_sample_value("mcp_qdrant_operations_total", labels) or 0.0
    gate = Gate(store)
    with caplog.at_level(logging.WARNING, logger=processor.logger.name):
        async with anyio.create_task_group() as tg:
            tg.start_soon(store.upsert_chunks, [_chunk(1000, "held")])
            await gate.wait_started()
            tg.start_soon(store.upsert_chunks, [_doc_chunk(200, "d2", 0)])
            tg.start_soon(write)
            await _settle()
            gate.open()
    after = REGISTRY.get_sample_value("mcp_qdrant_operations_total", labels) or 0.0
    assert after == before + 1
    warnings = [r for r in caplog.records if r.levelno == logging.WARNING]
    assert len(warnings) == 1
    assert await _ids(store) == {100, 150, 200, 1000}

    monkeypatch.setattr(store, "_delete_many", real_delete)
    await write()
    assert await _ids(store) == {100, 200, 1000}
