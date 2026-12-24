# Login Flow v2 (Multi-User Mode)

This is the recommended multi-user deployment mode for the Nextcloud MCP Server. It works with **stock Nextcloud 16+** (no upstream patches) and is the mode used by hosted offerings like [Astrolabe Cloud](https://astrolabecloud.com).

For the design rationale, see [ADR-022](ADR-022-deployment-mode-consolidation.md). For other deployment modes, see [Authentication](authentication.md).

## How It Works

Two authentication legs, each with a different mechanism:

```
┌─────────────────┐    OAuth/OIDC    ┌──────────────────┐   App password    ┌─────────────────┐
│   MCP Client    │ ───────────────> │   MCP Server     │ ────────────────> │   Nextcloud     │
│ (Claude, etc.)  │  (per-app scopes)│  (OIDC RP of IdP,│   (Basic Auth)    │   (NC 16+)      │
│                 │                  │  OAuth facade,   │                   │                 │
│                 │                  │  app-pwd holder) │                   │                 │
└─────────────────┘                  └──────────────────┘                   └─────────────────┘
                                              ▲
                                              │ OIDC discovery + token validation
                                              ▼
                                     ┌─────────────────┐
                                     │ OIDC Provider   │
                                     │ (Nextcloud OIDC,│
                                     │  Keycloak,      │
                                     │  AWS Cognito,…) │
                                     └─────────────────┘
```

- **MCP client → MCP server**: OAuth 2.1 with PKCE. The MCP server is **not** a standalone OAuth issuer — it acts as an OIDC relying party of a configurable identity provider and exposes an OAuth facade in front of it. The IdP is selected by `OIDC_DISCOVERY_URL` (defaults to Nextcloud's built-in OIDC); Keycloak, AWS Cognito, and other OIDC-compliant IdPs are also supported. Tokens are signed by that IdP, validated by the MCP server against the IdP's JWKS, and carry per-app scopes (`notes.read`, `talk.read`, `files.write`, …) that gate which tools the user can call.
- **MCP server → IdP (auth leg)**: The MCP server registers itself with the IdP via static `NEXTCLOUD_OIDC_CLIENT_ID`/`SECRET` (preferred — these are generic OIDC client credentials despite the Nextcloud-flavored naming, and work with any OIDC provider) or RFC 7591 DCR (fallback). This relationship is used for OIDC discovery, JWKS retrieval, and token validation.
- **MCP server → Nextcloud (data leg)**: Per-user **app password** obtained via Nextcloud's native [Login Flow v2](https://docs.nextcloud.com/server/latest/developer_manual/client_apis/LoginFlow/index.html#login-flow-v2). Sent as HTTP Basic Auth. Login Flow v2 is always Nextcloud's protocol regardless of which IdP authenticated the MCP client.

App passwords appear in **Settings → Security → Devices & Sessions** in Nextcloud and can be revoked by the user at any time.

### Why not forward OAuth bearer tokens to Nextcloud?

Earlier deployment modes forwarded the client's OAuth bearer token directly to Nextcloud APIs. That required upstream patches to `user_oidc` (Bearer-token validation on non-OCS endpoints) which were never merged. Nextcloud also doesn't enforce OAuth scopes on its app APIs even when Bearer tokens are accepted, so the security guarantees were weaker than they appeared. App passwords are the simplest mechanism that works on every supported Nextcloud version and surfaces user-revocable credentials in the standard UI.

Scope enforcement happens at the MCP server layer (defense-in-depth). See [Scope Enforcement](#scope-enforcement) below.

## Setup

### Required Environment Variables

```bash
# Nextcloud connection (data leg — always Nextcloud, regardless of which IdP authenticates clients)
NEXTCLOUD_HOST=https://your.nextcloud.example.com

# IdP selection (auth leg). Defaults to NEXTCLOUD_HOST/.well-known/openid-configuration
# (i.e. Nextcloud's built-in OIDC). Override to point at Keycloak, AWS Cognito, etc.
# OIDC_DISCOVERY_URL=https://keycloak.example.com/realms/myrealm/.well-known/openid-configuration

# OIDC client credentials for the MCP server's relying-party relationship with the IdP.
# These are generic OIDC client credentials — they work with any OIDC provider, despite
# the Nextcloud-flavored env-var names. Register a static client in your IdP
# (Nextcloud admin → OpenID Connect provider, Keycloak realm → Clients, etc.) and set these.
#
# Strongly recommended — do NOT rely on the DCR fallback with Nextcloud's built-in
# `oidc` app: it deletes dynamically-registered clients after ~1h, which breaks the
# connection permanently (see Troubleshooting → "Access forbidden" below).
NEXTCLOUD_OIDC_CLIENT_ID=<your-client-id>
NEXTCLOUD_OIDC_CLIENT_SECRET=<your-client-secret>

# Select Login Flow v2 mode (per-user Nextcloud app-password provisioning for the data leg)
MCP_DEPLOYMENT_MODE=login_flow

# App-password storage (required for persistence across restarts)
TOKEN_STORAGE_DB=/app/data/tokens.db
TOKEN_ENCRYPTION_KEY=<your-encryption-key>   # see "Generating an encryption key" below

# Public URLs (for browser redirects)
NEXTCLOUD_MCP_SERVER_URL=https://mcp.example.com
NEXTCLOUD_PUBLIC_ISSUER_URL=https://your.nextcloud.example.com  # Public URL of Nextcloud
```

When using an external IdP (Keycloak, Cognito, etc.), see [Keycloak Multi-Client Token Validation](keycloak-multi-client-validation.md) for how Nextcloud's `user_oidc` app handles realm-level token validation if you also federate Nextcloud's own login through the same IdP.

### Default IdP setup (Nextcloud's built-in `oidc` app)

When `OIDC_DISCOVERY_URL` is unset, Nextcloud's own **OpenID Connect provider**
(`oidc`) app is the IdP. Register a **static** client for the MCP server there —
don't rely on Dynamic Client Registration, because the `oidc` app auto-deletes
DCR clients after ~1 hour (see [Troubleshooting](#access-forbidden-after-the-connection-worked-for-a-while)).
From `oidc` 2.5.0 a DCR client also can't get a token for the MCP server's
resource at all (`invalid_target`): the app accepts an RFC 8707 resource only
when an admin approved it, which is automatic for a static client's own
resource URL and never for DCR.

1. Install/enable the **OpenID Connect provider** (`oidc`) app.
2. Go to **Administration settings → OpenID Connect provider → Add client** and set:
   - **Redirect URI:** `https://<your-mcp-server>/oauth/callback`
   - **Flow / response type:** authorization **code**
   - **Type:** **confidential** (so it issues a client secret)
   - **Resource identifier:** `https://<your-mcp-server>/mcp` (so issued tokens carry the MCP server's audience; the verifier's `_has_mcp_audience` accepts both this `/mcp` form and the bare server URL)
   - **Scopes:** leave empty to allow all, or list the per-app scopes you want plus `openid profile email offline_access`
3. Copy the generated client ID and secret into `NEXTCLOUD_OIDC_CLIENT_ID` /
   `NEXTCLOUD_OIDC_CLIENT_SECRET`.

### External IdP setup (Authentik / Keycloak / Cognito)

When `OIDC_DISCOVERY_URL` points at a third-party IdP rather than Nextcloud's own
OIDC, three things have to line up — and most setup confusion (e.g.
[#752](https://github.com/cbcoutinho/nextcloud-mcp-server/issues/752)) comes from
mismatches across them.

#### Nextcloud apps to install

| App | When to install | Notes |
|---|---|---|
| `user_oidc` | **Required** if your external IdP also issues identities used by Nextcloud (i.e. you want SSO into Nextcloud through the same IdP). | Validates incoming Bearer tokens at the **realm** level — see [keycloak-multi-client-validation.md](keycloak-multi-client-validation.md). |
| `oidc` (Nextcloud-as-IdP) | **Skip.** | Only relevant when Nextcloud itself is the IdP. With an external IdP, `OIDC_DISCOVERY_URL` already points elsewhere. |
| `astrolabe` | **Optional.** | Provides a per-user "Enable Semantic Search" settings page that triggers Login Flow v2 from the Nextcloud UI. Without it, users provision via the `nc_auth_provision_access` MCP tool (which uses MCP elicitation for clients that support it). |

#### OIDC clients to register in your IdP

| Client | Required? | What it represents |
|---|---|---|
| **MCP server** | Yes | The MCP server's RP relationship with the IdP. Configured via `NEXTCLOUD_OIDC_CLIENT_ID` / `NEXTCLOUD_OIDC_CLIENT_SECRET`. Used for OIDC discovery, JWKS retrieval, and token validation. |
| **Astrolabe** | Only if Astrolabe is installed | Used by the Astrolabe Nextcloud app for its own per-user OAuth flow against the MCP server. Its `client_id` must be listed in `ALLOWED_MGMT_CLIENT` (the management API matches it against the token's `client_id` claim), but **not** in `ALLOWED_MCP_CLIENTS` — Astrolabe never uses the MCP server's AS proxy, and `/mcp` authorizes by audience + `sub` rather than by client identity. See [ADR-005 → *Client Identity Is Not an Authorization Gate on `/mcp`*](ADR-005-token-audience-validation.md#client-identity-is-not-an-authorization-gate-on-mcp). |
| **MCP client** (e.g. Claude.ai, Claude Code) | Optional | The MCP server supports RFC 7591 Dynamic Client Registration, so MCP clients are auto-registered on first connect. Only register a static client if your IdP rejects DCR-issued clients or your MCP client cannot do DCR (see [#752 thread](https://github.com/cbcoutinho/nextcloud-mcp-server/issues/752#issuecomment-4362197279) for the Claude Code workarounds). When pre-allowlisting static MCP clients, set `ALLOWED_MCP_CLIENTS` — see [`auth/client_registry.py`](../nextcloud_mcp_server/auth/client_registry.py) for the format. Hosted clients that support Client ID Metadata Documents (ChatGPT, Claude) need neither: set `CIMD_ALLOWED_HOSTS` (e.g. `claude.ai,chatgpt.com`) and the AS proxy fetches their `client_id` URL instead — see [`auth/cimd.py`](../nextcloud_mcp_server/auth/cimd.py). When the IdP has no DCR and no static client is configured, `registration_endpoint` is omitted from the AS metadata. |

#### Mapping IdP users to Nextcloud accounts (`user_oidc`)

The IdP's `sub` is usually **not** the user's Nextcloud UID. `user_oidc` decides
the UID, and with its default `--unique-uid=1` the UID is a hash of the provider
and `sub`. The MCP server therefore doesn't read the UID from a token claim. For
each new token it asks Nextcloud who the token belongs to
(`GET /ocs/v2.php/cloud/user` with the bearer token), and keys search filters,
app passwords, refresh tokens and sessions on the answer. The answer is cached
with the token, so this costs one request per token, not per call.

Any `user_oidc` UID mapping works, as long as Nextcloud accepts the IdP's
bearer tokens:

```bash
php occ user_oidc:provider keycloak \
    --check-bearer=1 \
    --bearer-provisioning=1 \
    ...
```

- `--check-bearer=1` is **required**. Without it Nextcloud can't say who a
  token belongs to, and the server falls back to the token's `sub` (or
  `preferred_username`), which is the wrong account whenever it differs from
  the UID.
- `--bearer-provisioning=1` lets a user who has never logged in to the
  Nextcloud web UI get their account on first use. Without it their first
  lookup fails in the same way.

Checked against Keycloak with a standard (UUID) `sub`:

| `user_oidc` mapping | Nextcloud UID | Resolved by the server |
|---|---|---|
| default, `--unique-uid=1` | hash of provider + `sub` | ✅ |
| `--mapping-uid=preferred_username --unique-uid=0` | the username | ✅ |
| `--mapping-uid=email --unique-uid=0` | the email address | ✅ |
| `--mapping-uid=sub --unique-uid=0` | the `sub` | ✅ (UID and `sub` agree) |

**Symptom of a broken setup:** OAuth works and tools run, but semantic search
finds nothing and the user is asked to provision again. The server logs:

```
Could not resolve the Nextcloud UID for a validated token; using its sub/preferred_username claim for now (#1326)
```

Fix the provider's `--check-bearer` setting rather than the UID mapping.
**Never change `--mapping-uid` or `--unique-uid` on an existing install**:
existing users get new UIDs and lose their files, shares and indexed data.

**Upgrading from a release before this resolution existed:** users whose UID
differs from their `sub` (the default `--unique-uid=1` setups included) had
their app password and refresh token stored under the `sub`. The server now
looks them up under the UID, so those users are asked to provision once more.
The old rows are no longer read.

#### Scopes the IdP must advertise on the MCP-server client

Standard OIDC scopes (`openid`, `profile`, `email`) are not enough on their own —
the MCP server gates every Nextcloud-touching tool on a per-app scope (e.g.
`notes.read`, `calendar.write`). Those scopes must be issuable by the IdP on the
MCP-server client, otherwise the client's tokens won't carry them and tool calls
will be filtered out at `list_tools` time.

The authoritative list is served at:

```
GET https://<your-mcp-server>/.well-known/oauth-protected-resource/mcp
```

…in the `scopes_supported` field. In Authentik and Keycloak, register each scope
as a custom scope and expose it as a claim/scope mapping on the MCP-server
client. Add `offline_access` if you want refresh tokens for background sync.

If you also want resource-prefixed scopes (e.g. AWS Cognito's
`https://mcp.example.com/notes.read`), set `OIDC_RESOURCE_SERVER_ID` so the MCP
server strips the prefix before matching against `@require_scopes` decorators.
See `_strip_resource_prefix` in [`scope_authorization.py`](../nextcloud_mcp_server/auth/scope_authorization.py).

#### Diagnosing "OAuth succeeded but Nextcloud returns 401"

This is the most common failure mode after wiring up an external IdP, and it
trips up first-time setups. The two legs are independent:

```
MCP client ──── OAuth/OIDC ────> MCP server ──── Basic Auth ────> Nextcloud
            (auth leg, validated)             (data leg, app password)
```

If a tool call returns `401 Unauthorized` from a Nextcloud URL after OAuth
succeeded, the **data leg** has no credentials yet — the user hasn't completed
Login Flow v2 to provision an app password for that account. Fix it by calling
`nc_auth_provision_access` from the MCP client (or visiting the Astrolabe
settings page if installed). Subsequent tool calls reuse the stored app
password.

When the MCP client supports MCP elicitation (spec 2025-11-25), the server now
elicits a clickable Astrolabe settings URL automatically on the first failing
tool call, so the user has somewhere to click instead of just an error string.
Clients without elicitation support fall back to the existing
`ProvisioningRequiredError` text message.

### Generating an Encryption Key

App passwords are stored encrypted with Fernet. Generate a key once and reuse it:

```bash
python -c "from cryptography.fernet import Fernet; print(Fernet.generate_key().decode())"
```

Lose the key and stored app passwords become unrecoverable — users will need to re-provision.

### Docker Compose

The repo ships with a working reference under the `login-flow` profile:

```bash
docker compose --profile login-flow up -d
# Server listens on http://localhost:8004
```

Excerpt from `docker-compose.yml`:

```yaml
mcp-login-flow:
  build: .
  command: ["--transport", "streamable-http", "--oauth", "--port", "8004"]
  ports:
    - 127.0.0.1:8004:8004
  environment:
    - NEXTCLOUD_HOST=http://app:80
    - NEXTCLOUD_MCP_SERVER_URL=http://localhost:8004
    - NEXTCLOUD_PUBLIC_ISSUER_URL=http://localhost:8080
    - MCP_DEPLOYMENT_MODE=login_flow
    # Production: register a static OIDC client and set these — the DCR
    # fallback used by this dev/test service expires after ~1h against the
    # built-in `oidc` app (see "Default IdP setup" above and #907).
    # - NEXTCLOUD_OIDC_CLIENT_ID=<your-client-id>
    # - NEXTCLOUD_OIDC_CLIENT_SECRET=<your-client-secret>
    # Dev-only inline value. In production, mount via Docker secret and read
    # from a *_FILE env var or a secrets-management init step.
    - TOKEN_ENCRYPTION_KEY=<your-encryption-key>
    - TOKEN_STORAGE_DB=/app/data/tokens.db
  volumes:
    - login-flow-data:/app/data
```

> **Production note:** `TOKEN_ENCRYPTION_KEY` is a credential — losing it makes every stored app password unrecoverable. Inline-environment values are fine for local development but should be passed via Docker secrets (or your platform's equivalent) in production. See [Configuration → Best Practices for Docker](configuration.md#for-docker).

The `--oauth` flag enables the OAuth/OIDC identity layer that Login Flow v2 builds on (user identity via OAuth session, Nextcloud access via app passwords).

## Per-User Provisioning Flow

Each user goes through provisioning **once**, the first time they connect. Subsequent requests reuse the stored app password.

```
┌─────────────┐                  ┌──────────────────┐                  ┌─────────────────┐
│ MCP Client  │                  │   MCP Server     │                  │    Nextcloud    │
└──────┬──────┘                  └────────┬─────────┘                  └────────┬────────┘
       │  1. OAuth PKCE                   │                                     │
       ├─────────────────────────────────>│                                     │
       │  ← access token (per-app scopes) │                                     │
       │                                  │                                     │
       │  2. MCP request                  │                                     │
       ├─────────────────────────────────>│                                     │
       │                                  │                                     │
       │  3. No stored app password →     │                                     │
       │     elicit URL or 401            │                                     │
       │<─────────────────────────────────┤                                     │
       │  "Visit <login-url> to grant     │                                     │
       │   access"                        │                                     │
       │                                  │  4. POST /index.php/login/v2        │
       │                                  ├────────────────────────────────────>│
       │                                  │  ← {login_url, poll_endpoint, token}│
       │                                  │                                     │
       │  5. User opens login_url in browser, authenticates, clicks "Grant"     │
       │  ────────────────────────────────────────────────────────────────────> │
       │                                  │                                     │
       │                                  │  6. Poll endpoint (background)      │
       │                                  ├────────────────────────────────────>│
       │                                  │  ← {loginName, appPassword}         │
       │                                  │                                     │
       │                                  │  7. Verify granter == caller, then  │
       │                                  │     encrypt + store in SQLite       │
       │                                  │                                     │
       │  8. Retry MCP request            │                                     │
       ├─────────────────────────────────>│                                     │
       │                                  │  9. GET /apps/notes/...             │
       │                                  ├────────────────────────────────────>│
       │                                  │  Authorization: Basic <app-pwd>     │
       │                                  │  ← response                         │
       │  10. ← result                    │                                     │
```

### Step 7: the grant must come from the caller

The login URL is **transferable** — whoever opens it and clicks "Grant access"
produces the app password, and Nextcloud's Login Flow says nothing about who
asked for it. Before storing anything, the server therefore checks that the
account that granted is the OAuth caller who started the flow
(`nextcloud_mcp_server/auth/grant_ownership.py`, GHSA-84qv-22q6-x82r):

Both sides are resolved the same way — by asking Nextcloud who a credential
authenticates as (OCS `/cloud/user`) — and the canonical UIDs are compared:

- the **granter** is authenticated with the fresh app password, which maps the
  Login Flow `loginName` (possibly an email alias, or an LDAP login that differs
  from the UID) onto a canonical UID;
- the **caller** is authenticated with their own OAuth bearer token. The OAuth
  `sub` is also accepted, since it *is* the UID when Nextcloud is the IdP.

An IdP-supplied `preferred_username` is deliberately not accepted as a caller
identity: it is a claim the IdP — and on some IdPs the user — controls, so
honouring it would let an attacker name the victim's UID as their own. External
IdPs are handled by the bearer lookup instead, which means **Nextcloud must be
configured to accept the IdP's bearer tokens** (`user_oidc --check-bearer=1`, as
ADR-002 already requires). Without it the caller's UID cannot be established and
provisioning fails closed. Note that no token claim can substitute: with
`user_oidc --unique-uid` the Nextcloud UID is a hash of the IdP `sub`.

Once stored, the `loginName` is used only as the app password's credential.
Everything that identifies the user (search filters, share scope, verify-on-read,
the background indexer) uses the canonical UID. Users can therefore complete
Login Flow with whatever Nextcloud accepts at its login screen: their UID, an
email address, or an LDAP login.

A grant that does not match — or that cannot be verified at all — is refused:
nothing is stored, and the app password it produced is revoked. The MCP
provisioning tools go through this check.

### Provisioning via MCP Tools (Elicitation)

For MCP clients, the same flow is exposed as tools (`nc_auth_provision_access`, `nc_auth_check_status`). Clients that support **URL elicitation** (MCP spec 2025-11-25) get a clickable link automatically; clients without that capability fall back to a copy-paste URL in an error message. See [ADR-022 §"MCP Elicitation for Login Flow v2"](ADR-022-deployment-mode-consolidation.md) for the full capability matrix.

## Scope Enforcement

Nextcloud app passwords *can* carry a scope list upstream (for example `core:search:read` for Unified Search), but the app passwords this server provisions through Login Flow v2 carry none, so they grant the user's full API access. The MCP server enforces scopes at the application layer.

### Scope Reference

Scopes are **per-app** and follow an `<app>.<read|write>` pattern. There is no `mcp:` prefix.

| Scope | Covers |
|-------|--------|
| `notes.read` / `notes.write` | Notes app |
| `talk.read` / `talk.write` | Talk (spreed) |
| `files.read` / `files.write` | Files / WebDAV |
| `calendar.read` / `calendar.write` | Calendar (events + tasks/VTODO) |
| `contacts.read` / `contacts.write` | Contacts (CardDAV) |
| `deck.read` / `deck.write` | Deck |
| `tables.read` / `tables.write` | Tables |
| `cookbook.read` / `cookbook.write` | Cookbook |
| `todo.read` / `todo.write` | Tasks (VTODO outside Calendar) |
| `collectives.read` / `collectives.write` | Collectives |
| `shopping_list.read` / `shopping_list.write` | Shopping List |
| `pantry.read` / `pantry.write` | Pantry |
| `whiteboard.read` / `whiteboard.write` | Whiteboard. Reads and changes board files without `files.read` / `files.write` |
| `photos.read` / `photos.write` | Photos albums (see [photos.md](photos.md)). Reveals file paths without `files.read`; tag lists still apply |
| `lucarne.read` / `lucarne.write` | Lucarne |
| `activity.read` | Activity stream (read-only). Reveals file paths and who changed them; `EXCLUDED_TAGS` still applies |
| `news.read` | News (read-only) |
| `mail.read` / `mail.write` / `mail.send` / `mail.draft` | Mail (see [mail.md](mail.md#scopes)) |
| `sharing.write` | Share-link / share-permission management |
| `semantic.read` | Semantic search + RAG (when enabled) |
| `search.read` | Nextcloud Unified Search (`nc_search`, `nc_search_list_providers`). Each provider also needs its app's read scope, see [unified-search.md](unified-search.md#scopes) |

The authoritative list is enumerated at runtime by [`scope_authorization.discover_all_scopes()`](../nextcloud_mcp_server/auth/scope_authorization.py) from each tool's `@require_scopes(...)` decorator and exposed via the PRM endpoint (`/.well-known/oauth-protected-resource/mcp`).

Standard OIDC scopes (`openid`, `profile`, `email`) are accepted and grant no app access of their own. `openid` does gate the auth tools themselves (`nc_auth_provision_access` and friends), which is what keeps an unprovisioned user able to provision.

### How Scopes Are Enforced

Each MCP tool is decorated with `@require_scopes(...)`:

```python
@mcp.tool()
@require_scopes("notes.read")
async def nc_notes_get_note(note_id: int, ctx: Context): ...
```

Two layers apply, and **both** must permit a scope:

```
effective = token(consent ∩ client allowed_scopes)  ∩  stored (NULL = no restriction)
```

**Layer 1 — the OAuth token** is the ceiling. What lands in it is decided entirely by Nextcloud's `oidc` app:

1. the requested scope is filtered down to the client's **allowed scopes** (anything else is dropped silently), then
2. the admin setting `allow_user_settings` decides who has the final say:
   - **`no` (the default)** — everything requested is auto-granted, so the ceiling is the client's allowed-scopes list.
   - **`yes`** — the **per-user consent record** wins. Users pick a subset on the consent page and can re-edit it later in personal settings, so the ceiling is per-user and two people on the same client can differ.

Widening a client re-prompts affected users at their next authorize, but existing refresh tokens keep the scopes they were minted with until re-authorization.

**Layer 2 — the stored app-password scopes** can only *narrow*. Provisioning stores `NULL` by default, meaning "no additional restriction"; an explicit list (via `nc_auth_provision_access(scopes=[...])` or `PATCH /api/v1/users/{id}/scopes`) restricts further. `NULL` is not a grant — it defers to the token.

This distinction decides where a denial is fixed. A missing **stored** scope is fixed with `nc_auth_update_scopes`; a missing **token** scope cannot be — that needs the OIDC client's allowed scopes widened (admin) or the user's consent updated, followed by re-authorization.

The HTTP search routes (`/api/v1/search`, `/api/v1/vector-viz/search`, `/api/v1/chunk-context`) apply layer 2 as well: an explicit stored list without `semantic.read` gets a 403. A token without `semantic.read` is still accepted there and only logged, because released Astrolabe versions do not request it. A later version will refuse it.

When a client calls `list_tools`, the server returns only tools the user's **token** covers (dynamic tool filtering). When a client calls a tool whose scope is missing at either layer, the server returns:

```http
HTTP/1.1 403 Forbidden
WWW-Authenticate: Bearer error="insufficient_scope",
                  scope="notes.write",
                  resource_metadata="https://mcp.example.com/.well-known/oauth-protected-resource/mcp"
```

Clients can use this header to trigger **step-up authorization** — re-running the OAuth flow with additional scopes.

Implementation: [`nextcloud_mcp_server/auth/scope_authorization.py`](../nextcloud_mcp_server/auth/scope_authorization.py).

### Per-Group Scope Limits

To cap what members of a group can do, whatever client they use, set the limit **at the IdP**. The MCP server needs no configuration for this: it enforces whatever scopes the token carries.

**Nextcloud `oidc` app.** Group scope limits were added in the `cbcoutinho/oidc` fork and have been proposed upstream. They are managed on the admin page ("Group Scope Limits") or with occ:

```bash
occ oidc:group-scopes:set <group_id> "offline_access notes.read files.read"
occ oidc:group-scopes:list
occ oidc:group-scopes:delete <group_id>
```

How the limit is applied:

- A member of limited groups is issued only scopes in the union of those groups' limits.
- `openid profile email roles` are always allowed.
- Include `offline_access` in the limit if members need refresh tokens.
- Users in no limited group are not restricted.
- The limit covers DCR clients.
- It applies on authorize (before consent), on refresh (so removing a user from a group narrows their token at the next refresh), on token exchange, and on the `TokenGenerationRequestEvent` that Astrolabe mints through.

This adds a third term to Layer 1:

```
token = requested ∩ client allowed_scopes ∩ group limit
```

**Keycloak.** Keycloak does this natively. A client scope with **role scope mappings** is granted only to users who hold one of those roles, and groups can carry roles. A scope the user isn't permitted is left out of the token; the request itself doesn't fail. Keycloak checks this on the authorization-code, refresh and token-exchange grants. In `realm-export.json`:

```json
"roles":  { "realm": [ { "name": "notes-writer" } ] },
"groups": [ { "name": "notes-writers", "path": "/notes-writers", "realmRoles": ["notes-writer"] } ],
"scopeMappings": [ { "clientScope": "notes.write", "roles": ["notes-writer"] } ]
```

Use **realm** roles. Token exchange with an `audience` strips client roles that don't belong to the audience client, so a client-role mapping can fail unexpectedly. The dev realm in `keycloak/realm-export.json` gates `notes.write` and `files.write` this way.

## OAuth Endpoints

When `--oauth` is enabled, the MCP server exposes OAuth 2.1 endpoints. **These endpoints front the configured IdP**: discovery metadata is sourced from the IdP, and tokens served via the MCP server's `/token` endpoint are signed by the IdP's key and validated against its JWKS — the MCP server has no signing keys of its own. The IdP is selected by `OIDC_DISCOVERY_URL` (Nextcloud OIDC by default, or Keycloak / Cognito / etc.).

| Endpoint | RFC | Purpose |
|----------|-----|---------|
| `GET /.well-known/oauth-authorization-server` | RFC 8414 | Server metadata (advertises the configured IdP as the upstream issuer) |
| `GET /.well-known/oauth-protected-resource/mcp` | RFC 9728 | PRM — advertises supported scopes (dynamically discovered from `@require_scopes`) |
| `POST /register` | RFC 7591 | Dynamic Client Registration (for MCP clients; see also `NEXTCLOUD_OIDC_CLIENT_ID/SECRET` for the MCP server's own RP credentials with the IdP) |
| `PUT/DELETE /register/{client_id}` | RFC 7592 | Client management with registration token |
| `GET /authorize` | RFC 6749 | Authorization endpoint (PKCE required, S256) |
| `POST /token` | RFC 6749 | Token endpoint |

Implementation: [`nextcloud_mcp_server/auth/oauth_routes.py`](../nextcloud_mcp_server/auth/oauth_routes.py), [`nextcloud_mcp_server/auth/client_registration.py`](../nextcloud_mcp_server/auth/client_registration.py).

PKCE with S256 is **mandatory** — required by the MCP specification and enforced at the authorization endpoint.

## Token Format

The MCP server can issue or accept either JWT or opaque access tokens depending on configuration.

| | JWT (recommended) | Opaque |
|---|---|---|
| Validation | Signature check via JWKS (local, fast) | Introspection HTTP call |
| Scope claim | Embedded in `scope` claim | Returned by introspection endpoint |
| Size | ~800-1200 chars | ~72 chars |
| Standard | RFC 9068 | RFC 7662 |

JWTs are preferred for production because validation is local and stateless. Opaque tokens are useful when you need server-side revocation without JWT blocklist infrastructure.

**Astrolabe's OIDC client should issue JWT access tokens.** The management API (`/api/v1/*`) accepts an opaque token only when introspection confirms it, and the Nextcloud `oidc` app reports another client's opaque token as inactive. Earlier versions accepted those tokens without checking `ALLOWED_MGMT_CLIENT`. If Astrolabe gets `401` responses after an upgrade, and the server logs show `introspect` rejections with reason `inactive`, set the client's access token type to JWT. With the Nextcloud `oidc` app, this makes JWT the default for new clients:

```bash
php occ config:app:set oidc default_token_type --value='jwt'
```

### How long a revoked token stays accepted

The server caches each successful token verification in memory, for both `/mcp` and `/api/v1/*`. The cache holds at most 4096 entries and evicts the least-recently-used one first.

- A cached verification result is trusted until the token's `exp`. When Nextcloud could not confirm the user's canonical UID, it is trusted for 5 minutes at most.
- **JWT:** a JWT revoked at the identity provider stays valid until its `exp`, because the server verifies it locally against the JWKS. Clearing the cache does not change that, since the next request verifies the JWT locally again and accepts it. Keep JWT lifetimes short if this matters to you.
- **Opaque token:** an opaque token revoked at the identity provider stays accepted until its `exp`, unless its cache entry goes first. That happens when `POST /api/v1/users/{user_id}/revoke` is called for its user, or when the entry is evicted. The next request then introspects the token again and is refused.
- The cache belongs to one process. With several replicas, a revoke clears only the cache of the replica that served the request. The other replicas keep their entries until `exp` or eviction.

## Troubleshooting

### "Access forbidden" after the connection worked for a while

**Symptom:** authentication succeeds and tools work for a while (often up to an
hour), then the connection silently drops. Re-connecting redirects to Nextcloud
and shows an **"Access forbidden"** page. Restarting the MCP server and
re-creating the MCP client/connector don't help. ([#907](https://github.com/cbcoutinho/nextcloud-mcp-server/issues/907))

**Cause:** you didn't set `NEXTCLOUD_OIDC_CLIENT_ID` / `NEXTCLOUD_OIDC_CLIENT_SECRET`,
so the MCP server registered *its own* relying-party client with Nextcloud's
built-in `oidc` app via Dynamic Client Registration (DCR). The `oidc` app treats
DCR clients as ephemeral and **deletes them after `client_expire_time` (default
3600s = 1 hour)** — it prunes expired DCR clients on every `/authorize` request.
Once the server's client is gone, `/authorize` can't find it (→ the "Access
forbidden" page) and token refresh fails too. It's permanent because the server
cached that now-deleted client in `tokens.db` and keeps reusing it.

**Fix:** register a **static** (admin-created, non-DCR) client and configure it —
see [Default IdP setup](#default-idp-setup-nextclouds-built-in-oidc-app). Static
clients are never auto-deleted. Set `NEXTCLOUD_OIDC_CLIENT_ID` /
`NEXTCLOUD_OIDC_CLIENT_SECRET` (they take precedence over the cached DCR client)
and recreate the container. Existing users will need to re-authorize once after
this switch — their stored sessions were issued to the now-deleted DCR client,
so old refresh tokens no longer validate against the new static client.

As a non-recommended stopgap you can extend the DCR client lifetime globally:
`occ config:app:set oidc client_expire_time --value 31536000`.

### "Provisioning loop" — user keeps being asked to authorize

Check that `TOKEN_STORAGE_DB` is on a persistent volume. The default (`/tmp` or per-process tempfile) is wiped on container restart, so each restart loses every stored app password.

### "Login URL points to localhost in browser"

`NEXTCLOUD_PUBLIC_ISSUER_URL` is missing or wrong. Set it to the public URL of Nextcloud as the user's browser sees it. The server rewrites the login URL's origin from the internal `NEXTCLOUD_HOST` to the browser-reachable Nextcloud URL before returning it to the user.

### Login page 404s / lands on the IdP (external IdP, e.g. Keycloak)

With an **external** IdP, `NEXTCLOUD_PUBLIC_ISSUER_URL` points at the IdP (it doubles as the OAuth issuer for JWT validation), so the Login Flow v2 login URL gets rewritten onto the IdP's origin — which has no `/login/v2` endpoint and 404s. Set **`NEXTCLOUD_PUBLIC_URL`** to Nextcloud's own browser-reachable URL; it takes precedence over `NEXTCLOUD_PUBLIC_ISSUER_URL` for the login-page and elicitation-link rewrites while leaving JWT issuer validation on the IdP. Single-IdP (Nextcloud-is-the-IdP) deployments don't need it — the issuer URL already resolves to Nextcloud.

### Stored app password rejected by Nextcloud (401)

The user revoked it from **Settings → Security → Devices & Sessions**. `nc_auth_check_status` and `nc_auth_provision_access` validate the stored password against Nextcloud. On a rejection (HTTP 401 with OCS status 997) the status reads `revoked`, and `nc_auth_provision_access` starts a fresh Login Flow; `nc_auth_check_status` stays read-only. A 401 or 403 without that OCS answer (e.g. from a reverse proxy), throttling (429), network errors and passwords stored without a loginName leave the password in place. Other tools still fail with 401 until one of the two auth tools is called.

- **The rejected password is kept until a new flow replaces it.** `nc_auth_provision_access` deletes nothing: completing the new flow overwrites the stored row. If that flow is declined, cancelled, expires or cannot start, the status stays `revoked`, and the next `nc_auth_provision_access` call starts over from the same row.
- **Scopes survive a revocation.** The `revoked` status carries the previous grant's `scopes` (NULL: no additional restriction) and names a restricted list in its message. Calling `nc_auth_provision_access` without `scopes` keeps that list for the new grant; scopes the server no longer supports are dropped, and if none is left the call returns an error asking for `scopes` or `unrestricted=True` rather than widening the grant. Explicit `scopes` replace the list, and **`nc_auth_provision_access(unrestricted=True)` is the way back to an unrestricted grant** (it cannot be combined with `scopes`).
- **Expired flows are checked too.** When a pending Login Flow expires, `nc_auth_check_status` checks the stored password before reporting it: a rejected one reads `revoked` (with its scopes), a valid one `provisioned`, and one Nextcloud could not verify reads `provisioned` with a message saying so.
- **Check budgets.** `nc_auth_check_status` gives the check 5 s in total, because clients poll it; `nc_auth_provision_access` gives it 30 s, enough to wait out the throttling delay of Nextcloud 30/31. A check that runs out of time, or fails for any reason but a rejection, is *unverified*: the password is kept and counts as usable. `nc_auth_provision_access` then answers `already_provisioned` and says the password could not be confirmed. Try again later; if tools keep failing with 401, revoke the app password in Nextcloud and call the tool again once Nextcloud answers.
- **Rejected probes count as failed logins.** Nextcloud's brute-force protection counts each rejected check against the MCP server's address range, and every `nc_auth_provision_access` call on a kept rejected password probes it again. Nextcloud 30/31 answer such logins late (up to 25 s); 32 and later answer 429 once the limit is reached, which reads as unverified. Throttling is lifted after up to 30 minutes.
- **Known limit.** The background sweep (`cleanup_invalid_app_passwords`, at startup and on its cadence) still removes rejected passwords, scopes included. After that, `nc_auth_provision_access` without `scopes` finds no previous grant and asks for an unrestricted one; pass `scopes` to restrict it again.

### `cryptography.fernet.InvalidToken` on startup

`TOKEN_ENCRYPTION_KEY` changed since the DB was created — stored app passwords cannot be decrypted with a different key. Either restore the original key or wipe the DB and have users re-provision.

### Multiple worker processes

The provisioning session store is in-memory; `MCP_DEPLOYMENT_MODE=login_flow` assumes a single worker. Running with `uvicorn --workers N` will cause provisioning sessions to randomly fail. For higher concurrency, scale horizontally (multiple containers behind a sticky-session load balancer) rather than within a single process.

> **Sticky-session keying:** route on the **user identity** (e.g. the `sub` claim from the OAuth Bearer token) — **not** the raw token value, and **not** source IP. Bearer tokens rotate on refresh, which would silently break token-value affinity if a refresh lands between the request that initiates provisioning and the polling request that completes it. MCP clients may also not maintain stable IPs across those requests. A stable per-user identifier extracted from the `Authorization` header (e.g. `sub`) is the right key.

## See Also

- [ADR-022: Deployment Mode Consolidation](ADR-022-deployment-mode-consolidation.md) — design rationale
- [Authentication](authentication.md) — overview of all deployment modes
- [Authentication Flows](auth-flows.md) — sequence diagrams per mode
- [Configuration](configuration.md) — full environment variable reference
- [Nextcloud Login Flow v2 spec](https://docs.nextcloud.com/server/latest/developer_manual/client_apis/LoginFlow/index.html#login-flow-v2)
