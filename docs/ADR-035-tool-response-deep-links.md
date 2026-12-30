# ADR-035: Deep links from tool responses back to Nextcloud

**Status:** Accepted
**Date:** 2026-08-12
**Supersedes:** none
**Related:** ADR-017 (tool annotations), PR #1273 (`SemanticSearchResult.url`)

## Context

`nc_semantic_search` was the only tool that gave a user a way back to the source
of an answer: `SemanticSearchResult.url` carries a deep link into the Astrolabe
chunk viewer, built by `astrolabe_links.chunk_url()`. Every other tool returned
ids and titles with no way to reach the content in Nextcloud — an agent could say
"your Q3 plan note mentions X" but could not offer to open it.

We wanted the same affordance for the Notes, Files and Deck tools.

## Decision

**Deep links are a `url` field on the response models, populated by a
`@with_links` decorator (`nextcloud_mcp_server/links.py`).**

Two sub-decisions carry the weight.

### 1. A response field, not MCP `_meta`

The obvious home for "metadata a host renders as UI" is `_meta` on the tool
result. We rejected it **for now**, because no client consumes it:

- pydantic-ai discards `_meta` in `_map_mcp_tool_result` (pydantic-ai#6613)
- microsoft/agent-framework does not respect `CallToolResult._meta` (#2284)
- openai-agents-python has no support (openai-agents-python#2367)
- Claude Code filters tool metadata before the model sees it (claude-code#9767)
- Claude Desktop reads only `content`, ignoring `structuredContent`
  (blockscout/mcp-server#324), and does not surface resource entries
  (claude-ai-mcp#287)

`resource_link` content blocks — the spec-native way to return a link — are
subject to the same gap today.

A plain field reaches every client now, because FastMCP serialises the response
model into **both** `content` (JSON text) and `structuredContent`. It also puts
the link in front of the model itself, which is what lets an agent offer the link
in its reply rather than relying on host chrome.

This is explicitly **not** a judgement that `_meta` is wrong or unavailable. It
is available on the protocol version we target: `Result._meta` has existed since
`schema/2024-11-05/schema.ts`, the 2025-11-25 schema defines it with
`CallToolResult extends Result`, and our pinned `mcp` 1.29
(`LATEST_PROTOCOL_VERSION = "2025-11-25"`) carries it and passes it through
dispatch verbatim. The blocker is purely client support. Adopting it later is
tracked on Deck board 12; the intended key is `com.astrolabecloud.mcp/links`,
legal under the 2025-11-25 naming rules because a prefix is reserved only when
its *second* label is `mcp`/`modelcontextprotocol`.

### 2. A decorator, not population at each construction site

Three responses out of five would have been easy to fill in where they are
built. The other two are why we did not:

`DeckCard` and `DeckCardSummary` carry `stackId` but **no `boardId`**, while
Deck's route is `/apps/deck/board/{boardId}/card/{cardId}`. The board id lives
either on an enclosing model (`BoardOverviewResponse.board_id`,
`DeckStack.boardId`) or in the tool's own arguments (`deck_get_cards(board_id=…)`).
Only a wrapper sees both the returned model and the call's arguments, so the
decorator threads a small context dict down the walk.

The alternative — adding `boardId` to the card models — would change what the
Deck API layer returns to satisfy a presentation concern, and would still leave
~30 construction sites to edit.

**Amended (card links):** cards now link through Deck's redirect route,
`/index.php/apps/deck/card/{cardId}`, so the board-id threading described above
is gone. Opened directly, an `/index.php/apps/deck/board/{b}/card/{c}` URL lands
at a doubled `/apps/deck/index.php/apps/deck/...` path on any instance with
pretty URLs, because Deck's `router.js` builds its history base from
`generateUrl()` and assumes that contains `/index.php/`. The server answers the
redirect route with `linkToRouteAbsolute()`, which leaves `index.php` out exactly
when pretty URLs are on. The route has existed since Deck 1.6.1 (Nextcloud 23),
so no supported Deck version lacks it. Board and stack links have no redirect
route; they follow the pretty-URL rule below instead. The decorator stays,
because it is still the one place every tool's links are filled in.

### 4. App routes follow the instance's pretty-URL setting

**Amended.** A link is one of two kinds of route:

- A **server route** is answered by the server itself, with a redirect or a
  download: `/index.php/f/{fileid}`, Deck's card redirect route and Deck's
  attachment route. `/index.php` works on these whether pretty URLs are on or
  off, so they keep it.
- An **app route** returns the app's page, and the app's own frontend router
  then reads the rest of the path, assuming the form the instance uses. Links to
  a note, a Deck board or stack, and a collective or page in Collectives are
  app routes. With pretty URLs on, an `/index.php/apps/notes/note/{id}` link lands on
  a doubled `/apps/notes/index.php/apps/notes/...` path: Notes opens the note
  viewed last, and Collectives shows no page. With pretty URLs off, the bare
  `/apps/...` form returns 404. The server answers 200 to the wrong form, so
  only the link's path shows the bug, not a status check.

Neither form can be hardcoded, so app routes take the form the instance reports:
`capabilities.core["mod-rewrite-working"]` on the OCS capabilities endpoint,
which Nextcloud computes with the same expression as the frontend's
`modRewriteWorking`. Only an explicit `true` drops `/index.php`. A missing or
non-boolean value, or a failed lookup, keeps `/index.php` (what every link used
before), and the lookup never fails the tool call. The value comes from the
per-user capabilities cache in `capabilities.py`, and `@with_links` reads it only
when the response holds an item with an app route, so file-only responses cost
no lookup. `record_url()`, which builds the record viewer's `deep_link` outside
the walker, takes the same value. A base URL with a subdirectory keeps working:
the prefix goes after the base.

Collectives links are built from ids alone, `/apps/collectives/c-{collectiveId}`
and `.../c-{collectiveId}/p-{pageId}`; the app opens them and then rewrites the
address with the real slugs (checked on Collectives 4.8). A page does not carry
its collective's id, so its builder reads `collective_id` from the response
holding it (`GetPageResponse` gained that field). Trashed collectives and pages
get no link, since they do not open.

`with_links` returns the same model instance it received, so declared return
annotations stay truthful, the advertised `outputSchema` is unchanged, and the
"every tool returns a `BaseResponse` model" rule in `CLAUDE.md` continues to hold
verbatim. (An earlier `_meta` design required returning `CallToolResult` and
would have needed a carve-out there.)

### 3. Two links where a result is both a passage and a file

`SemanticSearchResult` keeps `url` pointing at the Astrolabe **chunk viewer**
(the passage that matched) and adds `file_url` pointing at the **file itself**
(`/index.php/f/{fileid}`), for `doc_type="file"` only. They answer different
questions — "show me the quote in context" vs "open the document" — and
overloading one field would have forced every caller to guess which it got.

`file_url` costs nothing to build: for files the indexed `doc_id` **is** the
Nextcloud fileid (`vector/scanner.py`), so no lookup is involved. It is `None`
for every other `doc_type`, because no other indexed id is a fileid and feeding
a note id to `/f/` opens an unrelated file.

`ReadFileResponse` gains a plain `url` for the same reason — an agent that has
just read a degraded parse should be able to offer the original. That one is
**not** free: a WebDAV `GET` returns no `OC-FileId` header (only `PUT` does), so
`nc_webdav_read_file` resolves the id with a Depth-0 PROPFIND
(`WebDAVClient.get_fileid`), skipped entirely when no browser base URL is
configured. It is stamped onto the response after the read rather than passed
into all five `ReadFileResponse(...)` sites, so a site that is added later
cannot silently return `None`.

### 5. Linkable rows name their type in `doc_type`

**Amended (Deck card #895).** A `url` alone does not tell a client what the row
is. Astrolabe builds its links from structured tool results, never from the
model's text, and it needs a type word for the link's label and for its
Sources list. Without one it either has to guess the type from each tool's row
shape (a per-tool list that drifts with every new tool) or leave the row
unlinked. Due-date card lists and file listings were left unlinked for exactly
that reason.

So every item model in `_URL_BUILDERS` that is a document of an indexed type
also declares `doc_type`, with the word `nc_semantic_search` uses for it
(`INDEXED_DOC_TYPES` in `vector/scanner.py`):

| `doc_type` | Models |
|---|---|
| `note` | `Note`, `NoteSearchResult`, `CreateNoteResponse`, `UpdateNoteResponse`, `AppendContentResponse` |
| `file` | `FileInfo` (files and folders alike) |
| `deck_card` | `DeckCard`, `DeckCardSummary`, `DueCardRow`, `CreateCardResponse`, `CardOperationResponse` |
| `collective_page` | `PageInfo`, `CreatePageResponse`, `UpdatePageContentResponse` |

It is a `Literal` field with a constant default, not something `@with_links`
stamps in. So it is in every serialisation, whether or not a browser base URL is
configured, it appears in `outputSchema` (an additive change), and size budgets
that measure serialised rows (`_fit_due_rows` in `server/deck.py`) count it
without special handling. `url` keeps its meaning and its builders; the row is
linkable when its `url` is set.

Deck boards, stacks and attachments, and Collectives collectives, have a `url`
but no word in `INDEXED_DOC_TYPES` (they are containers or attachments, not
indexed documents), so they get no `doc_type`. `tests/unit/test_links_doc_type.py`
fails when a model in `_URL_BUILDERS` neither declares a `doc_type` from
`INDEXED_DOC_TYPES` nor is listed in its exempt dict with a reason.

The `_meta` channel of decision 1 is unchanged by this: the server still emits
no `com.astrolabecloud.mcp/links`, and Astrolabe does not read `_meta`. It reads
only a tool result's text content, and a `_meta` list built before Astrolabe cuts
an oversized result could name rows the model never saw. Adopting `_meta` stays
with its own card on Deck board 12.

## Consequences

- Adding an app means one registry entry plus one `url` field. A unit test
  asserts every registered model declares the field, so the two cannot drift.
- **A link is either usable or absent.** Missing `file_id` or no
  configured base URL all yield `None` rather than a URL that 404s — the caller
  cannot distinguish a broken link from a working one, but `None` is unambiguous.
  This follows `chunk_url`'s existing contract.
  One weaker case: a card link goes through Deck's redirect route, so a card
  deleted after the response was built does not 404. Deck redirects a card the
  user cannot read to its board list instead.
- No new configuration: the base URL comes from `astrolabe_browser_base()`
  (`NEXTCLOUD_PUBLIC_URL` → `NEXTCLOUD_PUBLIC_ISSUER_URL` → `NEXTCLOUD_HOST`).
  Deployments that never set a public URL simply get no links.
- Response schemas gain an optional field — additive and backwards compatible.
- Server routes hardcode `/index.php`, as `ASTROLABE_APP_PATH` does, and app
  routes add it when the instance needs it (decision 4). These are URLs a browser
  opens, so `BaseNextcloudClient._resolve_url` never sees them and the "never
  hardcode `/index.php`" rule for API paths does not apply.
- `list_directory`'s PROPFIND now requests `oc:fileid`. It previously did not,
  so `FileInfo.file_id` was always `None` for directory listings even though the
  model declared it — a latent gap the file links surfaced. The search PROPFINDs
  already asked for it.

## Alternatives considered

**`_meta` on the tool result** — rejected for now; see above. Tracked for later.

**`resource_link` content blocks** — spec-native and the best long-term answer
for host-rendered links, but not surfaced by clients today, and one block per
item inflates large listings. Revisit alongside `_meta`.

**A Pydantic `computed_field` on each model** — no decorator at all, and the URL
would always be present. Rejected because it cannot work for cards (the board id
is not on the model), so it would have meant two mechanisms instead of one, and
it would couple model serialisation to global configuration. (Card links no
longer need the board id, see the amendment under decision 2, but the coupling
to global configuration still rules this out.)
