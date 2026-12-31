"""The Lance store's batching writer (ADR-047 §8 "Batched writes").

One writer per store and process. A write call checks its input, queues one
:class:`Op` and waits. A caller that finds no commit running takes the
queue, commits it in a worker thread and wakes the others: no background
task outlives a call, so the writer works when the store is used from
several event loops in turn.

The planning here is pure: :func:`take_batch` cuts a batch from the queue
under the row limit and :func:`plan` orders its operations into commit
groups that give the same rows as applying them one by one.
"""

from __future__ import annotations

import dataclasses
import logging
import threading
import time
from collections.abc import Callable
from typing import Any

import anyio
import anyio.lowlevel
import anyio.to_thread
from opentelemetry import context as otel_context
from opentelemetry import trace
from opentelemetry.trace import Link, Status, StatusCode

from nextcloud_mcp_server.observability import tracing
from nextcloud_mcp_server.observability.metrics import (
    vector_store_batches_total,
    vector_store_write_queue_rows,
    vector_store_write_wait_seconds,
)
from nextcloud_mcp_server.vector import write_pacing
from nextcloud_mcp_server.vector.store.types import And, AnyOf, Eq, Filter, Or

logger = logging.getLogger(__name__)

STORE_LABEL = "lance"

# Why a batch committed (mcp_vector_store_batches_total{reason}).
BATCH_MIN_ROWS = "min_rows"
BATCH_MAX_WAIT = "max_wait"
# A held batch re-checks its rules at least this often: a document that
# leaves flight without a write (it fails, is skipped or is deferred) or
# starts to wait for a prepare slot wakes no one, and the in-flight count
# is a plain per-process number, safe to read from any event loop.
HOLD_RECHECK_SECONDS = 0.25
BATCH_ALL_WAITING = "all_waiting"
BATCH_UNMARKED = "unmarked"
BATCH_CANCELLED = "cancelled"

# Kinds of operation, and of commit group: one group holds one kind.
UPSERT = "upsert"
DELETE = "delete"
UPDATE = "update"
METADATA = "metadata"


@dataclasses.dataclass(eq=False)
class Op:
    """One queued store operation and what it names (the order rules)."""

    kind: str
    args: Any
    rows: int
    # Encoded chunk ids the operation names.
    ids: frozenset[str] = frozenset()
    # doc_ids the operation names: an upsert's own, or a document scope.
    docs: frozenset[str] = frozenset()
    # Upsert only: id -> doc_id of its rows.
    id_docs: dict[str, str] = dataclasses.field(default_factory=dict)
    # Selects by a document scope (it cannot see which ids that holds).
    doc_scoped: bool = False
    # May span documents: nothing moves across it.
    barrier: bool = False
    # A live caller waits for it (cleared when that caller drives or leaves).
    waiter: bool = False
    # Made inside an ingest document job (write_pacing): may wait for more.
    may_wait: bool = dataclasses.field(default_factory=write_pacing.may_wait)
    # Its caller was cancelled while it was queued: it waits no further.
    cancelled: bool = False
    # The writer's clock when it was queued.
    arrived: float = 0.0
    # Written in the commit thread, read in the loop once the thread joined.
    done: bool = False
    error: BaseException | None = None
    # Tracing (docs/observability.md "Vector store spans"): the caller's
    # context, and its open ``queue_wait`` or ``commit_wait`` span.
    trace_ctx: Any = None
    span: Any = None
    # Ops it follows (a document's cleanup delete follows its upserts,
    # ADR-047 §8): it is not committed when any of them failed.
    follows: tuple["Op", ...] = ()


def _span_error(span: Any, exc: BaseException) -> None:
    """Mark ``span`` failed with the exception type only: a Lance error can
    quote the delete predicate, which holds ids."""
    span.set_status(Status(StatusCode.ERROR, type(exc).__name__))


def _start_queue_wait(op: Op) -> None:
    tracer = tracing.get_tracer()
    if tracer is None:
        return
    if op.trace_ctx is None:
        op.trace_ctx = otel_context.get_current()
    op.span = tracer.start_span(
        "vector_store.lance.queue_wait",
        context=op.trace_ctx,
        attributes={"vector_store.backend": STORE_LABEL},
        start_time=time.time_ns(),
    )


def _start_batch(batch: list[Op], reason: str) -> Any:
    """The shared batch span (a root span of its own trace), and each op's
    ``queue_wait`` ended and ``commit_wait`` started at the same instant."""
    tracer = tracing.get_tracer()
    if tracer is None:
        return None
    docs: set[str] = set()
    for op in batch:
        docs |= op.docs
    now = time.time_ns()
    span = tracer.start_span(
        "vector_store.lance.batch",
        context=otel_context.Context(),
        attributes={
            "vector_store.backend": STORE_LABEL,
            "vector_store.batch.reason": reason,
            "vector_store.operations": len(batch),
            "vector_store.documents": len(docs),
            "vector_store.rows": sum(op.rows for op in batch),
        },
        start_time=now,
    )
    link = Link(span.get_span_context())
    for op in batch:
        if op.span is None:
            continue
        op.span.set_attribute("vector_store.batch.reason", reason)
        op.span.end(end_time=now)
        op.span = tracer.start_span(
            "vector_store.lance.commit_wait",
            context=op.trace_ctx,
            attributes={"vector_store.backend": STORE_LABEL},
            links=[link],
            start_time=now,
        )
    return span


def _end_op(op: Op) -> None:
    span, op.span = op.span, None
    if span is None:
        return
    if op.error is not None:
        _span_error(span, op.error)
    else:
        span.set_status(Status(StatusCode.OK))
    span.end()


def _end_batch(span: Any, batch: list[Op]) -> None:
    if span is None:
        return
    errors = [op.error for op in batch if op.error is not None]
    if errors:
        _span_error(span, errors[0])
    else:
        span.set_status(Status(StatusCode.OK))
    span.end()


def as_error(exc: BaseException) -> Exception:
    """``exc`` as an ordinary exception for the callers: a commit can raise
    a ``BaseException`` that is not an ``Exception`` (a Rust panic reaches
    Python as pyo3's ``PanicException``), which ``except Exception``
    handlers would miss."""
    if isinstance(exc, Exception):
        return exc
    err = RuntimeError(f"Lance commit failed: {exc!r}")
    err.__cause__ = exc
    return err


def doc_scope(node: Filter) -> frozenset[str] | None:
    """The doc_ids a filter is limited to, or None when it can span
    documents: a top-level ``Eq``/``AnyOf`` on ``doc_id``, alone or as a
    child of an ``And``. An ``Or`` is limited to the union of its children's
    scopes when every child has one (a document write's cleanup delete,
    ADR-047 §8); with an unscoped child it can span documents."""
    if isinstance(node, Or):
        children = [doc_scope(child) for child in node.children]
        scoped = [c for c in children if c is not None]
        if not children or len(scoped) < len(children):
            return None
        return frozenset().union(*scoped)
    nodes = node.children if isinstance(node, And) else (node,)
    scopes = []
    for child in nodes:
        if isinstance(child, Eq) and child.field == "doc_id":
            scopes.append(frozenset({str(child.value)}))
        elif isinstance(child, AnyOf) and child.field == "doc_id":
            scopes.append(frozenset(str(v) for v in child.values))
    if not scopes:
        return None
    return frozenset.intersection(*scopes)


def _resolved(op: Op, known: dict[str, str]) -> tuple[frozenset[str], bool]:
    """The documents ``op`` names, and whether it names ids whose document
    the batch cannot see (an id belongs to one doc_id for good, so an upsert
    of the same batch shows it)."""
    if op.kind == UPSERT or not op.ids:
        return op.docs, False
    if all(i in known for i in op.ids):
        return op.docs | {known[i] for i in op.ids}, False
    return op.docs, True


def conflicts(a: Op, b: Op, known: dict[str, str]) -> bool:
    """Whether ``a`` and ``b`` must keep their arrival order."""
    if a.barrier or b.barrier:
        return True
    if a.ids & b.ids:
        return True
    a_docs, a_blind = _resolved(a, known)
    b_docs, b_blind = _resolved(b, known)
    if a_docs & b_docs:
        return True
    # Ids of an unseen document against a document scope may overlap.
    return (a_blind and b.doc_scoped) or (b_blind and a.doc_scoped)


def _paired(op: Op, batch: list[Op], max_rows: int) -> bool:
    """Whether ``op`` is a delete that follows an op of ``batch`` (a
    document's cleanup delete after its last upsert), which joins the batch
    even over ``max_rows``. A batch of one op above ``max_rows`` stays
    alone."""
    if op.kind != DELETE or not op.follows:
        return False
    if len(batch) == 1 and batch[0].rows > max_rows:
        return False
    return any(f is b for f in op.follows for b in batch)


def take_batch(queue: list[Op], max_rows: int) -> list[Op]:
    """Pop the next batch: queued operations in arrival order up to
    ``max_rows`` rows. A single larger operation forms a batch of its own.
    A delete that follows an op of the batch is taken with it, even when
    that puts the batch over ``max_rows`` (by its one row)."""
    batch: list[Op] = []
    rows = 0
    while queue:
        op = queue[0]
        if (
            batch
            and (rows + op.rows > max_rows or op.rows > max_rows)
            and not _paired(op, batch, max_rows)
        ):
            break
        batch.append(queue.pop(0))
        rows += op.rows
        if rows >= max_rows and not (queue and _paired(queue[0], batch, max_rows)):
            break
    return batch


def plan(batch: list[Op]) -> list[tuple[str, list[Op]]]:
    """Commit groups for ``batch``, in commit order.

    Each operation joins the first group of its kind after the last group
    that holds an earlier operation it conflicts with, else opens a new
    group at the end. Operations in one group never conflict, so each
    group equals applying its operations in any order, and the groups in
    order equal applying the batch one by one. A metadata write has a group
    of its own.
    """
    known: dict[str, str] = {}
    for op in batch:
        known.update(op.id_docs)
    groups: list[tuple[str, list[Op]]] = []
    where: dict[int, int] = {}  # id(op) -> group index
    for i, op in enumerate(batch):
        after = -1
        for earlier in batch[:i]:
            if conflicts(earlier, op, known):
                after = max(after, where[id(earlier)])
        target = None
        if op.kind != METADATA:
            for g in range(after + 1, len(groups)):
                if groups[g][0] == op.kind:
                    target = g
                    break
        if target is None:
            groups.append((op.kind, []))
            target = len(groups) - 1
        groups[target][1].append(op)
        where[id(op)] = target
    return groups


class Writer:
    """The queue of one store, driven by its callers.

    ``commit`` runs in a worker thread with one batch and marks each
    operation done (or failed) as its commit returns. ``lock`` is held
    while a batch commits; ``ensure_ready`` takes it too (and creates the
    indexes inside it), so it runs alone.

    Waiting (``max_wait`` above 0): a batch whose queued operations all
    may wait (:mod:`~nextcloud_mcp_server.vector.write_pacing`) commits once
    its rows reach ``min_rows``, its oldest operation has waited
    ``max_wait`` seconds, or every document in flight in this process is
    already queued. An operation that may not wait ends the wait at once.
    ``queue_max_rows`` bounds the queued rows: an operation that may wait
    and would exceed it waits before it is queued (alone it is always
    admitted into an empty queue).

    Admission order: callers that may wait are admitted in the order they
    arrive. While one waits for room, every later one waits behind it, even
    when it would fit; the head goes in when its rows fit or the queue is
    empty. ``submit`` and ``submit_many`` share this order, and a group of
    ``submit_many`` is admitted as a whole. Ops that may not wait, and
    every op without ``queue_max_rows``, go in at once and take no place in
    the order. A caller cancelled while it waits gives up its place.
    """

    def __init__(
        self,
        commit: Callable[[list[Op]], None],
        max_rows: Callable[[], int],
        *,
        max_wait: Callable[[], float] = lambda: 0.0,
        min_rows: Callable[[], int] = lambda: 1,
        queue_max_rows: Callable[[], int | None] = lambda: None,
        in_flight: Callable[[], int] = write_pacing.in_flight,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        self._commit = commit
        self._max_rows = max_rows
        self._max_wait = max_wait
        self._min_rows = min_rows
        self._queue_max_rows = queue_max_rows
        self._in_flight = in_flight
        self._clock = clock
        self.lock = anyio.Lock()
        self._queue: list[Op] = []
        # Callers waiting for admission, in arrival order (one token each).
        self._admission: list[object] = []
        self._tick: anyio.Event | None = None
        # The thread of the loop whose callers last submitted (the driver).
        self._driver: int | None = None
        # Called after each batch that committed (the upkeep trigger).
        self.on_commit: Callable[[], None] | None = None

    def _awaited(self) -> bool:
        """Whether a queued operation has a live caller to drive it."""
        return any(op.waiter for op in self._queue)

    def _wake(self) -> None:
        tick, self._tick = self._tick, None
        if tick is not None:
            tick.set()

    async def _next_tick(self, timeout: float | None = None) -> None:
        """Wait until the writer wakes (an op arrives, a commit ends), or
        for at most ``timeout`` seconds."""
        if self._tick is None:
            self._tick = anyio.Event()
        tick = self._tick
        if timeout is None:
            await tick.wait()
            return
        with anyio.move_on_after(timeout):
            await tick.wait()

    def queued_rows(self) -> int:
        return sum(op.rows for op in self._queue)

    def _set_gauge(self) -> None:
        vector_store_write_queue_rows.labels(store=STORE_LABEL).set(self.queued_rows())

    def hold(self) -> tuple[str | None, float]:
        """Why the queue commits now (a batch reason), or None and the
        seconds it may still wait."""
        max_wait = self._max_wait()
        if not self._queue:
            return BATCH_UNMARKED, 0.0
        if any(op.cancelled for op in self._queue):
            return BATCH_CANCELLED, 0.0
        if max_wait <= 0 or not all(op.may_wait for op in self._queue):
            return BATCH_UNMARKED, 0.0
        if self.queued_rows() >= self._min_rows():
            return BATCH_MIN_ROWS, 0.0
        waited = self._clock() - min(op.arrived for op in self._queue)
        if waited >= max_wait:
            return BATCH_MAX_WAIT, 0.0
        queued_docs: set[str] = set()
        for op in self._queue:
            queued_docs |= op.docs
        if self._in_flight() <= len(queued_docs):
            return BATCH_ALL_WAITING, 0.0
        return None, max_wait - waited

    def queued_ops(self) -> int:
        return len(self._queue)

    def check_driver(self) -> None:
        """Raise unless called on the thread whose loop drives this writer.

        ``lock`` is an ``anyio.Lock``: taken from another event loop it
        would not hold back this loop's batches."""
        driver = self._driver
        if driver is not None and driver != threading.get_ident():
            raise RuntimeError(
                "the Lance writer is driven by another event loop's thread"
            )

    async def exclusive(self, fn: Callable[..., Any], *args: Any) -> Any:
        """Run ``fn`` in a worker thread with no batch committing."""
        try:
            async with self.lock:
                return await anyio.to_thread.run_sync(fn, *args)
        finally:
            self._wake()

    async def _admit(self, ops: list[Op]) -> None:
        """Wait, for ops that may wait, until the queue has room for all
        of them, behind every caller that arrived earlier and still waits."""
        limit = self._queue_max_rows()
        if limit is None or not all(op.may_wait for op in ops):
            return
        rows = sum(op.rows for op in ops)

        def room() -> bool:
            return not self._queue or self.queued_rows() + rows <= limit

        if not self._admission and room():
            return
        token = object()
        self._admission.append(token)
        try:
            while not (self._admission[0] is token and room()):
                await self._next_tick()
        finally:
            self._admission.remove(token)
            # The next caller in line may go on now.
            self._wake()

    async def submit(self, op: Op) -> None:
        """Queue ``op`` and return once every commit holding it succeeded.

        Cancelling the caller does not take a queued ``op`` out of the
        queue: it is committed all the same, without waiting further."""
        await self.submit_many([op])
        if op.error is not None:
            raise op.error

    async def submit_many(self, ops: list[Op]) -> None:
        """Queue ``ops`` together and return once every one is done.

        They are admitted as one (their rows summed against
        ``queue_max_rows``) and appended with no await in between, so no
        other caller's op lands between them. A failed op keeps its
        ``error``; nothing is raised for it. Cancelling the caller marks
        every op not done ``cancelled``: they are committed all the same."""
        if not ops:
            return
        self._driver = threading.get_ident()
        await self._admit(ops)
        now = self._clock()
        for op in ops:
            op.waiter = True
            op.arrived = now
            _start_queue_wait(op)
            self._queue.append(op)
        self._set_gauge()
        self._wake()
        # Batches pop in arrival order: the last op done means all are.
        last = ops[-1]
        try:
            if all(op.may_wait for op in ops) and self._max_wait() > 0:
                # Let documents that are starting reach the writer before
                # the queue is counted against the documents in flight.
                await anyio.lowlevel.checkpoint()
            while not last.done:
                if self.lock.locked():
                    await self._next_tick()
                    continue
                reason, wait = self.hold()
                if reason is None:
                    await self._next_tick(min(wait, HOLD_RECHECK_SECONDS))
                    continue
                for op in ops:
                    op.waiter = False
                with anyio.CancelScope(shield=True):
                    await self._drive(last, reason)
        except BaseException:
            cancelled = False
            for op in ops:
                op.waiter = False
                if not op.done:
                    # Its wait ends: whoever drives next commits it at once.
                    op.cancelled = True
                    cancelled = True
            if cancelled:
                self._wake()
            # A cancelled waiter whose queue nobody else will drive.
            if self._queue and not self.lock.locked() and not self._awaited():
                with anyio.CancelScope(shield=True):
                    await self._drive(None, BATCH_CANCELLED)
            raise
        finally:
            for op in ops:
                op.waiter = False
                if op.done:
                    _end_op(op)

    def _committed(self) -> None:
        """Call ``on_commit`` (it only wakes the upkeep; never waits)."""
        if self.on_commit is None:
            return
        try:
            self.on_commit()
        except Exception:  # noqa: BLE001 -- a hook never fails a write
            logger.warning("Lance writer: on_commit hook failed", exc_info=True)

    def _observe(self, batch: list[Op], reason: str) -> None:
        now = self._clock()
        vector_store_batches_total.labels(store=STORE_LABEL, reason=reason).inc()
        wait = vector_store_write_wait_seconds.labels(store=STORE_LABEL)
        for op in batch:
            wait.observe(max(0.0, now - op.arrived))
        self._set_gauge()

    async def _drive(self, own: Op | None, reason: str) -> None:
        """Commit batches until ``own`` is done and a queued operation has
        a live caller to take over, or the queue is empty. An operation
        whose caller has left (cancelled) or whose caller is done is never
        left behind in the queue."""
        self.lock.acquire_nowait()
        try:
            while self._queue:
                batch = take_batch(self._queue, self._max_rows())
                self._observe(batch, reason)
                span = _start_batch(batch, reason)
                try:
                    # The worker thread runs in a copy of this context, so
                    # the store's commit spans are children of the batch.
                    with trace.use_span(
                        span or trace.INVALID_SPAN,
                        record_exception=False,
                        set_status_on_exception=False,
                    ):
                        await anyio.to_thread.run_sync(self._commit, batch)
                except BaseException as exc:  # the commit marks its own errors
                    # Whatever it raised, every operation taken leaves done.
                    err = as_error(exc)
                    for op in batch:
                        if not op.done:
                            op.error, op.done = err, True
                else:
                    self._committed()
                finally:
                    _end_batch(span, batch)
                    # An op whose caller left is ended here; the others end
                    # in their own ``submit``.
                    for op in batch:
                        if not op.waiter and op.cancelled:
                            _end_op(op)
                if (own is None or own.done) and self._awaited():
                    break
        finally:
            self.lock.release()
            self._wake()
