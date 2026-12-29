"""Deep links from tool responses back to the content in Nextcloud's web UI.

A tool opts in with :func:`with_links`. The decorator walks the response the tool
already built and fills in each linkable item's ``url`` field in place; nothing
else about the tool changes, and it still returns the same ``BaseResponse`` model.

The links live in the response body rather than in the result's ``_meta`` because
``_meta`` is dropped by every MCP client today, whereas MCPServer serialises the
model into both ``content`` and ``structuredContent``.

Links to an app's page (a note, a Deck board, a collective) carry ``/index.php``
only when the instance does not serve pretty URLs, as its
``core.mod-rewrite-working`` capability reports; see the route constants below.
See ``docs/ADR-035-tool-response-deep-links.md``.
"""

import functools
import logging
from collections.abc import Callable, Iterator
from typing import Any, NamedTuple

from mcp.server.mcpserver import Context
from nextcloud_client.models.deck import (
    DeckAttachment,
    DeckBoard,
    DeckBoardSummary,
    DeckCard,
    DeckCardSummary,
    DeckStack,
)
from pydantic import BaseModel

# The resolver is app-agnostic despite the module it lives in: it validates that
# the configured Nextcloud base URL is something a browser can actually open.
from nextcloud_mcp_server.astrolabe_links import astrolabe_browser_base as browser_base
from nextcloud_mcp_server.capabilities import mod_rewrite_working
from nextcloud_mcp_server.context import get_client
from nextcloud_mcp_server.models.collectives import (
    Collective,
    CreateCollectiveResponse,
    CreatePageResponse,
    ListTrashedCollectivesResponse,
    ListTrashedPagesResponse,
    PageInfo,
    UpdatePageContentResponse,
)
from nextcloud_mcp_server.models.deck import (
    CardOperationResponse,
    CreateCardResponse,
    DueCardRow,
)
from nextcloud_mcp_server.models.notes import (
    AppendContentResponse,
    CreateNoteResponse,
    Note,
    NoteSearchResult,
    UpdateNoteResponse,
)
from nextcloud_mcp_server.models.webdav import FileInfo

logger = logging.getLogger(__name__)

# These are URLs a browser opens, so BaseNextcloudClient._resolve_url — which
# prepends /index.php for bare /apps/... API calls — never sees them.
#
# Two kinds of route, because an app's frontend router and the server disagree
# about /index.php:
#
# * Server routes. The server answers them itself (a redirect or a download), so
#   /index.php works whether pretty URLs are on or off. They spell it out, as
#   ASTROLABE_APP_PATH does.
_FILE_PATH = "/index.php/f/{file_id}"
# Deck's redirect route rather than /board/{b}/card/{c}: the server answers it
# with linkToRouteAbsolute(), which drops index.php exactly when pretty URLs are
# on, and it needs no board id.
_CARD_PATH = "/index.php/apps/deck/card/{card_id}"
_DECK_FILE_PATH = "/index.php/apps/deck/cards/{card_id}/attachment/{attachment_id}"
#
# * App routes. The server serves the app's page and the app's router reads the
#   rest of the path, assuming the form the instance uses. On an instance with
#   pretty URLs, an /index.php/apps/notes/... link lands on a doubled
#   /apps/notes/index.php/apps/notes/... path (Notes then opens the previously
#   viewed note, Collectives shows nothing), and without pretty URLs a bare
#   /apps/... link 404s. Neither form can be hardcoded, so these paths carry no
#   prefix and are appended to ``_Bases.app``, which follows the instance's
#   ``core.mod-rewrite-working`` capability (see :func:`app_base`).
_NOTE_ROUTE = "/apps/notes/note/{note_id}"
_BOARD_ROUTE = "/apps/deck/board/{board_id}"
# Ids are enough: Collectives opens c-<id> and c-<id>/p-<id> and then rewrites
# the address with the real slugs.
_COLLECTIVE_ROUTE = "/apps/collectives/c-{collective_id}"
_PAGE_ROUTE = _COLLECTIVE_ROUTE + "/p-{page_id}"


def app_base(base: str, pretty_urls: bool | None) -> str:
    """The base an app route is appended to.

    ``pretty_urls`` is the instance's ``core.mod-rewrite-working`` capability.
    Only an explicit ``True`` drops ``/index.php``: when the capability is
    missing or could not be read, ``/index.php`` is kept, because it is what
    worked before this rule existed.
    """
    return base if pretty_urls is True else base + "/index.php"


class _Bases(NamedTuple):
    """What a URL builder needs besides the item itself."""

    #: Browser base URL; server routes are appended to it.
    base: str
    #: :func:`app_base` for this instance; app routes are appended to it.
    app: str
    #: The model holding the item, for items that lack an id their link needs
    #: (a Collectives page does not carry its collective's id).
    parent: BaseModel | None = None


def _note_url(bases: _Bases, item: Any) -> str | None:
    return bases.app + _NOTE_ROUTE.format(note_id=item.id)


def file_url(base: str | None, file_id: int | str | None) -> str | None:
    """Link that opens a file in Nextcloud's Files UI, or None.

    Public because two callers reach it outside the response walk: the semantic
    search tool, whose file results carry the fileid as their ``doc_id``, and
    ``nc_webdav_read_file``, which resolves one per read. Both would otherwise
    re-spell ``_FILE_PATH``.

    Returns None when there is no browser-reachable base URL, and when the id is
    missing — PROPFIND does not always return one, and Nextcloud's /f/ route
    needs it, so an id-less link would 404. Absent beats broken: a caller cannot
    tell a dead link from a live one, whereas None is unambiguous.
    """
    if not base or file_id is None:
        return None
    return base + _FILE_PATH.format(file_id=file_id)


def record_url(
    base: str | None, doc_type: str, doc_id: int, pretty_urls: bool | None = None
) -> str | None:
    """Link to an indexed non-file item (the record viewer), or None.

    Only notes and Deck cards have a route that opens one item; news items and
    mail messages get None rather than a link to the whole app. ``pretty_urls``
    is the instance's ``core.mod-rewrite-working`` capability, as for
    :func:`app_base`.
    """
    if not base:
        return None
    if doc_type == "note":
        return app_base(base, pretty_urls) + _NOTE_ROUTE.format(note_id=doc_id)
    if doc_type == "deck_card":
        return base + _CARD_PATH.format(card_id=doc_id)
    return None


def page_url(
    base: str | None,
    collective_id: int | str | None,
    page_id: int,
    pretty_urls: bool | None = None,
) -> str | None:
    """Link that opens a Collectives page, or None without a base or collective.

    For callers outside the response walk (semantic search results), which know
    the page's collective from the index rather than from a parent model.
    """
    if not base or collective_id is None:
        return None
    return app_base(base, pretty_urls) + _PAGE_ROUTE.format(
        collective_id=collective_id, page_id=page_id
    )


def _file_url(bases: _Bases, item: Any) -> str | None:
    return file_url(bases.base, item.file_id)


def _board_url(bases: _Bases, item: Any) -> str | None:
    return bases.app + _BOARD_ROUTE.format(board_id=item.id)


def _stack_url(bases: _Bases, item: Any) -> str | None:
    # Deck has no per-stack route; its board is the closest thing that opens.
    return bases.app + _BOARD_ROUTE.format(board_id=item.boardId)


def _card_url(bases: _Bases, item: Any) -> str | None:
    return bases.base + _CARD_PATH.format(card_id=item.id)


def _attachment_url(bases: _Bases, item: Any) -> str | None:
    # type="file" attachments are Files shares, so the file itself opens — this
    # is what Deck's own AttachmentList.vue links to. type="deck_file" ones live
    # in Deck's private storage and only have its download route.
    return file_url(
        bases.base, item.extendedData.fileid
    ) or bases.base + _DECK_FILE_PATH.format(card_id=item.cardId, attachment_id=item.id)


def _card_operation_url(bases: _Bases, item: Any) -> str | None:
    return bases.base + _CARD_PATH.format(card_id=item.card_id)


def _collective_url(bases: _Bases, item: Any) -> str | None:
    # A trashed collective does not open; the trash listing's items get no link.
    if isinstance(bases.parent, ListTrashedCollectivesResponse) or getattr(
        item, "trashTimestamp", None
    ):
        return None
    return bases.app + _COLLECTIVE_ROUTE.format(collective_id=item.id)


def _page_url(bases: _Bases, item: Any) -> str | None:
    # A page does not carry its collective's id; every response that holds pages
    # does, as ``collective_id``. A trashed page does not open.
    collective_id = getattr(bases.parent, "collective_id", None)
    if (
        collective_id is None
        or item.trashTimestamp
        or isinstance(bases.parent, ListTrashedPagesResponse)
    ):
        return None
    return bases.app + _PAGE_ROUTE.format(collective_id=collective_id, page_id=item.id)


def _created_page_url(bases: _Bases, item: Any) -> str | None:
    return bases.app + _PAGE_ROUTE.format(
        collective_id=item.collective_id, page_id=item.id
    )


#: Item model -> the function that builds its browser URL. Every model listed
#: here must declare a ``url`` field; ``test_links.py`` asserts that, because a
#: registry entry whose model lacks the field would silently produce no link.
#:
#: DeckLabel is deliberately absent: every board and card carries a list of them
#: and Deck has no route that opens one.
_URL_BUILDERS: dict[type[BaseModel], Callable[[_Bases, Any], str | None]] = {
    Note: _note_url,
    NoteSearchResult: _note_url,
    CreateNoteResponse: _note_url,
    UpdateNoteResponse: _note_url,
    AppendContentResponse: _note_url,
    FileInfo: _file_url,
    DeckBoard: _board_url,
    DeckBoardSummary: _board_url,
    DeckStack: _stack_url,
    DeckCard: _card_url,
    DeckAttachment: _attachment_url,
    DeckCardSummary: _card_url,
    CreateCardResponse: _card_url,
    DueCardRow: _card_url,
    CardOperationResponse: _card_operation_url,
    Collective: _collective_url,
    CreateCollectiveResponse: _collective_url,
    PageInfo: _page_url,
    CreatePageResponse: _created_page_url,
    UpdatePageContentResponse: _created_page_url,
}

#: Builders that append an app route, so need ``core.mod-rewrite-working``. A
#: response holding none of these models costs no capability lookup.
_APP_ROUTE_BUILDERS = frozenset(
    {_note_url, _board_url, _stack_url, _collective_url, _page_url, _created_page_url}
)


def attach_urls(result: BaseModel, pretty_urls: bool | None = None) -> None:
    """Fill in ``url`` on every linkable item inside ``result``, in place.

    ``pretty_urls`` is the instance's ``core.mod-rewrite-working`` capability
    (see :func:`app_base`). A no-op when no browser-reachable base URL is
    configured.
    """
    base = browser_base()
    if base is None:
        # browser_base already logged why, when the value was set but unusable.
        return
    app = app_base(base, pretty_urls)
    for item, parent, build in _linkable(result):
        url = build(_Bases(base, app, parent), item)
        if url is not None:
            setattr(item, "url", url)


def _linkable(
    item: BaseModel, parent: BaseModel | None = None
) -> Iterator[tuple[BaseModel, BaseModel | None, Callable[[_Bases, Any], str | None]]]:
    """Every registered item under ``item``, with its parent and builder."""
    fields = type(item).model_fields

    build = _URL_BUILDERS.get(type(item))
    if build is not None and "url" in fields:
        yield item, parent, build

    # Response models are finite trees, so the recursion needs no depth cap or
    # cycle handling. Two levels deep is routine: BoardOverviewResponse holds
    # stacks, which hold cards.
    for name in fields:
        value = getattr(item, name, None)
        if isinstance(value, BaseModel):
            yield from _linkable(value, item)
        elif isinstance(value, (list, tuple)):
            for element in value:
                if isinstance(element, BaseModel):
                    yield from _linkable(element, item)


def _find_context(args: tuple, kwargs: dict) -> Context | None:
    for value in (*args, *kwargs.values()):
        if isinstance(value, Context):
            return value
    return None


async def pretty_urls(client: Any) -> bool | None:
    """The instance's ``core.mod-rewrite-working`` capability, or None.

    For :func:`app_base` and :func:`record_url`. None when the lookup fails or
    the instance does not say: a link is a nicety, so reading the capability
    must never fail the tool call.
    """
    try:
        return await mod_rewrite_working(client, client.username)
    except Exception as exc:  # noqa: BLE001 — fall back to /index.php links
        logger.debug("Could not read mod-rewrite-working (%s); keeping /index.php", exc)
        return None


async def _pretty_urls_for(ctx: Context | None) -> bool | None:
    """:func:`pretty_urls` for the user behind ``ctx``; None without one."""
    if ctx is None or browser_base() is None:
        return None
    try:
        client = await get_client(ctx)
    except Exception as exc:  # noqa: BLE001 — fall back to /index.php links
        logger.debug("No client to read mod-rewrite-working (%s)", exc)
        return None
    return await pretty_urls(client)


def with_links(fn):
    """Fill in ``url`` on the response this tool returns.

    Place it below ``@require_scopes`` and above ``@instrument_tool``::

        @mcp.tool(...)
        @require_scopes("notes.read")
        @with_links
        @instrument_tool
        async def nc_notes_list_notes(...) -> ListNotesResponse: ...

    The wrapped tool returns the same model it built, so its declared return
    annotation stays truthful and the advertised ``outputSchema`` is unchanged.
    """

    @functools.wraps(fn)
    async def wrapper(*args: Any, **kwargs: Any) -> Any:
        result = await fn(*args, **kwargs)
        if isinstance(result, BaseModel):
            pretty_urls = None
            if any(b in _APP_ROUTE_BUILDERS for _, _, b in _linkable(result)):
                pretty_urls = await _pretty_urls_for(_find_context(args, kwargs))
            attach_urls(result, pretty_urls)
        return result

    # Marks the tool as opted in, so a test can check that every tool returning
    # a linkable model actually applies this decorator — the registry test alone
    # cannot see that. Written into __dict__ because that is precisely what
    # functools.wraps copies, so the flag stays visible through any outer
    # decorator (@require_scopes) on the fully decorated tool.
    wrapper.__dict__["__with_links__"] = True
    return wrapper
