"""Collectives pages at search time: access check, text, metadata and links."""

from types import SimpleNamespace
from unittest.mock import AsyncMock

import anyio
import httpx2
import pytest
from qdrant_client.models import ScoredPoint

from nextcloud_mcp_server.links import page_url
from nextcloud_mcp_server.search.algorithms import (
    SearchResult,
    build_search_result_from_point,
)
from nextcloud_mcp_server.search.verification import _verify_collective_pages
from nextcloud_mcp_server.server.semantic import _to_semantic_results
from nextcloud_mcp_server.vector.collective_content import (
    collective_page_text,
    fetch_collective_page,
)

pytestmark = pytest.mark.unit


def _result(page_id: int, collective_id: int | None = 9) -> SearchResult:
    metadata = {} if collective_id is None else {"collective_id": collective_id}
    return SearchResult(
        id=str(page_id),
        doc_type="collective_page",
        title=f"Page {page_id}",
        excerpt="...",
        score=0.9,
        metadata=metadata,
    )


def _http_error(status: int) -> httpx2.HTTPStatusError:
    request = httpx2.Request("GET", "http://nc/x")
    return httpx2.HTTPStatusError(
        str(status), request=request, response=httpx2.Response(status, request=request)
    )


def _client(get_pages) -> SimpleNamespace:
    return SimpleNamespace(
        collectives=SimpleNamespace(get_pages=AsyncMock(side_effect=get_pages)),
        username="alice",
    )


# --- verify-on-read ---


async def test_verifier_keeps_live_pages_and_drops_missing_and_trashed():
    async def get_pages(collective_id):
        return [{"id": 1}, {"id": 2, "trashTimestamp": 1700000000}]

    client = _client(get_pages)

    kept = await _verify_collective_pages(
        client, [_result(1), _result(2), _result(3)], anyio.Semaphore(5)
    )

    assert kept == {"1"}


async def test_verifier_keeps_pages_for_a_read_only_member():
    """The page listing is the only access signal: a member who can read the
    collective but not edit it keeps its pages."""

    async def get_pages(collective_id):
        return [{"id": 1}]

    client = _client(get_pages)
    client.username = "bob"
    client.collectives.get_collectives = AsyncMock(
        return_value=[{"id": 9, "canEdit": False, "level": 1}]
    )

    kept = await _verify_collective_pages(client, [_result(1)], anyio.Semaphore(5))

    assert kept == {"1"}
    client.collectives.get_pages.assert_awaited_once_with(9)


async def test_verifier_lists_each_collective_once():
    async def get_pages(collective_id):
        return [{"id": 1}, {"id": 2}] if collective_id == 9 else [{"id": 5}]

    client = _client(get_pages)

    kept = await _verify_collective_pages(
        client,
        [_result(1), _result(2), _result(5, collective_id=4)],
        anyio.Semaphore(5),
    )

    assert kept == {"1", "2", "5"}
    assert client.collectives.get_pages.await_count == 2


@pytest.mark.parametrize("status", [403, 404])
async def test_verifier_drops_pages_of_a_collective_the_user_left(status):
    async def get_pages(collective_id):
        raise _http_error(status)

    kept = await _verify_collective_pages(
        _client(get_pages), [_result(1)], anyio.Semaphore(5)
    )

    assert kept == set()


@pytest.mark.parametrize("error", [_http_error(503), RuntimeError("boom")])
async def test_verifier_keeps_pages_on_a_transient_error(error):
    async def get_pages(collective_id):
        raise error

    kept = await _verify_collective_pages(
        _client(get_pages), [_result(1)], anyio.Semaphore(5)
    )

    assert kept == {"1"}


async def test_verifier_keeps_a_result_it_cannot_check():
    """No collective_id means no way to ask Collectives, so keep it."""

    async def get_pages(collective_id):
        raise AssertionError("must not be called")

    kept = await _verify_collective_pages(
        _client(get_pages), [_result(1, collective_id=None)], anyio.Semaphore(5)
    )

    assert kept == {"1"}


# --- page text ---


def test_page_text_is_title_then_body():
    assert collective_page_text("Plan", "## Steps") == "Plan\n\n## Steps"
    assert collective_page_text("Empty", "") == "Empty"


async def test_fetch_reads_the_page_file():
    webdav = SimpleNamespace(read_file=AsyncMock(return_value=(b"Body", None, "e")))
    collectives = SimpleNamespace(
        get_page=AsyncMock(
            return_value={
                "id": 12,
                "title": "Plan",
                "fileName": "Plan.md",
                "filePath": "Sub",
                "collectivePath": "Collectives/Team",
                "parentId": 1,
                "timestamp": 1700000000,
                "size": 4,
            }
        )
    )
    client = SimpleNamespace(collectives=collectives, webdav=webdav)

    page, text = await fetch_collective_page(client, 9, 12)  # type: ignore[arg-type]

    collectives.get_page.assert_awaited_once_with(9, 12)
    webdav.read_file.assert_awaited_once_with("Collectives/Team/Sub/Plan.md")
    assert (page.title, text) == ("Plan", "Plan\n\nBody")


async def test_context_text_matches_the_indexed_text(mocker):
    """Chunk context rebuilds the same text the processor embedded."""
    from nextcloud_mcp_server.search import context

    mocker.patch.object(
        context, "_get_collective_id_from_qdrant", AsyncMock(return_value=9)
    )
    fetch = mocker.patch.object(
        context,
        "fetch_collective_page",
        AsyncMock(return_value=(None, "Plan\n\nBody")),
    )

    text = await context.fetch_document_text(
        SimpleNamespace(),
        "12",
        "collective_page",
        "alice",  # type: ignore[arg-type]
    )

    assert text == "Plan\n\nBody"
    fetch.assert_awaited_once()
    assert fetch.await_args.args[1:] == (9, 12)


async def test_context_without_indexed_collective_returns_none(mocker):
    from nextcloud_mcp_server.search import context

    mocker.patch.object(
        context, "_get_collective_id_from_qdrant", AsyncMock(return_value=None)
    )

    text = await context.fetch_document_text(
        SimpleNamespace(),
        "12",
        "collective_page",
        "alice",  # type: ignore[arg-type]
    )

    assert text is None


@pytest.mark.parametrize("metadata", [None, {}, {"collective_id": "x"}])
async def test_processor_refuses_a_page_task_without_a_collective(metadata):
    """The malformed task fails before any request is made."""
    from contextlib import AsyncExitStack

    from nextcloud_mcp_server.vector.processor import _index_document_inner
    from nextcloud_mcp_server.vector.scanner import DocumentTask

    client = SimpleNamespace(collectives=SimpleNamespace(get_page=AsyncMock()))
    task = DocumentTask(
        user_id="alice",
        doc_id="12",
        doc_type="collective_page",
        operation="index",
        modified_at=0,  # 0 skips the shared-version claim, which needs Qdrant
        metadata=metadata,
    )

    async with AsyncExitStack() as stack:
        with pytest.raises(ValueError, match="Invalid collective_page task"):
            await _index_document_inner(
                task,
                client,
                None,
                tier=None,
                exit_stack=stack,  # type: ignore[arg-type]
            )
    client.collectives.get_page.assert_not_awaited()


# --- result metadata and links ---


def test_search_result_carries_the_collective_id():
    point = ScoredPoint(
        id=1,
        version=0,
        score=0.5,
        payload={
            "doc_id": "12",
            "doc_type": "collective_page",
            "title": "Plan",
            "collective_id": 9,
        },
    )

    result = build_search_result_from_point(point)

    assert result is not None
    assert result.metadata["collective_id"] == 9


def test_page_url():
    base = "https://cloud.example.org"
    assert page_url(base, 9, 12) == (
        "https://cloud.example.org/index.php/apps/collectives/c-9/p-12"
    )
    assert page_url(base, 9, 12, pretty_urls=True) == (
        "https://cloud.example.org/apps/collectives/c-9/p-12"
    )
    assert page_url(None, 9, 12) is None
    assert page_url(base, None, 12) is None


def test_semantic_result_links_to_the_page_only_for_pages():
    page = _result(12)
    page.chunk_start_offset, page.chunk_end_offset = 0, 10
    note = SearchResult(
        id="7", doc_type="note", title="n", excerpt="", score=0.5, metadata={}
    )

    page_out, note_out = _to_semantic_results(
        [page, note],
        browser_base="https://cloud.example.org",
        fusion="rrf",
        algorithm="hybrid",
        rerank_model=None,
    )

    assert page_out.app_url == (
        "https://cloud.example.org/index.php/apps/collectives/c-9/p-12"
    )
    # The Astrolabe chunk link carries the collective for its access recheck.
    assert page_out.url is not None and "collective_id=9" in page_out.url
    assert note_out.app_url is None
