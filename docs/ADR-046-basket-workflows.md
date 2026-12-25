# ADR-046: Basket workflows, stored in the server's database

## Status

Proposed — 2026-12-10. Supersedes [ADR-041](ADR-041-document-basket.md)
(Proposed, never implemented, so its `basket_processors` capability never
existed either).

Implemented by #2214 (the library, the shared look of plugin pages and approvals)
and #2215 (subject access requests on it). How to build a plugin's page:
`docs/plugin-views.md`.

Builds on [ADR-044](ADR-044-plugin-platform.md), the plugin platform: §4b here
says when a plugin's UI is an embedded view and when it is a host's native page.

Tracked on Deck board 12, card #1379. Reference key, as in ADR-043: `#N` is a
Deck card, `PR #N` a GitHub pull request in this repo. A proof of concept ran
on the dev stack; its measurements are quoted below.

## Context

Many jobs on documents have the same shape: collect documents from searches and
folders, check them, do something with all of them, and keep a record of what was
done. Tagging a set, copying it to a folder, reviewing it, or preparing it for
someone outside the organisation differ only in the steps between and in what is
done at the end.

A plugin (ADR-044) can add tools and views. Without more, each plugin for such a
job would build its own storage, progress, history, sharing and screens, and
every host would meet a different UI each time. ADR-041 proposed a shared
**basket** (collect) plus a **processor** (act once on everything collected),
with one fixed lifecycle (`open → processing → done → closed`), stored as
`basket.json` in a Nextcloud folder.

This ADR turns that into a building block for plugins: **a plugin declares a
workflow, and core runs it**. Core offers a library, not a feature: it has no
basket tools, routes, pages or workflows of its own. What users and models see is
always the plugin's, in the plugin's terms. Three things changed since ADR-041:

1. **Workflows differ in their steps.** One needs a review before it runs,
   another an audit afterwards, a third can be undone. A fixed four-state
   lifecycle cannot express that, so each would need its own type again.
2. **Workflows need UI in more than one place.** The same basket is opened from
   Astrolabe's pages and from an MCP client. Some screens work well embedded in
   either, others are better as the host's own pages (§4b).
3. **Baskets hold hundreds to thousands of documents.** The POC measured the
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
Workflow   id, version, title, description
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
  affects another (numbering them, or one combined output). `run_item`
  handles one item. The engine then owns concurrency, progress and turning an
  error into that item's outcome.
- **Items carry `data`**: what a workflow keeps per item, such as a proposal, the
  user's decision and the result.
- **`in_place`** transitions change existing files. They are refused unless the
  caller checked the user's approval (§1a).
- **Failed items.** A run in which every item failed is a failed run: the basket
  goes back to the state it came from. A run with some failures moves on, but a
  transition marked **`needs_clean_run`** (one that releases the result, say) is
  refused until the user acknowledges the failures of the last run. The
  acknowledgement is recorded in the history, with who gave it. A cancelled run
  returns the basket to the state it came from (§4a), so it is never the run that
  such a transition follows.
- **Final** states have no outgoing transitions.
- **`fields`** are the basket data a workflow needs at creation (a reference
  number, a person's name, a target folder). They are editable while the state is editable, and
  frozen otherwise. They are applied when a processor runs, as in ADR-041.
- **Validation happens at registration**, so a malformed workflow (an unknown
  state, a processor without a running state, an exit from a final state, an
  unregistered processor) stops the server rather than failing at runtime.
- **Registry.** Plugins register theirs through `plugin_api.register_workflow` and
  `register_processor`, from their `register_tools` hook, so the plugin's
  availability gates them. Core registers none.

An example, for a plugin whose result needs review and audit:

| States (→ transitions) | Processor |
|---|---|
| Collecting ⇄ In review → Processing → Ready for audit → Released; Ready for audit → In review (rework); Collecting/In review → Withdrawn | Builds the result from the whole set |

ADR-041's `tag`, `copy`, `move` and `nc_task` processors are not part of core. A
plugin can bring them when somebody needs them.

**Workflow versions.** A basket records its workflow's `id` and `version`. A
new version may add states and transitions. It may only remove or rename a
state with a `renamed: {old: new}` map. A basket whose state no longer exists
loads read-only and can only be closed, rather than failing.

### 1a. Approving changes to existing files

ADR-043 §4 refuses an in-place tool unless the client can elicit, which not every
host can. For a workflow's own page there is a second route. A read-only call
returns the exact changes with a token bound to the user, the operation, the
basket and a digest of those changes. The token works once and expires after ten
minutes. The call that makes the changes computes the digest again from the
basket as it is then, inside the transaction that takes the transition, and
refuses if anything differs. So a token never applies to another basket, or to
one that has since changed or moved on.

- Tokens are rows in the database (`basket_approvals`, stored as a hash), so they
  work once across replicas too.
- As tools, these calls are visible to the plugin's view only, and refused for a
  client that cannot show one. Taking an `in_place` transition without a checked
  approval is refused by the library, whichever tool asks. A native page takes the
  same two steps through the same tools.

This proves that the caller was given exactly these changes moments ago. It does
**not** prove that a person clicked: that rests on the host. All other in-place
tools keep the elicitation rule.

A change a person must decide can ask for that proof too:
[ADR-047](ADR-047-person-confirmed-approvals.md) adds `person=True`. Such a
tool's token carries a short summary written by the server, Astrolabe's host
page shows it in its own dialog and records the person's confirmation, and the
server consumes that confirmation from Astrolabe, server to server, before the
tool runs. Approvals without `person=True` work as described here.

### 2. Baskets live in the server's database, outputs in Nextcloud

Basket state, data, items, the search log, runs and history are rows in the
MCP server's database, through the existing storage layer: SQLAlchemy Core,
SQLite by default and Postgres via `DATABASE_URL` (ADR-026), with one Alembic
migration adding the tables.

```
baskets          id, owner_uid, name, workflow, workflow_version, state,
                 data (JSON), folder_id, archived_at,
                 created_*, updated_*, row_version
basket_members   basket_id, principal_type (user|group), principal_id, role (viewer|editor),
                 share_id
basket_items     basket_id, doc_type, doc_id, title, path, added_by, added_at,
                 data (JSON)                                  PK (basket_id, doc_type, doc_id)
basket_queries   basket_id, n, text, filters (JSON), hits, by, at
basket_events    basket_id, at, by, transition, from_state, to_state
basket_runs      basket_id, n, transition, processor, from_state, state,
                 options (JSON), started_by, started_at, heartbeat_at,
                 cancel_requested_at, finished_at, summary (JSON), message
basket_outcomes  basket_id, run_n, doc_type, doc_id, outcome, detail
basket_approvals token_hash, user_id, operation, subject (basket id + digest), expires_at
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
organisation's data.** Each basket has an output folder in the owner's files,
`<the workflow's folder>/<name>`, or `<name>` in an existing folder the owner
chooses when creating the basket. The basket keeps its Nextcloud file id, because
its path differs per member and changes when somebody moves it. Into it go:

- every run's output (an archive, a report);
- an **audit snapshot** (`basket-<n>.json`: data, items, search log, events,
  outcomes) written at each processor run and when the basket reaches a final
  state.

The audit record therefore lives with the documents, under the organisation's
backup and retention. Deleting the output folder never
deletes the basket, and deleting the basket never deletes the folder.

Outputs and snapshots are written with the credentials of whoever takes the
transition (§3), never the owner's on their behalf. A member therefore needs
access to the output folder, which adding them to the basket gives (§3). It is
checked before the basket is locked, and the transition is refused if it is
missing.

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
- **Losing access is not deletion.** Revoking the server's access, which a user
  can undo at any time, leaves baskets as they are. Runs that need the user's
  credentials stop, and members keep working. Giving access again restores
  everything. Members cannot be changed meanwhile: only the owner does that, in
  a call made with their own access. They can still end the folder's share in
  Files.
- **A run ends once.** If its server stopped, the next reader ends it as failed.
  A result that arrives after that is discarded and logged, and never moves the
  basket.
- **Deleting a user, or purging a tenant, deletes** their baskets and their
  memberships in other baskets. A shared basket is kept instead: it passes to the
  editor who has been a member longest. Output folders and the audit snapshots in
  them stay in Nextcloud, under its own rules for a deleted user's files.

### 3. Sharing: owner plus members

A file store got sharing for free from folder shares. Here it is explicit:

- The **owner** can do everything, including adding members and deleting the
  basket.
- **Members** are Nextcloud users or groups, as `viewer` (read) or `editor`
  (change items and data, take transitions).
- **Only the owner shares.** A basket the caller has no access to is answered like
  one that does not exist. A basket has at most 100 members.
- **The output folder is shared with the members.** Adding a member creates a
  Nextcloud share of it with the owner's credentials, read-only for a viewer and
  writable for an editor, and records its id. Removing the member or changing the
  role removes or changes that share. If Nextcloud refuses the share, the member
  is not added. Shares the owner makes by hand are left alone.
- Group membership is read from Nextcloud for the calling user (OCS
  `cloud/user`) and cached for five minutes, so removing someone from
  a group takes effect within that window. Until then they can still act on the
  basket, though only on documents they can read themselves. This is about the
  basket only: Nextcloud ends their access to the output folder at once. Removing a member
  from the basket takes effect at once. If the groups cannot be read, only what
  is shared with the user directly is found.
- **A run always uses the credentials of the user who started it** (a
  background client). An item that user cannot read
  is reported `failed: no access`, never silently dropped. So sharing a
  basket never lets a member reach documents through another person's access.
- **Members open items in the document viewer** (`open_document`), with their
  own access: a member who cannot read a document sees its title and an error,
  not its content. Per-item run outcomes are visible to every member.
- **Titles and paths are visible to every member.** Adding a document to a
  shared basket shares its title and path with the members, exactly as adding
  it to a shared case folder did. The view says so when a basket has members.

### 4. The library, and what a plugin exposes

Core offers operations through `plugin_api` (ADR-044 §5). Each takes the user's
client and the workflow's id, and returns a model:

| Operation | Purpose |
|---|---|
| `create_basket`, `list_baskets`, `get_basket`, `read_basket` | Create with the workflow's fields; list; read one page or all items |
| `change_basket_items`, `change_basket` | Add and remove items, log searches, edit fields; a plugin's own change in one transaction |
| `add_from_search`, `add_folder` | Add many documents, server-side (§5) |
| `run_transition`, `cancel_run` | Take a transition, with a processor in the background; stop it (§4a) |
| `archive_basket` | Hide or show a finished basket (§4a) |
| `find_people`, `share_basket`, `unshare_basket` | Find users and groups; add a member or change their role; remove one (§3) |
| `mint_approval` | Approve changes to existing files (§1a) |

- **Scoped to the plugin's workflow.** An operation finds only baskets of the
  workflow it is given. One plugin's tools therefore never reach another's
  baskets, even with a valid id.
- **The plugin owns everything above it**: its MCP tools, its view,
  its scopes, and the words for them. A user works with a case, a batch or a
  request, not with a basket. A model sees a few tools that fit the job instead
  of a generic set whose meaning depends on an id.
- **No tools or routes in core.** A generic surface would let a model move any
  plugin's work on without that plugin's rules, and would put a second,
  vaguer way to do everything in every client's tool list.
- **`effect="record"`** is new, for a plugin's tools that write only server-side
  records the caller is allowed to change (basket rows), never a Nextcloud file.
  It sets `read_only_hint=false`. A host **may run it without asking**, unlike
  `copy` and `in_place`. This is what moving baskets out of Nextcloud files buys:
  the POC's view had to batch every add behind one confirmation dialog, because
  each add rewrote a file. An effect is fixed per tool, so a plugin whose
  transitions differ splits them over tools. Sharing is `copy`, so that a host
  asks: it gives others access.
- **Capability.** No new status field. `<name>_available` in `/api/v1/status` and
  the tool listing already say whether a plugin is there.

### 4a. Cancelling runs, archiving baskets

- **Cancel is cooperative.** `cancel_run` sets `cancel_requested_at`, and the
  processor checks it between items (`report.cancelled()`). The run ends as
  `cancelled`, the basket returns to the state it came from, and the items not
  reached get no outcome. A processor that builds one output from the whole set
  writes none, so a partial result is never mistaken for a complete one. A
  processor that ignores the flag is stopped by the stale-run
  rule, as if it had crashed.
- **Archiving hides a finished basket.** It is allowed only in a final state.
  `list_baskets` leaves archived baskets out unless asked
  (`include_archived=true`). Archived baskets are read-only. Unarchiving restores them unchanged. Archiving
  touches no Nextcloud files and deletes nothing. Retention (deleting old
  baskets) is a separate decision.

### 4b. The plugin's own view is the standard, a native page the exception

A plugin ships its UI as MCP App views (ADR-044 §1). An embedded view runs in a
sandboxed frame, so on its own it looks foreign and cannot use the host's file
picker or dialogs. Three ways to close that gap were built side by side for the
same job: the view in the host's style, the same view with the host's own
dialogs, and a page drawn by the host.

**Decision: the second is the standard.** A plugin's own view, in the host's
style, which opens the host's dialogs when it offers them.

- **Style.** The server gives every plugin view the same stylesheet, built on the
  style variables that MCP Apps hosts pass to a view. In Nextcloud these are the
  user's theme. A host that passes none gets a neutral look.
- **Dialogs.** A view asks the host to pick files or folders, or to confirm. A host
  that offers no such dialog leaves the view to its own fallback, such as a path
  field, so the view works in every MCP client.

**A host may draw a page itself** for a plugin whose UI needs more than a view
gives: large tables with the host's own components, several screens, or rows
shared with the host's search. This is a follow-up for such plugins, not where a
plugin starts.

| | Plugin's view (standard) | Native page (exception) |
|---|---|---|
| Ships with | The plugin | The host |
| Works in other MCP clients | Yes | No |
| Calls | The plugin's MCP tools | The same tools, through the host's relay |
| Cost of a change | One release | Two, kept in step |

Rules that keep the two from drifting apart:

1. **One contract: the plugin's tools.** A native page calls the tools the view
   calls. A plugin needs no HTTP routes for its UI, so scope checks, approvals
   (§1a) and refusals exist once.
2. **The view is always there.** Everything a native page can do is also possible
   through the view, so no host is required.
3. **A native page falls back to the view.** It declares the tools and arguments
   it needs. The host compares them with what the server lists, and shows the
   plugin's view if any is missing. An older or newer plugin therefore gets a
   working page, not a broken one.
4. **Views stay composable.** A step that only the plugin understands is a small
   view of its own, so a native page can open it with the item it concerns.

### 5. Bulk add, for baskets with thousands of documents

The view must never be the pipe that thousands of item ids go through.

- **`add_from_search(workflow, basket_id, query, folders)`** runs the search
  on the server and adds every hit, logging the query, its folders and its hit
  count. With `algorithm="exact"`, search returns every matching document
  (up to `MAX_EXACT_DOCUMENTS`, 20,000, and says when it was cut), so
  "everything mentioning this name" is one call.
- **`add_folder(workflow, basket_id, path, recursive)`** adds the
  files under a folder (WebDAV SEARCH by path prefix), logged as a query
  (`folder: <path>`).
- **Limits:** `BASKET_MAX_ITEMS` defaults to 10,000 (ADR-041 had 2,000; the
  file store was the reason), fewer than an exact search can return. Both report
  how many they added, skipped as duplicates, and left out at the cap.

### 5a. Large runs (follow-up, not in this ADR's first cut)

On the dev stack, a processor that worked through its items one at a time got
through 1,855 of 2,000 items whose files did not exist in ~10.5 minutes (~0.34 s
per item), before any real work: each item was a failed read plus a rewrite of a
status file. Real documents add fetching, text extraction and the work itself.
At the 10,000-item limit that is about an hour of overhead alone, so the start
of a large run says how many items it covers, and that it can be left.

What helps depends on what an item waits for:

- **Work that waits** on Nextcloud or another service gains from bounded
  concurrency (an `anyio` task group with a limiter sized against both).
  `run_item` processors get this from the engine.
- **CPU-bound work**, such as rendering PDFs, gains only from separate processes.
  PyMuPDF is not safe to call from several threads, so it takes turns within one.
- **Work in two passes**, where the second needs a result from all items of the
  first, can speed up each pass but not overlap them.
- **Progress and outcomes** are written in batches (every few seconds), not per
  item.
- **The largest runs** can fan items out to the existing worker queue
  (procrastinate on Postgres), so several replicas share one run.

Cancel (§4a) must be checked in every pass. Tracked as Deck #2282.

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

### 7. Moving an existing feature onto baskets

A feature that already has its own collect-then-act storage can become a
workflow. The plugin that owns it does the move. Core knows nothing about it.

- **Not yet released to users:** replace it. The old tools, routes and records go
  in one change under a `BREAKING CHANGE:` footer, without an import.
- **Released:** the plugin offers a tool that turns one old record into a basket,
  with its items, searches and past runs. The old folder stays the output folder,
  and the old record is renamed, never deleted. The old tools stay for one minor
  version, logging a deprecation warning on use, then go (ADR-044 §7).

## Alternatives considered

| Option | Why not |
|---|---|
| **MCP App views with no help from the host** (ADR-044 §1) | They look foreign in the host, and file picking and confirming have to be rebuilt inside a sandboxed frame. Shared style and host dialogs fix both (§4b) |
| **Native pages as the standard** | Ties every plugin to a host's release, and they work in no other MCP client |
| **Plugin HTTP routes for native pages** (an earlier draft) | A second contract for the same operations, with its own scopes, proxies and pacts. The tools already exist (§4b) |
| **Generic basket tools, routes and pages in core** (this ADR's first draft) | Bypasses the plugin that knows the rules, speaks of baskets where users speak of cases or batches, and adds tools to every client that no job needs (§4) |
| **Keep `basket.json` in Nextcloud** (ADR-041) | The measurements above. Paging, concurrent edits, multi-replica locking and run recovery all fight the store. Its one real advantage, sharing through folder shares, is kept for outputs and replaced for baskets by §3 |
| **A fixed lifecycle plus pluggable processors** (ADR-041) | Can't express review, audit or undo steps. Every new process would need its own type |
| **Baskets in Astrolabe's tables in Nextcloud's database** | Native Nextcloud sharing and data residency, but MCP clients would need Astrolabe installed to use baskets, and core would depend on an app. That inverts ADR-044 |
| **A general workflow engine** (BPMN, Temporal, Nextcloud Flow) | Far more than "a basket moves through states and runs one processor per transition". Flow may still trigger transitions later, as ADR-041 §Nextcloud Flow sketched |

## Consequences

- Core gains a library and tables, and no new surface. Every tool and view over a
  basket is a plugin's.
- A native page is a second UI to keep in step with the view. Sharing the tools,
  and falling back when they differ (§4b), is what makes that affordable.
- A new kind of collect-then-act process is a workflow declaration and
  possibly a processor, plus the plugin's tools. It is not a new storage format or
  run engine.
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
  transition with a test processor → outcomes; sharing with a second user and a group;
  run-as-starter refusing an item the starter cannot read; the audit snapshot
  written to the output folder.
- **Contract:** a view's calls, and a native page's, go through Astrolabe's generic
  relay, which is already pacted (ADR-043 §9A). Core adds no surface to pact. The
  shapes of the tools a native page reads are not pacted yet. The fallback (§4b)
  covers missing tools and arguments, not a changed result.
- **Each plugin** ships its tools and views with their tests in the pull request
  that adds them. This ADR adds none. The Astrolabe navigation e2e is tracked on
  board 11, card #2281.

## Resolved questions

1. **Can viewers see per-item outcomes?** Yes, and they can open each item in
   the document viewer, with their own access (§3).
2. **Group-membership cache:** five minutes (§3).
3. **Cancel:** yes, cooperative, plus archiving finished baskets (§4a).
4. **Where a run with failed items lands:** a run in which everything failed is a
   failed run. Individual failures must be acknowledged before a transition
   marked `needs_clean_run` (§1).
5. **Native or embedded?** The plugin's own view, with the host's style and dialogs.
   A native page only where a UI needs more (§4b).

## Open questions

1. When the parallel-run work (§5a) is needed, and whether it stays on one
   replica or goes to the worker queue.
2. How to pin the results a native page reads from a plugin's tools, beyond the
   names and arguments it checks today (§4b).
3. Whether a workflow may start by itself, for example on new files. For now
   every run is started by a person.
