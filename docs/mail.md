# Mail App

Tools for the [Nextcloud Mail](https://github.com/nextcloud/mail) app: browsing
accounts and mailboxes, reading and searching messages, sending, saving drafts,
and managing message state (flags, tags, move, delete).

### Mail Tools

| Tool | Description |
|------|-------------|
| `nc_mail_list_accounts` | List the user's configured mail accounts |
| `nc_mail_list_mailboxes` | List the mailboxes (folders) of an account |
| `nc_mail_list_messages` | List message envelopes in a mailbox, with an optional filter query (see below) |
| `nc_mail_get_message` | Get one message with its full body and attachment metadata |
| `nc_mail_get_message_source` | Get a message's raw RFC 2822 source (all headers) |
| `nc_mail_get_attachment` | Download one attachment (base64; capped at 5 MB inline) |
| `nc_mail_view_attachment` | Show an image attachment to a vision model as an image, scaled to a useful size |
| `nc_mail_send_message` | Send a message via the account's outbox |
| `nc_mail_save_draft` | Save a message, optionally with files from Nextcloud Files attached, to the account's Drafts mailbox **without sending it** |
| `nc_mail_update_draft` | Revise a saved draft (subject, body, recipients, attachments) by replacing it, **without sending it** |
| `nc_mail_set_flags` | Mark read/unread, star, mark answered or junk |
| `nc_mail_create_tag` | Create a tag, or look up an existing one by name |
| `nc_mail_set_tag` / `nc_mail_remove_tag` | Add / remove a tag on a message |
| `nc_mail_move_message` | Move a message to another mailbox |
| `nc_mail_delete_message` | Move a message to Trash; `permanent=true` deletes a message already in Trash for good |

### Scopes

| Scope | Covers |
|-------|--------|
| `mail.read` | The listing, reading and attachment tools |
| `mail.write` | Flags, tags, move, delete |
| `mail.send` | `nc_mail_send_message` |
| `mail.draft` | `nc_mail_save_draft`, `nc_mail_update_draft` |

The scopes are independent: none implies another. In particular `mail.draft`
does not grant sending, and `mail.send` does not grant saving drafts. Granting
`mail.read` + `mail.draft` while withholding `mail.send` lets an agent read mail
and prepare replies that a person reviews and sends.

`mail.draft` does include one deletion: `nc_mail_update_draft` moves the draft
it replaces to trash. This is deliberate, since replacing is the only way to
change an IMAP draft, and it is limited to drafts an assistant wrote. The tool
refuses any message that is not both:

- in its account's Drafts mailbox, so it cannot be used to delete other mail,
  and
- marked as AI-generated (`X-AI-Generated: 1`), which every draft
  `nc_mail_save_draft` saves carries. A draft the user wrote, or one where they
  unticked "Mark as AI generated", is theirs: `mail.draft` cannot change or
  trash it. Mail reports the marker since 5.12; on older versions every draft
  is refused.

Revising a draft therefore never needs `mail.write`, and granting `mail.draft`
never exposes the user's own drafts to deletion. The replaced draft goes to the
account's trash, not straight to expunge.

### Moving and deleting

`nc_mail_delete_message` never sends a `DELETE` for a message outside Trash.
It first looks up the message's mailbox (`GET /api/messages/{id}/body`) and the
account's `trashMailboxId` (`GET /api/accounts`), then:

| Where the message is | `permanent` | What happens |
|----------------------|-------------|--------------|
| Not in Trash | either | Moved to Trash with the move route, which never expunges |
| In Trash | `false` (default) | Refused: already in Trash, nothing changed |
| In Trash | `true` | `DELETE`, which expunges it for good |
| Mailbox or trash mailbox unknown | either | Refused, nothing changed; the error names what is missing |
| Unknown id (403/404) | either | The usual "Failed deleting message" error |

Trash is the account's `trashMailboxId`, not a mailbox named "Trash". An
account without a trash mailbox cannot delete through this tool. Pass
`permanent=true` only when the user asked for a permanent delete.

Message ids after a move or delete depend on the Mail version:

- **Mail 5.x** drops the cached row and re-caches the message under a new id.
  The old id is stale, and a retry fails (403).
- **Mail 6.x** updates the row in place, so the id stays valid. A repeated
  move is accepted, and a repeated delete finds the message in Trash and is
  refused unless `permanent=true`.

Do not rely on a retry failing. If an id fails after a move, re-list the
destination mailbox to find the message.

### Recipients

`to`, `cc` and `bcc` on `nc_mail_send_message`, `nc_mail_save_draft` and
`nc_mail_update_draft` are arrays of `{"label", "email"}` objects; `label` is optional:

```json
[{"label": "John Doe", "email": "john@example.com"}]
```

The JSON encoding of that array, passed as a string, is also accepted: the MCP
SDK decodes it before validation. A malformed list, an entry without an
`email`, an `email` that is not an address (no `@`, or a space inside), or a
list encoded twice fails argument validation with an error naming the
parameter, before any request reaches the Mail app. Surrounding spaces are
stripped from addresses. `nc_mail_send_message` needs at least one recipient
across `to`, `cc` and `bcc`, so a Bcc-only message is fine.

### Attachments

`nc_mail_send_message` and `nc_mail_save_draft` take an optional
`attachments` list of paths to files in the user's Nextcloud
(`["/Documents/invoice.pdf"]`, at most 20), and `nc_mail_update_draft` takes
the same list as `add_attachments`. They are passed to the Mail app as
its `cloud` attachment type, and Mail copies each file into the message.

Mail drops a `cloud` attachment it cannot use and still sends the message,
raising no error: the file is missing, sits in a share with download disabled,
or Mail could not store its copy. Two checks keep that from passing silently:

1. **Before anything is staged**, every path goes through the same guard as the
   file tools: the file must exist, must not be a folder, and must not be
   hidden by `EXCLUDED_TAGS`/`ALLOWED_TAGS`. This gives a clear error per path.
2. **After Mail stages the message**, the attachments it reports keeping are
   counted against the paths requested. If any is missing (for example a
   view-only share, which the first check cannot see, or a file deleted in
   between), the staged message or draft is deleted and the call fails.

Either way, nothing is sent or saved when an attachment is refused. Attaching
reads the files, so a call with attachments also needs `files.read`; a call
without them still needs only `mail.send` or `mail.draft`.

Cost: one PROPFIND per path, plus building the tag policy once per call. With
no tag list set that is free; with `EXCLUDED_TAGS` or `ALLOWED_TAGS` set it
costs a few requests per configured tag, however many files are attached.

### Saving drafts

`nc_mail_save_draft` prepares a message without sending it. It takes the same
`account_id`, `to`/`cc`/`bcc`, `subject`,
`body` and `is_html` as `nc_mail_send_message`, and saves the result to the
account's IMAP **Drafts** mailbox, where the user finds it in Nextcloud Mail and
in any other mail client and sends it from there.

Under the hood it makes the same two calls as the Mail web UI's composer:

1. `POST /apps/mail/api/drafts` stages the draft in Nextcloud's database
   (Mail 2.2.0+). A staged draft is visible in no mail client.
2. `POST /apps/mail/api/drafts/move/{id}` writes it to the Drafts mailbox with
   the `\Draft` flag (Mail 3.3.0+). The route is named "move" and calls
   `DraftsService::sendMessage`, but it only stores the message on IMAP.
   Nothing is sent over SMTP.

Things worth knowing:

- **No Drafts mailbox?** Mail creates one named `Drafts` on the first save and
  assigns it as the account's drafts mailbox.
- **The draft's id is looked up, conservatively.** Writing the draft to IMAP
  deletes the staging record, and the Mail app returns no id for the IMAP
  copy. The tool therefore lists the Drafts mailbox before the save, syncs and
  lists it again afterwards, and returns as `message_id` the one new message
  with the draft's subject. If there is not exactly one (another draft with
  that subject was saved meanwhile, the listing is sorted oldest first and
  full, or a request failed), `message_id` is null and `message` says why.
  The draft is saved either way; find it in the Drafts mailbox
  (`nc_mail_list_mailboxes` → `specialUse` contains `drafts`).
- **Attachments** work as described [above](#attachments). The response lists
  the names of the files attached.
- **Replies are not linked by headers.** Mail does not write
  `In-Reply-To`/`References` into drafts it saves to IMAP, so the tool has no
  reply-reference parameter. Set the subject (`Re: ...`) and recipients
  yourself. A reply sent from the draft is not linked to the original by
  headers; only clients that also thread by subject will group it.
- **Every draft is marked as AI-generated.** The tool always asks the Mail app
  to mark the draft (Mail 5.12+; older versions ignore it). Mail then writes an
  `X-AI-Generated: 1` header into the draft and pre-ticks "Mark as AI
  generated" when the draft is opened in Nextcloud Mail. The person sending it
  can untick it there.
- **A failed save leaves no staging record behind.** If writing to IMAP fails,
  the tool deletes the staging record before reporting the error. Mail would
  otherwise keep it, marked failed, where nothing lists it.

**Operators with a fixed OIDC client:** `mail.draft` must be in that client's
allowed scopes. Otherwise no token can carry it, the draft tools are hidden
from `list_tools`, and every call is refused. For Nextcloud's `oidc` app, add it in
Nextcloud → Administration → OpenID Connect (the app's `occ` commands can set
`--allowed_scopes` only when creating a client); for an external IdP, add the
scope to the client there. Users then have to re-authorize to get a token that
carries it. On Login Flow v2 deployments, a user whose stored app-password
grant is an explicit list also needs `mail.draft` added via
`nc_auth_update_scopes`. See [Scope Enforcement](login-flow-v2.md#scope-enforcement)
for how the two layers combine.

### Revising drafts

`nc_mail_update_draft` changes a saved draft. IMAP messages cannot be edited
in place, and the Mail app's own draft update route only reaches the staging
record, so the tool replaces the draft the way mail clients save an edit:

1. Load the message (`GET /apps/mail/api/messages/{id}/body`) and check that
   it is in the Drafts mailbox of its account (`mailboxId` equals the
   account's `draftsMailboxId`) and carries the AI-generated marker
   (`hasAiGeneratedHeader`, Mail 5.12+). Anything else is refused before any
   change, so the tool cannot delete other mail or a draft the user wrote,
   even though `mail.draft` does not include `mail.write` (see
   [Scopes](#scopes)).
2. Save a new draft with the changes, through the same two calls as
   `nc_mail_save_draft`.
3. Only once the new draft is on IMAP, move the old one to the account's
   `trashMailboxId` (`POST /apps/mail/api/messages/{id}/move`, which never
   expunges, see [Moving and deleting](#moving-and-deleting)). If that fails,
   or the account has no trash mailbox, the call still succeeds:
   `old_draft_deleted` is false and `warnings` names both ids, so the
   duplicate can be removed by hand.

What you omit is kept from the old draft:

- **Body.** Taken from the draft's stored RFC 2822 source, not from the
  display-ready body the message routes return (sanitized HTML, plain text
  with links turned into anchors and the signature split off). A body that
  cannot be carried over faithfully is refused, and you pass `body` instead:
  an encrypted draft, plain text in `format=flowed`, or HTML that embeds
  inline images (`cid:`). A new `body` keeps the draft's format unless
  `is_html` says otherwise; plain text for an HTML draft is converted.
  `include_signature` defaults to false here, since a kept body already
  contains its signature.
- **Recipients.** `to`, `cc` and `bcc` replace their list when passed (`[]`
  clears it).
- **Attachments.** Copied from the old draft on IMAP (Mail's
  `message-attachment` type), except those whose file name is in
  `remove_attachments`. A name the draft has no attachment of is refused.
  `add_attachments` adds files from Nextcloud Files, with the checks and the
  `files.read` scope described under [Attachments](#attachments). If Mail
  leaves out any attachment, added or copied, the new draft is discarded and
  the old one stays as it was. Inline images of an HTML draft are not carried
  over; `warnings` says so.

The new draft gets a new id, looked up as for `nc_mail_save_draft`
(`message_id`, null when not certain). Like every draft these tools save, it is
marked as AI-generated.

The tool never passes Mail's `draftId` parameter, which is how the web UI
replaces a draft. On create, Mail flags that UID as deleted in the account's
Drafts mailbox without checking that the message is there, and does so before
the new draft is stored. A failed save would then lose the old draft.

### Viewing Image Attachments

`nc_mail_view_attachment` returns an image attachment as an MCP image block,
which clients such as Claude Desktop and Claude Code pass to the model as a
picture. That is the difference to `nc_mail_get_attachment`: it hands the file
back as base64 text inside its JSON, which a model cannot look at.

```python
# A photo, scaled to at most 1568 px on its longer edge (the default)
await nc_mail_view_attachment(message_id=42, attachment_id="2")

# More pixels to read small print, or fewer to save tokens
await nc_mail_view_attachment(message_id=42, attachment_id="2", max_size=2576)
await nc_mail_view_attachment(message_id=42, attachment_id="2", max_size=512)
```

The `attachment_id` is the `id` of an entry in the message's `attachments` list
(from `nc_mail_get_message`).

- **The MCP server decodes it.** The attachment is downloaded as-is, then
  scaled to `max_size` (64 to 2576, the most any Claude model looks at) and
  re-encoded: JPEG, or PNG when the image has transparency. The EXIF
  orientation is applied, so a phone photo arrives upright. JPEG, PNG, GIF,
  WebP, BMP and TIFF work. HEIC does not: unlike files in the Files app, mail
  attachments get no Nextcloud-rendered preview to fall back on, so the tool
  says it cannot show the attachment.
- **Size limits.** A JPEG may have up to 80 megapixels, because the decoder
  skips resolution that would be scaled away. Any other format (PNG, GIF, WebP,
  BMP, TIFF) is decoded in full and is refused above 24 megapixels, which is
  checked from the header before decoding. At most two images are decoded at a
  time (a limit shared with `nc_webdav_view_image`), so a burst of requests
  queues up instead of using memory in parallel.
- **Images only.** An attachment whose type is not `image/*` is refused before
  it is decoded, with a pointer to `nc_mail_get_attachment`. When the mail
  client sent it as the generic `application/octet-stream`, the file name
  decides: `scan.pdf` is refused, `photo.png` or a name without an extension is
  tried.
- **Inline body parts cannot be fetched.** Attachments listed with `id: null`
  have no id to ask for, as with `nc_mail_get_attachment`.
- The structured part of the response says how large the image is, what its
  format is, and how large the attachment was after orientation, so a caller can
  tell whether a higher `max_size` would show more.
- Failures are reported as for `nc_mail_get_attachment`: "Attachment not found"
  for an unknown id, and the HTTP status for anything else Nextcloud answers.

### Marking messages read

`nc_mail_set_flags` changes only the flags you pass; everything else is left
alone. It is the tool to reach for after an agent has processed a message, so it
does not keep looking unhandled:

```
nc_mail_set_flags(message_id=42, seen=True)              # mark read
nc_mail_set_flags(message_id=42, seen=False)             # back to unread
nc_mail_set_flags(message_id=42, flagged=True)           # star it
```

`seen`, `flagged` and `answered` are standard IMAP flags and always apply.
`junk` is a custom IMAP keyword — mail servers that do not advertise custom
keywords for the mailbox silently ignore it.

There is **no bulk flag endpoint** in the Mail app; call the tool per message.

### Fresh listings

The Mail app answers listings from its database cache, which its background
job refreshes only for INBOX and the mailboxes set to sync in the background,
and only every 15 minutes to 6 hours depending on when the web UI was last
used. A draft saved a minute ago, or a message deleted in another client, may
therefore be missing or still listed.

`nc_mail_list_messages` asks Mail to fetch the mailbox's changes from IMAP
before it reads the first page, as the web UI does when a mailbox is opened
(`POST /apps/mail/api/mailboxes/{id}/sync` with `init=false` and the ids of
the cached page). It waits up to 5 seconds; `force_sync=true` waits up to 120.
`sync_status` in the answer tells how fresh the results are:

| `sync_status` | Meaning |
|---|---|
| `synced` | Changes fetched; the results are current |
| `initial_sync` | The mailbox had no cache yet and was loaded now |
| `timed_out` | Mail did not finish in time; results come from the cache (`notice` says what to do) |
| `busy` | Another sync of the mailbox was running; results come from the cache |
| `failed` | Mail could not fetch the changes (IMAP unreachable, server error); results come from the cache |
| `skipped` | `sync=false`, or a later page (only the first page syncs, so paging stays consistent) |

A mailbox Mail has never cached has nothing to fall back on: if its first load
does not finish in time, the tool fails with an error that says so and names
`force_sync=true`, instead of returning an empty list. Mail keeps what it
loaded, so a retry continues where the last one stopped. Mail also counts the
sync as use of the app, which keeps its background sync of the account at the
15-minute interval.

Mail refuses to list a mailbox (HTTP 409) while a sync holds it: its own
background job, the web UI, or an earlier call that answered `timed_out` and
whose sync is still running. The tool retries for up to 5 seconds, or 120 with
`force_sync=true`, and then fails with an error that says the mailbox is busy.

These limits apply to each step, not to the whole call. A mailbox Mail has
never cached takes three: reading it, loading it and reading it again. If each
one meets a lock, the call can take about 15 seconds, or 6 minutes with
`force_sync=true`. Semantic search and its indexer do not wait: search keeps
the results of a locked mailbox unverified, and the indexer lists it again on
its next scan.

### Filtering messages

`nc_mail_list_messages` accepts the Mail app's own filter grammar in
`search_filter`: space-separated `token:value` terms, ANDed together.

| Token | Values |
|-------|--------|
| `is:` / `not:` | `read`, `unread`, `starred`, `answered`, `important` |
| `from:` `to:` `cc:` `bcc:` | substring of the address or display name |
| `subject:` | substring |
| `body:` | substring — searched on the IMAP server, so slower |
| `tags:` | comma-separated tag **database ids** (not names) |
| `start:` / `end:` | date bounds |
| `flags:` | comma-separated `read`, `unread`, `starred`, `answered`, `important`, `attachments` |
| `match:anyof` | OR the from/to/cc/bcc/subject/body terms instead of ANDing |

```
nc_mail_list_messages(mailbox_id=10, search_filter="is:unread from:alice")
nc_mail_list_messages(mailbox_id=10, search_filter="subject:invoice start:2026-01-01")
```

### Tags

Mail tags are IMAP keywords, private to each user. A few notes that follow from
how the Mail app implements them:

- **Names normalise.** The IMAP label is derived as `$` + the lowercased name
  with spaces turned into underscores, so `"AI Index"`, `"ai index"` and
  `"ai_index"` are all the same tag.
- **`nc_mail_create_tag` is create-or-get.** Calling it for a name that already
  exists returns that tag instead of creating a duplicate. Since the Mail app
  exposes no tag-listing endpoint, this is also how you look a tag's id up —
  and the id is what the `tags:` filter needs.
- **`nc_mail_set_tag` creates the tag if needed**, so tagging works in one call.
- Tags attach to a message by its RFC `Message-ID`, so tagging propagates to
  copies of the same message in other mailboxes.

```
tag = nc_mail_create_tag(display_name="AI Index")        # -> tag.id = 7
nc_mail_set_tag(message_id=42, tag="AI Index")
nc_mail_list_messages(mailbox_id=10, search_filter="tags:7")
```

### Semantic search

Mail messages are indexed for semantic search as `doc_type="mail_message"` when
vector sync is enabled — see [semantic-search.md](semantic-search.md). Indexing
covers up to 100 messages per mailbox (the Mail API's per-request maximum;
paging beyond it is not implemented yet), and a message's sent timestamp is used
for change detection, since mail is immutable.

The indexed text is the subject, the `From`/`To`/`Cc`/`Bcc` lines, and the body
as Markdown, which is also what Astrolabe's chunk viewer renders. HTML bodies
keep headings, lists, links, emphasis, quoted replies and data tables. Layout
tables (newsletters) are flattened into ordinary blocks. Images become
`[image: <alt text>]` placeholders and are never loaded. In plain-text mail, a
line made only of `-` or `=` (such as a `-- ` signature delimiter) gets a
leading backslash in the indexed text, so it does not turn the line above it
into a heading.

Because the sent date never changes, the layout carries its own version
(`MAIL_CONTENT_VERSION`, stored on each chunk). When an upgrade raises it, the
next scan re-queues every indexed message once to rebuild its text. That costs
one re-embedding of at most 100 messages per mailbox per user, and needs no
operator action.

**To index only some of your mail**, set `MAIL_INDEX_TAG` to a tag name — see
[configuration.md](configuration.md#indexing-a-subset-of-mail--mail_index_tag).
Only messages carrying that tag are then indexed, and the 100-per-mailbox cap
applies to *tagged* messages, so it reaches much further back in the mailbox.
The tools above are how an agent participates in that: `nc_mail_create_tag` to
set the tag up, `nc_mail_set_tag` to mark a message for indexing, and
`nc_mail_remove_tag` to take it back out (which removes it from search on the
next query).

### Implementation notes

The Mail app publishes only a small OCS API; most of what these tools need lives
on its internal `/index.php/apps/mail/api/...` routes, which are CSRF-gated for
browser sessions. Nextcloud exempts any request carrying `OCS-APIRequest: true`
from that check, so an app password plus that header is sufficient — no
`requesttoken` round-trip. The GreenMail integration lane exercises this for
both the read and the write routes, so a regression shows up as a test failure
rather than as a silent assumption.

Because those routes are internal, the Mail app marks them
`OpenAPI::SCOPE_IGNORE` and may change them between releases. Breakage there
shows up as a failing integration test rather than a silent behaviour change.
