"""``iter_chunks`` for test doubles that fake ``list_chunks``.

Pages the double's ``list_chunks`` the way the Qdrant store does, so a fake
written for paging also serves callers that moved to ``iter_chunks``.
"""

from collections.abc import AsyncGenerator, Awaitable, Callable
from typing import Any


def iter_chunks_over(
    list_chunks: Callable[..., Awaitable[Any]],
) -> Callable[..., AsyncGenerator[list[Any], None]]:
    """An ``iter_chunks(filter, *, fields, with_vectors, batch_size)`` that
    yields each non-empty page of ``list_chunks``."""

    async def iter_chunks(
        filter=None, *, fields=None, with_vectors=False, batch_size=1024
    ) -> AsyncGenerator[list[Any], None]:
        cursor = None
        while True:
            page = await list_chunks(
                filter, cursor, batch_size, with_vectors=with_vectors, fields=fields
            )
            if page.chunks:
                yield page.chunks
            cursor = page.next_cursor
            if cursor is None:
                return

    return iter_chunks
