"""Unit tests for the deep links that point tool responses back at Nextcloud.

The contract these pin: a link is either usable or absent. A URL built from a
missing id would 404, which is worse than no link at all — the caller cannot tell
a broken link from a working one, whereas ``None`` is unambiguous.
"""

from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch
from urllib.parse import urlparse

import pytest
from mcp.server.mcpserver import Context
from nextcloud_client.models.deck import (
    DeckAttachment,
    DeckBoard,
    DeckBoardSummary,
    DeckCard,
    DeckCardSummary,
    DeckStack,
)

from nextcloud_mcp_server import capabilities
from nextcloud_mcp_server.links import (
    _URL_BUILDERS,
    attach_urls,
    file_url,
    record_url,
    with_links,
)
from nextcloud_mcp_server.models.collectives import (
    Collective,
    CreateCollectiveResponse,
    CreatePageResponse,
    GetPageResponse,
    ListCollectivesResponse,
    ListPagesResponse,
    ListTrashedCollectivesResponse,
    ListTrashedPagesResponse,
    PageInfo,
    SearchPagesResponse,
)
from nextcloud_mcp_server.models.deck import (
    BoardOverviewResponse,
    CardOperationResponse,
    CreateCardResponse,
    ListBoardsResponse,
    ListCardsResponse,
    StackOverview,
)
from nextcloud_mcp_server.models.notes import (
    CreateNoteResponse,
    Note,
    NoteSearchResult,
    SearchNotesResponse,
)
from nextcloud_mcp_server.models.webdav import (
    DirectoryListing,
    FileInfo,
    FilesByTagResponse,
)

pytestmark = pytest.mark.unit

BASE = "https://nc.example.com"


def _settings(browser_url: str | None = BASE) -> SimpleNamespace:
    """Settings-shaped object exposing only what ``browser_base`` reads."""
    return SimpleNamespace(nextcloud_browser_url=browser_url)


def _attach(result, browser_url: str | None = BASE, pretty_urls: bool | None = None):
    """Run the walker with a stubbed browser base URL."""
    with patch(
        "nextcloud_mcp_server.astrolabe_links.get_settings",
        return_value=_settings(browser_url),
    ):
        attach_urls(result, pretty_urls)
    return result


def _note(note_id: int = 42) -> Note:
    return Note(id=note_id, title="T", content="c", category="", modified=0, etag="e")


def _card(card_id: int = 42, stack_id: int = 3) -> DeckCard:
    return DeckCard(
        id=card_id,
        title="C",
        stackId=stack_id,
        type="plain",
        order=0,
        archived=False,
        owner="alice",
    )


# --- route builders ---------------------------------------------------------


def test_note_url_points_at_the_notes_app():
    assert _attach(_note(42)).url == f"{BASE}/index.php/apps/notes/note/42"


def test_note_write_envelopes_are_linked_too():
    """An agent that just created a note should get a link to open it."""
    created = _attach(CreateNoteResponse(id=7, title="T", category="", etag="e"))
    assert created.url == f"{BASE}/index.php/apps/notes/note/7"


def test_file_url_uses_the_fileid_permalink():
    info = FileInfo(name="a.txt", path="/a.txt", is_directory=False, file_id=99)
    assert _attach(info).url == f"{BASE}/index.php/f/99"


def test_file_without_a_fileid_gets_no_link():
    """PROPFIND does not always return one, and /f/ needs it."""
    info = FileInfo(name="a.txt", path="/a.txt", is_directory=False, file_id=None)
    assert _attach(info).url is None


def test_file_url_builder_is_callable_outside_the_walk():
    """Two callers reach it directly: the semantic search tool (whose file
    results carry the fileid as their doc_id) and nc_webdav_read_file."""
    assert file_url(BASE, 99) == f"{BASE}/index.php/f/99"
    # doc_id arrives as a str on the search path.
    assert file_url(BASE, "99") == f"{BASE}/index.php/f/99"


@pytest.mark.parametrize(
    "base, file_id", [(None, 99), ("", 99), (BASE, None)], ids=["none", "empty", "noid"]
)
def test_file_url_builder_omits_the_link_when_it_would_be_broken(base, file_id):
    assert file_url(base, file_id) is None


def test_stack_links_to_its_board():
    """Deck has no route that opens a single stack."""
    stack = DeckStack(id=3, title="S", boardId=7, order=0, deletedAt=0)
    assert _attach(stack).url == f"{BASE}/index.php/apps/deck/board/7"


def test_every_board_summary_in_a_board_list_is_linked():
    """deck_get_boards returns summaries by default; each row keeps its link."""
    response = ListBoardsResponse(
        boards=[
            DeckBoardSummary(id=7, title="A"),
            DeckBoardSummary(id=8, title="B", archived=True, deletedAt=1),
        ],
        total=2,
    )
    _attach(response)
    assert [b.url for b in response.boards] == [
        f"{BASE}/index.php/apps/deck/board/7",
        f"{BASE}/index.php/apps/deck/board/8",
    ]


def _attachment(attachment_id: int = 5, **extended) -> DeckAttachment:
    return DeckAttachment(
        id=attachment_id,
        cardId=42,
        type="file" if extended else "deck_file",
        data="a.pdf",
        lastModified=0,
        createdAt=0,
        createdBy="alice",
        deletedAt=0,
        extendedData=extended,
    )


def test_file_attachment_links_to_the_shared_file():
    """type="file" is a Files share, so the file itself opens — same link the
    Deck UI builds in AttachmentList.vue."""
    assert _attach(_attachment(fileid=99)).url == f"{BASE}/index.php/f/99"


def test_deck_file_attachment_links_to_decks_download_route():
    """type="deck_file" lives in Deck's private storage; there is no /f/ id."""
    assert (
        _attach(_attachment()).url
        == f"{BASE}/index.php/apps/deck/cards/42/attachment/5"
    )


def test_card_attachments_are_linked_through_the_card():
    card = _card(42)
    card.attachments = [_attachment(fileid=99)]
    _attach(card)
    assert card.attachments[0].url == f"{BASE}/index.php/f/99"


def test_attachment_survives_an_empty_extended_data():
    """Deck leaves extendedData [] when the underlying file is gone."""
    attachment = DeckAttachment.model_validate(
        {
            "id": 5,
            "cardId": 42,
            "type": "deck_file",
            "data": "a.pdf",
            "lastModified": 0,
            "createdAt": 0,
            "createdBy": "alice",
            "deletedAt": 0,
            "extendedData": [],
        }
    )
    assert (
        _attach(attachment).url == f"{BASE}/index.php/apps/deck/cards/42/attachment/5"
    )


def test_card_operation_response_uses_the_ids_it_carries():
    result = _attach(CardOperationResponse(card_id=42, stack_id=3, board_id=7))
    assert result.url == f"{BASE}/index.php/apps/deck/card/42"


# --- card links -------------------------------------------------------------


def test_card_links_through_decks_redirect_route():
    """Not /board/{b}/card/{c}: opened directly, that lands at a doubled
    /apps/deck/index.php/apps/deck/... path on a pretty-URL instance. The redirect
    route lets the server pick the right form, and needs no board id."""
    response = ListCardsResponse(cards=[_card(42)], total=1)
    _attach(response)
    assert response.cards[0].url == f"{BASE}/index.php/apps/deck/card/42"


def test_cards_nested_in_a_board_overview_are_linked():
    response = BoardOverviewResponse(
        board_id=7,
        title="B",
        total_cards=1,
        stacks=[
            StackOverview(
                id=3,
                title="S",
                card_count=1,
                cards=[DeckCardSummary(id=42, title="C", stackId=3)],
            )
        ],
    )
    _attach(response)
    assert response.stacks[0].cards[0].url == f"{BASE}/index.php/apps/deck/card/42"


def test_created_card_is_linked():
    created = _attach(CreateCardResponse(id=42, title="C", stackId=3))
    assert created.url == f"{BASE}/index.php/apps/deck/card/42"


# --- nested collections -----------------------------------------------------


def test_every_item_in_a_list_response_is_linked():
    response = SearchNotesResponse(
        results=[NoteSearchResult(id=1, title="a"), NoteSearchResult(id=2, title="b")],
        query="q",
        total_found=2,
    )
    _attach(response)
    assert [r.url for r in response.results] == [
        f"{BASE}/index.php/apps/notes/note/1",
        f"{BASE}/index.php/apps/notes/note/2",
    ]


def test_directory_listing_links_each_entry_that_can_be_linked():
    listing = DirectoryListing(
        path="/",
        files=[
            FileInfo(name="a", path="/a", is_directory=False, file_id=1),
            FileInfo(name="b", path="/b", is_directory=False, file_id=None),
        ],
        total_count=2,
        directories_count=0,
        files_count=2,
    )
    _attach(listing)
    assert listing.files[0].url == f"{BASE}/index.php/f/1"
    assert listing.files[1].url is None


def test_files_by_tag_links_each_entry_that_can_be_linked():
    """nc_webdav_find_by_tag_name's results link the same way a directory listing's do -
    both hold plain FileInfo entries, so one registry entry covers both tools."""
    found = FilesByTagResponse(
        tag="invoice",
        tag_id=7,
        files=[
            FileInfo(name="a", path="/a", is_directory=False, file_id=1),
            FileInfo(name="b", path="/b", is_directory=False, file_id=None),
        ],
        total_count=2,
    )
    _attach(found)
    assert found.files[0].url == f"{BASE}/index.php/f/1"
    assert found.files[1].url is None


# --- absent or unusable configuration ---------------------------------------


def test_no_configured_base_url_means_no_links():
    """Rather than a relative or half-formed URL."""
    assert _attach(_note(), browser_url=None).url is None


def test_unusable_base_url_means_no_links():
    """A bare host:port is not something a browser can open."""
    assert _attach(_note(), browser_url="internal-host:8080").url is None


def test_built_urls_are_absolute_and_browser_openable():
    parsed = urlparse(_attach(_note()).url)
    assert parsed.scheme in ("http", "https")
    assert parsed.netloc


def test_a_trailing_slash_on_the_base_url_does_not_double_up():
    assert _attach(_note(42), browser_url=f"{BASE}/").url == (
        f"{BASE}/index.php/apps/notes/note/42"
    )


# --- registry integrity -----------------------------------------------------


def test_every_registered_model_declares_a_url_field():
    """The walker silently skips a registered model that lacks the field.

    This is the guard that keeps the registry and the models in step: adding a
    builder without the matching field would otherwise produce no link and no
    error.
    """
    missing = [
        model.__name__ for model in _URL_BUILDERS if "url" not in model.model_fields
    ]
    assert not missing, f"registered without a url field: {missing}"


# --- the decorator ----------------------------------------------------------


async def test_decorator_returns_the_same_model_instance():
    """It fills a field in place; it must not re-wrap or copy the response."""

    @with_links
    async def tool(**kwargs):
        return _note(42)

    with patch(
        "nextcloud_mcp_server.astrolabe_links.get_settings",
        return_value=_settings(),
    ):
        result = await tool()

    assert isinstance(result, Note)
    assert result.url == f"{BASE}/index.php/apps/notes/note/42"


async def test_decorator_passes_through_a_non_model_return():
    @with_links
    async def tool():
        return {"raw": "dict"}

    assert await tool() == {"raw": "dict"}


# --- app routes and pretty URLs ---------------------------------------------
#
# A server route (/f/, Deck's card redirect) works with /index.php either way.
# An app route is read by the app's own router, so its form must match the
# instance: no /index.php exactly when core.mod-rewrite-working is true. The
# server answers 200 for both forms, so only the path tells them apart.

#: capability value -> the prefix app routes must carry.
PRETTY_CASES = [(True, ""), (False, "/index.php"), (None, "/index.php")]


def _board(board_id: int = 7) -> DeckBoard:
    # The builder reads only the id; the full model needs owner, ACL, users...
    return DeckBoard.model_construct(id=board_id, title="B")


def _collective(collective_id: int = 4, **extra) -> Collective:
    return Collective(
        id=collective_id,
        circleId="c",
        name="Handbook",
        level=1,
        canEdit=True,
        canShare=True,
        pageMode=0,
        **extra,
    )


def _page(page_id: int = 9, **extra) -> PageInfo:
    return PageInfo(
        id=page_id,
        title="P",
        fileName="P.md",
        filePath="",
        parentId=0,
        timestamp=0,
        size=0,
        **extra,
    )


@pytest.mark.parametrize(("pretty", "prefix"), PRETTY_CASES)
def test_note_link_follows_mod_rewrite_working(pretty, prefix):
    note = _attach(_note(137), pretty_urls=pretty)
    assert note.url == f"{BASE}{prefix}/apps/notes/note/137"


@pytest.mark.parametrize(("pretty", "prefix"), PRETTY_CASES)
def test_board_and_stack_links_follow_mod_rewrite_working(pretty, prefix):
    board = _attach(_board(7), pretty_urls=pretty)
    stack = _attach(
        DeckStack(id=3, title="S", boardId=7, order=0, deletedAt=0), pretty_urls=pretty
    )
    assert board.url == f"{BASE}{prefix}/apps/deck/board/7"
    assert stack.url == f"{BASE}{prefix}/apps/deck/board/7"


@pytest.mark.parametrize("pretty", [True, False, None])
def test_server_routes_keep_index_php_whatever_the_capability(pretty):
    """The server redirects these itself, so /index.php is right either way."""
    card = _attach(CreateCardResponse(id=42, title="C", stackId=3), pretty_urls=pretty)
    listing = _attach(
        DirectoryListing(
            path="/",
            files=[FileInfo(name="a", path="/a", is_directory=False, file_id=1)],
            total_count=1,
            directories_count=0,
            files_count=1,
        ),
        pretty_urls=pretty,
    )
    assert card.url == f"{BASE}/index.php/apps/deck/card/42"
    assert listing.files[0].url == f"{BASE}/index.php/f/1"


@pytest.mark.parametrize(("pretty", "prefix"), PRETTY_CASES)
def test_collective_links_follow_mod_rewrite_working(pretty, prefix):
    listed = _attach(
        ListCollectivesResponse(collectives=[_collective(4)], total=1),
        pretty_urls=pretty,
    )
    created = _attach(CreateCollectiveResponse(id=5, name="N"), pretty_urls=pretty)
    assert listed.collectives[0].url == f"{BASE}{prefix}/apps/collectives/c-4"
    assert created.url == f"{BASE}{prefix}/apps/collectives/c-5"


@pytest.mark.parametrize(("pretty", "prefix"), PRETTY_CASES)
def test_page_links_follow_mod_rewrite_working(pretty, prefix):
    """Pages take their collective id from the response that holds them."""
    expected = f"{BASE}{prefix}/apps/collectives/c-4/p-9"
    listed = _attach(
        ListPagesResponse(pages=[_page(9)], total=1, collective_id=4),
        pretty_urls=pretty,
    )
    found = _attach(
        SearchPagesResponse(results=[_page(9)], total=1, query="q", collective_id=4),
        pretty_urls=pretty,
    )
    got = _attach(GetPageResponse(page=_page(9), collective_id=4), pretty_urls=pretty)
    created = _attach(
        CreatePageResponse(id=9, title="P", collective_id=4, parent_id=0),
        pretty_urls=pretty,
    )
    assert listed.pages[0].url == expected
    assert found.results[0].url == expected
    assert got.page.url == expected
    assert created.url == expected


def test_page_without_a_known_collective_gets_no_link():
    assert _attach(GetPageResponse(page=_page(9))).page.url is None


def test_trashed_collectives_and_pages_get_no_link():
    trashed_collectives = _attach(
        ListTrashedCollectivesResponse(collectives=[_collective(4)], total=1)
    )
    trashed_pages = _attach(
        ListTrashedPagesResponse(pages=[_page(9)], total=1, collective_id=4)
    )
    stamped = _attach(
        ListPagesResponse(
            pages=[_page(9, trashTimestamp=1700000000)], total=1, collective_id=4
        )
    )
    assert trashed_collectives.collectives[0].url is None
    assert trashed_pages.pages[0].url is None
    assert stamped.pages[0].url is None
    assert _attach(_collective(4, trashTimestamp=1700000000)).url is None


@pytest.mark.parametrize(("pretty", "prefix"), PRETTY_CASES)
def test_a_base_url_with_a_subdirectory_is_kept(pretty, prefix):
    sub = f"{BASE}/nextcloud"
    note = _attach(_note(137), browser_url=sub, pretty_urls=pretty)
    assert note.url == f"{sub}{prefix}/apps/notes/note/137"


@pytest.mark.parametrize(("pretty", "prefix"), PRETTY_CASES)
def test_record_url_follows_the_same_rule_for_notes(pretty, prefix):
    assert record_url(BASE, "note", 137, pretty) == (
        f"{BASE}{prefix}/apps/notes/note/137"
    )
    assert record_url(BASE, "deck_card", 3, pretty) == (
        f"{BASE}/index.php/apps/deck/card/3"
    )


# --- the capability, read by the decorator -----------------------------------


def _ocs(core: object) -> dict:
    return {"ocs": {"data": {"capabilities": {"core": core}}}}


@pytest.fixture
def ctx_client():
    """A tool context whose client answers the capabilities lookup."""
    capabilities.clear_cache()
    client = MagicMock(username="alice")
    client.capabilities = AsyncMock()
    with (
        patch(
            "nextcloud_mcp_server.astrolabe_links.get_settings",
            return_value=_settings(),
        ),
        patch(
            "nextcloud_mcp_server.links.get_client",
            AsyncMock(return_value=client),
        ),
    ):
        yield MagicMock(spec=Context), client
    capabilities.clear_cache()


@pytest.mark.parametrize(
    ("core", "prefix"),
    [
        ({"mod-rewrite-working": True}, ""),
        ({"mod-rewrite-working": False}, "/index.php"),
        ({}, "/index.php"),
        ({"mod-rewrite-working": "yes"}, "/index.php"),
        ("not-a-dict", "/index.php"),
    ],
)
async def test_decorator_reads_mod_rewrite_working(ctx_client, core, prefix):
    ctx, client = ctx_client
    client.capabilities.return_value = _ocs(core)

    @with_links
    async def tool(ctx):
        return _note(137)

    result = await tool(ctx=ctx)
    assert result.url == f"{BASE}{prefix}/apps/notes/note/137"


async def test_a_failed_capability_lookup_keeps_index_php(ctx_client):
    """A link is a nicety: the tool call still succeeds."""
    ctx, client = ctx_client
    client.capabilities.side_effect = RuntimeError("OCS down")

    @with_links
    async def tool(ctx):
        return _collective(4)

    result = await tool(ctx)
    assert result.url == f"{BASE}/index.php/apps/collectives/c-4"


async def test_no_client_keeps_index_php(ctx_client):
    ctx, _ = ctx_client

    @with_links
    async def tool(ctx):
        return _note(137)

    with patch(
        "nextcloud_mcp_server.links.get_client",
        AsyncMock(side_effect=ValueError("no credentials")),
    ):
        result = await tool(ctx=ctx)
    assert result.url == f"{BASE}/index.php/apps/notes/note/137"


async def test_server_route_only_responses_skip_the_lookup(ctx_client):
    ctx, client = ctx_client

    @with_links
    async def tool(ctx):
        return CreateCardResponse(id=42, title="C", stackId=3)

    result = await tool(ctx=ctx)
    assert result.url == f"{BASE}/index.php/apps/deck/card/42"
    client.capabilities.assert_not_awaited()
