# Unified Search

| Tool | Description |
|------|-------------|
| `nc_unified_search_list_providers` | List the search providers the instance offers to the user (`files`, `calendar`, `mail`, ...) |
| `nc_unified_search` | Search with one provider, as the Nextcloud search bar does, one page at a time |

Both need the `unified_search.read` scope. Unified Search is part of the
Nextcloud server, so the tools are not gated on an app.

## Why

Every Nextcloud app can register a provider with Unified Search, so these tools
reach whatever the instance has installed with no index of the MCP server's
own: core providers (files, calendar, contacts, Talk, Mail, Deck, ...) and apps
that bring full-text or OCR search, such as `fulltextsearch`. The results are
the ones the user sees in the web UI, under the user's own permissions.

This complements `nc_semantic_search`, which searches by meaning but needs a
vector database and its own indexing.

## Searching

1. Call `nc_unified_search_list_providers` and pick a provider `id`.
2. Call `nc_unified_search(term=..., provider=<id>)`.
3. If `is_paginated` is true, pass the returned `cursor` back to read the next
   page, until a page comes back empty. The cursor is opaque (an offset for some
   providers, a date or id for others): pass it unchanged.

Each hit has `title`, `subline` and `resource_url` (a link to the web UI), plus
the provider's own `attributes`. The files provider sets `attributes.path` and
`attributes.fileId`; use the path with the `nc_webdav_*` tools.

## Limitations

- A search runs against one provider. Searching "everything" means one call
  per provider.
- `limit` is capped by the Nextcloud setting
  `unified_search.max_results_per_request`, so a page can be shorter than
  `limit` and still not be the last.
- Nextcloud answers an unknown provider id with a server error rather than a
  404. The tool then checks the id against the provider list and says which ids
  exist. Because the server error is retried first, that answer takes a few
  seconds.
- Provider-specific filters (`since`, `until`, `person`, ...) are not exposed.
- `EXCLUDED_TAGS` and `ALLOWED_TAGS` apply to hits that carry a `path` attribute,
  which the files provider sets. A provider that reports files without a path
  (some full-text search apps) cannot be checked against the tag lists; disable
  `nc_unified_search` with `MCP_DISABLED_TOOLS`, or restrict the providers with
  the Nextcloud setting `unified_search.providers_allowed`, if that matters.
