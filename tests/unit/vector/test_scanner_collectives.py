"""Scanning Collectives pages into the shared-text index.

A page id is its markdown file's id, global to the instance and readable by
every member of the collective, so ``collective_page`` is a shared text type
like ``deck_card``. These tests reuse the in-memory Qdrant harness from
``test_shared_text_dedup`` so the real claim/release filters run.
"""

from __future__ import annotations

import logging
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from nextcloud_mcp_server.server import tag_exclusion
from nextcloud_mcp_server.vector import scanner as scanner_mod
from nextcloud_mcp_server.vector.scanner import (
    AllowlistUnavailable,
    scan_collective_pages,
)
from nextcloud_mcp_server.vector.store import factory
from nextcloud_mcp_server.vector.store.qdrant import QdrantVectorStore
from tests.unit.vector.test_shared_text_dedup import (  # noqa: F401 (fixture)
    ALICE,
    BOB,
    _Env,
    env,
)

pytestmark = pytest.mark.unit

PAGE_ID = "501"  # the harness's visible_to() looks this id up
COLLECTIVE_ID = 9
PAGE_FOLDER = "Collectives/Team/Ops"  # invented
EXCLUDED_TAG, ALLOWED_TAG = "no-ai", "ai-ok"


class _PageEnv(_Env):
    """The harness with one collective holding one page instead of a board."""

    trashed = False
    listing_fails = False
    # System-tag state the WebDAV stand-in reports: tagged paths per tag name.
    tagged: dict[str, list[str]] = {}
    tag_lookup_fails = False
    # Collectives tags: the IDs on the page, and the collective's tag list.
    page_tags: tuple[int, ...] = ()
    collective_tags = ({"id": 7, "name": EXCLUDED_TAG}, {"id": 8, "name": ALLOWED_TAG})
    tag_list_fails = False
    # Members whose membership is read-only: Collectives lists the collective
    # for them with ``canEdit`` false.
    read_only: frozenset[str] = frozenset()

    def page(self) -> dict:
        return {
            "id": int(PAGE_ID),
            "title": "Runbook",
            "fileName": "Runbook.md",
            "filePath": "Ops",
            "collectivePath": "Collectives/Team",
            "parentId": 0,
            "size": 10,
            "timestamp": self.card_modified,
            "trashTimestamp": 1700000000 if self.trashed else None,
            "tags": list(self.page_tags),
        }

    def webdav(self) -> SimpleNamespace:
        names = sorted(self.tagged)

        async def get_tag_by_name(name: str) -> dict | None:
            if self.tag_lookup_fails:
                raise RuntimeError("systemtags unavailable")
            return {"id": names.index(name)} if name in names else None

        async def get_files_by_tag(tag_id: int) -> list[dict]:
            return [
                {"path": p, "is_directory": True} for p in self.tagged[names[tag_id]]
            ]

        return SimpleNamespace(
            get_tag_by_name=AsyncMock(side_effect=get_tag_by_name),
            get_files_by_tag=AsyncMock(side_effect=get_files_by_tag),
        )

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
                get_collectives=AsyncMock(
                    return_value=[
                        {
                            "id": COLLECTIVE_ID,
                            "canEdit": user_id not in self.read_only,
                            "level": 1,
                        }
                    ]
                ),
                get_pages=get_pages,
                get_tags=AsyncMock(
                    side_effect=RuntimeError("tags unavailable")
                    if self.tag_list_fails
                    else None,
                    return_value=list(self.collective_tags),
                ),
            ),
            webdav=self.webdav(),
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


@pytest.fixture
def tag_policy(pages: _PageEnv, monkeypatch):
    """Set EXCLUDED_TAGS / ALLOWED_TAGS; eviction writes to the harness."""
    monkeypatch.setattr(
        factory,
        "_override",
        QdrantVectorStore(pages.client, pages.settings.get_collection_name()),
    )

    def _set(*, excluded: str = "", allowed: str = "") -> None:
        monkeypatch.setattr(
            tag_exclusion,
            "get_settings",
            lambda: SimpleNamespace(excluded_tags=excluded, allowed_tags=allowed),
        )

    return _set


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


@pytest.mark.parametrize("order", [(ALICE, BOB), (BOB, ALICE)])
async def test_read_only_member_is_recorded_as_a_reader(
    pages: _PageEnv, order: tuple[str, str]
) -> None:
    """Write permission plays no part: a read-only member's scan records the
    page for them, whether it embeds the page or claims Alice's embedding."""
    pages.read_only = frozenset({BOB})

    await pages.round(*order)

    assert pages.embeddings == 1
    assert await pages.visible_to(BOB)
    assert await pages.visible_to(ALICE)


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


# --- EXCLUDED_TAGS / ALLOWED_TAGS ---


async def test_page_in_an_excluded_folder_is_not_queued(
    pages: _PageEnv, tag_policy
) -> None:
    tag_policy(excluded=EXCLUDED_TAG)
    pages.tagged = {EXCLUDED_TAG: [PAGE_FOLDER]}

    await pages.scan(ALICE, initial_sync=True)

    assert pages.queue.tasks == []


async def test_page_outside_the_allowlist_is_not_queued(
    pages: _PageEnv, tag_policy
) -> None:
    tag_policy(allowed=ALLOWED_TAG)
    pages.tagged = {ALLOWED_TAG: ["Collectives/Team/Other"]}

    await pages.scan(ALICE, initial_sync=True)

    assert pages.queue.tasks == []


async def test_page_inside_the_allowlist_is_queued(pages: _PageEnv, tag_policy) -> None:
    tag_policy(allowed=ALLOWED_TAG)
    pages.tagged = {ALLOWED_TAG: [PAGE_FOLDER]}

    await pages.scan(ALICE, initial_sync=True)

    assert [t.doc_id for t in pages.queue.tasks] == [PAGE_ID]


async def test_unresolvable_allowlist_queues_nothing_and_deletes_nothing(
    pages: _PageEnv, tag_policy
) -> None:
    await pages.round(ALICE)
    tag_policy(allowed=ALLOWED_TAG)
    pages.tagged = {ALLOWED_TAG: [PAGE_FOLDER]}
    pages.tag_lookup_fails = True
    pages.card_modified += 50  # would be re-queued if the scan ran

    with pytest.raises(AllowlistUnavailable):
        await pages.scan(ALICE)

    assert pages.queue.tasks == []
    assert scanner_mod._potentially_deleted == {}
    assert await pages.visible_to(ALICE)


async def test_indexed_page_tagged_later_is_evicted_for_every_reader(
    pages: _PageEnv, tag_policy
) -> None:
    await pages.round(ALICE, BOB)
    assert await pages.visible_to(BOB)
    tag_policy(excluded=EXCLUDED_TAG)
    pages.tagged = {EXCLUDED_TAG: [PAGE_FOLDER]}

    await pages.scan(ALICE)

    assert pages.queue.tasks == []
    assert not await pages.visible_to(ALICE)
    assert not await pages.visible_to(BOB)


# --- Collectives tags: the second source of a page's tags ---

EXCLUDED_TAG_ID, ALLOWED_TAG_ID = 7, 8


async def test_page_with_an_excluded_collectives_tag_is_not_queued(
    pages: _PageEnv, tag_policy
) -> None:
    tag_policy(excluded=EXCLUDED_TAG)
    pages.page_tags = (EXCLUDED_TAG_ID,)

    await pages.scan(ALICE, initial_sync=True)

    assert pages.queue.tasks == []


async def test_page_with_an_allowed_collectives_tag_only_is_queued(
    pages: _PageEnv, tag_policy
) -> None:
    tag_policy(allowed=ALLOWED_TAG)
    pages.tagged = {ALLOWED_TAG: ["Collectives/Team/Other"]}
    pages.page_tags = (ALLOWED_TAG_ID,)

    await pages.scan(ALICE, initial_sync=True)

    assert [t.doc_id for t in pages.queue.tasks] == [PAGE_ID]


async def test_indexed_page_given_an_excluded_collectives_tag_is_evicted(
    pages: _PageEnv, tag_policy
) -> None:
    await pages.round(ALICE, BOB)
    tag_policy(excluded=EXCLUDED_TAG)
    pages.page_tags = (EXCLUDED_TAG_ID,)

    await pages.scan(ALICE)

    assert pages.queue.tasks == []
    assert not await pages.visible_to(ALICE)
    assert not await pages.visible_to(BOB)


async def test_unfetchable_tag_list_queues_nothing_and_deletes_nothing(
    pages: _PageEnv, tag_policy
) -> None:
    await pages.round(ALICE)
    tag_policy(excluded=EXCLUDED_TAG)
    pages.page_tags = (ALLOWED_TAG_ID,)
    pages.tag_list_fails = True
    pages.card_modified += 50  # would be re-queued if the scan ran

    with pytest.raises(AllowlistUnavailable):
        await pages.scan(ALICE)

    assert pages.queue.tasks == []
    assert scanner_mod._potentially_deleted == {}
    assert await pages.visible_to(ALICE)


async def test_without_tag_settings_no_tag_list_is_fetched(
    pages: _PageEnv, tag_policy
) -> None:
    tag_policy()
    pages.page_tags = (EXCLUDED_TAG_ID,)
    client = pages.nc_client(ALICE)

    await scan_collective_pages(
        user_id=ALICE,
        send_stream=pages.queue,  # type: ignore[arg-type]
        nc_client=client,  # type: ignore[arg-type]
        initial_sync=True,
        scan_id=1,
    )

    assert [t.doc_id for t in pages.queue.tasks] == [PAGE_ID]
    client.collectives.get_tags.assert_not_awaited()
    client.webdav.get_tag_by_name.assert_not_awaited()


# --- Why a skipped Collectives scan was skipped (consent vs. app) -----------


def _caps_client(sources: list[dict] | None) -> SimpleNamespace:
    """A client whose capabilities carry the given Astrolabe ``sources``."""
    semantic: dict = {"enabled_doc_types": ["note"]}
    if sources is not None:
        semantic["sources"] = sources
    payload = {
        "ocs": {"data": {"capabilities": {"astrolabe": {"semantic_search": semantic}}}}
    }
    return SimpleNamespace(capabilities=AsyncMock(return_value=payload))


@pytest.fixture
def skip_log(caplog: pytest.LogCaptureFixture):
    from nextcloud_mcp_server.capabilities import clear_cache

    clear_cache()
    scanner_mod._consent_skip_logged.clear()
    yield caplog
    scanner_mod._consent_skip_logged.clear()
    clear_cache()


async def _skip(
    client: SimpleNamespace,
    caplog: pytest.LogCaptureFixture,
    *,
    enabled_apps: set[str] | None,
) -> None:
    # Set here, in the test's call phase: pytest swaps the capture handler
    # between phases, so a level set in the fixture would not apply.
    caplog.set_level(logging.DEBUG, logger=scanner_mod.logger.name)
    await scanner_mod._log_scan_skip(
        app_id="collectives",
        doc_type="collective_page",
        enabled_apps=enabled_apps,
        allowed=frozenset({"note"}),
        nc_client=client,  # type: ignore[arg-type]
        user_id=ALICE,
        scan_id=7,
    )


def _records(caplog: pytest.LogCaptureFixture) -> list[logging.LogRecord]:
    return [r for r in caplog.records if r.name == scanner_mod.logger.name]


async def test_missing_app_is_logged_as_app_not_enabled(skip_log) -> None:
    client = _caps_client([])

    await _skip(client, skip_log, enabled_apps={"notes"})

    [record] = _records(skip_log)
    assert record.levelno == logging.DEBUG
    assert "app not enabled" in record.getMessage()
    assert "consent" not in record.getMessage()
    client.capabilities.assert_not_awaited()


async def test_consent_skip_names_a_disabled_source_once(skip_log) -> None:
    client = _caps_client(
        [{"app": "collectives", "doc_types": ["collective_page"], "enabled": False}]
    )

    for _ in range(3):
        await _skip(client, skip_log, enabled_apps={"collectives"})

    [record] = _records(skip_log)
    assert record.levelno == logging.INFO
    message = record.getMessage()
    assert "consent allow-set" in message
    assert "disabled by the admin or by the user" in message


async def test_consent_skip_names_an_astrolabe_that_predates_the_type(
    skip_log,
) -> None:
    client = _caps_client([{"app": "notes", "doc_types": ["note"], "enabled": True}])

    await _skip(client, skip_log, enabled_apps=None)

    [record] = _records(skip_log)
    assert record.levelno == logging.INFO
    assert "Astrolabe predates" in record.getMessage()


async def test_consent_skip_is_logged_again_after_the_type_was_allowed(
    skip_log,
) -> None:
    client = _caps_client([])
    await _skip(client, skip_log, enabled_apps=None)

    scanner_mod._reset_consent_skip_logs(ALICE, frozenset({"collective_page"}))
    await _skip(client, skip_log, enabled_apps=None)
    # Another user's marker is untouched by Alice's reset.
    scanner_mod._reset_consent_skip_logs(BOB, None)
    await _skip(client, skip_log, enabled_apps=None)

    assert len([r for r in _records(skip_log) if r.levelno == logging.INFO]) == 2


def test_consent_skip_tracking_is_bounded(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(scanner_mod, "_consent_skip_logged", {})
    monkeypatch.setattr(scanner_mod, "_CONSENT_SKIP_LOGGED_MAX", 4)

    for n in range(10):
        assert scanner_mod._mark_consent_skip_logged((f"user{n}", "collective_page"))

    assert len(scanner_mod._consent_skip_logged) <= 4
    assert ("user9", "collective_page") in scanner_mod._consent_skip_logged


async def test_buffer_is_flushed_before_a_direct_eviction(
    pages: _PageEnv, tag_policy, monkeypatch
) -> None:
    """Deck #2697 AC-17: buffered changes reach the store before the scan
    evicts a denied page."""
    from nextcloud_mcp_server.vector import sharing_state
    from nextcloud_mcp_server.vector.payload_buffer import PayloadBuffer

    await pages.round(ALICE, BOB)
    tag_policy(excluded=EXCLUDED_TAG)
    pages.tagged = {EXCLUDED_TAG: [PAGE_FOLDER]}
    buffer = PayloadBuffer()
    buffer.add_reader("777", "file", "user:invented")  # pending at eviction
    pending_at_evict: list[int] = []
    real_evict = scanner_mod.evict_document_for_all_readers

    async def _evict(doc_id: str, doc_type: str) -> None:
        pending_at_evict.append(len(buffer))
        await real_evict(doc_id, doc_type)

    monkeypatch.setattr(scanner_mod, "evict_document_for_all_readers", _evict)
    token = sharing_state.activate_payload_buffer(buffer)
    try:
        await pages.scan(ALICE)
    finally:
        sharing_state.deactivate_payload_buffer(token)

    assert pending_at_evict == [0]
    assert not await pages.visible_to(BOB)
