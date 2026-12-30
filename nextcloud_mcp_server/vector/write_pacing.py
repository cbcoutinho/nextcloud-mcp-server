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
from collections.abc import Iterator
from contextvars import ContextVar

_marked: ContextVar[bool] = ContextVar("vector_write_may_wait", default=False)
_in_flight = 0


@contextlib.contextmanager
def document_in_flight() -> Iterator[None]:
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
