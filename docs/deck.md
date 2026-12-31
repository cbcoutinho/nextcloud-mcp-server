# Deck App

### Deck Tools

| Tool | Description |
|------|-------------|
| `deck_get_boards` | List all Deck boards (compact rows by default; `detail="full"` returns the complete board objects) |
| `deck_get_board` | Get a board (toggle `include_acl` / `include_users` / `include_labels`) |
| `deck_get_board_overview` | **Compact whole-board snapshot** — board → stacks → summary card rows in one call |
| `deck_get_cards_by_due_date` | **Open cards by due date across all boards** — overdue cards by default, or a `[due_after, due_before)` range (see below) |
| `deck_get_stacks` | List stacks in a board (cards as compact summaries by default) |
| `deck_get_stack` | Get a single stack (cards as compact summaries by default) |
| `deck_get_archived_stacks` | List archived stacks and their cards |
| `deck_get_cards` | List cards in a stack (compact summaries by default) |
| `deck_get_card` | Get a single card in full detail; only `card_id` is required, `board_id` and `stack_id` are optional (see below) |
| `deck_get_labels` / `deck_get_label` | List / get board labels |
| `deck_get_card_comments` | List card comments (compact, newest-first by default) |
| `deck_create_card_comment` | Comment on a card; `overflow="split"` posts an over-length message as a numbered thread |
| `deck_update_card_comment` | Edit your own comment (cannot be split — see below) |
| `deck_delete_card_comment` | Delete your own comment |
| `deck_create_board` | Create a new Deck board with title and color |
| `deck_update_board` | Rename, recolour, archive (`archived=true`) or unarchive (`archived=false`) a board; omitted fields keep their current values |
| `deck_delete_board` | Soft-delete a board (requires Deck ≥ 1.18.6, see below) |
| `deck_undo_delete_board` | Restore a board deleted with `deck_delete_board` |
| `deck_create_stack` | Create a new stack in a board |
| `deck_update_stack` | Update stack title and order |
| `deck_delete_stack` | Delete a stack and all its cards |
| `deck_create_card` | Create a new card in a stack with full options (title, description, due date, etc.) |
| `deck_update_card` | Update any aspect of a card (title, description, owner, order, etc.) |
| `deck_delete_card` | Delete a card |
| `deck_archive_card` | Archive a card |
| `deck_unarchive_card` | Unarchive a card |
| `deck_reorder_card` | Reorder/move a card within a single board (between stacks on that board) |
| `deck_move_card_to_board` | Move a card to a stack on a different board, remapping board-scoped labels |
| `deck_create_label` | Create a new label in a board |
| `deck_update_label` | Update label title and color |
| `deck_delete_label` | Delete a label |
| `deck_assign_label_to_card` | Assign a label to a card |
| `deck_remove_label_from_card` | Remove a label from a card |
| `deck_assign_user_to_card` | Assign a user to a card |
| `deck_unassign_user_from_card` | Remove a user assignment from a card |
| `deck_assign_dependent_card` | Mark a card as depending on another card ("Add dependent card") |
| `deck_remove_dependent_card` | Remove a dependency between two cards |

**Version gate on `deck_delete_board`:** the tool is only listed when Deck
reports version 1.18.6 or later. On older Deck releases, deleting a board whose
cards have file attachments breaks file access for every board member
([nextcloud/deck#8433](https://github.com/nextcloud/deck/issues/8433)). The fix
was also released as 1.16.9 and 1.17.8, but the gate uses a single minimum
version, so the tool stays hidden on those older release lines too.
`deck_update_board` and `deck_undo_delete_board` are not gated.

**Opening a card without its stack or board id:** `deck_get_card` needs only
`card_id`; `board_id` and `stack_id` are optional. This helps when a client has
only some of the ids, for example from a `deck_card` result of
`nc_semantic_search` or a Deck `/card/{id}` link:

```json
{"board_id": 7, "stack_id": 12, "card_id": 4242}
{"card_id": 4242}
{"board_id": 7, "card_id": 4242}
```

- Full form: one request to the card on that board and stack.
- `card_id` alone: one request that reads the card by its id (Deck's own
  `/apps/deck/cards/{cardId}` route), archived cards included.
- `board_id` without `stack_id`: the server finds the card's stack on that
  board. It lists the board's active stacks, then (only if the card is not
  there) its archived stacks, and then fetches the card. That is up to two
  extra requests. Only the named board is searched; a card that is on neither
  its active nor its archived stacks is an error naming the card and board.

### Confirmed writes (clients that opt in)

`deck_create_card`, `deck_update_card` and `deck_create_card_comment` ask for confirmation **only** when the client opts in by declaring the
client extension `nextcloud-mcp/confirm-writes` (the Nextcloud Assistant in
Astrolabe does). For such a request:

- `tools/list` marks these tools with
  `_meta["nextcloud-mcp/confirmation"] = "elicitation"`;
- each call asks one form-mode question (a single boolean `confirm`) naming the
  card (board, list and card title) and showing the new content (the first 2,000 characters), and writes
  only after an accept with `confirm: true`;
- any other answer, or a client that opted in but cannot answer a form, returns
  an error starting `Not changed:` and writes nothing.

Every other client, including one that supports elicitation but does not opt
in, gets the usual behaviour: no question, same arguments, same result. See
ADR-043 §4.

### Deck Resources
| Resource | Description |
|----------|-------------|
| `nc://Deck/boards` | List all deck boards |
| `nc://Deck/boards/{board_id}` | Get details of a specific board |
| `nc://Deck/boards/{board_id}/stacks` | List all stacks in a board |
| `nc://Deck/boards/{board_id}/stacks/{stack_id}` | Get details of a specific stack |
| `nc://Deck/boards/{board_id}/stacks/{stack_id}/cards` | List all cards in a stack |
| `nc://Deck/boards/{board_id}/stacks/{stack_id}/cards/{card_id}` | Get details of a specific card |
| `nc://Deck/boards/{board_id}/labels` | List all labels in a board |
| `nc://Deck/boards/{board_id}/labels/{label_id}` | Get details of a specific label |



### Compact Retrieval (token efficiency)

On large boards the full card objects (description, nested labels, assigned
users, attachments, etags) make `deck_get_stacks` responses too large to be
practical. The read tools therefore return **compact card summaries by
default** and support filtering so you fetch only what you need.

**Shared knobs** on `deck_get_cards`, `deck_get_stacks`, `deck_get_stack`
(and `deck_get_archived_stacks`, minus `status`):

| Parameter | Default | Effect |
|-----------|---------|--------|
| `detail` | `summary` | `summary` returns compact rows (id, title, stackId, labels as titles, assignee UIDs, due/done, counts, a short `descriptionPreview`); `full` returns the complete card objects (the pre-0.92 shape). |
| `status` | `open` | Filter before serialization: `open`, `done`, `archived`, or `all`. The first three **partition** the board (no overlap) — a card that is both done and archived is reported only under `archived`. |
| `label` | – | Only cards carrying a label with this exact title. |
| `assigned_to` | – | Only cards assigned to this user UID. |
| `description_max_length` | – | In `detail="full"`, truncate each description. |
| `description_preview_length` | `140` | In `detail="summary"`, length of the preview. |

**Network cost of the single-stack tools.** `deck_get_cards` and
`deck_get_stack` (with `include_cards=True`) fetch the stacks of the whole
board and pick the requested one, so their network cost matches
`deck_get_stacks`. Deck's single-stack endpoint returns cards without their
labels or comment counts, which would break the `label` filter.
`deck_get_stack(include_cards=False)` reads only the stack.

**`deck_get_board_overview(board_id, status="open", label=…, assigned_to=…)`**
is the token-efficient way to see a whole board: it returns the board title,
its label legend, and every stack with compact card rows in a single call —
prefer it over `deck_get_board` + `deck_get_stacks` for "show me the board"
requests. Use `deck_get_card` for the full body of a specific card.

**`deck_get_cards_by_due_date(due_before=…, due_after=…, assigned_to=…, limit=25)`**
answers due-date questions ("what is overdue?", "what is due this week?") in
one call across every board the user can access. It reads each active board's
stacks (at most 4 boards at a time) and lists the open cards with a due date,
earliest due first (ties by board id, then card id).

| Parameter | Default | Effect |
|-----------|---------|--------|
| `due_before` | now | ISO 8601 datetime **with a UTC offset**, e.g. `2027-01-04T00:00:00+01:00`. Only cards due before it, so the default lists everything overdue. |
| `due_after` | – | ISO 8601 datetime with a UTC offset. Only cards due at or after it. The range is `[due_after, due_before)`; `due_after >= due_before` is an error. |
| `assigned_to` | – | Only cards assigned to this user UID (as on `deck_get_board_overview`). |
| `limit` | `25` | Upper bound on the rows returned, 1–50. |

A datetime without an offset is rejected rather than read as UTC. Bounds and
due dates are compared as exact instants, so a card is overdue as soon as its
due time has passed, as on Deck's card badge. Done, archived and deleted cards,
cards without a due date, and every card on an archived or deleted board are
left out. "Open" follows Deck's done flag only: a card in a column titled
"Done" without the flag is still listed, and its `stackTitle` shows the column.

Each row carries `id`, `title` (cut to 100 characters), `boardId`,
`boardTitle` and `stackTitle` (cut to 40 characters), `stackId`, `duedate`
(UTC), `overdue` and the card's `url`. The result also has `total` (every
match), `returned`, `omitted` (`total - returned`), the bounds used,
`failed_board_ids` (boards that could not be read; their cards are not
counted) and, only when cards were left out, a `note` on how to narrow the
query.

**`returned` can be lower than `limit`.** The tool stops adding rows before
the serialized result, links included, would pass 7,500 characters, so it
stays under the 8,000-character cut Astrolabe applies to a tool result. The
rows kept are always the earliest-due ones, and at least one row is always
returned when anything matches.

**Comments** — `deck_get_card_comments` returns compact comments
(`id`, `actorId`, `message`, `creationDateTime`) by default. Use
`detail="full"` for the complete objects, `message_max_length` to truncate,
`order` (`newest`/`oldest`) to sort the page, and `limit`/`offset` to page.

#### Long comments

Nextcloud caps a comment at **1000 characters**
(`IComment::MAX_MESSAGE_LENGTH`). The limit is measured **after trimming
surrounding whitespace**, in **Unicode code points** — so an emoji counts as
one, not four — and the check is `> 1000`, meaning exactly 1000 is accepted.
Markdown and `@`-mentions are *not* expanded before the check: what you send
is what is counted.

`deck_create_card_comment` takes an `overflow` parameter deciding what happens
above that limit:

| `overflow` | Behaviour |
|---|---|
| `"error"` (default) | Nothing is posted. The error states the exact overage, that nothing was written, and how many comments a split would take. |
| `"split"` | The message is posted as a numbered thread. |

Splitting cuts at the most structural boundary that fits — markdown heading,
then code fence, paragraph, line, sentence, and finally word — so a part never
ends mid-word, and `@`-mentions (including `@"names with spaces"`) are never
severed. Each part is prefixed `(i/N)`, part 1 becomes the comment, and parts
2..N are posted as replies to part 1 so the card renders one thread rather than
N unrelated comments. If you pass `parent_id`, part 1 replies to it and the
rest still reply to part 1.

The response carries the whole thread:

```jsonc
{
  "comment":    { "id": 881, "message": "(1/3) ## Shipped state ..." },  // part 1
  "parts":      [ /* every part in order; parts[0] is part 1 */ ],
  "part_count": 3
}
```

For a single comment, `parts` is `null` and `part_count` is `1`, so existing
callers reading `comment` are unaffected.

Two limits worth knowing:

- **At most 10 parts.** Past that the call is rejected before anything is
  posted. Content that long belongs in a note (`nc_notes_create_note`) or a
  file (`nc_webdav_write_file`) attached with `deck_attach_note` /
  `deck_attach_file`, with a short pointer comment linking to it.
- **Splitting is not atomic.** Deck has no transactional multi-comment
  endpoint, so if a later part fails the earlier ones stay posted. No rollback
  is attempted — deleting them is itself a write that can fail, and a
  half-deleted thread is worse than a labelled partial one. The error names the
  comment ids that were created so you can post only the remainder rather than
  re-sending everything.

**`deck_update_card_comment` has no `overflow`**: an update replaces one comment
in place, so it cannot become several. Post a follow-up comment instead of
growing an existing one past the limit.

> **Upstream caveat.** Deck's `CommentService::create()` translates an
> over-length message into a clean HTTP 400, but its `update()` has no such
> catch — the exception escapes to Deck's exception middleware and comes back as
> a masked HTTP 500 whose body says only "Internal server error", with the real
> cause left in the server log. This server therefore validates length
> client-side before calling update, and maps a 500 from that endpoint to a
> message naming the length limit as the likely cause.

*Known limitation:* a fenced code block straddling a cut renders as two broken
fences. The fence boundary is high in the preference order so this is rare.

> **Breaking change:** list tools now default to `detail="summary"`
> and `status="open"`. The previous `include_archived_cards` parameter has
> been replaced by `status` (`status="all"` includes archived cards, matching
> `include_archived_cards=True`). Pass `detail="full"` to restore the old
> per-card shape.



### Deck Project Management

The server provides complete Nextcloud Deck integration, enabling you to manage projects, tasks, and workflows:

- Create and manage boards, stacks, and cards
- Organize tasks with labels and user assignments
- Archive/unarchive cards and reorder within or between stacks
- Full CRUD operations on all Deck entities
- Browse project structure through hierarchical resources

**Usage Examples:**

```python
# Create a new project board
await deck_create_board(title="Website Redesign", color="1976D2")

# Create workflow stacks
await deck_create_stack(board_id=1, title="To Do", order=1)
await deck_create_stack(board_id=1, title="In Progress", order=2)
await deck_create_stack(board_id=1, title="Done", order=3)

# Create task cards with details
await deck_create_card(
    board_id=1,
    stack_id=1,
    title="Design new homepage",
    description="Create mockups for the new homepage layout",
    type="plain",
    order=1,
    duedate="2025-08-15T17:00:00",
)

# Create and assign labels for organization
await deck_create_label(board_id=1, title="High Priority", color="F44336")
await deck_create_label(board_id=1, title="UI/UX", color="9C27B0")

# Assign labels and users to cards
await deck_assign_label_to_card(board_id=1, stack_id=1, card_id=1, label_id=1)
await deck_assign_user_to_card(board_id=1, stack_id=1, card_id=1, user_id="designer")

# Move cards through workflow
await deck_reorder_card(
    board_id=1,
    stack_id=1,  # From "To Do"
    card_id=1,
    order=1,
    target_stack_id=2,  # To "In Progress"
)

# Update task progress
await deck_update_card(
    board_id=1,
    stack_id=2,
    card_id=1,
    description="Homepage mockups completed, starting development",
    order=1,
)

# Complete tasks
await deck_reorder_card(
    board_id=1,
    stack_id=2,  # From "In Progress"
    card_id=1,
    order=1,
    target_stack_id=3,  # To "Done"
)

# Archive completed cards
await deck_archive_card(board_id=1, stack_id=3, card_id=1)

# Archive the board when the project ends (title and colour are kept),
# rename it later without unarchiving it, or unarchive it again
await deck_update_board(board_id=1, archived=True)
await deck_update_board(board_id=1, title="Website Redesign (2025)")
await deck_update_board(board_id=1, archived=False)

# Delete a board, then restore it (Deck >= 1.18.6)
await deck_delete_board(board_id=1)
await deck_undo_delete_board(board_id=1)
```
