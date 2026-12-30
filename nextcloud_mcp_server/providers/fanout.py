"""Concurrent embedding sub-requests for one document on the indexing path.

A provider splits a document's chunk texts into batches. Without fan-out, each
document sends one batch at a time. With it, every document still keeps one
request of its own (which never waits for anything), and may run *extra*
requests side by side, each taking a slot of a process-wide
:class:`anyio.CapacityLimiter` sized by ``EMBEDDING_EXTRA_CONCURRENT_REQUESTS``.

- Slots are taken without waiting (``acquire_on_behalf_of_nowait``): when no
  slot is free the document simply carries on with its own request.
- A slot is taken together with an unstarted batch, so a document never holds
  more slots than it has batches nobody has started.
- Each request (the document's own and each slot's) keeps taking the next
  unstarted batch until none is left; a slot is released as soon as its request
  finds nothing left, and in a ``finally``.
- At most ``documents embedding at once + EMBEDDING_EXTRA_CONCURRENT_REQUESTS``
  embedding requests are in flight per process.

Search queries (``embed()`` / ``embed_with_usage()``) never come through here.
"""

from __future__ import annotations

import logging
from collections.abc import Awaitable, Callable, Sequence
from typing import TYPE_CHECKING, TypeVar, cast

import anyio
from anyio.abc import TaskGroup

from .. import config

if TYPE_CHECKING:
    from .base import Provider

logger = logging.getLogger(__name__)

B = TypeVar("B")
R = TypeVar("R")

_UNSET = object()
# _UNSET: not resolved yet; None: resolved to 0 (sequential); else the limiter.
_limiter: anyio.CapacityLimiter | None | object = _UNSET


def resolve_extra_concurrent_requests(provider: Provider) -> int:
    """The number of shared extra slots for ``provider``'s process.

    An explicit ``EMBEDDING_EXTRA_CONCURRENT_REQUESTS`` applies to every
    provider; unset, the provider's own default applies.
    """
    configured = getattr(
        config.get_settings(), "embedding_extra_concurrent_requests", None
    )
    if configured is None:
        return int(provider.DEFAULT_EXTRA_CONCURRENT_REQUESTS)
    return max(0, int(configured))


def get_extra_limiter(provider: Provider) -> anyio.CapacityLimiter | None:
    """The process-wide limiter for extra requests, created lazily.

    Returns ``None`` when the setting resolves to 0 (today's sequential path).
    Sized once per process: a change of the setting needs a restart.
    """
    global _limiter
    if _limiter is _UNSET:
        extra = resolve_extra_concurrent_requests(provider)
        _limiter = anyio.CapacityLimiter(extra) if extra > 0 else None
        logger.info("Embedding extra concurrent requests per process: %d", extra)
    return cast("anyio.CapacityLimiter | None", _limiter)


def reset_extra_limiter() -> None:
    """Forget the shared limiter (tests), like ``reset_provider()``."""
    global _limiter
    _limiter = _UNSET


async def fan_out(
    batches: Sequence[B],
    request: Callable[[B], Awaitable[R]],
    limiter: anyio.CapacityLimiter | None,
) -> list[R]:
    """Run ``request`` over ``batches``; return the results in batch order.

    With ``limiter`` ``None`` (or one batch) this is a plain sequential loop.
    When a batch fails, the other batches are cancelled, their slots released,
    and the failed batch's own exception is raised (not an ``ExceptionGroup``).
    """
    n = len(batches)
    if limiter is None or n <= 1:
        return [await request(batch) for batch in batches]

    results: list[R | None] = [None] * n
    next_index = 0
    first_error: BaseException | None = None

    def claim() -> int | None:
        nonlocal next_index
        if next_index >= n:
            return None
        index = next_index
        next_index += 1
        return index

    async def run(index: int) -> None:
        nonlocal first_error
        try:
            results[index] = await request(batches[index])
        except BaseException as exc:
            if first_error is None and not isinstance(
                exc, anyio.get_cancelled_exc_class()
            ):
                first_error = exc
            raise

    def top_up(tg: TaskGroup) -> None:
        while next_index < n:
            token = object()
            try:
                limiter.acquire_on_behalf_of_nowait(token)
            except anyio.WouldBlock:
                return
            index = claim()
            assert index is not None  # checked by the loop condition
            tg.start_soon(slot_worker, token, index, tg)

    async def slot_worker(token: object, index: int, tg: TaskGroup) -> None:
        try:
            current: int | None = index
            while current is not None:
                await run(current)
                top_up(tg)
                current = claim()
        finally:
            limiter.release_on_behalf_of(token)

    async def own_worker(tg: TaskGroup) -> None:
        current = claim()
        top_up(tg)
        while current is not None:
            await run(current)
            top_up(tg)
            current = claim()

    try:
        async with anyio.create_task_group() as tg:
            tg.start_soon(own_worker, tg)
    except BaseExceptionGroup:
        if first_error is not None:
            raise first_error from None
        raise
    return cast("list[R]", results)
