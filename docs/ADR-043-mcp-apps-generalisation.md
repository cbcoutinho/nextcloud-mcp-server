# ADR-043: MCP Apps — what "general" means for views, hosts and the contract

## Status

Proposed — 2026-11-26. **Validation phase**: this ADR fixes the vocabulary,
the rules a view and a host must follow, and the contract tests, but leaves the
shape of the shared code open until a second view has been built against it
(§9). Breaking changes to the viewer tools and the Astrolabe host are allowed
during this phase. They are version-gated as usual, never merge-ordered (see
*Breaking changes* in `CLAUDE.md`).

Tracked on Deck board 12, card #1612. Reference key: `#N` is a Deck card
(never a GitHub issue), `PR #N` is a GitHub pull request in this repo, and
`note N` is a Nextcloud Notes id in the maintainers' knowledge base. Builds on
the POC (#1525) and the document-first layout (#1604). Contract-test work goes
on board 11, next to the viewer test-gap cards #564 and #565.

**Amended 2026-12-20 (#2422): view-callable tools.** A model-visible tool a
view calls no longer has to open that view: `app_tool(..., opens_view=False)`
publishes it without `_meta.ui.resourceUri` and with
`nextcloud-mcp/views`. The amendment touches §1 (vocabulary), §3 (Tier 1), §4
(the key) and §9 (the Pact).

## Context

### What exists

One MCP App, the **document viewer**, built on the `io.modelcontextprotocol/ui`
extension (apps spec 2026-01-26) via the python-sdk's `mcp.server.apps.Apps`:

| Piece | Where | Role |
|---|---|---|
| View | `ui://nextcloud-mcp/document-viewer.html` (`apps/document_viewer/view.html`) | ~1,000 lines of HTML/JS, pdf.js and its wasm inlined at serve time (~2 MB) |
| Launch tool | `open_document` (model-visible) | Returns the page of chunk geometry holding the focus (by `chunk_index` or offsets), and the etag |
| App tools | `read_document_bytes`, `read_document_text`, `read_document_chunks` (`visibility=["app"]`) | Called only by the view, through the host. Detection, preview and saving a redacted copy moved to the SAR plugin's redaction viewer (ADR-044 §7); the sections below that discuss them now apply to its `sar_` tools |
| Scopes metadata | `_meta["nextcloud-mcp/scopes"]` on each tool and the view | Lets a host proxy mint a per-call token |
| Registration | `_app_extensions()` in `app.py` | When the semantic extra is installed; without vector sync it renders without passages |

Astrolabe is a host in two places: the Astrolabe page and the Nextcloud
Assistant chat (via a reference widget). The host lives in
`lib/Controller/McpAppController.php` (view route, tools/call proxy, write
confirmation), `lib/Service/McpApp/ViewTools.php` (reads `tools/list`
metadata) and `src/components/McpAppHost.vue` (postMessage bridge).

### Hosts the POC has run in

| Behaviour | Astrolabe / Assistant | claude.ai | Le Chat |
|---|---|---|---|
| MCP Apps documented | n/a (our host) | Yes (claude.com connector docs) | **No** for the chat UI; Mistral documents `ui://` only for Studio workflows (`allow_mcp_ui`). It worked in our tenant demo anyway |
| Honours `_meta.ui.csp.resourceDomains` | Yes (builds the CSP from it) | **Documented yes, observed blocked**: cdnjs was refused although the content item carried `resourceDomains` (PR #1913); cause unconfirmed | Not checked |
| `ui/message` | Side-panel agent, no history | User allows it or sends it from a pre-filled composer; 8,000-character limit | Lands in the composer |
| Confirms app-tool writes | Yes: 409 until the user confirms | **No** confirmation observed; none documented | Not checked |
| Elicitation | No | Not documented | Not documented |
| Inline width | Host-chosen | ~355 px inline, ~570 px expanded | Expand failed on token expiry (#1602) |
| Hides app-only tools from the model | Yes (AgentLoop filters) | Yes | Yes |

These differences, not the spec, decide what a view can rely on. The apps
spec (2026-01-26, the only dated version; a `draft/` exists) permits most of
them:

- **CSP:** a host MUST build the CSP from the declared domains, but MAY
  restrict it further.
- **App-tool calls:** a host MAY subject them to user approval, but isn't
  required to.
- **Tool result size:** the spec says nothing about it.

Rows marked "observed" come from our own runs, not from documentation (note
465798). The ADR depends on that note **only** for those rows. Every other
claim cites code, a PR or public documentation.

### Problems the POC exposed

1. **Bulk bytes travel as base64 in tool results.** Up to 25 MB, twice per
   preview, through every hop.
   - **claude.ai's limits:** a ~150,000-character tool result limit and a
     240 s timeout (claude.com/docs/connectors/building).
   - **What happens above the limit:** the MCP Apps troubleshooting page
     describes it narrowly. With the code-execution sandbox active, an
     oversized result is written to a file, and the view gets a pointer instead
     of `structuredContent`.
   - **What Claude recommends:** app-initiated tool calls to load more data,
     with base64 payloads deferred to a separate tool.
   - **Still undocumented:** whether the limit also applies to app-initiated
     calls. It hasn't been measured either.
2. **The view can't be cached.** A ~2 MB resource under a URI that never
   changes, rebuilt at import, re-read per open.
3. **The viewer requires the vector index.** Geometry comes from Qdrant, so an
   unindexed file, or an instance without Qdrant, gets no viewer.
4. **The host is hard-wired to one view.** `VIEW_URI` is a constant in
   `McpAppHost.vue`, and `callTool` requires `file_id`.
5. **Confirmation depends on the host.** `apply_changes` asks through
   elicitation only when the client supports it. No observed host does, and
   claude.ai doesn't confirm either. Today the risk is low because the tool only
   writes a new copy.
6. **No contract covers the boundary both repos own.** Astrolabe reads
   `_meta.ui.resourceUri`, `_meta.ui.visibility`, `nextcloud-mcp/scopes` and
   `annotations.readOnlyHint` from our `tools/list`, plus the result shapes of the
   app tools. A renamed key or a dropped annotation changes Astrolabe's behaviour
   silently. For example, dropping `read_only_hint` from `preview_changes`
   would make every preview ask for confirmation.

## Decision drivers

- **Portable first.** A view must work in any spec-compliant host. Astrolabe
  features are optional extras, never prerequisites.
- **Degrade, don't disappear.** Every launch tool is useful as text in a host
  without apps support.
- **The host owns trust.** The sandbox, auth and confirmation stay on the host.
  The server never assumes a host confirmed anything it can't verify.
- **Generalise from two examples, not one.** Shared code is extracted when the
  second view needs it.
- **Contracts catch upgrades.** A dependency bump in either repo must fail a
  test before it fails a user.

## Decision

### 1. Vocabulary

- **View**: a `ui://nextcloud-mcp/<name>` resource with
  `mimeType: text/html;profile=mcp-app`.
- **Launch tool**: model-visible, bound to a view through
  `_meta.ui.resourceUri`. Calling it opens the view.
- **App tool**: `visibility=["app"]`, bound to the same view, callable only by
  that view through the host.
- **View-callable tool** (amendment, #2422): model-visible, *not* bound to a
  view (no `_meta.ui.resourceUri`), and marked with `nextcloud-mcp/views` for
  the views that may call it. A model call opens no view; those views call it
  as they call their bound tools. A host offers it to the model as a plain
  tool. Declared with `app_tool(..., opens_view=False)`; a launch tool or an
  `approval=True` tool can't be one.
- **Host**: the client that renders the view and proxies its requests:
  Astrolabe, claude.ai, Le Chat, ….

### 2. Server: one registry, views declared alongside their tools

- `viewer_tool(*scopes)` becomes `app_tool(view, *scopes, **kwargs)`. It keeps
  today's behaviour: enforce `@require_scopes`, publish
  `_meta["nextcloud-mcp/scopes"]`, and add the scopes to the view's union.
  - It **requires** an explicit `effect="read" | "copy" | "in_place"` and
    raises at import time without one.
    - `effect` sets `annotations.read_only_hint` (true only for `"read"`), so
      the hint hosts use to classify writes (§4) cannot drift from the
      declaration.
    - `effect` also selects the confirmation rule in §4: `"copy"` may proceed
      without elicitation, while `"in_place"` fails closed.
    - It is published as `_meta["nextcloud-mcp/effect"]` so a host can show the
      difference.
  - The `BaseResponse` rule in `CLAUDE.md` still applies to the
    structured content. App tools keep returning `CallToolResult` only where
    they need both text and `structuredContent`.
- One `register_view(uri, html, *, title, csp=None, enabled=...)` builds every
  view's resource the same way (`nextcloud_mcp_server/apps/`):
  - `html` is a function returning the page **as served**. Inlining vendored
    assets after the hash check stays with the view for now, because today's
    inliner is pdf.js-specific. It moves into shared code with the second view
    (§8);
  - set the `_meta.ui` block, the scopes union and a content version (§4);
  - `enabled(settings)` is the view's own gate (see "Each view gates itself"
    below);
  - build the resources **lazily**: `register_view` only records the view,
    and the resources are built when `_app_extensions()` assembles the extension
    at server start. By then every `app_tool` has been imported, so the scopes
    union is always complete.
  - *Background:* today the union depends on a "keep this last in the module"
    comment, guarded by
    `test_the_viewer_resource_publishes_every_scope_its_tools_need`
    (`tests/unit/server/test_document_viewer.py`). The comment goes away, and
    the test stays as a regression guard.
- **Each view gates itself.** The global "only with vector sync" switch becomes
  a per-view requirement, evaluated like capability gating (fail-open, see
  `capabilities.py`). The document viewer gets a non-indexed mode (problem 3):
  render the file without chunk outlines or passages, and treat geometry as an
  enhancement.
- **Layout.** Each view gets a package, `nextcloud_mcp_server/apps/<view>/`,
  with `view.html`, `tools.py` and vendored assets. Domain logic such as
  redaction moves out of the view module into its own package (for example
  `redaction/`), so non-UI callers like the SAR export (ADR-040) can share it.

### 3. The portable host contract (what a view may assume)

**Tier 1, required.** A view must be fully usable with only:

- `ui/initialize` and `ui/notifications/initialized`;
- `ui/notifications/tool-input` and `ui/notifications/tool-result` for its
  launch tool;
- `tools/call` for the tools bound to its URI or marked for it
  (`nextcloud-mcp/views`, §4). The MCP Apps spec lets a view call any
  `"app"`-visible tool of its server, but a host may narrow that: an
  Astrolabe release that predates the marker refuses a marked tool. A view
  treats that refusal like any other rejected call;
- `ui/notifications/size-changed`.

`tools/call` from a view is itself gated: the spec requires the host to
advertise `hostCapabilities.serverTools` in the `ui/initialize` result. A view
checks it. Without it, the view shows the launch result's text and deep link
(§6) instead of a broken UI. Today's viewer assumes `tools/call` works and
doesn't check, which is a spec violation to fix.

**Tier 2, optional.** A view feature-detects each of these (from
`hostCapabilities`, `hostContext` or a rejected request) and hides the
matching UI when it is missing:

- `ui/message`;
- `ui/update-model-context`;
- `ui/request-display-mode`;
- `host-context-changed` theming;
- `ui/open-link` (`openLinks`), for the deep link to the original (§6);
- `resources/read` (`serverResources`), for the resource-based reads in §5.
  The spec lets a host advertise this and still block or gate individual
  reads (sandbox rule 8), so a rejected read falls back to Tier 1 paging too;
- `ui/download-file` (`downloadFile`, draft spec only), for saving the
  original to the user's machine.

**The launch result says what the user may do.** A view can't list the tools
the host will let it call, and a host may silently drop tools the user's token
doesn't cover (Astrolabe's `ViewTools` drops `apply_changes` without
`files.write`). So the launch tool's `structuredContent` carries a `can`
object, for example `can: {save: false}`. The server computes it with the same
scope check `require_scopes` applies, so the two can't drift. The view hides
controls whose action is false, instead of offering a save that fails. This
is portable: it needs nothing from the host.

**Self-contained.** A view makes **no network requests**. Every script, style,
font and wasm module is inlined at serve time, and data arrives only through
tool calls. `_meta.ui.csp.resourceDomains` may still be declared for hosts that
honour it, but nothing may depend on it. This turns the PR #1913 workaround into a
rule.

**Narrow-first layout.** Views are designed for ~360 px inline and grow into
fullscreen when the host offers it.

### 4. Nextcloud extensions to the contract (namespaced, optional for hosts)

The keys live under `nextcloud-mcp/` in `_meta`. A host that ignores them must
still work.

| Key | On | Meaning |
|---|---|---|
| `nextcloud-mcp/scopes` | each app/launch/view-callable tool; the view (union, including the tools marked for it) | Scopes a proxy should request for that call (exists today) |
| `nextcloud-mcp/version` | the view **and** every tool bound to it | Hash of the HTML **as served**, after inlining, so a vendored-asset bump changes it. On a tool it is the version of the **bound view**, not of the tool's own schema or description. *New* |
| `nextcloud-mcp/effect` | each app/launch tool | `read`, `copy` or `in_place` (§2). Informational for hosts. *New* |
| `nextcloud-mcp/launch` | launch tools | Where a host may offer the tool: `{"placement", "label", "icon", "applies_to"}`. Placements `navigation`, `file_action` (`applies_to.mime_types`), `record_action` (`applies_to.doc_types`). `label` is plain text (≤ 40 characters), `icon` a Material Design Icons name. Core's `open_document` and `open_record` publish it. Added by ADR-044 §3 |
| `nextcloud-mcp/views` | view-callable tools | The views that may call the tool without the tool opening them: a JSON array of 1 to 16 distinct view URIs, each starting with `ui://`, at most 512 bytes, without whitespace, control characters, `"`, `<` or `>`. Such a tool has no `_meta.ui.resourceUri`, no `nextcloud-mcp/version` and no `nextcloud-mcp/launch`; its `_meta.ui` is absent. It carries `scopes`, `effect` and the derived annotations as a bound tool does. A host ignores a malformed marker as a whole, and reads `launch` only from a bound tool. Amendment, #2422 |

**How a host checks freshness without the payload.**
- Copying the version onto the bound tools puts it in `tools/list`, which a
  host already reads (Astrolabe caches it in `ViewTools`) and which is small.
- The host compares the launch tool's `version` against its cached
  `(uri, version)` entry, and calls `resources/read` only on a miss.
- Reading the version from `resources/read` itself would save nothing, so that
  is not the mechanism.

Write classification stays standard: a tool **without**
`annotations.readOnlyHint: true` is a write, and a host should confirm it.
Astrolabe does this today, and the rule becomes part of the contract the
server promises to keep. The server side of that promise is `effect` (§2).

**Confirmation rule (server side):**

- **Copy-only writes** may proceed without any confirmation when elicitation
  is unavailable. Example: `apply_changes`, which creates a new file and never
  modifies the source.
  - **Not every host confirms.** The 2026-01-26 spec only says hosts MAY
    require approval. The draft adds non-normative guidance to approve tools
    with `readOnlyHint: false`. claude.ai neither documents nor showed a
    confirmation, so in claude.ai the user's
    click on "Save copy" in the view is the only confirmation.
  - **Why that's acceptable:**
    - nothing existing is changed or lost;
    - the copy lands beside the original, where the user can see it;
    - saves are create-only, so they never overwrite. An unnamed copy steps
      `-redacted`, `-v2`, `-v3`… up to a cap (`MAX_COPY_SUFFIX`), and a name the
      user typed fails if it's taken.
  - **What it limits:** repeated saves can produce several copies, but the cap
    bounds how many.
  - **`effect="copy"` is the author's promise**, and code review has to check
    it: `app_tool` can't prove a tool never overwrites. Each `copy` tool
    therefore ships with tests that pin both collision paths. For
    `apply_changes` these exist:
    `test_save_steps_past_existing_copies_and_never_overwrites` and
    `test_save_with_an_explicit_name_that_exists_fails_instead_of_renaming`.
- **In-place writes** (`effect="in_place"`: anything that changes or deletes
  existing data) must **fail closed** without elicitation, whether or not a
  host confirmed. `app_tool` enforces this itself, so the rule doesn't depend on
  each tool author remembering it. This covers the future views that edit data
  in place (Deck, Tables).
  - **Consequence, stated deliberately:** no host observed so far, Astrolabe
    included, supports elicitation, so **an `in_place` tool can't run in any
    current host**. That is intended: we won't build in-place editing on an
    unverifiable assumption.
  - **Two ways forward, decided with the first in-place view:**
    - Astrolabe implements elicitation. It's our host, so this is the
      preferred route.
    - Or a confirmation the server can verify itself, such as a short-lived,
      single-use token the server mints when it shows a proposal (the
      propose → apply pattern of #1578), bound to the user, the target and the
      etag.
  - An Astrolabe-only flag the server simply trusts is **not** acceptable.
- **Built-in writes for a client that opted in** (Deck card #2925): the plain
  write tools `nc_notes_create_note`, `nc_notes_update_note`,
  `nc_notes_append_content`, `deck_create_card`, `deck_update_card` and
  `deck_create_card_comment` ask a client that opted in with the client
  extension `nextcloud-mcp/confirm-writes`, and refuse it when it can't be
  asked.
  - **Opt-in:** the client declares `nextcloud-mcp/confirm-writes` with `{}`
    under `capabilities.extensions` (on 2026-07-28 in each request's `_meta`
    `io.modelcontextprotocol/clientCapabilities`, on 2025-11-25 in
    `initialize`). The server reads only whether the key is present, per
    request. Astrolabe declares it on Assistant connections, always together
    with form elicitation.
  - **Marker:** for a request that carries the opt-in, `tools/list` publishes
    `_meta["nextcloud-mcp/confirmation"] = "elicitation"` on those tools. The
    marked entries are per-request copies; a listing without the opt-in, or
    without a request context, is exactly the unmarked one. The tools carry no
    `effect`, and their annotations and input schemas don't change.
  - **Call:** with form elicitation, the tool asks one question (a form with a
    single required boolean `confirm`) before it writes, and writes only after
    an accept with `confirm: true`. Any other answer, a client without form
    elicitation, or a question that can't be built (the target can't be read)
    gives `isError: true` with text starting `Not changed:`, and nothing is
    written. A caller without the tool's scope gets the scope error and is
    never asked.
  - **The question is deterministic:** built from the call's arguments and
    the target's current state only, with new content cut at 2,000 characters
    (`CONTENT_LIMIT`) and a line saying how many were left out. Astrolabe's
    gate binds a Confirm to a digest of that text.
  - **The opt-in only makes the server stricter.** A client without it gets
    today's behaviour, also when it declares elicitation; it never skips a
    question. So it is not the trusted Astrolabe-only flag rejected above.
    The helper is `nextcloud_mcp_server/server/confirm_writes.py`.

### 5. Payload rules

- **A launch tool result stays small**: ids, metadata and geometry. Bulk
  content goes through app tools.
- **Bulk content is paged.** Binary reads take a bounded range, for example
  `read_document_bytes(file_id, offset, length)` with a server-side cap per
  call. Previews return only the affected pages where the format allows it. This
  is a **breaking change** to `read_document_bytes` and `preview_changes`. It
  lands with a `BREAKING CHANGE:` commit footer, and its PR names the release
  that carries it ("paged in 0.x.0").

  *Status (Deck #1771):* `read_document_bytes` has been paged since 0.233.0.
  `preview_changes` now takes the etag and returns a PDF of only the changed
  pages, plus `pages`, the original page numbers in order. The view keeps the
  original it already read and swaps in just those pages. CHANGELOG.md's
  BREAKING CHANGE entry names the release.
- **Pages are etag-guarded.** Each paged read takes the etag that the launch
  tool returned. If the file changed between pages, the server returns the same
  conflict error as `apply_changes` with a stale etag.
  - The view reloads from `open_document` **at most once** automatically.
  - On a second conflict it stops and tells the user that the file is changing
    and to reopen it, instead of looping on a frequently edited file.
  - **Staged changes are tied to the etag.** Their geometry was computed
    against that version. On a reload with a new etag, the view drops them and
    says so ("the file changed; N staged changes were cleared"). It never
    silently re-applies them to a different version. `preview_changes` and
    `apply_changes` already take the etag, so the server rejects stale
    changes too.
- **Text content is paged the same way.** Non-PDF files get a text mode in
  the same view, fed by a paged app tool such as
  `read_document_text(file_id, offset, window)`, guarded by the etag like the
  byte reads. Plain text and markdown come first; CSV tables and other formats
  follow as separate work. Images render from the paged byte reads as a blob
  URL, so the view stays self-contained.

  *Status (Deck #1773):*
  - `open_document` returns `mode`, which tells the view how to show the
    file: `pdf`, `image`, `text`, or null for no preview.
  - `read_document_text(file_id, offset, window, etag)` pages a text file by
    code point, as the index's chunk offsets count, and returns the same
    conflict result on a stale etag. "Text" is the allow-list that
    `nc_webdav_edit_file` uses; an SVG counts as an image.
  - `read_document_bytes` also serves images, with their own MIME type.
  - In text mode the view marks the focused passage by its offsets. Redact
    controls are hidden for every file that is not a PDF.
  - CSV tables remain follow-up work. Each text page currently downloads the
    whole file, capped at 25 MB, to slice it by character.
- **Passage lists are paged.** `open_document` returns the first page of
  indexed passages with a cursor, instead of a fixed cap (today
  `MAX_CHUNKS = 1000`, which silently loses later passages). The first page
  always includes the focus passage, wherever it sits in the document.
- **Focus can be given by offset.** Besides `chunk_index`, the launch tool
  accepts `chunk_start` / `chunk_end` and resolves them on the server. Links
  already in assistant histories and unified-search results carry only
  offsets, and they outlive any Astrolabe release.
- **Resource reads are an optional fast path, not the base.** A per-user,
  short-lived file resource read through `resources/read` could serve both a
  view (Tier 2, `serverResources`) and a model host that stores the file in
  its sandbox (GH #2005). It doesn't replace paged `tools/call` reads:
  - not every host proxies `resources/read` from a view;
  - a blob comes back as one base64 response, with no range or paging in the
    spec, so large files still need the paged tool.
  - If adopted, the resource URI is never the authorization: the server
    re-checks scopes and file access on every read, and binds the resource to
    the user and the etag.

  *Status (Deck card #1946, GH #2005), model-side part only:*
  - **URI form.** `nc://Files/{file_id}/{etag}`. It names the file by its
    numeric id, never by path, so no file name reaches a URI, a log line or a
    host's link text. The etag is always present (percent-encoded), so a link
    means "this version": a read of a changed file fails with a conflict and no
    bytes.
  - **Issuing.** `nc_webdav_download_file(path)` (`files.read`, read-only)
    returns a `ResourceLink` with the original file name, MIME type and size,
    a text fallback for hosts that ignore resource links, and
    `structuredContent` with the same metadata, the etag and the Files-app URL.
    It never returns bytes.
  - **Authorization on every read, nothing kept from issuing.** The read is
    `@require_scopes("files.read")`. It resolves the id with the caller's own
    credentials (`find_files_by_ids`, so Nextcloud's ACLs decide), refuses
    folders and `EXCLUDED_TAGS` paths with the same "not found or not
    accessible" error as an unknown id, and compares the etag before and after
    the download. A URI issued to one user is "not found" for another.
  - **No server state.** No minted ids, no signing key, no expiry. A link stays
    readable for as long as the caller keeps access and the file is unchanged,
    which is what "until expiry" means here. Issue and read may land on
    different replicas, and single-user mode behaves the same.
  - **Whole-file cap.** `WEBDAV_DOWNLOAD_MAX_MB`, 10 by default, checked on the
    listed size before the download and again while the GET streams (aborted
    at the cap, so a wrong listed size cannot get past it). The SDK
    holds the whole file in memory and base64-encodes it into one JSON
    response (about 4/3 of the file again, no streaming, no range), so the cap
    bounds server memory per concurrent read. It does not promise that every
    client can read a file of that size: the Python SDK client rejects a
    server-sent event over 1 MiB by default, which is a file of about 780 KB.
    The cap gets revisited once host limits are measured (open questions 1
    and 6).
  - **Read result.** One `BlobResourceContents` whose `mimeType` is always
    `application/octet-stream`: in mcp 2.3 a template has one fixed MIME type
    and `_meta` for all its reads. The file's own type is on the link.
  - **Still deferred:** wiring the document viewer to `resources/read` through
    `serverResources` (needs host measurements and Astrolabe's allowlisting
    proxy, §7). The paged app tools stay the base for views.
- **Size budget for a view.** A view's `resources/read` stays under **3 MB**
  (today ~2 MB). It is measured on the **serialized `resources/read` JSON
  response**, the wire payload including escaping, not the raw HTML. This
  provisional ceiling gets revisited once host caps on `resources/read` are
  known. It is enforced by a unit test,
  `test_views_stay_within_size_budget`, which builds each registered view and
  checks its size; the harness card adds it.
- **Before fixing the cap**, measure the effective result limit for
  app-initiated `tools/call` in claude.ai and Le Chat (§9).
- **No sensitive content in URLs or link text.** Proposals are passed by id
  (card #1578), not by `redact_text` in viewer links.

### 6. Fallback rules for hosts without apps

Every launch tool returns:

- **Text** that answers the user's question on its own;
- an ADR-035 **deep link** to the same object in Nextcloud/Astrolabe;
- **`structuredContent`** for the view, including the same deep link as a
  `deep_link` field. The view offers it through `ui/open-link` when the host
  advertises `openLinks`.

`client_supports_apps(ctx)` (python-sdk 2.x, `mcp/server/apps.py`) may be used
to trim the text when a view will render, but never to drop the deep link.

### 7. Astrolabe as a general host

- **Resolve the view from the tool, not a constant.** Take the view URI from the
  launch tool's `_meta.ui.resourceUri` and remove `VIEW_URI` from
  `McpAppHost.vue`.
- **Validate arguments against the schema.** `callTool` checks arguments against
  the tool's `inputSchema` from `tools/list` instead of requiring `file_id`. Any
  file-specific checks (such as `withProposal`) are keyed on the tool name.
- **Cache by version.** Cache the view by `(uri, nextcloud-mcp/version)`, taking
  the version from the launch tool's `_meta` in the cached `tools/list` (§4).
  Today every open costs a new MCP connection plus `resources/read`.
- **Degrade against older servers.** Astrolabe ships on its own cadence, so it
  must work with servers that predate this ADR:
  - no `nextcloud-mcp/version` → don't cache, and read the view on every open
    (today's behaviour);
  - a `read_document_bytes` whose `inputSchema` has no `offset` → the view
    falls back to a single unpaged read;
  - an unknown tool → the existing 404/refusal path.
- **Show a view entry point only when the server lists it.** Whether to show
  "Open in App" comes from the cached `tools/list` (a launch tool with
  `_meta.ui.resourceUri` is present), not from a new `/api/v1/status` field. A
  status flag would be a second source of truth for the same fact. If the
  listing fails or the tool is absent, hide the entry point. Today it shows
  unconditionally, and an older server answers with a 502.
- **Advertise only what is wired up.**
  - `message` goes in `hostCapabilities` only when the agent is available.
  - `serverResources` goes in only once a resource-read proxy exists. That
    proxy needs the same guards as `callTool`: it accepts only resource URIs
    the open view's server declares, and for a per-user file resource it
    checks the URI belongs to the file the view was opened for. Without that
    allowlist, a view could read any resource on the server.
- **Document `ui/message`.** The Assistant answers it with a separate agent.
  The ADR records this as an Astrolabe choice, not part of the contract. Views
  must not assume the message lands in the user's chat.

### 8. Shared view runtime: deferred until the second view

The bridge (JSON-RPC, handshake, Tier 2 feature detection, theming tokens)
stays inside the document viewer until a second view exists. At that point it
is extracted as `apps/_shared/bridge.js` and inlined at serve time like the
vendored assets. Whether to adopt the ext-apps SDK's `App` class (which needs a
bundling step) is decided then, by comparing it against the hand-rolled bridge
on the second view.

*Decision (Deck #1777): keep the hand-rolled bridge, now shared.*
- `apps/_shared/bridge.js` holds the JSON-RPC requests, `callTool`, the
  `ui/initialize` handshake, and the dispatch of host notifications. Each
  view references it as `<script src="../_shared/bridge.js">`, and
  `apps.inline_shared` inlines it when the view is served. The tag still loads
  the file when a view is opened on its own from the source tree.
- The record viewer, the second view, needed about 60 lines from it. The SDK's
  `App` class would add a bundling step to both views and change none of what
  they do, so it is not adopted. Revisit if a view needs SDK-only behaviour.

### 9. Contract and end-to-end tests

Three boundaries, each with the right tool.

**A. Astrolabe → MCP server: Pact (both repos).** Astrolabe is the consumer
(`tests/contract/Consumer/`, pact-php driving `mcp/sdk`). The MCP server is the
provider (`test_mcp_provider_verification.py`). Interactions, all JSON-RPC over
`POST /mcp`:

| Interaction | Pins |
|---|---|
| `initialize` advertising `io.modelcontextprotocol/ui` | Extension negotiation |
| `tools/list` | For each app-bound tool: `_meta.ui.resourceUri`, `_meta.ui.visibility`, `_meta["nextcloud-mcp/scopes"]`, `_meta["nextcloud-mcp/version"]`, `_meta["nextcloud-mcp/effect"]`, `annotations.readOnlyHint`, `inputSchema` shape (type matchers, not literal descriptions) |
| `tools/list`, state "the example plugin's view tools are listed" (#2422) | The view-callable `example_ping`: `_meta["nextcloud-mcp/views"]` containing `ui://example/home.html`, `nextcloud-mcp/scopes` `["example.read"]`, `nextcloud-mcp/effect` `"read"`, and no `_meta.ui.resourceUri`. The provider serves the example plugin enabled |
| `resources/read` `ui://…` | `mimeType`, `_meta.ui.csp`, `_meta["nextcloud-mcp/scopes"]`, `_meta["nextcloud-mcp/version"]`, non-empty `text` |
| `tools/call open_document` | `structuredContent` keys the host reads (`file_id`, `etag`, staged changes) |
| `tools/call apply_changes` with a stale etag | Error shape (`isError`, conflict text) |

Provider states: "file N is an indexed PDF", "file N changed since etag E".

*Known obstacles, to resolve in the first Pact card:*

1. **Authentication.** `tools/list` is filtered by token scopes, and the
   authenticated surface waits on ADR-029 phase 4 (the Bearer-token/provider-state
   hook). This is the critical dependency.
   - **Interim:** verify against a provider started in single-user mode
     (`NEXTCLOUD_USERNAME` / app password, no OAuth). There every tool is
     visible, so the metadata keys (`_meta.ui.*`, `nextcloud-mcp/scopes`,
     `readOnlyHint`) get pinned before phase 4 lands. Those are the keys most
     likely to regress silently.
   - **What the interim misses:** the scope filtering itself stays unverified
     until phase 4.
2. **Session and streaming.**
   - **Today the provider always answers SSE.** It runs stateful, with
     `Mcp-Session-Id`, because `app.py` passes neither option to
     `streamable_http_app`.
   - **Regex-matching session ids doesn't work.** A replayed id gets a 404
     from a stateful server.
   - **Proposed:** verify against a provider started with
     `stateless_http=True, json_response=True` (python-sdk 2.3.0 app-factory
     options).
     - These are set by a **test-only app factory** in `tests/contract/`, which
       calls `get_app()` with those options. There is no environment flag, so
       a deployment can't turn the mode on by accident. That matters because it
       also makes `client_supports_apps()` false (item 3).
     - In this mode each request stands alone, needs no `initialize`, and gets
       plain JSON. A stateless server ignores `Mcp-Session-Id`.
3. **Stateless mode loses client capabilities.** The stateless transport is
   built without the client's `initialize` capabilities, so
   `client_supports_apps()` is always false there.
   - Nothing calls it today. Any path that branches on the client advertising
     `io.modelcontextprotocol/ui` (§6) must be covered by e2e, not by Pact.
   - The `initialize` exchange (extension and `protocolVersion`) is pinned as its
     own interaction.
4. **Interaction order is a non-issue once stateless.** Astrolabe's `mcp/sdk`
   (0.10, protocol 2025-11-25) runs `initialize` → `notifications/initialized` →
   one operation → `DELETE` (only if the server issued a session) for every
   call. Each operation is recorded as its own interaction:
   - the body is matched on `method` and the key params;
   - the client's real `Accept: application/json, text/event-stream` is
     recorded;
   - `notifications/initialized` is a 202 with an empty body;
   - `DELETE` stays out of the contract.
5. **Bearer token.** One token is minted before verification and injected with
   the verifier's custom-header option (`add_custom_header` in pact-python,
   `CustomHeaders` in pact-php). The consumer side matches it with a regex,
   `Bearer .+`, as `McpServerClientPactTest` already does. A per-state token
   would need a custom state-change endpoint, because pact-python's built-in
   handler discards the state handler's return value.

*Status (Deck #1769):*

- **Provider pacticipant.** Astrolabe publishes this contract against
  `nextcloud-mcp-server-mcp`, separate from the `/api/v1` pact's
  `nextcloud-mcp-server`.
- **Where it is verified.** `tests/contract/test_mcp_jsonrpc_provider_verification.py`
  verifies it against an in-process server. That server is the real
  `NextcloudMCPServer` with the real app extensions, served stateless with
  JSON responses.
  - It is built directly, not through `get_app()`, because `get_app()` needs a
    deployment's environment.
  - Only the Nextcloud client and the Qdrant index behind the tools are fakes.
  - No token is needed: the tools fetch their Nextcloud client from the fake.
- **What the pact covers.** It holds what Astrolabe's PHP actually sends:
  - `initialize`;
  - `notifications/initialized`;
  - `tools/list`;
  - `tools/call open_document`: focus by offsets, by stale offsets and by
    index.
- **What it doesn't cover yet.** `resources/read` and the `apply_changes`
  conflict are not in it, because Astrolabe's PHP doesn't make those calls:
  the view makes them through the host, and they belong to the view harness
  (§9B).

Moving Astrolabe to protocol 2026-07-28 would remove the need for the
stateless workaround. That protocol drops sessions and the handshake, so every
request stands alone, and it adds an `Mcp-Method` header to match on.

**B. View ↔ host postMessage: e2e, not Pact.** Three pieces, all tied to the
apps spec version, so a spec bump fails every side:

- **Baseline first, with sunpeak.** Before any of the breaking changes here,
  record what today's viewer does, so later changes are judged against a
  baseline rather than memory. [sunpeak](https://github.com/Alignbase/sunpeak)
  (MIT) fits this:
  - `sunpeak test` (Playwright fixtures) connects to the running MCP server
    over `/mcp`, so it works with a Python server. Auth is a `-H
    "Authorization: Bearer …"` header.
  - Its simulated Claude and ChatGPT hosts advertise the capabilities those
    hosts report (sunpeak says it checked them against production Claude on
    2026-05-13). That gives the Tier 2 feature-detection paths a test without
    real accounts.
  - Simulation fixtures (JSON tool inputs and results) pin view states, such as
    a scanned page, staged redactions, or a stale etag.
  - It replaced MCPJam, which we removed because it didn't run locally and
    sent analytics to the cloud. sunpeak's source (0.20.102, read on
    2026-12-01) has no analytics client. Its only outbound requests are an npm
    version check in `sunpeak upgrade`, Anthropic-hosted fonts in the simulated
    Claude host, and model APIs for evals, which we don't use. CI runs it with
    outbound network blocked, to keep that true across upgrades, and pins an
    exact version.
- **What sunpeak doesn't cover: a strict, Tier 1-only host.** Its iframe CSP
  allows `'unsafe-inline' 'unsafe-eval' blob:` and the declared
  `resourceDomains`, so it would not have caught the claude.ai block that
  PR #1913 worked around. Its hosts also advertise the full capability set, so
  they never exercise Tier 1 alone. That stays our own small harness, below.
- **MCP server side**: a fake-host harness (an iframe with
  `sandbox="allow-scripts"` and claude.ai's restrictive CSP) loads each view in
  Playwright under Chromium and Firefox, answers Tier 1 only, and asserts the
  view renders. This proves the Tier 1 and self-contained rules. It is the
  scratch technique from PR #1913, made permanent. It explicitly asserts that
  a scanned (JPEG 2000 / JBIG2) page renders. That is the wasm-decoder path from
  PR #1924, and it depends on the host CSP allowing wasm compilation.
- **Astrolabe side**: `npm run test:e2e` drives `McpAppHost.vue` against the
  real view from the docker-compose stack.

**C. MCP server → Nextcloud.** Unchanged: integration lanes against a real
Nextcloud (ADR-029, *Upstream Nextcloud apps*).

### 10. Exit criteria for the validation phase (Proposed → Accepted)

- [ ] A second view built on `app_tool` / `register_view`. Candidates:
      - **Record view (preferred):** text with chunk context for indexed items
        that aren't files (notes, Deck cards, calendar, mail, news). Today
        Astrolabe's chunk viewer is the only viewer these have. Widening
        `open_document` to `(doc_type, doc_id)` was rejected as the premature
        generalisation §8 warns about. Until this view exists, Astrolabe keeps
        a minimal fallback for those types, so its chunk viewer can be removed
        for files first.
        *Status (Deck #1777):* the record viewer ships as
        `ui://nextcloud-mcp/record-viewer.html` with one read-only tool,
        `open_record(doc_type, doc_id, chunk_start?, chunk_end?)`, for
        `note`, `deck_card`, `news_item` and `mail_message`. Calendar events
        are not indexed, so there is nothing to open. The text is fetched live,
        rebuilt as the indexer builds it, so chunk offsets point into it.
        `focus` is null when they no longer fit. One tool serves four apps:
        it publishes all four read scopes, since a host mints each call's
        token from the published set and Astrolabe lists no viewer tool that
        publishes none. It checks only the scope the call's `doc_type` needs
        (`app_tool(..., any_scope=True)`). Deck card #2239 added
        `collective_page` (scope `collectives.read`, `deep_link` to the
        page's Collectives route); Astrolabe reads the `doc_type` enum to
        decide whether a page opens here or natively.
      - SAR case review.
      - Search-results map (PCA coordinates already exist).
      - Deck board.
  - It may be read-only or copy-only.
  - §4's fail-closed path is exercised regardless, by a unit test: an
    `effect="in_place"` tool is refused without elicitation, and runs after an
    accepted elicitation from the MCP Inspector.
  - A live in-place view waits for one of the two routes in §4.
- [ ] Both views pass the Tier 1 harness (§9B) and are checked by hand in
      Astrolabe and claude.ai.
  - Le Chat is **best-effort**, because Mistral doesn't document MCP Apps in
    the chat UI.
  - "Pass" there means the launch tool renders the view, or the text and
    deep-link fallback (§6) if it doesn't.
  - A Le Chat failure is recorded, not blocking.
- [ ] Pact §9A green in both repos' CI (shadow mode is acceptable).
- [ ] The app-initiated result limit measured per host, and the paging cap
      in §5 set from it.
- [ ] §8 decided (shared bridge vs ext-apps SDK) and recorded here.

### 11. Follow-up work (cards created once this ADR is reviewed)

Listed so the gap between Proposed and Accepted is visible, not silent:

| Work | Board | Covers |
|---|---|---|
| sunpeak baseline of today's viewer (pinned version, outbound network blocked, fixtures for the main states) | 11 | §9B |
| Pact: Astrolabe ⇄ MCP JSON-RPC surface (consumer + provider, test-only stateless app factory) | 11 | §9A |
| View harness: sandboxed Playwright host, Tier 1 only, scanned-page case, size-budget test | 11 | §9B, §5 |
| `app_tool` / `register_view` + `effect` + `nextcloud-mcp/version` | 12 | §2, §4 |
| Paged, etag-guarded `read_document_bytes` / `preview_changes` (breaking) | 12 | §5 |
| Viewer without the index (no chunk geometry) | 12 | §2, problem 3 |
| Viewer text mode (`read_document_text`) and image rendering; CSV later | 12 | §5 |
| Paged passage list, focus by offset | 12 | §5 |
| `can` in launch results; view checks `serverTools`; `deep_link` in `structuredContent` | 12 | §3, §6 |
| Record view for non-file items (second-view candidate) | 12 | §10 |
| Astrolabe general host (per-URI, schema validation, version cache, degradation, entry point from `tools/list`, `serverResources` proxy with allowlist) | 12 | §7 |
| Resource-based file reads for views and model sandboxes (GH #2005), after host support is measured | 12 | §5 |
| Re-test claude.ai `resourceDomains` with a minimal view | 12 | Open question 4 |

## Alternatives considered

- **Serve views from a plain HTTP route.** Hosts load `ui://` resources over the
  MCP session and won't iframe arbitrary URLs. The view would also need its own
  auth, CORS and token handling. Rejected. Astrolabe's view route is the host
  side of the same idea and stays.
- **Per-host builds of a view.** Divergence with no upper bound. The tier model
  plus feature detection covers the observed differences.
- **Adopt the ext-apps SDK now.** Adds a JS build step to the server for one
  view. Deferred to §8.
- **Pact message contracts for postMessage.** Possible, but the counterpart is a
  spec-defined protocol rather than a service we version, and a browser harness
  tests what actually breaks (CSP, sandbox, rendering). Rejected in favour of §9B.
- **Resource reads as the only byte transport** (GH #2005). Attractive: one
  mechanism for views and model sandboxes, no base64 in tool results. Not
  adopted as the base, because `resources/read` from a view is a host option
  (`serverResources`) and blobs have no paging. Kept as a Tier 2 fast path
  (§5).
- **MCPJam as the view test host.** Removed earlier: it didn't run locally and
  sent analytics to the cloud. sunpeak replaces it (§9B).
- **Expose app tools to the model** (for example, a headless save). Out of scope
  here. The headless redaction design is card #1578, and its fail-closed rule
  matches §4.

## Consequences

- The document viewer moves package and its bulk tools change signature.
  These are breaking changes, recorded with `BREAKING CHANGE:` footers and
  named release versions. Astrolabe adapts to what the server advertises
  (§7, *Degrade against older servers*) rather than relying on deploy order.
- Astrolabe loses its single-view assumptions. Each new view then needs no host
  change unless it uses a Nextcloud extension.
- Pact coverage of the MCP JSON-RPC surface depends on ADR-029 phase 4. Until
  then, §9A covers only what can run without an authenticated provider state,
  and the gap stays tracked on board 11.
- Views carry their dependencies, so their size grows. Version-keyed caching
  (§4, §7) is the mitigation, and a hard size budget per view is left to the
  validation phase.

## Open questions

1. Does claude.ai or Le Chat apply the documented tool result cap to
   app-initiated `tools/call`? This sets the §5 paging cap.
2. ~~Should `nextcloud-mcp/version` instead be a version component in the URI
   (`ui://nextcloud-mcp/document-viewer.html?v=<hash>`)?~~ **Decided
   (2026-12-01): `_meta`.** The version stays in `_meta` and the URI stays
   stable, because Astrolabe is the only host known to cache views and it reads
   `tools/list`. The URI form would make caching automatic on every host, at
   the cost of tools pointing at a changing URI. Revisit it if caching becomes
   a real problem, for example a host we can't modify is shown to cache by URI.
3. Will MCP standardise per-tool scopes? Neither the apps spec nor the core
   draft has a field today. Core relies on `insufficient_scope` step-up, and a
   tool-scopes working group exists (SEP-1302). Migrate
   `nextcloud-mcp/scopes` if a standard field lands.
4. Why did claude.ai block cdnjs despite `resourceDomains` on the content item
   (PR #1913)? Its docs say the field is honoured. Re-test with a minimal view
   before treating "views are self-contained" as a claude.ai workaround. The
   rule stands regardless: it is the only form that works on every host.
5. For views shown inline in the Assistant chat, should a newer `open_document`
   result update the existing widget in place (note 465798, 2026-11-24)? That is
   a host feature outside the spec, and it may belong in §7.
6. Which hosts advertise `serverResources` and `downloadFile`, and do they
   actually forward a view's `resources/read`? sunpeak records claude.ai
   advertising both (2026-05-13), but advertising isn't forwarding. This decides
   whether the §5 resource fast path and GH #2005 are worth building. Measure it
   with the host caps in §10.
