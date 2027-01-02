# Notes App

### Notes Tools

| Tool | Description |
|------|-------------|
| `nc_notes_create_note` | Create a new note with title, content, and category |
| `nc_notes_update_note` | Update an existing note by ID |
| `nc_notes_append_content` | Append content to an existing note with a clear separator |
| `nc_notes_delete_note` | Delete a note by ID |
| `nc_notes_search_notes` | Keyword search: every term must appear in the title, category or content; newest first (see [Keyword search](#keyword-search-nc_notes_search_notes)) |
| `nc_notes_list_notes` | List notes (optionally one exact category) with id, title and category, plus `total_found` — the full count, unaffected by `limit` (default 100) |
| `nc_notes_semantic_search` | Search notes by meaning using vector embeddings (requires vector sync) |
| `nc_notes_semantic_search_answer` | Search notes semantically and generate a natural language answer via MCP sampling (requires vector sync and sampling-capable MCP client) |

### Confirmed writes (clients that opt in)

`nc_notes_create_note`, `nc_notes_update_note` and `nc_notes_append_content` ask for confirmation **only** when the client opts in by declaring the
client extension `nextcloud-mcp/confirm-writes` (the Nextcloud Assistant in
Astrolabe does). For such a request:

- `tools/list` marks these tools with
  `_meta["nextcloud-mcp/confirmation"] = "elicitation"`;
- each call asks one form-mode question (a single boolean `confirm`) naming the
  note (title and category) and showing the new content (the first 2,000 characters), and writes
  only after an accept with `confirm: true`;
- any other answer, or a client that opted in but cannot answer a form, returns
  an error starting `Not changed:` and writes nothing.

Every other client, including one that supports elicitation but does not opt
in, gets the usual behaviour: no question, same arguments, same result. See
ADR-043 §4.

### Keyword search (`nc_notes_search_notes`)

`nc_notes_search_notes` runs the Notes app's own search provider through
Nextcloud's Unified Search (`/ocs/v2.php/search/providers/notes/search`), as
the calling user, in a single request.

- **Matching.** The query is split on whitespace. A note matches only if
  *every* term appears, case-insensitively, as a substring of its title,
  category or content (`gro milk` finds a note titled "Groceries" that mentions
  "milk").
- **Order.** Results are ordered by last modified, newest first. There is no
  relevance ranking.
- **Fields.** Each result has `id`, `title` and `url`. `score` is always null
  and `category` always empty: the provider reports neither. Use
  `nc_notes_get_note` for the full note.
- **Count and `limit`.** `total_found` counts every match. The optional `limit`
  only cuts `results`, which may then hold fewer entries than `total_found`.
  Without `limit`, every match is returned.
- **Empty query.** An empty or whitespace-only query is rejected with an error.
  Use `nc_notes_list_notes` to list every note.
- **Cost.** Matching runs inside Nextcloud, which still reads all of the user's
  notes for each search. What this design removes is the transfer of every
  note to the MCP server and the scoring in Python that the earlier
  implementation did.

### Note Attachments

This server supports adding and retrieving note attachments via WebDAV. Please note the following behavior regarding attachments:

* When a note is deleted, its attachments remain in the system. This matches the behavior of the official Nextcloud Notes app.
* Orphaned attachments (attachments whose parent notes have been deleted) may accumulate over time.
* WebDAV permissions must be properly configured for attachment operations to work correctly.
