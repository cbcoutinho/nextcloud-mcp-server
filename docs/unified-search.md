# Unified Search (`nc_search`)

The MCP server can query **Nextcloud's own search stack** through the search
providers registered with Nextcloud's Unified Search. It calls the core OCS
routes, as the calling user:

- `GET /ocs/v2.php/search/providers`: the providers available to the user
- `GET /ocs/v2.php/search/providers/{providerId}/search`: one provider's results

Nextcloud enforces its own ACLs on every result. The MCP server never talks to
a search engine (such as Elasticsearch) directly.

**No vector sync is needed.** The tools need neither `VECTOR_SYNC_ENABLED` nor a
database, so they work in every deployment mode: single-user,
`multi_user_basic` (also with `VECTOR_SYNC_ENABLED=false`), Login Flow v2 and
OAuth. They are separate from `nc_semantic_search`, which searches this
server's own Qdrant index. Neither falls back to nor fuses with the other.

## Tools

| Tool | What it does |
|------|--------------|
| `nc_search_list_providers` | Lists the providers you can query: `id`, `app_id`, `name`, `order` and the filters each supports, in Nextcloud's order |
| `nc_search` | Searches one or more providers and returns the results grouped per provider |

Both are read-only and registered under the app name `unified_search`
(`--enable-app unified_search`). They are on by default and are not gated on
any app's capabilities: the routes are part of Nextcloud core.

### `nc_search` parameters

| Parameter | Meaning |
|-----------|---------|
| `term` | What to search for. Required, not blank |
| `providers` | Provider ids to query. Omit it for the default (below) |
| `since` / `until` | ISO 8601 bounds. Sent only to providers that advertise the filter; any other named provider is skipped with a reason and not called |
| `person` | Only results involving this user id. Same rule as `since` |
| `limit` | Results per provider, 1-25 |
| `cursor` | A group's `cursor`, to read its next page. Only with exactly one provider |

Each group carries `provider_id`, `name`, `is_paginated`, `cursor`, `entries`,
`withheld_count` and `error`. One provider failing (an HTTP error, a 400, a
timeout) sets that group's `error` and leaves the other groups intact.

Each entry has `title`, `subline`, `url` (the `resourceUrl`), `file_id`,
`path`, `last_modified` and the remaining provider `attributes`. UI-only fields
(`thumbnailUrl`, `icon`, `rounded`) are dropped. A file hit's `path` is in the
form the `nc_webdav_*` tools take, so it can be passed to `nc_webdav_read_file`.
It comes from the `files` provider's attributes, or from the `dir` and
`scrollto` parameters of a Files app link (fulltextsearch). A `/f/{id}` short
link gives `file_id` only.

For `fulltextsearch` entries the title prefix `(<content provider>) ` is split
off into `source`, with the matching text in `excerpt` and the document's title
in `document_title`.

## Default provider

With `providers` omitted, exactly one provider is queried:

1. `fulltextsearch` (file **content**, OCR text included) when it is available to you;
2. else `files`, which matches file **names** and metadata only;
3. if neither is available, `nc_search` returns an error that points to
   `nc_search_list_providers`.

Other providers (Mail, Deck, Talk, ...) are queried only when named in
`providers`.

For `fulltextsearch`, `term` uses the Full Text Search query syntax, passed
through unchanged. Several words match files containing **any** of them;
`+word` requires a word, `-word` excludes it, `"two words"` matches the
phrase, and `prefix*` matches a prefix. For example, `+invoice +2026 -draft`.

An empty `fulltextsearch` result can also mean that its search backend is down:
the fulltextsearch provider reports a backend failure as no hits.

## Making full-text search available

Install and configure, on the Nextcloud side:

1. the **fulltextsearch** app,
2. **files_fulltextsearch** (the content provider for files),
3. a search platform and backend, for example **fulltextsearch_elasticsearch**
   with an Elasticsearch server (optionally with OCR),

then index (`occ fulltextsearch:index`). The provider then shows up in
`nc_search_list_providers` as `fulltextsearch`, and `nc_search` uses it by
default. The MCP server needs no configuration for this.

Elasticsearch 8 and 9 both work: fulltextsearch_elasticsearch bundles an
elasticsearch-php client for each (`lib/Vendor8` and `lib/Vendor`). The
compose profile below uses 9.

To try it locally, the `fulltextsearch` compose profile starts Elasticsearch and
a post-installation hook sets up the three apps:

```bash
docker compose --profile fulltextsearch --profile single-user up --build -d
uv run pytest tests/integration/test_unified_search_fulltextsearch.py -v
```

## Result cap

Nextcloud caps `limit` with the system setting
`unified-search.max-results-per-request` (25 by default). Use `cursor` to read
further pages of a paginated provider.

## Scopes

Both tools require the `search.read` scope. On top of that, a provider is
hidden from both tools when your token lacks the scopes of its app:

| Provider ids | Also needs |
|---|---|
| `files`, `fulltextsearch` | `files.read` |
| `search-deck-card-board`, `search-deck-comment` | `deck.read` |
| `mail` | `mail.read` |
| `talk-conversations`, `talk-message`, `talk-message-current` | `talk.read` |
| `notes` | `notes.read` |
| `collectives`, `collectives-pages`, `collectives-page-content` | `collectives.read` |
| `calendar` | `calendar.read` |
| `tasks` | `todo.read` + `calendar.read` |
| `contacts` | `contacts.read` |

Any other provider stays visible with `search.read` alone. Where the server
does not enforce scopes (the BasicAuth modes), nothing is hidden.

### Nextcloud app-password scope `core:search:read`

Nextcloud protects the Unified Search routes with its own app-password scope,
`core:search:read`, but enforces it only for app passwords that **carry a
scope list**. An app password without one has full access.

- App passwords this server provisions through **Login Flow v2** are created
  without a scope list, so they reach Unified Search as they are.
- If you supply an app password you created **with scopes** yourself (for
  example in single-user or `multi_user_basic` mode), it must include
  `core:search:read`, or Nextcloud refuses the search routes.

## Tag policy (`EXCLUDED_TAGS` / `ALLOWED_TAGS`)

With no tag list set, nothing is filtered and no tag lookup is made. When
`EXCLUDED_TAGS` or `ALLOWED_TAGS` is set (see
[Tag-Based File Exclusion](configuration.md#tag-based-file-exclusion-optional)),
entries are handled by provider group:

| Group | Providers | Handling |
|---|---|---|
| Policed | `files`, `fulltextsearch`, `comments`, `systemtags`, `collectives`, `collectives-pages`, `collectives-page-content` | Checked by path, fail-closed: an entry whose path is excluded, is outside the allowlist, or cannot be determined is withheld |
| Exempt | `calendar`, `tasks`, `contacts`, `search-deck-card-board`, `search-deck-comment`, `mail`, `talk-conversations`, `talk-message`, `talk-message-current`, `notes`, `settings`, `users`, `appstore` | Returned unfiltered, as those apps' own tools are |
| Any other provider | | All entries withheld while a policy is set: it may be file-backed |

Withheld entries are counted in the group's `withheld_count`, so a client can
tell "filtered" from "no hits".

## Excluded provider: `astrolabe_semantic`

Astrolabe registers a provider, `astrolabe_semantic`, that calls back into this
MCP server's own Qdrant search. It is never listed by
`nc_search_list_providers`, and `nc_search` never sends it a request: naming it
in `providers` returns an error on its group saying it is excluded. Use
`nc_semantic_search` for that index.
