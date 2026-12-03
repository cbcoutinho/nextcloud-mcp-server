# Notes App

### Notes Tools

| Tool | Description |
|------|-------------|
| `nc_notes_create_note` | Create a new note with title, content, and category |
| `nc_notes_update_note` | Update an existing note by ID |
| `nc_notes_append_content` | Append content to an existing note with a clear separator |
| `nc_notes_delete_note` | Delete a note by ID |
| `nc_notes_get_attachment` | Read a note's attachment: images come back as images, other files as text or base64 |
| `nc_notes_upload_attachment` | Attach a file (e.g. an image) to a note, optionally appending the Markdown that shows it |
| `nc_notes_search_notes` | Search notes by title or content (keyword search) |
| `nc_notes_list_notes` | List notes (optionally one exact category) with id, title and category, plus `total_found` — the full count, unaffected by `limit` (default 100) |
| `nc_notes_semantic_search` | Search notes by meaning using vector embeddings (requires vector sync) |
| `nc_notes_semantic_search_answer` | Search notes semantically and generate a natural language answer via MCP sampling (requires vector sync and sampling-capable MCP client) |

### Note Attachments

`nc_notes_upload_attachment` stores a file through the Notes attachment API
(Notes 4.12.3 or later), so it lands where the Notes app keeps the note's
attachments and shows up in the note like one added in the Notes app. The file
is passed base64-encoded in `content_base64`, or as `local_path`, a file on the
MCP server's own host (see below). The response gives the stored `filename` and the
`markdown` that shows it, and `insert_into_note=True` appends that markdown to
the end of the note, guarded by the note's ETag:

```python
await nc_notes_upload_attachment(
    note_id=123,
    filename="whiteboard.png",
    content_base64=png_b64,
    insert_into_note=True,
)
# filename: ".attachments.123/whiteboard.png"
# markdown: "![whiteboard.png](.attachments.123/whiteboard.png)"
```

A phone photo of a few MB is too large to pass as base64 in one tool call. For
a server that runs next to the agent (stdio), `local_path` reads the file from
disk instead, and `filename` defaults to its name:

```python
await nc_notes_upload_attachment(
    note_id=123, local_path="/home/me/Pictures/IMG_0042.jpg", insert_into_note=True
)
```

`local_path` is **off by default**. The file is read with the MCP server
process's permissions, so enable it with `NOTES_ATTACHMENT_LOCAL_PATHS=true`
only where the agent may read that host's files anyway, typically a stdio
server on the agent's own machine, never a shared HTTP deployment. The path
must be absolute and name a readable regular file. Both inputs are capped at
`WEBDAV_WRITE_MAX_MB` (default 50).

A name that is taken is stored as `name (1).ext`, so uploading twice stores two
copies. If the note changes while the link is being added, the note is left as
it was and the error names the stored file. Add the markdown yourself rather
than uploading again.

`nc_notes_get_attachment` reads one back through the same API, so it works for
notes in any category. Pass the path the note links to
(`.attachments.123/whiteboard.png`) or just the file name. A PNG, JPEG, GIF or
WebP comes back as an image block a vision model can look at. An image over
3.5 MB, such as many phone photos, is sent as a smaller copy, at most 1568
pixels on its longer edge, and `message` says so. An image over 40 MB is not
returned.

Any other file comes back in `content`, and `encoding` says how: `utf-8` for a
text file, `base64` for the rest. Over 5 MB `content` is empty and `message`
says why.

The `nc://Notes/{note_id}/attachments/{attachment_filename}` resource returns
the stored bytes of any attachment up to 5 MB, images included. A slash in the
path is written as `%2F`.

Please note the following behavior regarding attachments:

* When a note is deleted, its attachments remain in the system. This matches the behavior of the official Nextcloud Notes app.
* Orphaned attachments (attachments whose parent notes have been deleted) may accumulate over time.
* WebDAV permissions must be properly configured for attachment operations to work correctly.
