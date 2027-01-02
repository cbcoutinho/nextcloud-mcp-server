"""Provider verification: astrolabe -> nextcloud-mcp-server ``POST /mcp``.

Astrolabe's PHP drives this server's MCP JSON-RPC surface for the MCP App
viewer (ADR-043 §9A, Deck card #1769): the handshake, ``tools/list`` (it reads
the viewer tools' argument names, scopes and view URI) and ``tools/call
open_document`` (it reads ``structuredContent.focus_chunk``), and the record
viewer (ADR-043 §10, Deck card #2418): ``open_record`` in ``tools/list`` and
``tools/call open_record`` on a note (it reads ``structuredContent.focus``,
the marked passage or null). Astrolabe
publishes that as a pact against the provider pacticipant
``nextcloud-mcp-server-mcp``, separate from the ``/api/v1`` pact, because this
surface is verified here against an in-process server whose provider states
are fakes, not against the live docker stack.

The server is the real ``NextcloudMCPServer`` with the real app extensions,
served stateless with JSON responses, as astrolabe's client expects. Only
what lies behind the tools is faked: the Nextcloud client and the Qdrant
index, with one indexed file (4242), and note 77, whose text each record
viewer state picks (``open_record`` marks a passage when its offsets fit the
text; it does not read the index). The in-repo example plugin is served
enabled, for its view-callable ``example_ping`` (``nextcloud-mcp/views``,
Deck card #2422). The Deck tools are served too, over one fake board with an
overdue card, for ``tools/call deck_get_cards_by_due_date``: Astrolabe links
its rows by ``url`` and ``doc_type`` (Deck card #895).

Environment-gated like the ``/api/v1`` verifier; one pact source is needed:
- ``PACT_VERIFY_MCP=true`` with ``PACT_BROKER`` (+ ``PACT_USERNAME`` /
  ``PACT_PASSWORD``). The opt-in keeps a plain ``pytest -m contract`` run
  (the consumer job, which is off the tailnet) from reaching for the broker.
  Or
- ``PACT_MCP_PACT_DIR``: a local directory holding astrolabe's
  ``astrolabe-nextcloud-mcp-server-mcp.json``.

``PACT_URL``, ``PACT_PROVIDER_VERSION``, ``PACT_PROVIDER_BRANCH`` and
``PACT_PUBLISH_RESULTS`` work as in ``test_mcp_provider_verification.py``.

A provider state with no key in ``_PROVIDER_STATES``:
- local pacts: the test reads the pact files first and fails before
  ``verify()``, naming every unhandled state;
- broker: nothing is fetched for a pre-check (pending pacts stay tolerated).
  The state callback raises ``KeyError``, pact-python answers the pact core
  with HTTP 500, and the core retries that state change for about two minutes
  per interaction before it reports the failure. pact-python 4.2.0's
  ``Verifier`` has no option to stop that retry.
"""

import importlib
import os
import socket
import sys
import threading
import time
from collections.abc import Iterator
from datetime import datetime, timezone
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock, patch

import httpx2
import pytest
import uvicorn
from nextcloud_client.models.deck import (
    DeckBoard,
    DeckCard,
    DeckPermissions,
    DeckStack,
    DeckUser,
)
from pact import Verifier

from tests.support.fake_qdrant import FakeQdrant
from tests.support.pact_states import unhandled_states

PROVIDER_NAME = "nextcloud-mcp-server-mcp"
FILE_ID = 4242

_BROKER_URL = os.environ.get("PACT_BROKER")
_BROKER_USERNAME = os.environ.get("PACT_USERNAME")
_BROKER_PASSWORD = os.environ.get("PACT_PASSWORD")
_BROKER_READY = bool(
    os.environ.get("PACT_VERIFY_MCP", "").lower() == "true"
    and _BROKER_URL
    and _BROKER_USERNAME
    and _BROKER_PASSWORD
)
_LOCAL_PACT_DIR = os.environ.get("PACT_MCP_PACT_DIR")

pytestmark = [
    pytest.mark.contract,
    pytest.mark.skipif(
        not (_BROKER_READY or _LOCAL_PACT_DIR),
        reason=(
            "/mcp provider verification needs a pact source: "
            "PACT_VERIFY_MCP=true with PACT_BROKER (+ PACT_USERNAME/"
            "PACT_PASSWORD), or PACT_MCP_PACT_DIR."
        ),
    ),
]

# File 4242's index: chunk 1 sits at offsets 120..480, nothing at 121..480,
# and chunk 2 exists. Every provider state below holds for this one index.
_CHUNKS = [(0, 0, 120), (1, 120, 480), (2, 480, 900), (3, 900, 1200)]
_PAYLOADS = [
    {
        "chunk_index": i,
        "chunk_start_offset": start,
        "chunk_end_offset": end,
        "page_number": 1,
        "page_count": 1,
        "title": "Report",
        "excerpt": f"Passage {i}",
        "chunk_bbox": [],
    }
    for i, start, end in _CHUNKS
]


def _no_setup(**_: object) -> None:
    """The fixed index above already satisfies the state."""


# Note 77 for the record viewer (ADR-043 §10). ``open_record`` does not read the
# index: it marks a passage when the offsets fit the note's text, which the
# indexer builds as ``title + "\n\n" + content``. So each state serves its own
# note: 43 code points (0..43 fits) and 42 (1..43 does not).
NOTE_ID = 77
_NOTE_43 = {"title": "Garden plan", "content": "Plant tomatoes along the wall."}
_NOTE_42 = {"title": "Garden plan", "content": "Plant tomatoes along the wall"}
_current_note: dict[str, str] = dict(_NOTE_43)


def _serve_note(note: dict[str, str]):
    """A state handler that makes note 77 read as ``note``."""

    def setup(**_: object) -> None:
        _current_note.clear()
        _current_note.update(note)

    return setup


# Keys match astrolabe's given(...) strings exactly. A mapping (not a
# catch-all dispatcher) makes the verifier fail on a state nobody handles.
_PROVIDER_STATES = {
    "the document viewer tools are listed": _no_setup,
    "file 4242 is indexed": _no_setup,
    "file 4242 is indexed with a chunk at offsets 120..480": _no_setup,
    "file 4242 is indexed but no chunk has offsets 121..480": _no_setup,
    # The provider always serves the example plugin enabled (provider_url).
    "the example plugin's view tools are listed": _no_setup,
    "the record viewer tools are listed": _no_setup,
    "note 77 is indexed with a passage at offsets 0..43": _serve_note(_NOTE_43),
    "note 77 is indexed but no passage has offsets 1..43": _serve_note(_NOTE_42),
    # Deck card #895: deck_get_cards_by_due_date rows carry doc_type and url.
    "a deck card with a due date exists": _no_setup,
    # Deck card #2925: nc_notes_create_note asks a client that declares
    # nextcloud-mcp/confirm-writes, then creates the note (the fake client's
    # create_note) after an accept. The test replaces this handler with
    # _ask_new_note, which needs the running server.
    "a new note can be created": _no_setup,
}

# The arguments astrolabe's pact sends: requestState is sealed to them.
_NEW_NOTE = {
    "title": "Weekend hike plan",
    "content": "Pack water and a map.",
    "category": "",
}


def _ask_new_note(provider_url: str) -> dict[str, str]:
    """Ask the create-note question and return its sealed ``requestState``.

    The value differs on every ask, so the pact's repeated call takes it from
    this provider state instead of from its own example.
    """
    response = httpx2.post(
        f"{provider_url}/mcp",
        headers={
            "Accept": "application/json, text/event-stream",
            "MCP-Protocol-Version": "2026-07-28",
            "Mcp-Method": "tools/call",
            "Mcp-Name": "nc_notes_create_note",
        },
        json={
            "jsonrpc": "2.0",
            "id": 1,
            "method": "tools/call",
            "params": {
                "name": "nc_notes_create_note",
                "arguments": _NEW_NOTE,
                "_meta": {
                    "io.modelcontextprotocol/protocolVersion": "2026-07-28",
                    "io.modelcontextprotocol/clientCapabilities": {
                        "elicitation": {"form": {}},
                        "extensions": {"nextcloud-mcp/confirm-writes": {}},
                    },
                    "io.modelcontextprotocol/clientInfo": {
                        "name": "provider-state",
                        "version": "0",
                    },
                },
            },
        },
    )
    response.raise_for_status()
    return {"newNoteRequestState": response.json()["result"]["requestState"]}


# The one Deck board behind "a deck card with a due date exists": card 314,
# due on a fixed past date, so both the consumer's call (``due_before``
# 2027-03-01T00:00:00+01:00) and the tool's default range (everything overdue)
# list it. Cards link through Deck's redirect route, which needs no
# capability lookup, under the fixed browser base below.
DUE_CARD_ID = 314
_DUE_AT = datetime(2026, 12, 1, 9, 0, tzinfo=timezone.utc)
_BROWSER_BASE = "https://cloud.example.test"


def _due_board() -> tuple[list[DeckBoard], list[DeckStack]]:
    perms = DeckPermissions(
        PERMISSION_READ=True,
        PERMISSION_EDIT=True,
        PERMISSION_MANAGE=True,
        PERMISSION_SHARE=True,
    )
    owner = DeckUser(primaryKey="pact", uid="pact", displayname="Pact")
    board = DeckBoard(
        id=9,
        title="Team tasks",
        owner=owner,
        color="0082c9",
        archived=False,
        labels=[],
        acl=[],
        permissions=perms,
        users=[],
        deletedAt=0,
    )
    card = DeckCard(
        id=DUE_CARD_ID,
        title="Renew the certificate",
        stackId=21,
        type="plain",
        order=0,
        archived=False,
        owner="pact",
        duedate=_DUE_AT,
        deletedAt=0,
    )
    stack = DeckStack(
        id=21, title="To do", boardId=9, order=0, deletedAt=0, cards=[card]
    )
    return [board], [stack]


_EXAMPLE_SRC = Path(__file__).parents[2] / "plugins" / "example" / "src"


def _example_plugin():
    """The in-repo example plugin, whose view and view-callable ``example_ping``
    back the state above. Installed (``uv sync --group plugin-example``) it
    loads as the server finds it, by its entry point; otherwise, as in the
    provider job, from its source tree, which needs nothing but the server."""
    from importlib.metadata import entry_points  # noqa: PLC0415

    if eps := entry_points(group="nextcloud_mcp_server.plugins", name="example"):
        (ep,) = eps
        return ep.load()
    if str(_EXAMPLE_SRC) not in sys.path:
        sys.path.append(str(_EXAMPLE_SRC))
    return importlib.import_module("nextcloud_mcp_example").plugin


def _fake_client() -> MagicMock:
    client = MagicMock()
    client.webdav.find_files_by_ids = AsyncMock(
        return_value=[
            {"path": "/Documents/report.pdf", "content_type": "application/pdf"}
        ]
    )
    client.webdav.get_file_info = AsyncMock(return_value={"etag": '"e1"'})
    client.username = "pact"

    async def get_note(note_id: int) -> dict:
        if note_id != NOTE_ID:
            raise LookupError(f"note {note_id} is not in the provider states")
        return {"id": note_id, **_current_note}

    client.notes.get_note = AsyncMock(side_effect=get_note)
    client.notes.create_note = AsyncMock(
        return_value={
            "id": 78,
            "title": "Packing list",
            "content": "Tent and stove",
            "category": "Trips",
            "etag": "e78",
            "modified": 1767225600,
            "favorite": False,
            "readonly": False,
        }
    )
    boards, stacks = _due_board()
    client.deck.get_boards = AsyncMock(return_value=boards)
    client.deck.get_stacks = AsyncMock(return_value=stacks)
    return client


@pytest.fixture
def provider_url() -> Iterator[str]:
    """The real server, stateless with JSON responses, on a free local port."""
    from nextcloud_mcp_server import plugins  # noqa: PLC0415
    from nextcloud_mcp_server.app import _app_extensions  # noqa: PLC0415
    from nextcloud_mcp_server.apps.document_viewer import tools as dv  # noqa: PLC0415
    from nextcloud_mcp_server.apps.record_viewer import tools as rv  # noqa: PLC0415
    from nextcloud_mcp_server.config import Settings  # noqa: PLC0415
    from nextcloud_mcp_server.errors import NextcloudMCPServer  # noqa: PLC0415
    from nextcloud_mcp_server.server import (
        deck,  # noqa: PLC0415
        notes,  # noqa: PLC0415
    )
    from nextcloud_mcp_server.server.confirm_writes import (  # noqa: PLC0415
        install_list_tools_marker,
    )
    from nextcloud_mcp_server.vector.store.qdrant import (  # noqa: PLC0415
        QdrantVectorStore,
    )

    example = _example_plugin()
    viewer_settings = MagicMock(vector_sync_enabled=True)
    viewer_settings.get_collection_name.return_value = "pact"
    client = _fake_client()
    with (
        patch.object(dv, "get_client", AsyncMock(return_value=client)),
        patch.object(
            dv,
            "get_vector_store",
            AsyncMock(return_value=QdrantVectorStore(FakeQdrant(_PAYLOADS), "pact")),
        ),
        patch.object(dv, "get_settings", return_value=viewer_settings),
        patch.object(dv, "browser_base", return_value=None),
        # The record viewer reads the note through the real fetch_document_text
        # (the indexer's title rebuild); no browser base means no deep-link
        # capability call.
        patch.object(rv, "get_client", AsyncMock(return_value=client)),
        patch.object(rv, "browser_base", return_value=None),
        # deck_get_cards_by_due_date reads the fake board, and its rows get
        # card links under a fixed browser base (doc_type needs none).
        patch.object(deck, "get_client", AsyncMock(return_value=client)),
        patch.object(notes, "get_client", AsyncMock(return_value=client)),
        patch(
            "nextcloud_mcp_server.astrolabe_links.get_settings",
            return_value=MagicMock(nextcloud_browser_url=_BROWSER_BASE),
        ),
        # Only the example plugin, enabled: an installed sar plugin is not
        # part of this contract.
        patch.object(plugins, "load_plugins", return_value=(example,)),
        patch.dict(os.environ, {"EXAMPLE_PLUGIN_ENABLED": "true"}),
        # Single-user mode (ADR-043 §9A): no OAuth, so a request without a token
        # passes the scope checks. Pinned here, not read from the environment,
        # where a login-flow setting refuses every call for lacking a token.
        patch(
            "nextcloud_mcp_server.auth.scope_authorization.get_settings",
            return_value=MagicMock(enable_login_flow=False),
        ),
    ):
        mcp = NextcloudMCPServer(
            "Nextcloud MCP",
            extensions=_app_extensions(
                MagicMock(spec=Settings, vector_sync_enabled=True)
            ),
        )
        deck.configure_deck_tools(mcp)
        notes.configure_notes_tools(mcp)
        install_list_tools_marker(mcp)
        app = mcp.streamable_http_app(stateless_http=True, json_response=True)
        # Bound here and handed to uvicorn, so no other process can take the
        # port between picking it and serving on it.
        sock = socket.socket()
        sock.bind(("127.0.0.1", 0))
        port = sock.getsockname()[1]
        server = uvicorn.Server(uvicorn.Config(app, log_level="warning"))
        thread = threading.Thread(
            target=server.run, kwargs={"sockets": [sock]}, daemon=True
        )
        thread.start()
        deadline = time.monotonic() + 10
        while not server.started:
            if time.monotonic() > deadline or not thread.is_alive():
                pytest.fail("in-process MCP server did not start")
            time.sleep(0.05)
        try:
            # The verifier requires the host to be spelled localhost. Its HTTP
            # client tries each address localhost resolves to, so ::1 first
            # still reaches 127.0.0.1.
            yield f"http://localhost:{port}"
        finally:
            server.should_exit = True
            thread.join(timeout=10)
            sock.close()
            assert not thread.is_alive(), "in-process MCP server did not stop"


def test_verify_astrolabe_mcp_jsonrpc_pact(provider_url: str) -> None:
    """The server honours every /mcp interaction astrolabe published."""
    verifier = Verifier(PROVIDER_NAME).add_transport(url=provider_url)
    verifier.state_handler(
        _PROVIDER_STATES
        | {"a new note can be created": lambda **_: _ask_new_note(provider_url)},
        teardown=False,
    )

    if _LOCAL_PACT_DIR:  # an explicit local pact wins over the broker
        # A state without a handler fails here, naming them all, before the
        # pact core would retry its state change for minutes.
        if missing := unhandled_states(
            _LOCAL_PACT_DIR, PROVIDER_NAME, _PROVIDER_STATES
        ):
            pytest.fail(f"pact provider states without a handler: {missing}")
        # Strict on purpose: a local dir is a pact someone chose to check, so
        # finding none there is an error, unlike an empty broker.
        verifier.add_source(_LOCAL_PACT_DIR)
    elif pact_url := os.environ.get("PACT_URL"):
        # One pact version, from a broker webhook (pact.yml, Deck #1462).
        verifier.add_source(
            pact_url, username=_BROKER_USERNAME, password=_BROKER_PASSWORD
        )
    else:
        broker = verifier.broker_source(
            _BROKER_URL,
            username=_BROKER_USERNAME,
            password=_BROKER_PASSWORD,
            selector=True,
        )
        # Pending: a new astrolabe interaction reports without failing this
        # build until it has verified once.
        broker.include_pending()
        # WIP: astrolabe's feature-branch pacts verify here before they merge.
        # Fixed on purpose: the date only bounds which branch pacts count as
        # WIP, and this provider had none before it.
        broker.include_wip_since("2026-12-01")
        broker.consumer_version(main_branch=True)
        broker.consumer_version(deployed_or_released=True)
        provider_branch = os.environ.get("PACT_PROVIDER_BRANCH")
        if provider_branch:
            broker.provider_branch(provider_branch)
        broker.build()
        # No pact yet is not a failure: astrolabe publishes this contract on its
        # own cadence, and until then there is nothing to verify.
        verifier.set_error_on_empty_pact(enabled=False)

    if os.environ.get("PACT_PUBLISH_RESULTS", "").lower() == "true":
        verifier.set_publish_options(
            version=os.environ.get("PACT_PROVIDER_VERSION", "dev"),
            branch=os.environ.get("PACT_PROVIDER_BRANCH"),
        )

    verifier.verify()
