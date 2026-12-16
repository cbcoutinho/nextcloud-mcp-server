# ADR-046: Basket workflows, stored in the server's database

## Status

Proposed — 2026-12-10. Supersedes [ADR-041](ADR-041-document-basket.md)
(Proposed, never implemented). The redaction rules and archive format of
[ADR-040](ADR-040-sar-redacted-export.md) are unchanged: they become the SAR
plugin's `sar_redact` processor.

Amends [ADR-044](ADR-044-plugin-platform.md) §1 and §2: a plugin's UI may be
native to a host as well as an MCP App view (§4b).

Tracked on Deck board 12, card #1379. Reference key, as in ADR-043: `#N` is a
Deck card, `PR #N` a GitHub pull request in this repo. A proof of concept ran
on the dev stack; its measurements are quoted below.

## Context

ADR-040 built SAR cases: a user collects documents from searches into a case,
then exports one redacted archive. ADR-041 generalised the case into a
**basket** (collect) plus a **processor** (act once on everything collected),
with one fixed lifecycle (`open → processing → done → closed`), stored as
`basket.json` in a Nextcloud folder.

Three things have changed since:

1. **SAR leaves core** (ADR-044 §7). The SAR plugin needs to bring its own
   lifecycle (collecting, review, redaction, audit, disclosure), not only a
   processor. A fixed four-state machine cannot express "in review" or
   "disclosed", so each workflow would need its own case type again.
2. **Workflows need UI in more than one place.** The same basket is opened from
   Astrolabe's pages and from an MCP client. Some screens work well embedded in
   either, others belong in the host's own pages (§4b).
3. **Cases hold hundreds to thousands of documents.** The POC measured the
   JSON-file store against that:

   | Measured on the dev stack (2,000-item basket) | Time |
   |---|---|
   | WebDAV read of `basket.json` (whole file, even for one page of items) | 130–220 ms |
   | One view tool call through Astrolabe, of which the tool itself ~200 ms | ~450 ms |
   | Add 2,000 items in one call (read, rewrite the whole file) | 1.5 s |
   | List baskets (reads every `basket.json` in full) | grows with baskets × items |

   On top of that, the file store needs ETag-guarded read-modify-write with
   retries, a per-process lock that does not cover a second replica, and
   heartbeat files judged on Nextcloud's clock to recover a stuck run
   (ADR-041's longest section).

## Decision

### 1. A workflow is declarative: states, transitions, processors

```
Workflow   id, version, title, description, page?
           states:      [State(id, label, editable, final)]
           initial:     state id
           transitions: [Transition(id, label, sources, target, processor?,
                                    running?, confirm?, in_place?, needs_clean_run?)]
           fields:      [DataField(name, label, kind, required, help)]
Processor  id, title, item_types, options: [DataField], and one of
           run(nc, basket, options, report) -> summary
           run_item(nc, item, shared) -> ItemResult(outcome, detail, data)
                                         with prepare(nc, basket, options) -> shared
```

- **`editable`** states allow changes to items and basket data; every other
  state locks them.
- A **transition with a processor** moves the basket into its `running` state
  (which must not be editable) and starts the run in the background. When the
  run ends, the basket moves to `target`, or back to the state it came from if
  the run failed. A transition without a processor is immediate.
- **Two kinds of processor.** `run` gets the whole set, for work where one item
  affects another (a name found in one document is redacted in all). `run_item`
  handles one item. The engine then owns concurrency, progress and turning an
  error into that item's outcome.
- **Items carry `data`**: what a workflow keeps per item, such as a proposal, the
  user's decision and the result.
- **`in_place`** transitions change existing files. They are refused unless the
  caller checked the user's approval (§1a).
- **Failed items.** A run in which every item failed is a failed run: the basket
  goes back to the state it came from. A run with some failures moves on, but a
  transition marked **`needs_clean_run`** (SAR's "Mark as disclosed") is refused
  until the user acknowledges the failures of the last run. The acknowledgement
  is recorded in the history, with who gave it.
- **Final** states have no outgoing transitions.
- **`fields`** are the basket data a workflow needs at creation (for SAR, the
  subject's identifiers). They are editable while the state is editable, and
  frozen otherwise. They are applied when a processor runs, as in ADR-041.
- **`page`** names the plugin's own page, when creating and reviewing its baskets
  needs more than the generic one. The generic page still lists them.
- **Validation happens at registration**, so a malformed workflow (an unknown
  state, a processor without a running state, an exit from a final state, an
  unregistered processor) stops the server rather than failing at runtime.
- **Registry.** Core registers the `basket` workflow and `tag` processor.
  Plugins register theirs through `plugin_api.register_workflow` and
  `register_processor`, from their `register_tools` hook, so the plugin's
  availability gates them.

The POC's workflows, as they would ship:

| Workflow | States (→ transitions) | Processor |
|---|---|---|
| `basket` (core) | Collecting → Tagging → Done → Closed; Done → Collecting (reopen) | `tag` |
| `sar` (SAR plugin) | Collecting ⇄ In review → Redacting → Ready for audit → Disclosed; Ready for audit → In review (rework); Collecting/In review → Withdrawn | `sar_redact` |

ADR-041's `copy`, `move` and `nc_task` processors keep their design (resolve
paths by file id at run time, `move` is destructive and needs an approval (§1a) or elicitation).
They are added as transitions of the `basket` workflow when built.

**Workflow versions.** A basket records its workflow's `id` and `version`. A
new version may add states and transitions. It may only remove or rename a
state with a `renamed: {old: new}` map. A basket whose state no longer exists
loads read-only and can only be closed, rather than failing.

### 1a. Approving changes to existing files

ADR-043 §4 refuses an in-place tool unless the client can elicit, which not every
host can. For a workflow's own page there is a second route. A read-only call
returns the exact changes with a token bound to the user, the operation and a
digest of those changes. The token works once and expires after ten minutes. The
call that makes the changes computes the digest again and refuses if it differs.

- Tokens are rows in the database (`basket_approvals`, stored as a hash), so they
  work once across replicas too.
- As tools, these calls are visible to the page only, and refused for a client
  that cannot show one. The generic `basket_transition` never takes an approval,
  so a model cannot either. A native page uses the same two steps over HTTP.

This proves that the caller was given exactly these changes moments ago. It does
**not** prove that a person clicked: that rests on the host. All other in-place
tools keep the elicitation rule.

### 2. Baskets live in the server's database, outputs in Nextcloud

Basket state, data, items, the search log, runs and history are rows in the
MCP server's database, through the existing storage layer: SQLAlchemy Core,
SQLite by default and Postgres via `DATABASE_URL` (ADR-026), with one Alembic
migration adding the tables.

```
baskets          id, owner_uid, name, workflow, workflow_version, state,
                 data (JSON), output_folder, archived_at,
                 created_*, updated_*, row_version
basket_members   basket_id, principal_type (user|group), principal_id, role (viewer|editor)
basket_items     basket_id, doc_type, doc_id, title, path, added_by, added_at,
                 data (JSON)                                  PK (basket_id, doc_type, doc_id)
basket_queries   basket_id, n, text, filters (JSON), hits, by, at
basket_events    basket_id, at, by, transition, from_state, to_state
basket_runs      basket_id, n, transition, processor, from_state, state,
                 options (JSON), started_by, started_at, heartbeat_at,
                 cancel_requested_at, finished_at, summary (JSON), message
basket_outcomes  basket_id, run_n, doc_type, doc_id, outcome, detail
basket_approvals token_hash, user_id, operation, subject, expires_at
```

What this replaces from ADR-041:

| ADR-041 (file) | Here (database) |
|---|---|
| Read the whole file to show a page of items | `SELECT … LIMIT/OFFSET`, counts in SQL |
| Rewrite the whole file per change, ETag retry, lineage check | One transaction. `row_version` guards concurrent state changes |
| Per-process lock (does not cover a second replica) | Row locks, or a conditional `UPDATE … WHERE state = ? AND row_version = ?` |
| Heartbeat file judged on Nextcloud's clock, missing-file rules | `basket_runs.heartbeat_at` on the database clock. Stale past `BASKET_RUN_STALE_SECONDS` |
| Listing reads every basket file | One query over `baskets` + `basket_members` |
| Id = file id of `basket.json` | Database id |

**Nextcloud keeps what must outlive the server and travel with the
organisation's data.** Each basket has an `output_folder` in the owner's files
(default `/Baskets/<name>`). Into it go:

- every run's output (the SAR archive, its status file);
- an **audit snapshot** (`basket-<n>.json`: data, items, search log, events,
  outcomes) written at each processor run and when the basket reaches a final
  state.

The audit record therefore lives with the documents, under the organisation's
backup and retention, as ADR-040 intended. Deleting the output folder never
deletes the basket, and deleting the basket never deletes the folder.

Outputs and snapshots are written with the credentials of whoever takes the
transition (§3), never the owner's on their behalf. A member therefore needs
write access to the output folder. This is checked before the basket is locked,
and the transition is refused if it is missing.

**Requirements this places on deployments:**

- Baskets need a **persistent** database. Where there is none (the
  per-process tempfile fallback without `TOKEN_STORAGE_DB` or `DATABASE_URL`,
  or the database-free OAuth mode proposed in PR #2191), baskets are
  unavailable and say why. They do not silently lose data on restart.
- A transition with a processor also needs credentials that outlive the
  request (a background client). Without them the transition is refused
  before the basket is locked.
- With more than one replica, baskets need the Postgres backend (ADR-026),
  as every other piece of shared state already does.
- Rows are keyed by the user's **canonical Nextcloud UID** (the principal id
  from `_ensure_principal_id`, GH #980), never the login name.
- **Deprovisioning** (revoking access, deleting a user, purging a tenant)
  deletes the baskets the user owns, including shared ones, and their own
  memberships in other baskets. Output folders, and the audit snapshots in them,
  stay in Nextcloud. To keep a shared basket, transfer its ownership first.

### 3. Sharing: owner plus members

A file store got sharing for free from folder shares. Here it is explicit:

- The **owner** can do everything, including adding members and deleting the
  basket.
- **Members** are Nextcloud users or groups, as `viewer` (read) or `editor`
  (change items and data, take transitions).
- Group membership is read from Nextcloud for the calling user (OCS
  `cloud/users/{uid}`) and cached for five minutes, so removing someone from
  a group takes effect within that window.
- **A run always uses the credentials of the user who started it** (a
  background client, as SAR export does today). An item that user cannot read
  is reported `failed: no access`, never silently dropped. So sharing a
  basket never lets a member reach documents through another person's access.
- **Members open items in the document viewer** (`open_document`), with their
  own access: a member who cannot read a document sees its title and an error,
  not its content. Per-item run outcomes are visible to every member.
- **Interactive redaction stays in the document viewer** for now. A basket's
  batch redaction and the viewer's per-document redaction remain separate
  tools. Combining them into one review UX is later work.
- **Titles and paths are visible to every member.** Adding a document to a
  shared basket shares its title and path with the members, exactly as adding
  it to a shared case folder did. The view says so when a basket has members.

### 4. Tools, views and capability

One set of operations serves every caller. Each is a function that takes a user's
client and returns a model. The tools below and the HTTP routes (§4b) are thin
adapters over it: they check scopes, call it and map its errors. The tools are
bound to the core view `ui://nextcloud-mcp/baskets.html`.

| Tool | Effect | Purpose |
|---|---|---|
| `basket_home` | read | Your baskets and the workflows available (navigation launch) |
| `basket_get` | read | One basket: a page of items (`items_total`), runs, events, possible transitions |
| `basket_create` | record | Create, with the workflow's fields |
| `basket_items` | record | Add/remove items, log the search they came from, edit fields |
| `basket_add_from_search` | record | Add every hit of a search, server-side (§5) |
| `basket_add_folder` | record | Add the files under a folder, server-side (§5) |
| `basket_members` | record | Owner only: add/remove members |
| `basket_cancel` | record | Editors: ask the running processor to stop (§4a) |
| `basket_archive` | record | Owner: archive or unarchive a basket in a final state (§4a) |
| `basket_search` | read | Search, one row per document, marking hits already in the basket |
| `basket_transition` | copy | Take a transition. One with a processor runs in the background. An `in_place` one is refused here: it needs an approval (§1a) |

- **`effect="record"`** is new. It means the tool writes only server-side
  records the caller is allowed to change (basket rows), never a Nextcloud
  file. It sets `read_only_hint=false`. A host **may run it without asking**,
  unlike `copy` and `in_place`. This is what moving baskets out of Nextcloud
  files buys: the POC's view had to batch every add behind one confirmation
  dialog, because each add rewrote a file.
- **Capability.** `GET /api/v1/status` advertises `basket_workflows` (a list of
  ids) instead of ADR-041's `basket_processors`. Astrolabe uses it to decide
  whether to show its basket pages (§4b, §7).
- **HTTP routes.** The same operations are served under `/api/v1/baskets`, for
  native pages (§4b).

### 4a. Cancelling runs, archiving baskets

- **Cancel is cooperative.** `basket_cancel` sets `cancel_requested_at`, and the
  processor checks it between items (`report.cancelled()`). The run ends as
  `cancelled`, the basket returns to the state it came from, and the items not
  reached get no outcome. A cancelled SAR export writes no archive and marks
  its status file `cancelled`, so a partial archive is never mistaken for a
  disclosure. A processor that ignores the flag is stopped by the stale-run
  rule, as if it had crashed.
- **Archiving hides a finished basket.** It is allowed only in a final state.
  `basket_home` leaves archived baskets out unless asked
  (`include_archived=true`), and the view has a filter for them. Archived
  baskets are read-only. Unarchiving restores them unchanged. Archiving
  touches no Nextcloud files and deletes nothing. Retention (deleting old
  baskets) is a separate decision.

### 4b. Native pages and embedded views

ADR-044 made MCP App views the only UI a plugin can have. That is too narrow. An
embedded view runs in a sandboxed frame: it cannot use the host's navigation,
file picker, sharing dialog or components, and every action is a relayed tool
call that the host may ask the user to confirm. For a small, self-contained step
that is a good trade, because the same view then works in any MCP client. For a
page a user works in all day, it is not.

**A plugin may offer both, over the same operations:**

| | Embedded (MCP App view) | Native (host page) |
|---|---|---|
| Good for | One step with a clear result: open a document, mark redactions, review one proposal, pick from a short list | Lists and tables over many items, several screens, anything that needs navigation, deep links, the file picker or sharing |
| Reached from | A chat, or inside a native page | The host's menu |
| Calls | MCP tools | HTTP routes |
| Ships with | The plugin | The host |
| Works in other MCP clients | Yes | No |

Rules that keep the two from drifting apart:

1. **Logic lives in the operation**, never in a tool, a route or a page. Scope
   checks, approvals (§1a) and refusals are the same on both paths.
2. **Every operation is available as a tool**, except the approved in-place calls
   (§1a). A native page is never the only way to do something.
3. **Native pages are generic.** A host renders baskets from the workflow's
   declaration: its states, transitions, fields, items and runs. It holds no
   code for a particular plugin, so a plugin can add a workflow without a host
   release.
4. **What a plugin alone understands is an embedded view**, opened by the native
   page with the basket and item it concerns. Views therefore stay small enough
   to be composed.
5. **Routes are a contract.** Those a host calls are versioned under `/api/v1`,
   advertised in `/api/v1/status`, and covered by Pact on both sides. A host
   falls back to the embedded view when a server does not advertise them.

Where exactly the line falls for each screen is still being explored (*Open
questions*).

### 5. Bulk add, for cases with thousands of documents

The view must never be the pipe that thousands of item ids go through.

- **`basket_add_from_search(basket_id, query, filters, max)`** runs the search
  on the server and adds every hit, logging the query, its filters and its hit
  count. With `algorithm="exact"`, search returns every matching document
  (up to `MAX_EXACT_DOCUMENTS`, 20,000, and says when it was cut), so
  "everything mentioning the subject's name" is one call.
- **`basket_add_folder(basket_id, path, recursive, mime_types)`** adds the
  files under a folder (WebDAV SEARCH by path prefix), logged as a query
  (`folder: <path>`).
- **Limits:** `BASKET_MAX_ITEMS` defaults to 10,000 (ADR-041 had 2,000; the
  file store was the reason). Both bulk tools report how many they added,
  skipped as duplicates, and left out at the cap.

### 5a. Large runs (follow-up, not in this ADR's first cut)

A processor runs its items one at a time. On the dev stack, a SAR export of
items whose files did not exist got through 1,855 of 2,000 in ~10.5 minutes
(~0.34 s per item), before any real work: each item is a failed read plus a
rewrite of the status file. Real documents add fetching, text extraction, NER
and rendering on top, which has not been measured at this size.

The export has two passes, and they need different fixes:

- **Pass 1, read and detect names**, waits on Nextcloud and NER, so bounded
  concurrency helps (an `anyio` task group with a limiter sized against both).
- **Pass 2, redact and render**, is CPU-bound PyMuPDF work. PyMuPDF is not
  safe to call from several threads, so it already takes turns within a
  process. Only separate processes make it faster. It also needs the complete
  set of names from pass 1, so it cannot start early.
- **Status and outcome writes** should be batched (every N items or seconds),
  not made per item.
- **The largest cases** can fan items out to the existing worker queue
  (procrastinate on Postgres), so several replicas share one run.

Cancel (§4a) must be checked in both passes. Tracked as Deck #2282.

### 6. What a host must provide (Astrolabe)

The POC found five host-side problems that an embedded view makes visible.
They are Astrolabe's to fix (its ADR-0002), and they apply to every view:

1. **Reuse MCP sessions and tokens across requests.** Each relayed call opens
   a new session today: a token mint plus four HTTP round trips (initialize,
   initialized, the call, DELETE). That accounts for ~250 ms of the ~450 ms per
   call. Caching both per user for a few minutes removes most of it.
2. **Keep empty JSON objects as objects.** The relay round-trips tool
   arguments through PHP arrays, so `{}` arrives as `[]`, and a tool with an
   object parameter rejects it.
3. **Don't cache a failed listing for long.** One MCP server restart hid every
   plugin page until the cache expired.
4. **Name the view in its confirmation.** "The document viewer wants to…" is
   shown for every view. Honour `effect="record"` (§4) by not confirming.
5. **Say what to do when access is missing.** A user who has not given the
   server an app password sees "You no longer have access to this document" on
   every plugin page, instead of being sent to the Astrolabe settings.

### 7. Migration from SAR cases

- The SAR plugin adds `sar_case_migrate(case_id)`. It turns an ADR-040 case
  file into a `sar` basket: name, subject, items, query log, and exports as
  runs. The basket's `output_folder` is the case folder, so existing archives
  stay where they are. The case file is renamed `sar-case.migrated.json`,
  never deleted.
- `sar_case_*` tools and `/api/v1/sar/*` routes stay for one minor version
  after baskets ship, logging a deprecation warning on use, then are removed
  under a `BREAKING CHANGE:` footer.
- Astrolabe's SAR-specific UI gives way to the generic basket pages (§4b) when
  `basket_workflows` contains `sar`. This replaces the interim rule of hiding it
  when the SAR plugin advertises a navigation page.

## Alternatives considered

| Option | Why not |
|---|---|
| **MCP App views as the only plugin UI** (ADR-044 §1) | Everything a host already does well (navigation, file picking, sharing, large tables) has to be rebuilt inside a sandboxed frame, and each action is a relayed call (§4b) |
| **A native page per plugin in Astrolabe** | Ties every plugin to an Astrolabe release, and puts private plugins' code in a public app |
| **Keep `basket.json` in Nextcloud** (ADR-041) | The measurements above. Paging, concurrent edits, multi-replica locking and run recovery all fight the store. Its one real advantage, sharing through folder shares, is kept for outputs and replaced for baskets by §3 |
| **A fixed lifecycle plus pluggable processors** (ADR-041) | Can't express SAR's review, audit and disclosure states. Every new process would need its own case type |
| **Baskets in Astrolabe's tables in Nextcloud's database** | Native Nextcloud sharing and data residency, but MCP clients would need Astrolabe installed to use baskets, and core would depend on an app. That inverts ADR-044 |
| **A general workflow engine** (BPMN, Temporal, Nextcloud Flow) | Far more than "a basket moves through states and runs one processor per transition". Flow may still trigger transitions later, as ADR-041 §Nextcloud Flow sketched |

## Consequences

- Astrolabe carries no code for a particular plugin. It may carry generic basket
  pages, driven by the workflow's declaration, and it embeds views for the rest.
  The same operations serve Claude and other MCP clients as tools.
- Two ways to reach an operation means two adapters to keep in step. Keeping all
  logic below them (§4b) is what makes that affordable.
- A new kind of collect-then-act process is a workflow declaration and
  possibly a processor, in core or a plugin. It is not a new case type, API
  or UI.
- Baskets require a persistent database, and Postgres when replicated. That
  is a new requirement for single-user deployments that want baskets.
- Sharing is now the server's to implement and test (§3), including group
  membership caching (five minutes) and the run-as-starter rule.
- `effect="record"` extends ADR-043's effect vocabulary. Hosts that don't know
  it treat it as a write and confirm, which is safe.

## Testing

- **Unit:** workflow validation and transitions (POC:
  `tests/unit/test_basket_workflow.py`), field coercion, the store against
  SQLite (paging, deduplication, `row_version` conflicts, stale-run recovery,
  member roles), and the run engine with a fake processor (success and
  failure paths, a run that ends after its basket moved on).
- **Integration** against a real Nextcloud and Postgres: create → bulk add →
  transition with `tag` → outcomes; sharing with a second user and a group;
  run-as-starter refusing an item the starter cannot read; the audit snapshot
  written to the output folder.
- **Contract:** Astrolabe's consumer pact covers every `/api/v1/baskets` route it
  calls, verified by this server. A view's calls go through Astrolabe's generic
  relay, which is already pacted (ADR-043 §9A). The `nextcloud-mcp-server-mcp` provider
  verification gains states for the basket tools Astrolabe's pact uses. The
  Astrolabe navigation e2e is tracked on board 11, card #2281.

## Resolved questions

1. **Can viewers see per-item outcomes?** Yes, and they can open each item in
   the document viewer, with their own access (§3).
2. **Group-membership cache:** five minutes (§3).
3. **Cancel:** yes, cooperative, plus archiving finished baskets (§4a).
4. **Where a run with failed items lands:** a run in which everything failed is a
   failed run. Individual failures must be acknowledged before a transition
   marked `needs_clean_run`, such as disclosure (§1).

## Open questions

1. How the basket's batch redaction and the document viewer's interactive
   redaction become one review UX (§3).
2. When the parallel-run work (§5a) is needed, and whether it stays on one
   replica or goes to the worker queue.
3. Which screens are native and which are embedded (§4b). The starting point is a
   native basket list and item table, with the document viewer and a plugin's own
   review steps embedded. This is to be settled together with the contract
   between Astrolabe and the server.
4. Whether a workflow may start by itself, for example on new files. For now
   every run is started by a person.
