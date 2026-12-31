"""Store-call spans shared by every ``VectorStore`` (Deck #2891).

Each store decorates its protocol methods with :func:`store_call`, so a new
store gets the same ``vector_store.<operation>`` spans without any caller
changing. Callers only label a delete with :func:`delete_purpose`. A store
method that calls another one (``delete_documents`` → ``delete_where``)
opens one span, not two.

The spans carry the backend and counts only: no filter, id, path or
message. A failed call records the exception type in the status.
"""

from __future__ import annotations

import contextvars
import functools
from collections.abc import Awaitable, Callable, Generator
from contextlib import contextmanager
from typing import Any, ParamSpec, TypeVar

from opentelemetry.trace import Status, StatusCode

from nextcloud_mcp_server.observability import tracing

P = ParamSpec("P")
R = TypeVar("R")

DELETE_PURPOSES = frozenset({"cleanup", "marker", "placeholder", "image", "prune"})

_purpose: contextvars.ContextVar[str | None] = contextvars.ContextVar(
    "vector_store_delete_purpose", default=None
)
_in_call: contextvars.ContextVar[bool] = contextvars.ContextVar(
    "vector_store_in_call", default=False
)


def backend_name(store: Any) -> str:
    """The store's name for the ``vector_store.backend`` attribute: always
    a string, ``unknown`` when the store has none."""
    name = getattr(store, "name", None)
    return name if isinstance(name, str) else "unknown"


@contextmanager
def delete_purpose(purpose: str) -> Generator[None]:
    """Label the store deletes made inside with ``vector_store.purpose``."""
    if purpose not in DELETE_PURPOSES:
        raise ValueError(f"unknown delete purpose: {purpose!r}")
    token = _purpose.set(purpose)
    try:
        yield
    finally:
        _purpose.reset(token)


@contextmanager
def store_span(
    operation: str, store: Any, attributes: dict[str, Any] | None = None
) -> Generator[Any]:
    """One ``vector_store.<operation>`` span, a child of the current span."""
    tracer = tracing.get_tracer()
    if tracer is None or _in_call.get():
        yield None
        return
    token = _in_call.set(True)
    try:
        with tracer.start_as_current_span(
            f"vector_store.{operation}",
            record_exception=False,
            set_status_on_exception=False,
        ) as span:
            span.set_attribute("vector_store.backend", backend_name(store))
            if operation == "delete":
                span.set_attribute("vector_store.purpose", _purpose.get() or "other")
            for key, value in (attributes or {}).items():
                span.set_attribute(key, value)
            try:
                yield span
            except BaseException as exc:
                span.set_status(Status(StatusCode.ERROR, type(exc).__name__))
                raise
    finally:
        _in_call.reset(token)


def store_call(
    operation: str, *, search_kind: str | None = None
) -> Callable[[Callable[P, Awaitable[R]]], Callable[P, Awaitable[R]]]:
    """Decorate an async store method with its ``vector_store.<operation>``
    span."""
    attributes = {"vector_store.search.kind": search_kind} if search_kind else None

    def wrap(fn: Callable[P, Awaitable[R]]) -> Callable[P, Awaitable[R]]:
        @functools.wraps(fn)
        async def traced(*args: P.args, **kwargs: P.kwargs) -> R:
            with store_span(operation, args[0], attributes):
                return await fn(*args, **kwargs)

        return traced

    return wrap


def step_span(
    step: str,
) -> Callable[[Callable[P, Awaitable[R]]], Callable[P, Awaitable[R]]]:
    """Decorate an async domain step that makes store calls with a
    ``vector_sync.<step>`` span around them."""

    def wrap(fn: Callable[P, Awaitable[R]]) -> Callable[P, Awaitable[R]]:
        @functools.wraps(fn)
        async def traced(*args: P.args, **kwargs: P.kwargs) -> R:
            tracer = tracing.get_tracer()
            if tracer is None:
                return await fn(*args, **kwargs)
            with tracer.start_as_current_span(
                f"vector_sync.{step}",
                record_exception=False,
                set_status_on_exception=False,
            ) as span:
                try:
                    return await fn(*args, **kwargs)
                except BaseException as exc:
                    span.set_status(Status(StatusCode.ERROR, type(exc).__name__))
                    raise

        return traced

    return wrap
