"""Whether a note alice shares with bob is readable through bob's Notes API.

Deck card #1667. The Notes app's ``BeforeShareCreatedListener`` retargets a
*user* share of a note file into the recipient's Notes folder, so a plain user
share is readable with ``notes.read`` under the owner's note id (file ids are
global).

That breaks when bob already holds an older share of the same file, e.g. a Deck
attachment on a board he can see: files_sharing's ``MountProvider`` mounts one
share per node at the *oldest* share's target and ``moveShare``s the newer user
share to match, so the note lands in ``/Deck`` and the Notes API 404s. Upstream:
nextcloud/notes#1893 (same symptom, custom share folder variant).
"""

import os
import uuid

import anyio
import pytest
from httpx2 import BasicAuth, HTTPStatusError
from nextcloud_client import NextcloudClient

from nextcloud_mcp_server.search.algorithms import SearchResult
from nextcloud_mcp_server.search.verification import _verify_notes
from nextcloud_mcp_server.server.deck import _resolve_note_attach_path
from nextcloud_mcp_server.server.notes import _read_shared_note

pytestmark = pytest.mark.integration

DECK_SHARE = 12  # IShare::TYPE_DECK — what deck_attach_file creates
USER_SHARE = 0
PERMISSION_READ = 1


class NoteHiddenFromRecipient(AssertionError):
    """bob's Notes API 404s on a note shared with him (the upstream bug)."""


def _user_client(username: str, password: str) -> NextcloudClient:
    return NextcloudClient(
        base_url=os.environ["NEXTCLOUD_HOST"],
        username=username,
        auth=BasicAuth(username, password),
        password=password,
    )


@pytest.fixture
async def alice_and_bob(test_users_setup):
    clients = {
        name: _user_client(name, test_users_setup[name]["password"])
        for name in ("alice", "bob")
    }
    try:
        yield clients["alice"], clients["bob"]
    finally:
        for c in clients.values():
            await c._client.aclose()


@pytest.fixture
async def alice_note(alice_and_bob):
    """A note alice owns, yielded as (note, its path in alice's Files)."""
    alice, _ = alice_and_bob
    marker = uuid.uuid4().hex
    note = await alice.notes.create_note(
        title=f"Shared ADR {marker[:8]}",
        content=f"Decision record {marker}",
        category=f"shared-{marker[:8]}",
    )
    try:
        yield note, await _resolve_note_attach_path(alice, note["id"])
    finally:
        await alice.notes.delete_note(note["id"])


@pytest.fixture
async def bob_card(alice_and_bob):
    """A Deck card on a board alice shares with bob (view only)."""
    alice, _ = alice_and_bob
    board = await alice.deck.create_board(
        f"notes-share-{uuid.uuid4().hex[:8]}", "0082c9"
    )
    try:
        await alice.deck.add_acl_rule(
            board_id=board.id,
            type=0,
            participant="bob",
            permission_edit=False,
            permission_share=False,
            permission_manage=False,
        )
        stack = await alice.deck.create_stack(board.id, "Todo", 0)
        yield await alice.deck.create_card(board.id, stack.id, "ADR")
    finally:
        await alice.deck.delete_board(board.id)


async def _assert_bob_reads(bob: NextcloudClient, note: dict) -> None:
    try:
        read = await bob.notes.get_note(note["id"])
    except HTTPStatusError as e:
        if e.response.status_code == 404:
            raise NoteHiddenFromRecipient(f"note {note['id']}") from e
        raise
    assert read["id"] == note["id"]
    assert read["content"] == note["content"]


async def test_user_shared_note_is_readable_by_recipient(alice_and_bob, alice_note):
    alice, bob = alice_and_bob
    note, path = alice_note
    await alice.sharing.create_share(
        path=path, share_with="bob", share_type=USER_SHARE, permissions=PERMISSION_READ
    )

    await _assert_bob_reads(bob, note)


@pytest.mark.xfail(
    strict=True,
    # Only bob's 404 counts: a failing setup call must fail the test.
    raises=NoteHiddenFromRecipient,
    reason="upstream: an older Deck share of the note pins bob's mount to /Deck "
    "(nextcloud/notes#1893 variant); flips to XPASS once Notes/server fix it",
)
async def test_note_attached_to_deck_before_user_share(
    alice_and_bob, alice_note, bob_card
):
    alice, bob = alice_and_bob
    note, path = alice_note
    await alice.sharing.create_share(
        path=path, share_with=str(bob_card.id), share_type=DECK_SHARE
    )
    # Precondition: bob reaches the note through the Deck share alone. It is
    # created first, so it is the oldest share whatever the timestamps.
    assert await bob.webdav.find_files_by_ids([note["id"]])
    await alice.sharing.create_share(
        path=path, share_with="bob", share_type=USER_SHARE, permissions=PERMISSION_READ
    )

    await _assert_bob_reads(bob, note)


async def test_mcp_reads_note_attached_to_deck_before_user_share(
    alice_and_bob, alice_note, bob_card
):
    """The MCP server's workaround for the xfail above (Deck card #1667)."""
    alice, bob = alice_and_bob
    note, path = alice_note
    await alice.sharing.create_share(
        path=path, share_with=str(bob_card.id), share_type=DECK_SHARE
    )
    assert await bob.webdav.find_files_by_ids([note["id"]])
    await alice.sharing.create_share(
        path=path, share_with="bob", share_type=USER_SHARE, permissions=PERMISSION_READ
    )

    # Only received shares qualify: for its owner the same file is not one.
    assert await _read_shared_note(alice, note["id"]) is None
    read = await _read_shared_note(bob, note["id"])
    assert read is not None
    assert (read.id, read.content, read.readonly) == (note["id"], note["content"], True)

    hit = SearchResult(
        id=str(note["id"]), doc_type="note", title=note["title"], excerpt="", score=1.0
    )
    assert await _verify_notes(bob, [hit], anyio.Semaphore(1)) == {str(note["id"])}
