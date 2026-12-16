# ADR-044: Plugins — server, UI and distribution

## Status

Proposed — 2026-12-09.

[ADR-046](ADR-046-basket-workflows.md) §4b proposes to amend §1 and §2: a plugin's
UI may also be native to a host, over the same operations.

Tracked on Deck board 149, *Plugin Platform & Add-ons*, card #2258. Reference
key, as in ADR-043: `#N` is a Deck card (never a GitHub issue), `PR #N` is a
GitHub pull request in this repo.

**Companion:** Astrolabe ADR-0002, *Astrolabe hosts plugin views and drops its
native SAR UI* (`adr/0002-astrolabe-as-plugin-host.md`, cbcoutinho/astrolabe#733), owns the
decisions only Astrolabe can make: which placements it renders and where, its
full-page view mode, and how its native SAR UI is retired. This follows the
split between ADR-043 and Astrolabe ADR-0001: this ADR owns the server side and
the contract, the companion owns the host.

Builds on:
- ADR-040 (SAR cases and redacted export), the first plugin;
- ADR-043 (MCP Apps: views, the portable host contract, the namespaced `_meta`
  keys in §4 and the general host in §7);
- the plugin entry points of Deck #1381 (`nextcloud_mcp_server/plugins.py`).

## Context

### What exists

- **Plugin entry points** (`plugins.py`, Deck #1381). A `Plugin(name,
  available, register_tools, routes, scopes)` published under the
  `nextcloud_mcp_server.plugins` entry-point group is loaded at startup. When
  `available(settings)` is true, its tools are registered, its HTTP routes are
  mounted beside the management API, and its scopes are offered through DCR.
  `/api/v1/status` reports `<name>_available` for every installed plugin. SAR
  is the only plugin (`sar_plugin.py`).
- **Known gaps**, listed in `plugins.py` itself: a plugin's scopes must already
  be in the core scope list, and there is no stable import surface. A draft
  stack (PR #1627 scope registry and plugin-owned settings, PR #1628
  `plugin_api`, PR #1633 SAR as a workspace package; card #1386) addresses
  both, but has not merged.
- **MCP App views** (ADR-043). `register_view` and `app_tool` record views and
  their tools; `build_apps` assembles them when the server is constructed. The
  two views (document viewer, record viewer) are imported from a hard-coded
  list in `app._app_extensions`.

### Problems

1. **A plugin cannot ship UI.** `_app_extensions()` builds the views when the
   server object is created; `register_plugin_tools()` runs afterwards. A
   plugin calling `app_tool` from `register_tools` is too late.
2. **SAR's UI lives in the host.** Astrolabe carries about 700 lines of
   SAR-specific Vue (case list, case panel, case sidebar on the search page),
   PHP proxies for `/api/v1/sar/*`, and a `sar_available` check. Every add-on
   built this way needs a matching Astrolabe release, and its UI exists only in
   Astrolabe, not in other MCP Apps hosts.
3. **Hosts hard-code which views exist.** Astrolabe maps view URIs to launch
   tools in `ViewTools::LAUNCH_TOOLS` and in `viewerChoice.js`. A view the host
   doesn't know about is never offered.
4. **Redaction is spread across core.** The core document viewer stages,
   detects, previews and saves redactions, using `redaction/` and the NER
   client. SAR uses the same modules for its export.
5. **Core carries features few deployments use.** SAR and redaction serve a
   narrow audience but add settings, scopes, heavy dependencies and UI to every
   install. There is also no place for contributors to add a feature without
   making it part of core.

## Decision drivers

- **Hosts need no per-plugin code.** A server with more plugins offers more UI
  without a host release. This is what makes an add-on shippable on its own
  schedule, and what lets other people build on the core.
- **One mechanism for every plugin.** Plugins in this repository, in other
  repositories, public or private, all use the same protocol, with no special
  rights in the core or the host.
- **Portable UI.** A plugin's UI works in every MCP Apps host, not only in
  Astrolabe (ADR-043's first driver).
- **The deployment decides.** Which plugins, and so which UI, a deployment
  offers follows from the image it runs. No host-side feature flags.
- **Degrade, never break.** Core, plugins and Astrolabe ship independently.
  Everything gates on what the server lists, never on deploy order (see
  *Breaking changes* in `CLAUDE.md`).

## Decision

### 1. A plugin's UI is a set of MCP App views

A plugin that needs UI ships it as MCP App views and app tools, following every
rule of ADR-043 (the portable contract §3, the namespaced keys §4, the payload
rules §5, the fallbacks §6). There is no other UI extension mechanism: no
host-side panels, no plugin-specific REST for a host to proxy.

Consequence for SAR: the case list, the case workspace and the redaction viewer
become views of the SAR plugin (§7).

### 2. The Plugin protocol

`Plugin` gains two members. The existing ones keep their meaning.

| Member | Runs | Purpose |
|---|---|---|
| `name` | — | `[a-z][a-z0-9_]*`, unique; the namespace for everything below |
| `available(settings)` | startup, status | whether the feature is configured and usable |
| `settings` *(new, from PR #1627)* | startup | the plugin's own settings model, read from the environment; its validation can fail startup, but only when the plugin is configured (§2, *Settings*) |
| `scopes` | startup | OAuth scopes, added to the supported set (scope registry, PR #1627) and offered through DCR only while available |
| `views()` *(new)* | startup, **before** `build_apps` | calls `plugin_api.register_view` / `app_tool` for the plugin's views; run once per process |
| `register_tools(mcp)` | startup | plain MCP tools |
| `routes()` | startup | optional HTTP routes beside the management API, for non-MCP integrations |

- **Ordering.** `views` runs for every available plugin before
  `_app_extensions()` builds the extension. Core's own views register through
  the same path, and the hard-coded view list in `_app_extensions` goes.
- **Namespacing, enforced by `load_plugins`.** A plugin's view URIs must start
  with `ui://<name>/`, its tool names (plain and app tools) with `<name>_`,
  and its scopes with `<name>.` (as `sar.read` and `sar.write` already do).
  Core keeps `ui://nextcloud-mcp/`, its tool names and its scopes.
  - A plugin name is also rejected when `<name>_` is the prefix of any tool core
    registers (`nc`, `deck`, `talk`, `collectives`, …), computed from core's own
    tool list at startup rather than a hand-kept list.
  - Any tool, view URI or scope that collides with one already registered fails
    startup.
  - A violation fails startup and names the plugin, like the existing checks.
- **Settings.** An installed plugin that is not configured is not an error:
  its settings model must accept the empty environment, and `available` is then
  false. Validation fails startup only for a plugin the operator turned on (for
  SAR, `SAR_ENABLED=true`) with settings that don't hold together. Installing a
  plugin therefore never breaks a deployment that doesn't use it.
- **Routes are optional and secondary.** A plugin whose UI is views needs no
  routes for a host. `routes()` stays for integrations that are not MCP
  clients.

### 3. Hosts discover entry points from the listing: `nextcloud-mcp/launch`

A new namespaced key joins ADR-043 §4's table. It sits on a view's **launch
tool** (the tool whose result opens the view) and says where a host may offer
it.

| Key | On | Meaning |
|---|---|---|
| `nextcloud-mcp/launch` | launch tools | `{"placement": …, "label": …, "icon": …, "applies_to": {…}}`. Optional for hosts, like every `nextcloud-mcp/` key. *New* |

- **Placements, v1:**
  - `navigation`: a top-level entry that opens the view as a page (SAR cases).
  - `file_action`: an action on a file (the redaction viewer; core's
    `open_document`). `applies_to.mime_types` narrows it.
  - `record_action`: an action on a non-file item (core's `open_record`).
    `applies_to.doc_types` narrows it.

  New placements are added by amending this table. A host ignores a placement
  it doesn't know.
- **Arguments.** A `navigation` launch tool takes no required arguments (a host
  calls it with none). An action launch tool requires at most the item's id
  arguments (`file_id`, or `doc_type` + `doc_id`). A host doesn't offer a launch
  tool that breaks this.
- **`label`** is plain text of at most 40 characters, which hosts render as
  text and never interpret as markup. **`icon`** is a Material Design Icons
  name (the set Nextcloud uses), never a URL; a host that doesn't know a name
  shows a generic icon. A plugin can therefore not inject content into the
  host's own chrome. Longer labels are rejected by `app_tool` at startup.
- **Several `navigation` entries** (from one or several plugins) are expected.
  Hosts order them by plugin name, then label; there is no collision to
  resolve, since tool names are unique per server. Core publishes no `navigation` entry
  today; if it does, its entries sort before every plugin's.
- **Core publishes it too.** `open_document` and `open_record` carry the key,
  so Astrolabe can replace `ViewTools::LAUNCH_TOOLS` with a lookup over
  `tools/list`, keeping the map only as the fallback for servers without the
  key.
- **No status flag.** As ADR-043 §7 decided for views, whether to show an entry
  point comes from `tools/list`, not from `/api/v1/status`. `<name>_available`
  stays in status for older hosts and for support, and status additionally
  lists installed plugins with their versions.

### 4. The trust model for plugin views is the existing one

Plugin views, including third-party ones, run under exactly the rules ADR-043
and Astrolabe already apply to core views:

- a sandboxed iframe with `allow-scripts` and without `allow-same-origin`;
- the CSP from the view's `_meta.ui.csp`;
- a relay that calls only tools bound to the open view, each with its own
  published scopes;
- write classification by `effect`, with in-place writes failing closed
  without elicitation (ADR-043 §4).

**The trust boundary is the install, not the sandbox.** A plugin runs in the
server process with the server's privileges, so installing one means trusting
its code, exactly like installing any Python dependency. The sandbox only
contains what a view does in the browser. A plugin's `scopes` are offered
through DCR and so widen what clients may ask a user to consent to; the `<name>.`
prefix (§2) keeps them recognisable on the consent screen. The operator
chooses the plugins by choosing what to install, so hosts keep no per-plugin
allowlist. A host may still add one later; nothing here requires it.

### 5. `plugin_api` is the only import surface, and it is versioned with core

- Plugins import only `nextcloud_mcp_server.plugin_api` (PR #1628). An import
  boundary test enforces it for every in-repo plugin, and the extracted SAR
  repository runs the same check.
- Besides the helpers in PR #1628 (`get_client`, `require_scopes`,
  `instrument_tool`, `authenticate`, `indexed_chunks`, the background client
  and task group, the semantic search entry points), it exports the view
  helpers `register_view`, `app_tool`, `inline_shared` and the vendored shared
  assets (`bridge.js`, pdf.js), so a plugin view reuses them instead of copying
  them.
- **Stability policy.** `plugin_api` follows core's version. Removing or
  changing anything it exports is a `BREAKING CHANGE:` and lands in
  `CHANGELOG.md` like any other. A unit test snapshots the exported names, so
  an accidental removal fails CI.
- **Pins.** Plugins in `plugins/` need no pin: they are tested against the core
  they ship with. Plugins elsewhere pin core to one minor version
  (`>=0.N,<0.N+1`) and Renovate proposes each bump. While core is 0.x, that pin
  is the compatibility check; there is no separate runtime handshake.
  - *Cost:* core releases a minor version every few days, so an out-of-repo
    plugin merges a Renovate bump about as often. Most are a green CI run;
    only a bump whose CHANGELOG lists a `plugin_api` break needs work.

### 6. Where plugins live, and how they are installed

- **A plugin is a Python distribution with an entry point.** Core never imports
  it, and `pip install nextcloud-mcp-server` installs core only.
- **`plugins/` in this repository** holds plugins that are maintained here but
  are not core. Each is its own uv workspace member (`plugins/<name>/`, with its
  own `pyproject.toml`, entry point and tests), and imports only `plugin_api`.
  It is the place for contributors to add a feature without putting it in
  core, and it holds the example plugin that shows how to write one (§8).
- **Plugins elsewhere** follow the same layout in their own repository and
  depend on `nextcloud-mcp-server` from PyPI, pinned to one minor version
  (§5).
- **Images.** The published image installs core, plus SAR until it moves to
  its own repository (§7). A build argument,
  `PLUGINS`, names the in-repo plugins to add (for example `PLUGINS="sar"`). A
  plugin from another repository is installed by an image built `FROM` the core
  image of the version it pins. Tags of such images carry both versions:
  `<core-version>-<plugin>-<plugin-version>`. The tag is unambiguous because
  core versions are plain `X.Y.Z` and plugin names contain no `-` (§2); a
  plugin version with a pre-release segment uses PEP 440's form without `-`
  (`1.2.0rc1`). PEP 440 local versions (`+…`) can't be used: Docker tags don't
  allow `+`.
- A plugin need not be published to an index; an image build can install it
  from source.

### 7. SAR and redaction leave core

- **Core drops SAR, then redaction, each with a `BREAKING CHANGE:` footer.**
  Each removal lands only together with what replaces it, so every published
  release has SAR and redaction either in core or in the plugin. First, SAR
  moves to `plugins/sar/`, and the published image is built with
  `PLUGINS="sar"` (#2264), so it keeps SAR until the plugin moves to its own
  repository; from then on SAR ships only in a separately built image. Core keeps redaction for now, because the
  document viewer uses it. Second, redaction moves into the plugin with SAR's
  redaction viewer (#2261). Then the core
  document viewer becomes a read-only viewer: `open_document`,
  `read_document_chunks`, `read_document_bytes` and `read_document_text` stay.
  `detect_personal_data`, `preview_changes`, the save-a-redacted-copy flow, the
  `redact_text` staging parameter, `detect_available` and the redaction
  controls in `view.html` leave core, together with `redaction/`,
  `providers/ner.py`, the SAR modules and their settings and scopes. The commit
  that removes them carries a `BREAKING CHANGE:` footer listing the tools,
  settings and scopes. The SAR tools keep their names: all are already
  `sar_`-prefixed (`sar_case_create`, `sar_case_get`, …), so moving them
  renames nothing. (Done in #2128: the redaction viewer is
  `ui://sar/redaction-viewer.html`, launched by `sar_open_redaction`, with
  `sar_detect_personal_data`, `sar_preview_changes` and `sar_apply_changes`.
  It is served only with `SAR_ENABLED`.)
- **They move to `plugins/sar/` in this repository** at the same time, so
  deployments that use SAR keep it by installing the plugin (`PLUGINS="sar"`).
  Later, the plugin moves to a separate repository; nothing in core changes
  when it does.
- **SAR's views.** `ui://sar/cases.html` (placement `navigation`) holds the
  case list and the case workspace, including searching and adding documents
  (card #2262). `ui://sar/redaction-viewer.html` (placement `file_action`, PDFs)
  is the redaction viewer, built on core's vendored pdf.js and bridge (card
  #2261). The case workspace opens documents in it.
- **SAR's REST API is retired** once Astrolabe no longer calls it: deprecated
  with a log line for one release, then removed. Both releases are named by
  version in the PR and the CHANGELOG, never by ordering (card #2263, Astrolabe
  ADR-0002 §5). With it go the SAR provider states in core's Pact verification.
- **Order of the move** (each step a card on board 149): the scope registry,
  `plugin_api`, `plugins/sar/` and the `PLUGINS` build argument (#1386 with
  #2264, landing together as above); plugin views and `launch` (#2259); the
  redaction move (#2261) and the SAR views (#2262); generic launch entries in
  Astrolabe (#2260, after board 12 #1778); retiring Astrolabe's native SAR UI
  (#2263); the move to a separate
  repository (#2265); deployments that use SAR install the plugin (#2266). The
  steps gate on versions and on what the server lists, never on merge order.

### 8. Testing

Per `docs/testing.md`, each check in the cheapest tier that catches it:

- **Unit (core):** an example plugin in `plugins/example/` exercises every
  `Plugin` member: a view and its launch tool appear in the listing; namespace
  violations fail startup; a plugin's `views` runs before `build_apps`. It
  replaces SAR as the in-tree proof of the protocol and is the starting point
  for new plugins (card #2267). The `plugin_api` snapshot test lives in core.
- **Each plugin in `plugins/`** brings its own unit tests, and CI runs them
  with core's. The import boundary test checks that each imports only
  `plugin_api`.
- **Contract (Pact):** the MCP JSON-RPC pact between Astrolabe and
  `nextcloud-mcp-server-mcp` covers `nextcloud-mcp/launch` on core's launch
  tools. A plugin that leaves this repository becomes its own pacticipant.
- **e2e:** core's integration tier runs against the core image. SAR's lane runs
  against an image built with `PLUGINS="sar"`. Astrolabe's e2e for placements
  uses stubbed listings, so it doesn't need a plugin image (Astrolabe ADR-0002).

## Alternatives considered

- **Host-side extension points** (plugins ship Vue components or PHP into
  Astrolabe). Couples every plugin to Astrolabe's release cycle and build, and
  the UI exists in no other host. Rejected; it is today's SAR model, problem 2.
- **Feature flags in Astrolabe per deployment.** Duplicates what the server
  already knows. Rejected in favour of §3.
- **Keep redaction in core and expose it through `plugin_api`.** The smallest
  diff, and the core viewer keeps its redaction UI. Rejected: redaction is
  SAR's main capability and serves the same narrow audience.
- **A separate repository for SAR straight away.** Skips `plugins/` but breaks
  SAR's CI and test fixtures in one step. Rejected; moving through `plugins/`
  first keeps SAR tested beside core until the move.
- **A runtime `plugin_api` version handshake.** Redundant with the dependency
  pin while core is 0.x. Deferred until core is 1.x.

## Consequences

- Hosts gain any plugin's UI without a release. Astrolabe loses its SAR code,
  and core loses SAR, `redaction/`, the NER client and the viewer's redaction
  features.
- Core's document viewer is read-only. Deployments that use redaction install
  the SAR plugin.
- `plugin_api` becomes a public contract: renaming a helper it exports is now a
  breaking change.
- Contributors get `plugins/` for features that don't belong in core.
- A second plugin is the real test of the protocol. The document basket
  (ADR-041, Deck #1379), which generalises SAR cases, is a likely candidate.

## Open questions

1. **Full-page views in other hosts.** `navigation` is natural in Astrolabe; in
   chat hosts the launch tool simply opens the view inline. Confirm that the
   SAR case views work in an inline frame of chat-host size.
2. **Which in-repo plugins the published image includes.** This ADR says none.
   Revisit if a contributed plugin becomes broadly useful, or promote it to
   core instead.
3. **Plugin settings in the Astrolabe admin page.** Out of scope here. Plugins
   are configured by environment variables, like core.
