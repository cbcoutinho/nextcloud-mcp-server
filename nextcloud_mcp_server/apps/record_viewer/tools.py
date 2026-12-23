"""MCP Apps record viewer (ADR-043 §10).

One read-only tool bound to ``ui://nextcloud-mcp/record-viewer.html``: open an
indexed item that isn't a file (a note, Deck card, news item, mail message or
Collectives page)
as text, with the passage a search hit or citation points at marked. The text
is fetched live with the caller's own credentials and rebuilt exactly as the
indexer built it, so chunk offsets from the index point into it.
"""

import logging
from pathlib import Path
from typing import Annotated, Literal, get_args

from mcp.server.mcpserver import Context
from mcp.types import CallToolResult, TextContent
from pydantic import Field

from nextcloud_mcp_server.apps import app_tool, inline_shared, register_view
from nextcloud_mcp_server.auth.scope_authorization import (
    InsufficientScopeError,
    check_scopes,
)
from nextcloud_mcp_server.context import get_client
from nextcloud_mcp_server.links import (
    browser_base,
    page_url,
    pretty_urls,
    record_url,
)
from nextcloud_mcp_server.search.context import fetch_document_text
from nextcloud_mcp_server.vector.collective_resolver import resolve_collective_id

logger = logging.getLogger(__name__)

_VIEW_FILE = Path(__file__).with_name("view.html")
# shortcut: one result carries the whole text, cut at this many characters; page
# it like read_document_text if host result limits (#1779) turn out lower.
MAX_TEXT_CHARS = 1_000_000
PREVIEW_CHARS = 500

RecordType = Literal[
    "note", "deck_card", "news_item", "mail_message", "collective_page"
]
# The scope each type needs. One tool serves every type: it publishes all of them
# (a host mints the call's token from them) and checks the one a call needs.
READ_SCOPES: dict[str, str] = {
    "note": "notes.read",
    "deck_card": "deck.read",
    "news_item": "news.read",
    "mail_message": "mail.read",
    "collective_page": "collectives.read",
}

RECORD_URI = register_view(
    "ui://nextcloud-mcp/record-viewer.html",
    lambda: _view_html(),
    title="Record viewer",
)


@app_tool(
    RECORD_URI,
    *sorted(READ_SCOPES.values()),
    title="Open Record",
    effect="read",
    any_scope=True,
    launch={
        "placement": "record_action",
        "label": "Open",
        "icon": "text-box-search-outline",
        "applies_to": {"doc_types": list(get_args(RecordType))},
    },
)
async def open_record(
    ctx: Context,
    doc_type: RecordType,
    doc_id: Annotated[int, Field(ge=1)],
    chunk_start: Annotated[int | None, Field(ge=0)] = None,
    chunk_end: Annotated[int | None, Field(ge=0)] = None,
) -> CallToolResult:
    """Open an indexed note, Deck card, news item, mail message or Collectives page.

    ``doc_type`` and ``doc_id`` are the values search results carry. Pass
    ``chunk_start`` and ``chunk_end``, a chunk's character offsets from a search
    result or citation link, to mark that passage. ``focus`` in the result is
    the marked passage, or null when the offsets no longer fit the text (it
    changed since it was indexed). Needs the read scope of the item's app
    (notes.read, deck.read, news.read, mail.read or collectives.read).
    Read-only.
    """
    scope = READ_SCOPES[doc_type]
    allowed, missing = await check_scopes(ctx, scope)
    if not allowed:
        raise InsufficientScopeError(
            sorted(missing), f"Opening a {doc_type} needs the {scope} scope"
        )
    if (chunk_start is None) != (chunk_end is None):
        raise ValueError("Pass chunk_start and chunk_end together")
    client = await get_client(ctx)
    text = await fetch_document_text(client, str(doc_id), doc_type, client.username)
    if text is None:
        raise ValueError(f"{doc_type} {doc_id} not found or not accessible")
    size = len(text)
    truncated = size > MAX_TEXT_CHARS
    text = text[:MAX_TEXT_CHARS]
    focus = None
    if chunk_start is not None and chunk_end is not None:
        if chunk_start < chunk_end <= len(text):
            focus = {"start": chunk_start, "end": chunk_end}
    # The indexer puts each type's title first: note, card, news or page title,
    # mail subject.
    title = text.split("\n", 1)[0].strip()[:200] or f"{doc_type} {doc_id}"
    structured = {
        "doc_type": doc_type,
        "doc_id": doc_id,
        "title": title,
        # Offsets count code points, as Python indexes str (the view uses
        # Array.from, not UTF-16 indexes).
        "text": text,
        "size": size,
        "truncated": truncated,
        "focus": focus,
        # ADR-035 link to the item in Nextcloud; None for news and mail, or
        # without a browser base URL.
        "deep_link": await _deep_link(client, doc_type, doc_id),
    }
    lines = [f"{title} ({doc_type} {doc_id}, {size} characters)"]
    if truncated:
        lines.append(f"Shown: the first {MAX_TEXT_CHARS} characters.")
    if focus:
        lines += ["Marked passage:", text[chunk_start:chunk_end][:PREVIEW_CHARS]]
    else:
        if truncated and chunk_end is not None and len(text) < chunk_end <= size:
            lines.append("The passage lies past the part shown; it is not marked.")
        elif chunk_start is not None:
            lines.append(
                "The passage offsets don't fit the current text; it changed "
                "since it was indexed."
            )
        lines.append(text[:PREVIEW_CHARS])
    return CallToolResult(
        content=[TextContent(type="text", text="\n".join(lines))],
        structured_content=structured,
    )


async def _deep_link(client, doc_type: str, doc_id: int) -> str | None:
    base = browser_base()
    if doc_type == "collective_page":
        return await _page_link(client, base, doc_id)
    # Only a note link is an app route whose form depends on pretty URLs (see
    # links.app_base); skip the capability lookup for the others.
    pretty = await pretty_urls(client) if base and doc_type == "note" else None
    return record_url(base, doc_type, doc_id, pretty)


async def _page_link(client, base: str | None, page_id: int) -> str | None:
    """The Collectives route of a page; its collective comes from the index,
    or from the caller's collectives when the page is not indexed yet."""
    if not base:
        return None
    collective_id = await resolve_collective_id(
        client, client.username, str(page_id), None
    )
    if collective_id is None:
        return None
    return page_url(base, collective_id, page_id, await pretty_urls(client))


def _view_html() -> str:
    return inline_shared(_VIEW_FILE.read_text())
