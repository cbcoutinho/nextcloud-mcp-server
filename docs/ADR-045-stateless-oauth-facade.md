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
| `exp`, `iat` | `exp` is the only expiry check (30 s clock skew); Fernet's own timestamp is not used (`decrypt` without `ttl`) |
| `jti` | random id; single use of codes |
| `aud` | `at`, `rt` and `code`, the types that carry a credential: `<NEXTCLOUD_MCP_SERVER_URL>/mcp` |
| `cid` | the MCP client the token was issued to |
| `scope` | `state`, `code`, `at`, `rt`: the granted scopes, space-separated |
| `sub`, `login` | Nextcloud UID and login name |
| `up`, `scheme` | upstream (`login_flow_v2`, `nc_oauth2`); `basic` or `bearer` |
| `cred` | the Nextcloud credential (app password or OAuth2 access token) |
| `nrt` | `nc_oauth2` refresh tokens only: the Nextcloud refresh token |

`unseal` takes the expected `typ` (and `aud`) and refuses anything else, so a
refresh token is never usable as an access token, a `state` never as a `code`.
A sealed access token is about 450 bytes, well within a header.

| Token | Lifetime | Carries |
|---|---|---|
| `state` | 20 min (`login_flow_v2`: every poll unseals it, so it lives as long as the flow), 10 min (`nc_oauth2`) | client id, redirect URI, PKCE challenge, client `state` |
| `lf2` | 20 min (Nextcloud's flow lifetime) | Login Flow v2 poll endpoint + token, the sealed `state` |
| `code` | 60 s, single use | grant claims + credential |
| `at` | `STATELESS_ACCESS_TOKEN_TTL` (1 h); never past the Nextcloud token minus 60 s | grant claims + credential |
| `rt` | `STATELESS_REFRESH_TOKEN_TTL` (30 d) | grant claims + app password (`login_flow_v2`) or Nextcloud refresh token (`nc_oauth2`) |

Fernet, not a signed JWT: the payload holds a Nextcloud credential, so it must
be confidential, not only tamper-evident. One key, the existing
`TOKEN_ENCRYPTION_KEY`, as everywhere else in the repo.

### Exchangeable upstream

`auth/stateless_upstreams.py` defines `StatelessUpstream` (`begin`,
`refresh`, `revoke`, `state_ttl`) with two implementations, chosen by
`MCP_STATELESS_UPSTREAM`. How the browser leg completes is deliberately not
part of the protocol, because the two differ in kind: Login Flow v2 completes
by polling (`LoginFlowV2Upstream.poll` behind `/oauth/lf2/poll`), Nextcloud
OAuth2 by a redirect (`NcOAuth2Upstream.complete` behind `/oauth/callback`).
Each route serves only its own upstream and answers 404 otherwise.

| Upstream | Nextcloud mechanism | Credential | Scheme to Nextcloud |
|---|---|---|---|
| `nc_oauth2` (default) | core `oauth2` app ("OAuth 2.0 clients") | access token (1 h) + rotating refresh token | `Bearer` |
| `login_flow_v2` (opt-in) | Login Flow v2 (`/index.php/login/v2`) | app password, never expires | `Basic loginName:appPassword` |

`login_flow_v2` has no return URL. `/oauth/authorize` serves a small page that
opens Nextcloud's login page and polls `POST /oauth/lf2/poll` with the sealed
`lf2` handle; when Nextcloud reports the grant, the poll answers with the
redirect back to the MCP client. A 429 or 5xx from Nextcloud while polling is
transient (the page keeps polling); only an expired or refused flow ends it.
`nc_oauth2` is an ordinary redirect to `/index.php/apps/oauth2/authorize` and
back to `/oauth/callback`.

`nc_oauth2` is the default and lands first. `login_flow_v2` needs nothing
configured in Nextcloud, but it can be phished (see *Security*) and leaves an
app password per connect behind, so it is an explicit opt-in
(`MCP_STATELESS_UPSTREAM=login_flow_v2`) that is decided and merged on its
own.

### Request path

`SealedTokenVerifier` is the MCP SDK `TokenVerifier`. It unseals the access
token, then checks the credential inside against Nextcloud (OCS
`cloud/user`), with the same 60-second success cache as
`BasicAuthMiddleware` (`auth/credential_cache.py`, now shared by both). A
rejection is cached too, for 30 s: every rejected check is a failed login at
Nextcloud from the MCP server's IP, and a client retrying a revoked token for
the 30-day life of its refresh token would otherwise feed Nextcloud's
brute-force throttle for every user of the deployment. An outage is not
cached. The verifier fails closed when Nextcloud cannot be reached. The
`AccessToken` carries the UID as `subject` and the issuer as `iss`, so the
SDK's session-owner principal `(client_id, iss, subject)` tells two users of
one MCP client apart. `get_client` builds a
`NextcloudClient` from the token: Basic for app passwords, Bearer (CalDAV
included) for OAuth2 tokens.

### What the mode does not have

No storage, no DCR, no `/oauth/login` / provisioning tools, no browser UI at
`/app`, no management API routes that need storage, no semantic search,
vector sync, background operations or webhooks. The config validator rejects
`TOKEN_STORAGE_DB`, those features, `NEXTCLOUD_USERNAME`/`_PASSWORD`, the
OIDC client settings and `ENABLE_DCR=true` in this mode.

### Scopes

The requested scopes are sealed into the tokens. `/oauth/authorize` grants
the intersection of the `scope` parameter with the scopes the server
supports (`discover_all_scopes`); no `scope` parameter means all of them, and
a request with no supported scope at all is answered with `invalid_scope`.
The grant travels in the sealed `state`, `code`, `at` and `rt` (`scope`
claim), so a refresh keeps it and cannot widen it. `tools/list` and
`@require_scopes` then filter as in `login_flow`. Neither state nor a consent
page is needed for that.

The scopes narrow what the MCP client can do through this server, not the
credential: the app password or OAuth2 token inside is still a full-account
credential, and Nextcloud enforces its own ACLs on every call. There is no
per-user consent step; deployments that need one stay on `login_flow`.

### MCP sessions

The mode runs the streamable HTTP transport with `stateless_http=True`: no
MCP session is held in memory, every request is authenticated and served on
its own, and any replica can serve any request without session affinity.
Nothing in the mode needs a session (elicitation is used only by
`login_flow`'s provisioning).

### Mode name

`login_flow_stateless` was chosen when Login Flow v2 was the default
upstream. With `nc_oauth2` first it describes the mode badly, and a rename
gets more expensive with every release that ships it (env files, Helm
values, `/api/v1/status`, Astrolabe's display). To be settled before the mode
is enabled; candidates: `oauth_stateless`, `stateless_oauth`.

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
→ revoke) in the draft reference #2187, and surfaced two issues:

- Nextcloud's consent page sets `form-action 'self' <redirect_uri>`, and
  browsers apply `form-action` to every hop of a form's redirect chain. A 302
  from `/oauth/callback` on to the MCP client's `redirect_uri` is blocked.
  The callback therefore answers with a small page that navigates on
  (`meta refresh`, no script, `form-action 'none'`, no referrer).
- Capability gating asked Nextcloud for capabilities once per gated tool and
  did not cache failures, so a revoked credential cost a burst of failed logins
  per `tools/list`, which feeds Nextcloud's brute-force throttle. It now asks
  once per `tools/list` (`fix(capabilities)`, separate PR; this affects
  `multi_user_basic` too).

## Security

- **`TOKEN_ENCRYPTION_KEY` is equivalent to access to every connected
  account**: whoever holds it can unseal any token. Rotating it invalidates
  every token, and every user connects again.
- Tokens, credentials and payloads never appear in logs, error messages,
  spans or metrics; logs name the UID and the client id only. That includes
  the `nextcloud_client` DEBUG request log, which redacts `Authorization`
  (keeping the scheme) and `Cookie` (`fix(client)`, separate PR; it used to
  print the header in full, in every mode).
- `typ` is checked on every unseal, `aud` on every credential-bearing one
  (`at`, `rt`, `code`), so two deployments that share a key cannot accept
  each other's tokens.
- PKCE S256 is required, the redirect URI must match exactly (allowlist or
  CIMD), and no error path redirects to an unverified URI: a bad or expired
  `state` answers the browser directly.
- The Login Flow v2 `server` must be `NEXTCLOUD_HOST` or the browser-facing
  Nextcloud URL, and the poll endpoint must be on `NEXTCLOUD_HOST`.
- **Login Flow v2 is phishable, like an OAuth device flow.** The Nextcloud
  login URL is not bound to the browser that started the authorization, and
  `/oauth/lf2/poll` hands the authorization code to whoever holds the poll
  handle; the token endpoint requires no client secret. An attacker can start
  `/oauth/authorize` with an allowed client and their own PKCE challenge, send
  the victim the Nextcloud login URL from the connect page ("please connect
  your account"), and redeem the code once the victim clicks "Grant access".
  The redirect-URI allowlist and PKCE do not help, because the code never
  passes through the victim's browser. The attacker needs no account and no
  secret: anyone who can reach the server and knows an allowed client id and
  one of its redirect URIs (both public for most hosts) can start the flow.
  The only barrier is Nextcloud's grant
  page, which names the requesting app ("Nextcloud MCP Server") but not the
  party that will receive the credential. This cannot be fixed in the facade:
  Login Flow v2 has no way to bind the grant to the initiating browser.
  `nc_oauth2` is not affected by *this* attack, because its code returns by
  redirect to the registered callback in the victim's own browser, and from
  there only to the redirect URI sealed in the `state`. This is the attack
  the stored `login_flow` mode blocks with `grant_belongs_to_caller`
  (GHSA-84qv-22q6-x82r), which needs a signed-in caller the stateless facade
  does not have. Hence `nc_oauth2` is the default, and `login_flow_v2` is an
  explicit opt-in for deployments whose users are not exposed to strangers'
  links.
- **Both upstreams trust the MCP client list.** The facade has no consent
  page of its own, and Nextcloud's grant page names this server, not the MCP
  client. Whoever may act as an MCP client (its redirect URI is accepted) can
  send a user a link to `/oauth/authorize` and receive the grant after one
  click on Nextcloud's page, with either upstream. So the client list is the
  trust boundary: `CIMD_ALLOWED_HOSTS=*`, which would make every website a
  client, is refused in this mode, and the Login Flow v2 connect page names
  the client id and the host the result returns to. A consent page of the
  facade's own would need a session to bind it to; none exists by design. The
  same
  property exists in the stored `login_flow` mode's provisioning link, where
  `grant_belongs_to_caller` can compare identities because the caller is
  already authenticated; the stateless facade has no prior identity to
  compare against.
- **The token rate limit is per calling server for web hosts.** A host like
  LibreChat calls `/oauth/token` from its own backend, so all its users share
  one 30/min budget, and `FORWARDED_ALLOW_IPS` does not help (there is no
  proxy in between). Raise `STATELESS_TOKEN_RATE_LIMIT` to fit the host's
  users; `docs/stateless-oauth.md` says so.
- Rate limits per client IP on `/oauth/authorize` (30/min, each call can open
  a Login Flow v2 in Nextcloud), `/oauth/lf2/poll` (120/min) and
  `/oauth/token` (30/min), configurable with
  `STATELESS_{AUTHORIZE,POLL,TOKEN}_RATE_LIMIT`. The IP is the TCP peer, not
  `X-Forwarded-For` (which callers can forge), so behind a reverse proxy each
  limit applies to the whole deployment, and anonymous requests can exhaust
  the shared authorize/token budget. The fix is the existing
  `FORWARDED_ALLOW_IPS` (uvicorn's trusted-proxy list), which makes the TCP
  peer the real client again; the docs say so. Without it, one login polls 30
  times a minute, so the default poll limit allows about four concurrent
  logins behind a proxy.
- `/oauth/revoke` accepts a token without `client_id` (RFC 7009 §2.1 lets
  the server decide how a public client authenticates; there is no client
  authentication here). Holding the token is the authorization; with a
  `client_id`, a token of another client is ignored. It is not rate limited:
  each call needs a valid token, and only its owner's grant is affected.
- **A Login Flow v2 grant is handed out once.** If Nextcloud cannot confirm
  the new app password right after the grant (an outage at that moment), the
  poll ends the login with an error and tries to delete the app password. If
  Nextcloud is still down, that fails too: the app password stays in the
  user's device list, and the server logs it as an error.
- **Login Flow v2 leaves app passwords behind.** Every connect creates an
  app password that never expires; reconnecting does not delete the previous
  one, and neither does a key rotation. Only `/oauth/revoke` or the user
  (Settings → Security → Devices & sessions) removes them.
- **Authorization codes** live 60 s and are single use through an in-memory
  `jti` set. With several replicas a code could in theory be redeemed once per
  replica; PKCE (the attacker also needs the verifier) and the 60 s window
  bound that.
- **Revocation latency**: deleting the app password (Settings → Security) or
  the OAuth2 token in Nextcloud ends access after at most 60 s (verifier cache)
  plus 10 s (Nextcloud's token cache). `POST /oauth/revoke` (RFC 7009)
  deletes the credential in Nextcloud and takes effect at once on the replica
  that served it; other replicas follow within the cache window. Revoking an
  `nc_oauth2` refresh token kills the chain in Nextcloud, but the refresh
  token does not name the access token in use, so the serving replica drops
  its whole success cache (each user's next request re-checks once).
- **`/oauth/revoke` answers 200 only when the credential is gone.** If
  Nextcloud is unreachable or answers 429/5xx, the endpoint answers 503
  `temporarily_unavailable` (RFC 7009 §2.2.1) and the client retries. A 401
  from Nextcloud means the credential was already dead, which counts as
  success. An app password never expires, so a false 200 during an outage
  would leave a working credential behind.
- **The verifier checks the user, not only the credential.** OCS
  `cloud/user` must report the `sub` sealed into the token, as refresh
  already required; a mismatch is a rejection.
- A refresh token is only as revocable as the credential inside it: refreshing
  re-validates the app password (`login_flow_v2`) or uses Nextcloud's rotating
  refresh token (`nc_oauth2`), so a revoked credential fails the refresh with
  `invalid_grant`.
- **The facade does not rotate its own refresh tokens.** OAuth 2.1 (§4.3.1)
  requires public clients' refresh tokens to be sender-constrained or rotated
  with reuse detection. Reuse detection needs a record of used tokens, which a
  stateless server does not have; a new refresh token is issued on every
  refresh, but the old one stays valid until it expires (30 days by default).
  What bounds a stolen `login_flow_v2` refresh token is the app password in
  it: revoking that in Nextcloud (or through `/oauth/revoke`) kills every
  refresh token that carries it. For `nc_oauth2`, Nextcloud's own rotation
  provides the reuse detection (next point).
- **`nc_oauth2` refresh is single-use, end to end.** Nextcloud rotates its
  refresh token on every use, so a sealed refresh token works exactly once.
  If an MCP client refreshes twice in parallel, or loses the response to a
  refresh, its remaining refresh token is dead and the user must connect
  again. Rotation also invalidates the previous Nextcloud access token at
  once (phase 0 #7); the facade keeps honouring it for at most the verifier
  cache window, which smooths in-flight requests but also means an old access
  token outlives a rotation by up to 70 s. MCP clients that serialize
  refreshes, as the reference SDKs do, are not affected by the single use.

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
4. **One pull request with both upstreams.** Proposed first (#2187), because
   the upstream abstraction is only proven by a second implementation and the
   phase-0 results for `nc_oauth2` (Bearer only, `redirect_uri` ignored)
   shaped the interface. Too large to review safely: #2187 stays open as a
   draft reference showing both, and the change lands in steps, `nc_oauth2`
   first, with the server accepting the mode only from the step that enables
   it, so `master` stays releasable after every merge.

## Rollout

The change lands in steps, each releasable on its own; the server accepts
the mode only from step 4 on.

1. This ADR and `auth/sealed_tokens.py` (no wiring).
2. The authorization server with the `nc_oauth2` upstream: authorize,
   callback, code exchange, metadata, rate limits.
3. Token lifecycle: verifier, rejection cache, refresh, revoke (503 when
   Nextcloud does not confirm).
4. Enable the mode: config validation, `app.py` wiring with
   `stateless_http`, `get_client`, scopes, compose service, CI lane, E2E,
   docs. The mode name is settled before this step (see *Mode name*).
5. `login_flow_v2` as an explicit opt-in upstream, decided on its own.

Shared refactors (`ValidatedCredentialCache`, `validate_authorization_request`,
`auth=` on credential validation) and two fixes found on the way (one
capabilities lookup per `tools/list`, redacted DEBUG request log) land
independently beforehand.

## Consequences

- A fourth deployment mode to keep in sync (`AuthMode`, `MODE_REQUIREMENTS`,
  `Settings`, `app.py` wiring, the management status endpoint).
- New endpoints in this mode only: `GET /oauth/authorize`,
  `POST /oauth/lf2/poll`, `GET /oauth/callback`, `POST /oauth/token`,
  `POST /oauth/revoke`, `GET /oauth/static/stateless_connect.js`, and the RFC
  8414 / RFC 9728 metadata.
- An integration lane, `stateless`, runs compose services with
  `read_only: true` and no volume: `mcp-stateless-oauth2` (`nc_oauth2`) and,
  with step 5, `mcp-stateless` (`login_flow_v2`). The Nextcloud OAuth2 client
  of the former is created by
  `app-hooks/before-starting/28-create-stateless-oauth2-client.sh` with
  per-run credentials.
- `/api/v1/status` reports `auth_mode: login_flow_stateless`. Astrolabe only
  displays the value (`src/components/admin/AdminSettings.vue`, checked on
  its master); `/health/live` reports the coarse `mode: oauth`, as for
  `login_flow`.
