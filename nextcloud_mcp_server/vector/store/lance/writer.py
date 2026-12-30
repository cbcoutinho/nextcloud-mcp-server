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
from collections.abc import Callable
from typing import Any

import anyio
import anyio.to_thread

from nextcloud_mcp_server.vector.store.types import And, AnyOf, Eq, Filter, Or

logger = logging.getLogger(__name__)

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
    # Written in the commit thread, read in the loop once the thread joined.
    done: bool = False
    error: BaseException | None = None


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


def take_batch(queue: list[Op], max_rows: int) -> list[Op]:
    """Pop the next batch: queued operations in arrival order up to
    ``max_rows`` rows. A single larger operation forms a batch of its own."""
    batch: list[Op] = []
    rows = 0
    while queue:
        op = queue[0]
        if batch and (rows + op.rows > max_rows or op.rows > max_rows):
            break
        batch.append(queue.pop(0))
        rows += op.rows
        if rows >= max_rows:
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
    """

    def __init__(
        self, commit: Callable[[list[Op]], None], max_rows: Callable[[], int]
    ) -> None:
        self._commit = commit
        self._max_rows = max_rows
        self.lock = anyio.Lock()
        self._queue: list[Op] = []
        self._tick: anyio.Event | None = None
        # Called after each batch that committed (the upkeep trigger).
        self.on_commit: Callable[[], None] | None = None

    def _awaited(self) -> bool:
        """Whether a queued operation has a live caller to drive it."""
        return any(op.waiter for op in self._queue)

    def _wake(self) -> None:
        tick, self._tick = self._tick, None
        if tick is not None:
            tick.set()

    async def exclusive(self, fn: Callable[..., Any], *args: Any) -> Any:
        """Run ``fn`` in a worker thread with no batch committing."""
        try:
            async with self.lock:
                return await anyio.to_thread.run_sync(fn, *args)
        finally:
            self._wake()

    async def submit(self, op: Op) -> None:
        """Queue ``op`` and return once every commit holding it succeeded.

        Cancelling the caller does not take ``op`` out of the queue: it is
        committed all the same."""
        op.waiter = True
        self._queue.append(op)
        try:
            while not op.done:
                if self.lock.locked():
                    if self._tick is None:
                        self._tick = anyio.Event()
                    await self._tick.wait()
                    continue
                op.waiter = False
                with anyio.CancelScope(shield=True):
                    await self._drive(op)
        except BaseException:
            op.waiter = False
            # A cancelled waiter whose queue nobody else will drive.
            if self._queue and not self.lock.locked() and not self._awaited():
                with anyio.CancelScope(shield=True):
                    await self._drive(None)
            raise
        finally:
            op.waiter = False
        if op.error is not None:
            raise op.error

    def _committed(self) -> None:
        """Call ``on_commit`` (it only wakes the upkeep; never waits)."""
        if self.on_commit is None:
            return
        try:
            self.on_commit()
        except Exception:  # noqa: BLE001 -- a hook never fails a write
            logger.warning("Lance writer: on_commit hook failed", exc_info=True)

    async def _drive(self, own: Op | None) -> None:
        """Commit batches until ``own`` is done and a queued operation has
        a live caller to take over, or the queue is empty. An operation
        whose caller has left (cancelled) or whose caller is done is never
        left behind in the queue."""
        self.lock.acquire_nowait()
        try:
            while self._queue:
                batch = take_batch(self._queue, self._max_rows())
                try:
                    await anyio.to_thread.run_sync(self._commit, batch)
                except BaseException as exc:  # the commit marks its own errors
                    # Whatever it raised, every operation taken leaves done.
                    err = as_error(exc)
                    for op in batch:
                        if not op.done:
                            op.error, op.done = err, True
                else:
                    self._committed()
                if (own is None or own.done) and self._awaited():
                    break
        finally:
            self.lock.release()
            self._wake()
