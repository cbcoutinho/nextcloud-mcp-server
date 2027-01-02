"""Unit tests for the scanner's Qdrant scroll helpers.

The vector-sync scanner runs in-process inside the always-on per-tenant API
Pod, so its deletion-tracking scrolls must stay bounded by *page size* rather
than by the tenant's indexed-point count. An earlier version paginated the
fetch but accumulated every page into one returned list, which scaled peak RSS
with corpus size and OOMKilled the API Pod on a large tenant.
"""

from types import SimpleNamespace
from typing import Any

import pytest

from nextcloud_mcp_server.vector.scanner import _iter_all_points, _scroll_doc_ids
from nextcloud_mcp_server.vector.store import ChunkPage, Eq
from tests.unit.vector._iter_chunks import iter_chunks_over

pytestmark = pytest.mark.unit


def _point(doc_id: str | None) -> SimpleNamespace:
    """A ChunkRecord stand-in: only ``.payload`` is read by the helpers."""
    return SimpleNamespace(payload=None if doc_id is None else {"doc_id": doc_id})


def _paged_client(pages: list[list[Any]]) -> SimpleNamespace:
    """Fake VectorStore whose list_chunks() hands back one page per call.

    ``calls`` records every list_chunks() invocation so a test can assert how
    many round-trips happened at a given point in the consumption.
    """
    calls: list[dict[str, Any]] = []

    async def list_chunks(filter=None, cursor=None, limit=100, **kwargs: Any):
        calls.append({"filter": filter, "cursor": cursor, "limit": limit, **kwargs})
        index = cursor or 0
        next_cursor = index + 1 if index + 1 < len(pages) else None
        return ChunkPage(chunks=pages[index], next_cursor=next_cursor)

    return SimpleNamespace(
        list_chunks=list_chunks, iter_chunks=iter_chunks_over(list_chunks), calls=calls
    )


async def test_scroll_doc_ids_collects_every_page():
    client = _paged_client([[_point("a"), _point("b")], [_point("c")], [_point("d")]])

    doc_ids = await _scroll_doc_ids(
        client,  # ty: ignore[invalid-argument-type]
        scroll_filter=Eq("doc_type", "file"),
    )

    assert doc_ids == {"a", "b", "c", "d"}
    assert len(client.calls) == 3


async def test_scroll_doc_ids_skips_points_without_a_doc_id():
    client = _paged_client([[_point("a"), _point(None), SimpleNamespace(payload={})]])

    doc_ids = await _scroll_doc_ids(
        client,  # ty: ignore[invalid-argument-type]
        scroll_filter=Eq("doc_type", "file"),
    )

    assert doc_ids == {"a"}


async def test_iter_all_points_yields_before_fetching_later_pages():
    """Regression guard: the helper must stream, never accumulate.

    Consuming the first point may only have cost one round-trip. If someone
    re-introduces "fetch every page into a list, then return it", every page is
    fetched before the first point is yielded and this fails.
    """
    client = _paged_client([[_point("a")], [_point("b")], [_point("c")]])

    points = _iter_all_points(
        client,  # ty: ignore[invalid-argument-type]
        scroll_filter=Eq("doc_type", "file"),
        payload_fields=["doc_id"],
    )
    try:
        first = await anext(points)
        assert first.payload == {"doc_id": "a"}
        assert len(client.calls) == 1
    finally:
        await points.aclose()


async def test_iter_all_points_requests_the_configured_page_size():
    client = _paged_client([[_point("a")]])

    collected = [
        point.payload["doc_id"]
        async for point in _iter_all_points(
            client,  # ty: ignore[invalid-argument-type]
            scroll_filter=Eq("doc_type", "file"),
            payload_fields=["doc_id"],
            page_size=7,
        )
    ]

    assert collected == ["a"]
    assert client.calls[0]["limit"] == 7
    assert client.calls[0]["with_vectors"] is False
    assert client.calls[0]["fields"] == ["doc_id"]
