"""A Deck card several users can see is embedded once per content change.

Chunk and placeholder point ids for ``deck_card`` are user-agnostic, so every
member of a shared board writes the same points. The scanner used to check
freshness per ``user_id``: each member's scan found nothing under its own id,
re-queued the unchanged card and took the stamp over, so the card was embedded
again on every scan.

These tests run ``scan_deck_cards`` for two users against an in-memory Qdrant,
so the real filters, ``set_payload`` unions and releases are exercised. The
worker is a stand-in that does what ``_index_document_inner`` does around the
embedding (race-guard claim, principal seeding, placeholder cleanup, upsert)
and counts embeddings.
"""

from __future__ import annotations

import uuid
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from qdrant_client import AsyncQdrantClient, models

from nextcloud_mcp_server.search.access_filter import build_ownership_filter
from nextcloud_mcp_server.vector import payload_keys
from nextcloud_mcp_server.vector import placeholder as placeholder_mod
from nextcloud_mcp_server.vector import scanner as scanner_mod
from nextcloud_mcp_server.vector import sharing_state as ss
from nextcloud_mcp_server.vector.scanner import DocumentTask, scan_deck_cards

pytestmark = pytest.mark.unit

_COLLECTION = "shared_text_dedup"
_DIM = 4
_MODEL = "model-a"
ALICE = "alice"
BOB = "bob"
CARD_ID = "501"


class _Settings:
    vector_sync_scan_interval = 60

    def __init__(self) -> None:
        self.model = _MODEL

    def get_collection_name(self) -> str:
        return _COLLECTION

    def get_embedding_identity(self) -> str:
        return self.model


class _Producer:
    def __init__(self) -> None:
        self.tasks: list[DocumentTask] = []
        self.index_tasks_sent = 0

    async def send(self, task: DocumentTask) -> None:
        self.tasks.append(task)
        if task.operation == "index":
            self.index_tasks_sent += 1


class _Env:
    """Two users, one shared board, one in-memory collection."""

    def __init__(self, client: AsyncQdrantClient, settings: _Settings) -> None:
        self.client = client
        self.settings = settings
        self.queue = _Producer()
        self.embeddings = 0
        self.card_modified = 1_000
        self.visible = {ALICE: True, BOB: True}

    def nc_client(self, user_id: str) -> SimpleNamespace:
        card = SimpleNamespace(
            id=int(CARD_ID), archived=False, lastModified=self.card_modified
        )
        stack = SimpleNamespace(id=7, cards=[card] if self.visible[user_id] else [])
        board = SimpleNamespace(id=3, archived=False, deletedAt=0)
        deck = SimpleNamespace(
            get_boards=AsyncMock(return_value=[board]),
            get_stacks=AsyncMock(return_value=[stack]),
        )
        return SimpleNamespace(deck=deck)

    async def scan(self, user_id: str, *, initial_sync: bool = False) -> None:
        await scan_deck_cards(
            user_id=user_id,
            send_stream=self.queue,
            nc_client=self.nc_client(user_id),  # type: ignore[arg-type]
            initial_sync=initial_sync,
            scan_id=1,
        )

    async def work(self) -> None:
        """Drain the queue the way the processor would."""
        tasks, self.queue.tasks = self.queue.tasks, []
        for task in tasks:
            if task.operation == "delete":
                await ss.release_document_for_user(
                    task.doc_id, task.doc_type, task.user_id
                )
                continue
            if (
                await ss.claim_shared_version(
                    task.doc_id, task.doc_type, task.user_id, task.modified_at
                )
                == ss.VERSION_CLAIMED
            ):
                await placeholder_mod.delete_placeholder_point(
                    task.doc_id, task.doc_type, task.user_id
                )
                continue
            prior = await ss.existing_principals(task.doc_id, task.doc_type)
            principals = sorted(set(prior) | {ss.user_principal(task.user_id)})
            await placeholder_mod.delete_placeholder_point(
                task.doc_id, task.doc_type, task.user_id
            )
            self.embeddings += 1
            await self.client.upsert(
                _COLLECTION,
                points=[
                    models.PointStruct(
                        id=str(
                            uuid.uuid5(
                                uuid.NAMESPACE_DNS,
                                f"{task.doc_type}:{task.doc_id}:chunk:0",
                            )
                        ),
                        vector={"dense": [0.1] * _DIM},
                        payload={
                            "user_id": task.user_id,
                            "owner_id": task.user_id,
                            ss.ACL_PRINCIPALS_KEY: principals,
                            "doc_id": task.doc_id,
                            "doc_type": task.doc_type,
                            "is_placeholder": False,
                            "modified_at": task.modified_at,
                            payload_keys.EMBEDDING_IDENTITY: self.settings.model,
                        },
                    )
                ],
            )

    async def round(self, *users: str) -> None:
        for user in users:
            await self.scan(user)
            await self.work()

    async def visible_to(self, user_id: str) -> bool:
        points, _ = await self.client.scroll(
            _COLLECTION,
            scroll_filter=models.Filter(
                must=[
                    models.FieldCondition(
                        key="doc_id", match=models.MatchValue(value=CARD_ID)
                    ),
                    models.FieldCondition(
                        key="is_placeholder", match=models.MatchValue(value=False)
                    ),
                    build_ownership_filter(user_id),
                ]
            ),
            limit=10,
        )
        return bool(points)


@pytest.fixture
async def env(monkeypatch) -> _Env:
    client = AsyncQdrantClient(location=":memory:")
    await client.create_collection(
        _COLLECTION,
        vectors_config={
            "dense": models.VectorParams(size=_DIM, distance=models.Distance.COSINE)
        },
        sparse_vectors_config={"sparse": models.SparseVectorParams()},
    )
    settings = _Settings()
    get_client = AsyncMock(return_value=client)
    for mod in (ss, scanner_mod, placeholder_mod):
        monkeypatch.setattr(mod, "get_qdrant_client", get_client)
        monkeypatch.setattr(mod, "get_settings", lambda: settings)
    monkeypatch.setattr(
        placeholder_mod,
        "get_provider",
        lambda: SimpleNamespace(get_dimension=lambda: _DIM),
    )
    # The per-user display-path cleanup in release_document_for_user needs a DB.
    from nextcloud_mcp_server.vector import document_path_store

    monkeypatch.setattr(
        document_path_store.DocumentPathStore,
        "shared",
        AsyncMock(side_effect=RuntimeError("no database in unit tests")),
    )
    monkeypatch.setattr(scanner_mod, "_potentially_deleted", {})
    yield _Env(client, settings)
    await client.close()


async def test_unchanged_shared_card_is_embedded_once(env: _Env) -> None:
    await env.scan(ALICE, initial_sync=True)
    await env.work()
    await env.scan(BOB, initial_sync=True)
    await env.work()
    for _ in range(4):
        await env.round(ALICE, BOB)

    assert env.queue.index_tasks_sent == 1
    assert env.embeddings == 1


async def test_both_users_find_the_card_after_alternating_scans(env: _Env) -> None:
    for _ in range(3):
        await env.round(ALICE, BOB)

    assert await env.visible_to(ALICE)
    assert await env.visible_to(BOB)
    assert not await env.visible_to("carol")


async def test_card_queued_by_both_users_settles_without_a_loop(env: _Env) -> None:
    # Both scans run before any worker picks the task up.
    await env.scan(ALICE)
    await env.scan(BOB)
    await env.work()
    for _ in range(3):
        await env.round(BOB, ALICE)

    assert env.embeddings == 1
    assert await env.visible_to(ALICE)
    assert await env.visible_to(BOB)


async def test_concurrently_queued_tasks_embed_once(env: _Env) -> None:
    # The placeholder check is bypassed: two tasks for the same version reach
    # the worker (e.g. a webhook and a scan). The second is claimed.
    await env.scan(ALICE)
    env.queue.tasks.append(
        DocumentTask(
            user_id=BOB,
            doc_id=CARD_ID,
            doc_type="deck_card",
            operation="index",
            modified_at=env.card_modified,
        )
    )
    await env.work()

    assert env.embeddings == 1
    assert await env.visible_to(BOB)


@pytest.mark.parametrize("leaver", [ALICE, BOB], ids=["indexer", "pure-claimer"])
async def test_losing_access_keeps_the_card_for_the_other_user(
    env: _Env, leaver: str
) -> None:
    for _ in range(2):
        await env.round(ALICE, BOB)
    stayer = BOB if leaver == ALICE else ALICE

    env.visible[leaver] = False
    # First scan starts the grace period, a later one past it sends the delete.
    await env.round(leaver)
    for key in list(scanner_mod._potentially_deleted):
        scanner_mod._potentially_deleted[key] -= 10_000
    await env.round(leaver, stayer)

    assert not await env.visible_to(leaver)
    assert await env.visible_to(stayer)
    assert env.embeddings == 1


async def test_card_removed_for_everyone_is_deleted(env: _Env) -> None:
    await env.round(ALICE, BOB)
    env.visible = {ALICE: False, BOB: False}
    await env.round(ALICE, BOB)
    for key in list(scanner_mod._potentially_deleted):
        scanner_mod._potentially_deleted[key] -= 10_000
    await env.round(ALICE, BOB)

    points, _ = await env.client.scroll(_COLLECTION, limit=10)
    assert points == []


async def test_edited_card_is_embedded_again_once_and_keeps_both_readers(
    env: _Env,
) -> None:
    await env.round(ALICE, BOB)
    assert env.embeddings == 1

    env.card_modified += 50
    for _ in range(3):
        await env.round(BOB, ALICE)

    assert env.queue.index_tasks_sent == 2
    assert env.embeddings == 2
    assert await env.visible_to(ALICE)
    assert await env.visible_to(BOB)


async def test_model_change_re_embeds_once(env: _Env) -> None:
    await env.round(ALICE, BOB)
    env.settings.model = "model-b"
    for _ in range(3):
        await env.round(ALICE, BOB)

    assert env.embeddings == 2


async def test_new_user_first_sync_claims_an_indexed_card(env: _Env) -> None:
    await env.round(ALICE)
    await env.scan(BOB, initial_sync=True)

    assert env.queue.tasks == []
    assert await env.visible_to(BOB)
    assert env.embeddings == 1


async def test_leftover_placeholder_of_other_user_does_not_requeue(
    env: _Env,
) -> None:
    await env.round(ALICE)
    # Bob's placeholder for the indexed version, left behind and long stale.
    await placeholder_mod.write_placeholder_point(
        CARD_ID, "deck_card", BOB, modified_at=env.card_modified
    )
    await env.client.set_payload(
        _COLLECTION,
        payload={"queued_at": 0},
        points=models.Filter(
            must=[
                models.FieldCondition(
                    key="is_placeholder", match=models.MatchValue(value=True)
                )
            ]
        ),
    )
    for _ in range(3):
        await env.round(ALICE, BOB)

    assert env.embeddings == 1


async def test_stale_placeholder_for_newer_version_requeues_once(env: _Env) -> None:
    await env.round(ALICE)
    env.card_modified += 50
    # Bob queued the edit but the task was lost; the placeholder went stale.
    await placeholder_mod.write_placeholder_point(
        CARD_ID, "deck_card", BOB, modified_at=env.card_modified
    )
    await env.client.set_payload(
        _COLLECTION,
        payload={"queued_at": 0},
        points=models.Filter(
            must=[
                models.FieldCondition(
                    key="is_placeholder", match=models.MatchValue(value=True)
                )
            ]
        ),
    )
    await env.scan(ALICE)
    await env.scan(BOB)
    assert len(env.queue.tasks) == 1
    await env.work()
    for _ in range(2):
        await env.round(ALICE, BOB)

    assert env.embeddings == 2


async def test_points_written_before_the_fix_settle(env: _Env) -> None:
    """Points from the old loop carry only the last indexer as principal."""
    await env.round(ALICE)
    # Bob's old-code run re-embedded and took over user_id/acl_principals.
    await env.client.set_payload(
        _COLLECTION,
        payload={"user_id": BOB, "owner_id": BOB, ss.ACL_PRINCIPALS_KEY: ["user:bob"]},
        points=models.Filter(
            must=[
                models.FieldCondition(
                    key="doc_id", match=models.MatchValue(value=CARD_ID)
                )
            ]
        ),
    )
    for _ in range(3):
        await env.round(ALICE, BOB)

    assert env.embeddings == 1
    assert await env.visible_to(ALICE)
    assert await env.visible_to(BOB)


async def test_legacy_point_without_principals_keeps_its_indexer(env: _Env) -> None:
    await env.round(ALICE)
    await env.client.delete_payload(
        _COLLECTION,
        keys=[ss.ACL_PRINCIPALS_KEY],
        points=models.Filter(
            must=[
                models.FieldCondition(
                    key="doc_id", match=models.MatchValue(value=CARD_ID)
                )
            ]
        ),
    )
    await env.round(BOB)

    assert await ss.existing_principals(CARD_ID, "deck_card") == [
        "user:alice",
        "user:bob",
    ]
    assert env.embeddings == 1


async def test_note_in_shared_folder_is_queued_once(env: _Env) -> None:
    """Notes take the same path: a shared folder inside two users' Notes."""

    def notes_client() -> SimpleNamespace:
        async def get_all_notes(prune_before=None):
            yield {"id": 77, "modified": 2_000, "etag": "e1"}

        return SimpleNamespace(notes=SimpleNamespace(get_all_notes=get_all_notes))

    for _ in range(3):
        for user in (ALICE, BOB):
            await scanner_mod.scan_notes(
                user_id=user,
                send_stream=env.queue,
                nc_client=notes_client(),  # type: ignore[arg-type]
                initial_sync=False,
                scan_id=1,
                prune_before=None,
                indexed_doc_ids=set(),
                grace_period=90,
                current_time=0,
            )
            await env.work()

    assert env.queue.index_tasks_sent == 1
    assert env.embeddings == 1
    assert await ss.existing_principals("77", "note") == ["user:alice", "user:bob"]


async def test_lookup_failure_falls_back_to_indexing(monkeypatch) -> None:
    monkeypatch.setattr(
        ss, "get_qdrant_client", AsyncMock(side_effect=RuntimeError("down"))
    )
    outcome = await ss.claim_shared_version(
        CARD_ID, "deck_card", ALICE, 1, stale_after=60
    )
    assert outcome == ss.VERSION_NEEDS_INDEX


async def test_processor_race_guard_skips_fetch_for_claimed_card(monkeypatch) -> None:
    from nextcloud_mcp_server.vector import processor

    claim = AsyncMock(return_value=ss.VERSION_CLAIMED)
    drop_placeholder = AsyncMock()
    monkeypatch.setattr(processor, "claim_shared_version", claim)
    monkeypatch.setattr(processor, "delete_placeholder_point", drop_placeholder)
    nc_client = SimpleNamespace(deck=SimpleNamespace(get_card=AsyncMock()))
    task = DocumentTask(
        user_id=BOB,
        doc_id=CARD_ID,
        doc_type="deck_card",
        operation="index",
        modified_at=1_000,
        metadata={"board_id": 3, "stack_id": 7},
    )

    result = await processor._index_document_inner(
        task, nc_client, AsyncMock(), tier=None, exit_stack=AsyncMock()
    )

    assert result is None
    claim.assert_awaited_once_with(CARD_ID, "deck_card", BOB, 1_000)
    drop_placeholder.assert_awaited_once()
    nc_client.deck.get_card.assert_not_awaited()
