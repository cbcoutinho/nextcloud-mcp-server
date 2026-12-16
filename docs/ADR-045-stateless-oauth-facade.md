# ADR-045: Stateless OAuth 2.1 facade (`login_flow_stateless`)

## Status

Proposed — 2026-12-15. GitHub issue #2112 (option B).

Builds on:
- ADR-022 (deployment modes; `login_flow` and `multi_user_basic`);
- ADR-023 (the MCP server as OAuth authorization server with local PKCE,
  client allowlist, CIMD and RFC 8707 resource checks);
- ADR-005 (token audience).

## Context

Issue #2112 describes a self-hosted multi-user deployment behind an MCP host
(LibreChat) that already runs OAuth 2.1 + PKCE and stores each user's tokens
encrypted in its own database. Neither existing multi-user mode fits it:

- **`multi_user_basic`** is stateless, works with a read-only root filesystem
  and no volume, and revocation is native (the user deletes the app password
  in Nextcloud). But it needs `Authorization: Basic`, and an OAuth client
  built on `@modelcontextprotocol/sdk` only ever sends `Bearer`.
- **`login_flow`** speaks OAuth to the MCP client, but it makes the server
  stateful (`TOKEN_STORAGE_DB`, a volume, backups), needs an OIDC relying-party
  client in Nextcloud's `oidc` app or an external IdP, and connects a user in
  two steps (OIDC login, then `nc_auth_provision_access` for the app password).

The reporter bridged the gap with a ~1,000-line sidecar that runs Login Flow
v2 behind an OAuth facade and rewrites `Bearer` to `Basic`.

## Decision

A fourth deployment mode, `MCP_DEPLOYMENT_MODE=login_flow_stateless`. Towards
the MCP client the server is an OAuth 2.1 authorization server, as in ADR-023.
Towards Nextcloud it obtains a per-user credential in **one** browser step,
using only what stock Nextcloud ships. It stores **nothing**: every piece of
state lives in a token the client holds, sealed with `TOKEN_ENCRYPTION_KEY`.

### Sealed tokens instead of a database

`auth/sealed_tokens.py`. A sealed token is a Fernet token over a small JSON
payload:

| Field | Meaning |
|---|---|
| `v` | payload version (1) |
| `typ` | `state`, `lf2`, `code`, `at` or `rt` |
| `exp`, `iat` | checked by us (30 s clock skew), on top of Fernet's timestamp |
| `jti` | random id; single use of codes |
| `aud` | `at`, `rt` and `code`, the types that carry a credential: `<NEXTCLOUD_MCP_SERVER_URL>/mcp` |
| `cid` | the MCP client the token was issued to |
| `sub`, `login` | Nextcloud UID and login name |
| `up`, `scheme` | upstream (`login_flow_v2`, `nc_oauth2`); `basic` or `bearer` |
| `cred` | the Nextcloud credential (app password or OAuth2 access token) |
| `nrt` | `nc_oauth2` refresh tokens only: the Nextcloud refresh token |

`unseal` takes the expected `typ` (and `aud`) and refuses anything else, so a
refresh token is never usable as an access token, a `state` never as a `code`.
A sealed access token is about 450 bytes, well within a header.

| Token | Lifetime | Carries |
|---|---|---|
| `state` | 10 min | client id, redirect URI, PKCE challenge, client `state` |
| `lf2` | 20 min | Login Flow v2 poll endpoint + token, the sealed `state` |
| `code` | 60 s, single use | grant claims + credential |
| `at` | `STATELESS_ACCESS_TOKEN_TTL` (1 h); never past the Nextcloud token minus 60 s | grant claims + credential |
| `rt` | `STATELESS_REFRESH_TOKEN_TTL` (30 d) | grant claims + app password (`login_flow_v2`) or Nextcloud refresh token (`nc_oauth2`) |

Fernet, not a signed JWT: the payload holds a Nextcloud credential, so it must
be confidential, not only tamper-evident. One key, the existing
`TOKEN_ENCRYPTION_KEY`, as everywhere else in the repo.

### Exchangeable upstream

`auth/stateless_upstreams.py` defines `StatelessUpstream` (`begin`,
`complete`, `refresh`, `revoke`) with two implementations, chosen by
`MCP_STATELESS_UPSTREAM`:

| Upstream | Nextcloud mechanism | Credential | Scheme to Nextcloud |
|---|---|---|---|
| `login_flow_v2` (default) | Login Flow v2 (`/index.php/login/v2`) | app password, never expires | `Basic loginName:appPassword` |
| `nc_oauth2` | core `oauth2` app ("OAuth 2.0 clients") | access token (1 h) + rotating refresh token | `Bearer` |

`login_flow_v2` has no return URL. `/oauth/authorize` serves a small page that
opens Nextcloud's login page and polls `POST /oauth/lf2/poll` with the sealed
`lf2` handle; when Nextcloud reports the grant, the poll answers with the
redirect back to the MCP client. `nc_oauth2` is an ordinary redirect to
`/index.php/apps/oauth2/authorize` and back to `/oauth/callback`.

### Request path

`SealedTokenVerifier` is the MCP SDK `TokenVerifier`. It unseals the access
token, then checks the credential inside against Nextcloud (OCS
`cloud/user`), with the same 60-second success cache as
`BasicAuthMiddleware` (`auth/credential_cache.py`, now shared by both). It
fails closed when Nextcloud cannot be reached. `get_client` builds a
`NextcloudClient` from the token: Basic for app passwords, Bearer (CalDAV
included) for OAuth2 tokens.

### What the mode does not have

No storage, no DCR, no `/oauth/login` / provisioning tools, no browser UI at
`/app`, no management API routes that need storage, no semantic search,
vector sync, background operations or webhooks. The config validator rejects
`TOKEN_STORAGE_DB`, those features, `NEXTCLOUD_USERNAME`/`_PASSWORD`, the
OIDC client settings and `ENABLE_DCR=true` in this mode.

### Scopes

The access token carries every scope the server supports
(`discover_all_scopes`), and `@require_scopes` is satisfied for all tools.
The app password or OAuth2 token is a full-account credential anyway, and
Nextcloud enforces its own ACLs on every call, so per-app scopes on our side
would be advisory. Deployments that need per-app consent stay on `login_flow`.

## Phase 0: verification against Nextcloud

Before writing production code, the assumptions were checked with a throwaway
script against Nextcloud 33.0.12 (official image, `oauth2` app 1.21.0) with a
user `alice` who logs in by uid and by email (`alice@example.org`).

| # | Hypothesis | Result |
|---|---|---|
| 1 | Login Flow v2 init returns `login` + `poll.{token,endpoint}`; the poll returns `server`, `loginName`, `appPassword` after the grant | ✅ poll is 404 before the grant, 200 exactly once after it, 404 again afterwards. `loginName` is what the user typed (`alice@example.org` for an email login), not the UID |
| 2 | `Basic loginName:appPassword` works against OCS `cloud/user`, WebDAV, CalDAV, CardDAV, Notes, Deck | ✅ all 200/207, for uid and email logins alike; with an email login `Basic uid:appPassword` works too |
| 3 | `DELETE /ocs/v2.php/core/apppassword` revokes the app password | ✅ 200, the next request is 401 |
| 4 | An `oauth2` client can be created by `occ` | ✅ `occ oauth2:add-client --output=json <name> <redirect_uri>` |
| 5 | `/apps/oauth2/authorize` returns `code` + `state` | ✅ but a `redirect_uri` parameter is **ignored** (the registered URI always wins) and PKCE is silently ignored. The facade enforces PKCE itself |
| 6 | The token endpoint returns `access_token`, `refresh_token`, `expires_in`, `user_id` | ✅ `expires_in=3600`, `user_id` is the UID; a code is single use (`400`) |
| 7 | Refresh rotates: old refresh **and** old access token become invalid | ✅ old refresh → 400, old access → 401 |
| 8 | `Basic <user>:<oauth2 access token>` works everywhere | ❌ OCS, Notes, Deck 200, but **WebDAV/CalDAV/CardDAV 401**. `nc_oauth2` therefore always uses Bearer; probing `cloud/user` would pick the wrong scheme |
| 9 | `Bearer <oauth2 access token>` fails on `@CORS` app APIs (Notes) | ❌ in our favour: Bearer works against all six APIs |
| 10 | An expired OAuth2 access token is 401 | ✅ after Nextcloud's 10 s token cache; its refresh token still works |
| 11 | `DELETE core/apppassword` with Bearer revokes an OAuth2 token | ✅ 200, then 401, and its refresh token is dead too |
| – | Nextcloud publishes OAuth metadata for the `oauth2` app | ❌ `/.well-known/openid-configuration` and `/.well-known/oauth-authorization-server` are 404. Endpoints are fixed: `/index.php/apps/oauth2/authorize`, `/index.php/apps/oauth2/api/v1/token` |

A full run of the server in this mode against the same instance, from a
read-only working directory, confirmed the flow end to end for both upstreams
(authorize → grant → token → Notes, Calendar, Files, Contacts tools → refresh
→ revoke), and surfaced two issues fixed in this change:

- Nextcloud's consent page sets `form-action 'self' <redirect_uri>`, and
  browsers apply `form-action` to every hop of a form's redirect chain. A 302
  from `/oauth/callback` on to the MCP client's `redirect_uri` is blocked.
  The callback therefore answers with a small page that navigates on
  (`meta refresh`, no script, `form-action 'none'`, no referrer).
- Capability gating asked Nextcloud for capabilities once per gated tool and
  did not cache failures, so a revoked credential cost a burst of failed logins
  per `tools/list`, which feeds Nextcloud's brute-force throttle. It now stops
  after the first failure (this affects `multi_user_basic` too).

## Security

- **`TOKEN_ENCRYPTION_KEY` is equivalent to access to every connected
  account**: whoever holds it can unseal any token. Rotating it invalidates
  every token, and every user connects again.
- Tokens, credentials and payloads never appear in logs, error messages,
  spans or metrics; logs name the UID and the client id only.
- `typ` is checked on every unseal, `aud` on every credential-bearing one
  (`at`, `rt`, `code`), so two deployments that share a key cannot accept
  each other's tokens.
- PKCE S256 is required, the redirect URI must match exactly (allowlist or
  CIMD), and no error path redirects to an unverified URI: a bad or expired
  `state` answers the browser directly.
- The Login Flow v2 `server` must be `NEXTCLOUD_HOST` or the browser-facing
  Nextcloud URL, and the poll endpoint must be on `NEXTCLOUD_HOST`.
- Rate limits per client IP on `/oauth/token` (30/min) and `/oauth/lf2/poll`
  (120/min).
- **Authorization codes** live 60 s and are single use through an in-memory
  `jti` set. With several replicas a code could in theory be redeemed once per
  replica; PKCE (the attacker also needs the verifier) and the 60 s window
  bound that.
- **Revocation latency**: deleting the app password (Settings → Security) or
  the OAuth2 token in Nextcloud ends access after at most 60 s (verifier cache)
  plus 10 s (Nextcloud's token cache). `POST /oauth/revoke` (RFC 7009)
  deletes the credential in Nextcloud and takes effect at once on the replica
  that served it.
- A refresh token is only as revocable as the credential inside it: refreshing
  re-validates the app password (`login_flow_v2`) or uses Nextcloud's rotating
  refresh token (`nc_oauth2`), so a revoked credential fails the refresh with
  `invalid_grant`.

## Alternatives considered

1. **Option A of #2112: accept `Bearer base64(user:appPassword)` in
   `multi_user_basic`.** Small, but the MCP host would hold a raw app password
   as its "access token", nothing expires, and the user still needs an
   external broker to obtain it. It does not give OAuth clients a login.
2. **A server-side database** (what `login_flow` does). Defeats the purpose:
   the reporter's requirement is a read-only root filesystem with no volume.
3. **Signed JWTs instead of Fernet.** Signing protects integrity only; the
   credential inside would be readable by anyone who sees the token, including
   the MCP host's logs.
4. **Two pull requests** (Login Flow v2 first, `nc_oauth2` second). Merged
   into one: the upstream abstraction is only proven by a second
   implementation, and the phase-0 results for `nc_oauth2` (Bearer only,
   `redirect_uri` ignored) shaped the interface.

## Consequences

- A fourth deployment mode to keep in sync (`AuthMode`, `MODE_REQUIREMENTS`,
  `Settings`, `app.py` wiring, the management status endpoint).
- New endpoints in this mode only: `GET /oauth/authorize`,
  `POST /oauth/lf2/poll`, `GET /oauth/callback`, `POST /oauth/token`,
  `POST /oauth/revoke`, `GET /oauth/static/stateless_connect.js`, and the RFC
  8414 / RFC 9728 metadata.
- An integration lane, `stateless`, runs the `mcp-stateless` compose service
  with `read_only: true` and no volume.
