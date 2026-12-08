"""Placing a webhook Collectives page in its collective (Deck card #2239).

The chain is task metadata, then the page's indexed points, then the user's
collectives from the API (cached per user). An unplaceable page is dropped by
the processor with a warning and left to the scanner.
"""

import logging

import pytest

from nextcloud_mcp_server.vector import collective_resolver, processor
from nextcloud_mcp_server.vector.scanner import DocumentTask

pytestmark = pytest.mark.unit


@pytest.fixture(autouse=True)
def _fresh_cache():
    collective_resolver.clear_collective_lookup_cache()
    yield
    collective_resolver.clear_collective_lookup_cache()


@pytest.fixture
def qdrant_lookup(mocker):
    return mocker.patch.object(
        collective_resolver,
        "_get_collective_id_from_qdrant",
        mocker.AsyncMock(return_value=None),
    )


@pytest.fixture
def nc_client(mocker):
    client = mocker.MagicMock()
    client.collectives.get_collectives = mocker.AsyncMock(
        return_value=[{"id": 3, "name": "Field Guide"}, {"id": 4, "name": "Recipes"}]
    )
    pages = {3: [{"id": 100}, {"id": 101}], 4: [{"id": 200}]}
    client.collectives.get_pages = mocker.AsyncMock(side_effect=lambda cid: pages[cid])
    return client


async def test_metadata_wins_without_any_lookup(nc_client, qdrant_lookup):
    got = await collective_resolver.resolve_collective_id(
        nc_client, "alice", "101", {"collective_id": 9}
    )

    assert got == 9
    qdrant_lookup.assert_not_called()
    nc_client.collectives.get_collectives.assert_not_called()


async def test_index_lookup_is_used_before_the_api(nc_client, qdrant_lookup):
    qdrant_lookup.return_value = 3

    got = await collective_resolver.resolve_collective_id(
        nc_client, "alice", "101", None
    )

    assert got == 3
    qdrant_lookup.assert_awaited_once_with("101")
    nc_client.collectives.get_collectives.assert_not_called()


async def test_api_lookup_places_the_page_and_is_cached_per_user(
    nc_client, qdrant_lookup
):
    first = await collective_resolver.resolve_collective_id(
        nc_client, "alice", "200", None
    )
    second = await collective_resolver.resolve_collective_id(
        nc_client, "alice", "100", {}
    )

    assert (first, second) == (4, 3)
    # The second page came from the cached map: one listing for both.
    assert nc_client.collectives.get_collectives.await_count == 1

    await collective_resolver.resolve_collective_id(nc_client, "bob", "100", None)
    assert nc_client.collectives.get_collectives.await_count == 2


async def test_cache_expires_after_the_ttl(nc_client, qdrant_lookup, mocker):
    clock = mocker.patch.object(collective_resolver.time, "monotonic")
    clock.return_value = 1000.0
    await collective_resolver.resolve_collective_id(nc_client, "alice", "100", None)

    clock.return_value = 1000.0 + collective_resolver.COLLECTIVE_LOOKUP_TTL_SECONDS
    await collective_resolver.resolve_collective_id(nc_client, "alice", "100", None)

    assert nc_client.collectives.get_collectives.await_count == 2


async def test_unknown_page_in_a_fresh_map_does_not_refetch(
    nc_client, qdrant_lookup, mocker
):
    clock = mocker.patch.object(collective_resolver.time, "monotonic")
    clock.return_value = 1000.0
    await collective_resolver.resolve_collective_id(nc_client, "alice", "100", None)

    got = await collective_resolver.resolve_collective_id(
        nc_client, "alice", "999", None
    )

    assert got is None
    assert nc_client.collectives.get_collectives.await_count == 1


async def test_page_newer_than_the_map_is_found_by_a_refresh(
    nc_client, qdrant_lookup, mocker
):
    clock = mocker.patch.object(collective_resolver.time, "monotonic")
    clock.return_value = 1000.0
    await collective_resolver.resolve_collective_id(nc_client, "alice", "100", None)

    pages = {3: [{"id": 100}, {"id": 102}], 4: []}
    nc_client.collectives.get_pages.side_effect = lambda cid: pages[cid]
    clock.return_value = 1010.0
    got = await collective_resolver.resolve_collective_id(
        nc_client, "alice", "102", None
    )

    assert got == 3


async def test_unreadable_collective_does_not_hide_the_others(nc_client, qdrant_lookup):
    async def pages(cid):
        if cid == 3:
            raise RuntimeError("forbidden")
        return [{"id": 200}]

    nc_client.collectives.get_pages.side_effect = pages

    got = await collective_resolver.resolve_collective_id(
        nc_client, "alice", "200", None
    )

    assert got == 4


async def test_api_failure_resolves_to_none(nc_client, qdrant_lookup):
    nc_client.collectives.get_collectives.side_effect = RuntimeError("down")

    got = await collective_resolver.resolve_collective_id(
        nc_client, "alice", "100", None
    )

    assert got is None


@pytest.mark.parametrize("bad", [0, -1, "x", True, None, ""])
def test_invalid_metadata_id_is_ignored(bad):
    assert collective_resolver.collective_id_from_metadata({"collective_id": bad}) is (
        None
    )


def _page_task(metadata=None) -> DocumentTask:
    return DocumentTask(
        user_id="alice",
        doc_id="101",
        doc_type="collective_page",
        operation="index",
        modified_at=0,
        metadata=metadata,
    )


@pytest.fixture
def process_env(mocker):
    mocker.patch.object(
        processor,
        "get_qdrant_client",
        mocker.AsyncMock(return_value=mocker.MagicMock()),
    )
    mocker.patch.object(
        processor, "allowed_doc_types", mocker.AsyncMock(return_value=None)
    )
    return mocker.patch.object(processor, "_index_document", return_value=None)


async def test_processor_fills_in_the_resolved_collective(
    process_env, nc_client, qdrant_lookup
):
    task = _page_task()

    await processor.process_document(task, nc_client, max_retries=1)

    process_env.assert_awaited_once()
    indexed = process_env.await_args.args[0]
    assert indexed.metadata == {"collective_id": 3}


async def test_processor_drops_an_unplaceable_page_with_one_warning(
    process_env, nc_client, qdrant_lookup, mocker, caplog
):
    rec = mocker.patch.object(processor, "record_ingest_dropped")
    task = _page_task()
    task.doc_id = "999"

    with caplog.at_level(logging.WARNING, logger=processor.logger.name):
        await processor.process_document(task, nc_client, max_retries=1)

    process_env.assert_not_called()
    rec.assert_called_once_with("collective_unresolved")
    warnings = [r for r in caplog.records if r.levelno == logging.WARNING]
    assert len(warnings) == 1
    assert "collective_page_999" in warnings[0].getMessage()
