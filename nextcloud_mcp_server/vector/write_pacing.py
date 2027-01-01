"""Writes that may wait (ADR-047 §8 "Batched writes").

An ingest document job runs its pipeline inside :func:`document_in_flight`.
Store writes made there carry a "may wait" marker: the Lance writer may hold
them back, within a bound, so that the writes of several documents share one
commit. Writes made anywhere else (the scanner, the API server, the
``vector-store`` commands) carry no marker and commit as before.

The in-flight count is per process, as the Lance writer is: the writer
compares it with the documents already queued, so a batch never waits for a
document that is not on its way.
"""

from __future__ import annotations

import contextlib
import random
from collections.abc import AsyncGenerator, Callable, Generator
from contextvars import ContextVar

import anyio

_marked: ContextVar[bool] = ContextVar("vector_write_may_wait", default=False)
_in_flight = 0


@contextlib.contextmanager
def document_in_flight() -> Generator[None]:
    """Mark the store writes of the enclosed document job as "may wait"
    and count the job as in flight until it ends."""
    global _in_flight
    token = _marked.set(True)
    _in_flight += 1
    try:
        yield
    finally:
        _in_flight -= 1
        _marked.reset(token)


def may_wait() -> bool:
    """Whether the current context's store writes may wait."""
    return _marked.get()


def in_flight() -> int:
    """Document jobs of this process between their start and end."""
    return _in_flight


# --- prepare slots (INGEST_PREPARE_SLOTS) ------------------------------------

# Deferral delay of a job that got no prepare slot: fixed plus a random
# jitter, so waiting jobs do not all return at once.
PREPARE_RETRY_FIXED_SECONDS = 30
PREPARE_RETRY_JITTER_SECONDS = 30


class PrepareBusy(Exception):
    """A document job got no prepare slot within INGEST_PREPARE_WAIT_SECONDS.

    A control-flow signal, not a failure: the retry strategy re-runs the job
    on its own queue after ``retry_in`` seconds, so a job that only waits
    leaves ``doing`` and is never reclaimed by the time-in-``doing`` sweep.
    It is raised before the job's first fetch or store write."""

    def __init__(self, retry_in: int) -> None:
        super().__init__(f"no prepare slot; retry in {retry_in}s")
        self.retry_in = retry_in


_limiter: anyio.CapacityLimiter | None = None
_limiter_slots: int | None = None
_release: ContextVar[Callable[[], None] | None] = ContextVar(
    "vector_prepare_release", default=None
)


def _prepare_limiter(slots: int) -> anyio.CapacityLimiter:
    global _limiter, _limiter_slots
    if _limiter is None or _limiter_slots != slots:
        _limiter, _limiter_slots = anyio.CapacityLimiter(slots), slots
    return _limiter


def prepare_retry_in() -> int:
    return PREPARE_RETRY_FIXED_SECONDS + random.randint(  # noqa: S311 -- jitter
        0, PREPARE_RETRY_JITTER_SECONDS
    )


@contextlib.asynccontextmanager
async def prepare_slot(slots: int | None, wait_seconds: float) -> AsyncGenerator[None]:
    """Hold one of ``slots`` prepare slots of this process around a
    document's preparation; ``None`` means no limit. A job waiting for a
    slot does not count as in flight. With no slot within ``wait_seconds``
    it raises :class:`PrepareBusy`. :func:`release_prepare_slot` gives the
    slot back early, before the store writes."""
    global _in_flight
    from nextcloud_mcp_server.observability.tracing import (  # noqa: PLC0415
        trace_operation,
    )

    if slots is None:
        with trace_operation(
            "vector_sync.prepare_slot_wait",
            {"vector_sync.prepare_slot.outcome": "unlimited"},
        ):
            pass
        yield
        return
    limiter = _prepare_limiter(slots)
    holder = object()
    counted = _marked.get()
    if counted:
        _in_flight -= 1
    with trace_operation(
        "vector_sync.prepare_slot_wait", {"vector_sync.prepare_slot.slots": slots}
    ) as span:
        try:
            with anyio.move_on_after(wait_seconds) as scope:
                await limiter.acquire_on_behalf_of(holder)
        finally:
            if counted:
                _in_flight += 1
        if span is not None:
            span.set_attribute(
                "vector_sync.prepare_slot.outcome",
                "deferred" if scope.cancelled_caught else "acquired",
            )
    if scope.cancelled_caught:
        from nextcloud_mcp_server.observability.metrics import (  # noqa: PLC0415
            ingest_prepare_deferrals_total,
        )

        ingest_prepare_deferrals_total.inc()
        raise PrepareBusy(prepare_retry_in())
    held = [True]

    def release() -> None:
        if held[0]:
            held[0] = False
            limiter.release_on_behalf_of(holder)

    token = _release.set(release)
    try:
        yield
    finally:
        _release.reset(token)
        release()


def release_prepare_slot() -> None:
    """Give the current job's prepare slot back (its preparation is done)."""
    release = _release.get()
    if release is not None:
        release()
