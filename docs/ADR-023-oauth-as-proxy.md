# ADR-023: OAuth Authorization Server Proxy

> **Note (2026-12-21):** the server-rendered `/app` web UI and the browser
> login (`/oauth/login`, `/oauth/login-callback`, `/oauth/logout`) described
> below were removed because Astrolabe is the UI. Besides MCP, the server now
> offers only the `/api/v1` management API and the MCP App views; provisioning
> goes through the MCP tools (`nc_auth_provision_access` / `nc_auth_check_status`
> or Flow 2). The text below is kept as written.

## Status

Accepted

## Date

2026-03-02

## Context

When the MCP server operates in OAuth mode (e.g., `mcp-login-flow` profile), MCP clients like Claude Code need to authenticate before calling any tools. The server advertises itself as an OAuth Protected Resource via RFC 9728 (Protected Resource Metadata / PRM), which tells clients where to find the Authorization Server.

### The Problem

The original design used a **pass-through** pattern for Flow 1 (client authentication):

1. PRM at `/.well-known/oauth-protected-resource` pointed `authorization_servers` to Nextcloud's public URL
2. Claude Code performed OIDC discovery on Nextcloud, used DCR to register its own client, and obtained tokens directly from Nextcloud
3. Tokens issued by Nextcloud had Claude Code's `client_id` as the `aud` (audience) claim

This caused an audience mismatch:

```
Token rejected: Missing MCP audience.
Got klehQp8uHCK9fu... (Claude Code's client_id),
need 8ilzB5ZPWr2Qt4... (MCP server's client_id) or http://localhost:8004
```

The `_has_mcp_audience()` check in `unified_verifier.py` correctly requires tokens to contain either the MCP server's `client_id` or its URL as the audience — but tokens obtained directly from Nextcloud by a third-party client will never have that audience.

This meant Claude Code could never authenticate → could never call `nc_auth_provision_access` → Login Flow v2 never triggered → the server was unusable.

### Why Not Just Relax Audience Validation?

Audience validation exists for security (RFC 7519 §4.1.3). Removing it would allow any valid Nextcloud token to access the MCP server, including tokens issued for completely different purposes.

## Decision

Make the MCP server act as its own **OAuth Authorization Server proxy** (intermediary pattern). The MCP server advertises itself as the AS, handles client registration and authorization, but proxies the actual authentication to Nextcloud using its own credentials. This ensures all tokens have the correct audience.

### Flow Overview

```
Client                    MCP Server (AS Proxy)              Nextcloud (IdP)
  |                              |                                |
  |-- POST /oauth/register ----->| ---- proxy DCR --------------->|
  |<---- client_id, etc. --------|<---- client_id, etc. ----------|
  |                              |                                |
  |-- GET /oauth/authorize ----->| (store client params)          |
  |  (client_id, redirect,       | redirect with MCP's client_id  |
  |   code_challenge, state)     |------- GET /authorize -------->|
  |                              |  (MCP client_id, MCP callback) |
  |                              |                                |
  |                              |    [user authenticates]        |
  |                              |                                |
  |                              |<------ code + state -----------|
  |                              | (exchange code server-side)    |
  |                              |------- POST /token ----------->|
  |                              |  (code, MCP client_id+secret)  |
  |                              |<------ NC token (aud=MCP) -----|
  |                              |                                |
  |                              | (generate proxy_code, store    |
  |                              |  mapping to NC token)          |
  |<-- redirect to client -------|                                |
  |    (proxy_code, state)       |                                |
  |                              |                                |
  |-- POST /oauth/token -------->| (verify PKCE, lookup code)    |
  |  (proxy_code, code_verifier) | return stored NC token        |
  |<---- access_token -----------|                                |
  |                              |                                |
  |-- POST /mcp (Bearer token) ->| verify_access_token()         |
  |  (NC token with aud=MCP ✓)   | _has_mcp_audience() → PASS    |
```

### Key Design Decisions

#### 1. PKCE Handling — Local Verification

The MCP server receives the client's `code_challenge` but does **not** forward it to Nextcloud. Instead:

- **Nextcloud side**: MCP server authenticates as a confidential client (`client_id` + `client_secret`), so PKCE is not required
- **Client side**: MCP server verifies PKCE locally when the client exchanges the proxy code at `/oauth/token`

This avoids the impossible situation where the server would need the `code_verifier` to exchange code with Nextcloud but doesn't have it (only the client does).

#### 2. In-Memory Proxy Code Storage

Proxy codes (the authorization codes issued by the AS proxy to clients) use in-memory storage rather than SQLite because:

- They have a 60-second TTL
- They are single-use (deleted on exchange)
- They only exist during the brief OAuth flow
- The MCP server is single-instance

#### 3. PRM Points to MCP Server

The `authorization_servers` field in the PRM response now points to the MCP server URL instead of Nextcloud's public URL. This is what triggers the entire proxy flow — clients discover the MCP server as their AS.

#### 4. DCR Proxy

Client registration requests at `/oauth/register` are proxied to Nextcloud's DCR endpoint. The resulting `client_id` is stored in the local `ClientRegistry` so that `/oauth/authorize` can validate it. The client receives the same DCR response it would get from Nextcloud directly.

Enrolling new downstream clients is **opt-in with `ENABLE_DCR=true`** (default off). With it off, `/oauth/register` answers only from a matching `ALLOWED_MCP_CLIENTS` entry and never forwards to the IdP, and the AS metadata omits `registration_endpoint` unless a static client exists. An unknown `client_id` is rejected at `/oauth/authorize` whatever the setting.

The `ClientRegistry` — and therefore `ALLOWED_MCP_CLIENTS` — gates **only** these AS-proxy endpoints. `/mcp` never consults it: it authorizes by audience and `sub`, so a client that obtains its token straight from the IdP (as the Astrolabe Nextcloud app does) needs no entry. See [ADR-005 → *Client Identity Is Not an Authorization Gate on `/mcp`*](ADR-005-token-audience-validation.md#client-identity-is-not-an-authorization-gate-on-mcp).

#### 5. Resource Indicators (RFC 8707)

`/oauth/authorize` and both token grants accept a `resource` parameter only if it names this server: the `<NEXTCLOUD_MCP_SERVER_URL>/mcp` resource advertised in the protected-resource metadata, or the server origin. Scheme and host case and default ports are ignored. Any other value is answered with `invalid_target` (RFC 8707 §2) before a proxy code is consumed or the IdP is contacted. At `/oauth/authorize` that error is redirected to the client with its `state` and `iss`, and the token endpoint returns it as a 400. Omitting `resource` keeps working.

#### 6. Refresh Tokens Are Bound to Their Client

The refresh grant is proxied with the MCP server's own client credentials, so the IdP cannot tell which MCP client a refresh token was issued to. RFC 6749 §6 requires the authorization server to check that binding, so the proxy keeps it itself (#1618):

- Each `authorization_code` exchange that returns a refresh token opens a *refresh grant* for the client (`refresh_grants`, `refresh_grant_tokens`, migration 016). Tokens are recorded as SHA-256 hashes, never as themselves.
- The `refresh_token` grant requires a `client_id` (form field or HTTP Basic) and refuses a mismatch or an expired token with `invalid_grant`, **before** contacting the IdP. Proxying first would let another client rotate the token and leave its owner holding a dead one.
- A matching `client_id` names the client but does not authenticate it. A client that dynamic registration issued a secret must present it, on both grants, in the form or in HTTP Basic, or it gets `invalid_client` and the IdP is not contacted. The grant keeps a SHA-256 of the secret, so this holds after a restart, when the in-memory `ClientRegistry` is empty. The secret's `client_secret_expires_at` is not enforced. `ALLOWED_MCP_CLIENTS` and CIMD clients have no secret here, so they stay public clients. A CIMD client that declares `private_key_jwt` is treated as public too: the metadata does not advertise that method.
- On success, the rotated token joins the grant. With an IdP that does not rotate, the grant is renewed on the same token. A grant lasts as long as the token's `refresh_expires_in` (90 days if the IdP does not send it), and every refresh renews it.
- A rotated-away token stays recorded as used. Presenting it again is refused without contacting the IdP, and more than 60 seconds after the rotation it also revokes the whole grant, so the newest token stops working as well (RFC 9700 §4.14.2). Within the 60 seconds it is only refused, because a client that lost a response retries, and processes that share credentials race each other. A client that fails authentication cannot trigger the revocation.
- Revocation is local. The proxy does not hold the newest token, so it cannot revoke it at the IdP. That token is useless elsewhere, because the IdP issued it to the MCP server's own client. Access tokens already issued last until they expire.
- Reuse is recognised only if the IdP returns a new refresh token on refresh. With one that does not, a copied refresh token of a public client works until it expires.
- A token with no grant was issued before grants existed, and its client is unknown. For 30 days after migration 016 runs it is accepted if the IdP accepts it, and the first client to refresh it claims it. After that it gets `invalid_grant` and the client authorizes again. A client that refreshes at least once in those 30 days notices nothing. The upgrade restarts the server with an empty `ClientRegistry`, which no longer knows which clients were issued a secret. Such a client therefore claims the token without authenticating, and its grant stays without a secret until the client authorizes again.

Unlike proxy codes, grants outlive the OAuth flow and must survive restarts, so they are in the token database and not in memory. With the default ephemeral token database (neither `DATABASE_URL` nor `TOKEN_STORAGE_DB` set) they are lost on restart, and the 30 days start again.

## Alternatives Considered

### 1. Relax Audience Validation

Remove `_has_mcp_audience()` check entirely. **Rejected**: Violates RFC 7519 security model.

### 2. Client Pre-Registration

Require clients to register directly with Nextcloud and configure the MCP server with their `client_id`. **Rejected**: Poor UX, doesn't work with DCR-based clients like Claude Code.

### 3. Token Exchange (RFC 8693)

The MCP server could accept any Nextcloud token and exchange it for one with the correct audience. **Rejected**: Nextcloud's OIDC app doesn't support RFC 8693 token exchange. This was already explored in ADR-005.

### 4. Custom Audience Configuration

Add configuration to accept specific external `client_id` values as valid audiences. **Rejected**: Requires manual configuration per client, doesn't scale with DCR.

## New Endpoints

| Endpoint | Method | Purpose |
|----------|--------|---------|
| `/.well-known/oauth-authorization-server` | GET | RFC 8414 AS metadata |
| `/oauth/authorize` | GET | Authorization (modified: intermediary, not pass-through) |
| `/oauth/token` | POST | Token exchange (proxy codes + refresh token proxy) |
| `/oauth/register` | POST | DCR proxy to Nextcloud |

## Files Modified

| File | Changes |
|------|---------|
| `nextcloud_mcp_server/auth/oauth_routes.py` | New: `oauth_as_metadata`, `oauth_register_proxy`, `oauth_token_endpoint`, `_oauth_callback_as_proxy`. Modified: `oauth_authorize` (intermediary pattern), `oauth_callback` (AS proxy routing) |
| `nextcloud_mcp_server/app.py` | New routes, PRM `authorization_servers` → MCP server URL, `app.state.supported_scopes` |
| `nextcloud_mcp_server/auth/client_registry.py` | New: `register_proxy_client()`, wildcard scope support |

## Consequences

### Positive

- Tokens always have the correct audience — `_has_mcp_audience()` passes
- Works with any MCP client that implements RFC 9728 (PRM) discovery
- No changes needed to Nextcloud's OIDC configuration
- DCR still works transparently (clients register via proxy)
- Existing Flow 2 (resource provisioning) and browser login are unaffected

### Negative

- MCP server is now stateful during the OAuth flow (in-memory proxy codes)
- Extra network hop for token exchange (MCP server → Nextcloud → back)
- Token refresh requires proxying through the MCP server
- Single-instance limitation for proxy code storage (acceptable for current deployment model)

### Risks

- In-memory proxy codes are lost on server restart (mitigated by 60s TTL — user just retries)
- Discovery endpoint fetch during OAuth flow adds latency (could be cached)

## References

- [RFC 8414 — OAuth 2.0 Authorization Server Metadata](https://tools.ietf.org/html/rfc8414)
- [RFC 9728 — OAuth 2.0 Protected Resource Metadata](https://tools.ietf.org/html/rfc9728)
- [RFC 7636 — PKCE](https://tools.ietf.org/html/rfc7636)
- [RFC 7591 — Dynamic Client Registration](https://tools.ietf.org/html/rfc7591)
- ADR-004 — MCP Application OAuth (progressive consent architecture)
- ADR-005 — Token Audience Validation
