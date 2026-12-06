"""Scanning Collectives pages into the shared-text index.

A page id is its markdown file's id, global to the instance and readable by
every member of the collective, so ``collective_page`` is a shared text type
like ``deck_card``. These tests reuse the in-memory Qdrant harness from
``test_shared_text_dedup`` so the real claim/release filters run.
"""

from __future__ import annotations

from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from nextcloud_mcp_server.vector import scanner as scanner_mod
from nextcloud_mcp_server.vector.scanner import scan_collective_pages
from tests.unit.vector.test_shared_text_dedup import (  # noqa: F401 (fixture)
    ALICE,
    BOB,
    _Env,
    env,
)

pytestmark = pytest.mark.unit

PAGE_ID = "501"  # the harness's visible_to() looks this id up
COLLECTIVE_ID = 9


class _PageEnv(_Env):
    """The harness with one collective holding one page instead of a board."""

    trashed = False
    listing_fails = False

    def page(self) -> dict:
        return {
            "id": int(PAGE_ID),
            "timestamp": self.card_modified,
            "trashTimestamp": 1700000000 if self.trashed else None,
        }

    def nc_client(self, user_id: str) -> SimpleNamespace:
        pages = [self.page()] if self.visible[user_id] else []
        get_pages = AsyncMock(
            side_effect=RuntimeError("Collectives down")
            if self.listing_fails
            else None,
            return_value=pages,
        )
        return SimpleNamespace(
            collectives=SimpleNamespace(
                get_collectives=AsyncMock(return_value=[{"id": COLLECTIVE_ID}]),
                get_pages=get_pages,
            )
        )

    async def scan(self, user_id: str, *, initial_sync: bool = False) -> None:
        await scan_collective_pages(
            user_id=user_id,
            send_stream=self.queue,
            nc_client=self.nc_client(user_id),  # type: ignore[arg-type]
            initial_sync=initial_sync,
            scan_id=1,
        )


@pytest.fixture
def pages(env: _Env) -> _PageEnv:  # noqa: F811
    return _PageEnv(env.client, env.settings)


async def test_page_task_carries_its_collective(pages: _PageEnv) -> None:
    await pages.scan(ALICE, initial_sync=True)

    [task] = pages.queue.tasks
    assert (task.doc_type, task.doc_id, task.operation) == (
        "collective_page",
        PAGE_ID,
        "index",
    )
    assert task.metadata == {"collective_id": COLLECTIVE_ID}


async def test_page_shared_by_two_members_is_embedded_once(pages: _PageEnv) -> None:
    for _ in range(3):
        await pages.round(ALICE, BOB)

    assert pages.embeddings == 1
    assert await pages.visible_to(ALICE)
    assert await pages.visible_to(BOB)
    assert not await pages.visible_to("carol")


async def test_edited_page_is_embedded_again(pages: _PageEnv) -> None:
    await pages.round(ALICE, BOB)
    pages.card_modified += 50  # Collectives moves the page timestamp on save

    await pages.round(ALICE, BOB)

    assert pages.embeddings == 2


async def test_member_who_leaves_loses_the_page_and_the_other_keeps_it(
    pages: _PageEnv,
) -> None:
    await pages.round(ALICE, BOB)
    pages.visible[ALICE] = False

    # First scan starts the grace period; once it has passed, the next sends
    # the delete, which releases only Alice.
    await pages.round(ALICE)
    for key in list(scanner_mod._potentially_deleted):
        scanner_mod._potentially_deleted[key] -= 10_000
    await pages.round(ALICE)

    assert not await pages.visible_to(ALICE)
    assert await pages.visible_to(BOB)


async def test_trashed_page_is_not_indexed(pages: _PageEnv) -> None:
    pages.trashed = True

    await pages.scan(ALICE, initial_sync=True)

    assert pages.queue.tasks == []


async def test_failed_listing_does_not_start_deletion(pages: _PageEnv) -> None:
    """A transient error must not count the collective's pages as deleted."""
    await pages.round(ALICE)
    pages.listing_fails = True

    await pages.round(ALICE)

    assert scanner_mod._potentially_deleted == {}
    assert await pages.visible_to(ALICE)
