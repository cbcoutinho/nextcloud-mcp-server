"""EXCLUDED_TAGS / ALLOWED_TAGS on Collectives pages at index and query time.

Covers search verification, chunk-context expansion and the processor. The tag
lookups run for real against a WebDAV stand-in; every name and path is
invented.
"""

from types import SimpleNamespace
from unittest.mock import AsyncMock

import anyio
import pytest

from nextcloud_mcp_server.search import verification
from nextcloud_mcp_server.search.algorithms import SearchResult
from nextcloud_mcp_server.search.verification import (
    PagePolicyOutcome,
    _verify_collective_pages,
    verify_search_results,
)
from nextcloud_mcp_server.vector.collective_content import (
    CollectivePageDenied,
    CollectivePagePolicyUnavailable,
    fetch_collective_page,
)

pytestmark = pytest.mark.unit

TE = "nextcloud_mcp_server.server.tag_exclusion"
COLLECTIVE_ID = 9
DENIED_ID, OPEN_ID = 12, 13
DENIED_FOLDER = "Collectives/Team/Restricted"


def _page(page_id: int, folder: str) -> dict:
    return {
        "id": page_id,
        "title": f"Page {page_id}",
        "fileName": f"Page {page_id}.md",
        "filePath": folder,
        "collectivePath": "Collectives/Team",
        "parentId": 0,
        "timestamp": 1700000000,
        "size": 4,
    }


PAGES = {DENIED_ID: _page(DENIED_ID, "Restricted"), OPEN_ID: _page(OPEN_ID, "Open")}
TAGGED_ID = 14  # in an open folder, carrying the excluded name as a Collectives tag
EXCLUDED_TAG_ID, OTHER_TAG_ID = 7, 9
COLLECTIVE_TAGS = [
    {"id": EXCLUDED_TAG_ID, "collectiveId": COLLECTIVE_ID, "name": "no-ai"},
    {"id": OTHER_TAG_ID, "collectiveId": COLLECTIVE_ID, "name": "misc"},
]
TAGGED_PAGES = {
    **PAGES,
    OPEN_ID: {**PAGES[OPEN_ID], "tags": [OTHER_TAG_ID]},
    TAGGED_ID: {**_page(TAGGED_ID, "Open"), "tags": [EXCLUDED_TAG_ID]},
}


def _result(page_id: int) -> SearchResult:
    return SearchResult(
        id=str(page_id),
        doc_type="collective_page",
        title=f"Page {page_id}",
        excerpt="...",
        score=0.9,
        metadata={"collective_id": COLLECTIVE_ID},
    )


@pytest.fixture
def tag_lookup() -> SimpleNamespace:
    """System-tag state: the excluded tag sits on DENIED_FOLDER."""
    return SimpleNamespace(fails=False)


@pytest.fixture
def client(tag_lookup) -> SimpleNamespace:
    async def get_tag_by_name(name: str) -> dict | None:
        if tag_lookup.fails:
            raise RuntimeError("systemtags unavailable")
        return {"id": 1}

    async def get_files_by_tag(tag_id: int) -> list[dict]:
        return [{"path": DENIED_FOLDER, "is_directory": True}]

    return SimpleNamespace(
        username="alice",
        collectives=SimpleNamespace(
            get_pages=AsyncMock(return_value=list(PAGES.values())),
            get_page=AsyncMock(side_effect=lambda _c, page_id: PAGES[page_id]),
            get_tags=AsyncMock(return_value=COLLECTIVE_TAGS),
        ),
        webdav=SimpleNamespace(
            get_tag_by_name=AsyncMock(side_effect=get_tag_by_name),
            get_files_by_tag=AsyncMock(side_effect=get_files_by_tag),
            read_file=AsyncMock(return_value=(b"Body", None, "e")),
        ),
    )


@pytest.fixture
def excluded(mocker):
    mocker.patch(
        f"{TE}.get_settings",
        return_value=SimpleNamespace(excluded_tags="no-ai", allowed_tags=""),
    )


@pytest.fixture
def allowlist(mocker):
    mocker.patch(
        f"{TE}.get_settings",
        return_value=SimpleNamespace(excluded_tags="", allowed_tags="ai-ok"),
    )


@pytest.fixture
def evictions(mocker) -> SimpleNamespace:
    return SimpleNamespace(
        shared=mocker.patch.object(
            verification, "evict_document_for_all_readers", AsyncMock()
        ),
        released=mocker.patch.object(
            verification, "delete_document_points", AsyncMock()
        ),
    )


# --- verification ---


async def test_verifier_records_a_denied_page(client, excluded):
    outcome = PagePolicyOutcome()

    kept = await _verify_collective_pages(
        client,
        [_result(DENIED_ID), _result(OPEN_ID)],
        anyio.Semaphore(5),
        outcome=outcome,
    )

    assert kept == {str(OPEN_ID)}
    assert outcome.denied == {str(DENIED_ID)}


async def test_search_drops_a_denied_page_and_evicts_it_for_all_readers(
    client, excluded, evictions
):
    kept, dropped = await verify_search_results(
        client, [_result(DENIED_ID), _result(OPEN_ID)], max_concurrent=5
    )

    assert [r.id for r in kept] == [str(OPEN_ID)]
    assert dropped == 1
    evictions.shared.assert_awaited_once_with(str(DENIED_ID), "collective_page")
    evictions.released.assert_not_awaited()


async def test_search_withholds_every_page_without_eviction_when_the_policy_fails(
    client, allowlist, tag_lookup, evictions
):
    tag_lookup.fails = True

    kept, dropped = await verify_search_results(
        client, [_result(DENIED_ID), _result(OPEN_ID)], max_concurrent=5
    )

    assert kept == []
    assert dropped == 0
    evictions.shared.assert_not_awaited()
    evictions.released.assert_not_awaited()


async def test_search_without_tag_settings_makes_no_tag_request(client, evictions):
    kept, _ = await verify_search_results(
        client, [_result(DENIED_ID), _result(OPEN_ID)], max_concurrent=5
    )

    assert {r.id for r in kept} == {str(DENIED_ID), str(OPEN_ID)}
    client.webdav.get_tag_by_name.assert_not_awaited()


# --- chunk-context expansion ---


async def test_fetch_refuses_a_denied_page_before_reading(client, excluded):
    with pytest.raises(CollectivePageDenied):
        await fetch_collective_page(client, COLLECTIVE_ID, DENIED_ID)  # type: ignore[arg-type]

    client.webdav.read_file.assert_not_awaited()


async def test_context_expansion_returns_no_text_for_a_denied_page(
    client, excluded, mocker
):
    from nextcloud_mcp_server.search import context

    mocker.patch.object(
        context, "_get_collective_id_from_qdrant", AsyncMock(return_value=COLLECTIVE_ID)
    )

    text = await context.fetch_document_text(
        client,  # type: ignore[arg-type]
        str(DENIED_ID),
        "collective_page",
        "alice",
    )

    assert text is None
    client.webdav.read_file.assert_not_awaited()


# --- processor ---


@pytest.mark.parametrize(
    "page_id",
    [DENIED_ID, TAGGED_ID],
    ids=["excluded-system-tag", "excluded-collectives-tag"],
)
async def test_processor_skips_and_evicts_a_denied_page(
    client, excluded, mocker, page_id
):
    client.collectives.get_page.side_effect = lambda _c, pid: TAGGED_PAGES[pid]
    from nextcloud_mcp_server.vector import processor
    from nextcloud_mcp_server.vector.scanner import DocumentTask

    mocker.patch.object(processor, "get_qdrant_client", AsyncMock())
    mocker.patch.object(processor, "allowed_doc_types", AsyncMock(return_value=None))
    mocker.patch.object(
        processor, "resolve_collective_id", AsyncMock(return_value=COLLECTIVE_ID)
    )
    evict = mocker.patch.object(
        processor, "evict_document_for_all_readers", AsyncMock()
    )
    embed = mocker.patch.object(processor, "get_provider")
    skipped = mocker.patch.object(processor, "record_vector_sync_processing")
    task = DocumentTask(
        user_id="alice",
        doc_id=str(page_id),
        doc_type="collective_page",
        operation="index",
        modified_at=0,  # skips the shared-version claim, which needs Qdrant
        metadata={"collective_id": COLLECTIVE_ID},
    )

    await processor.process_document(task, client, max_retries=1)  # type: ignore[arg-type]

    client.webdav.read_file.assert_not_awaited()
    embed.assert_not_called()
    evict.assert_awaited_once_with(str(page_id), "collective_page")
    assert skipped.call_args.args[1] == "skipped"


# --- Collectives tags: the second source of a page's tags ---


@pytest.fixture
def tagged(client) -> SimpleNamespace:
    """Pages carrying Collectives tags; TAGGED_ID has the excluded name."""
    client.collectives.get_pages.return_value = list(TAGGED_PAGES.values())
    client.collectives.get_page.side_effect = lambda _c, page_id: TAGGED_PAGES[page_id]
    return client


async def test_search_drops_a_page_with_an_excluded_collectives_tag(
    tagged, excluded, evictions
):
    kept, dropped = await verify_search_results(
        tagged, [_result(TAGGED_ID), _result(OPEN_ID)], max_concurrent=5
    )

    assert [r.id for r in kept] == [str(OPEN_ID)]
    assert dropped == 1
    evictions.shared.assert_awaited_once_with(str(TAGGED_ID), "collective_page")
    evictions.released.assert_not_awaited()
    tagged.collectives.get_tags.assert_awaited_once_with(COLLECTIVE_ID)


async def test_search_withholds_pages_without_eviction_when_the_tag_list_fails(
    tagged, excluded, evictions
):
    tagged.collectives.get_tags.side_effect = RuntimeError("tags unavailable")

    kept, dropped = await verify_search_results(
        tagged, [_result(TAGGED_ID), _result(OPEN_ID)], max_concurrent=5
    )

    assert kept == []
    assert dropped == 0
    evictions.shared.assert_not_awaited()
    evictions.released.assert_not_awaited()


async def test_search_without_tag_settings_fetches_no_tag_list(tagged, evictions):
    kept, _ = await verify_search_results(
        tagged, [_result(TAGGED_ID), _result(OPEN_ID)], max_concurrent=5
    )

    assert {r.id for r in kept} == {str(TAGGED_ID), str(OPEN_ID)}
    tagged.collectives.get_tags.assert_not_awaited()


async def test_fetch_refuses_a_page_with_an_excluded_collectives_tag(tagged, excluded):
    with pytest.raises(CollectivePageDenied):
        await fetch_collective_page(tagged, COLLECTIVE_ID, TAGGED_ID)  # type: ignore[arg-type]

    tagged.webdav.read_file.assert_not_awaited()


async def test_fetch_reads_nothing_when_the_tag_list_fails(tagged, excluded):
    tagged.collectives.get_tags.side_effect = RuntimeError("tags unavailable")

    with pytest.raises(CollectivePagePolicyUnavailable):
        await fetch_collective_page(tagged, COLLECTIVE_ID, OPEN_ID)  # type: ignore[arg-type]

    tagged.webdav.read_file.assert_not_awaited()


async def test_context_expansion_returns_no_text_for_a_collectives_tagged_page(
    tagged, excluded, mocker
):
    from nextcloud_mcp_server.search import context

    mocker.patch.object(
        context, "_get_collective_id_from_qdrant", AsyncMock(return_value=COLLECTIVE_ID)
    )

    text = await context.fetch_document_text(
        tagged,  # type: ignore[arg-type]
        str(TAGGED_ID),
        "collective_page",
        "alice",
    )

    assert text is None
    tagged.webdav.read_file.assert_not_awaited()
