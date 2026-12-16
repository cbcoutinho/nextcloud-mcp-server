# Stateless OAuth (`login_flow_stateless`)

A multi-user mode for MCP hosts that run OAuth 2.1 themselves (LibreChat, web
AI hosts, anything built on `@modelcontextprotocol/sdk`) and store each user's
tokens. The MCP server is the OAuth authorization server towards the host,
obtains a Nextcloud credential in a single browser step, and **stores
nothing**: no database, no volume. The credential travels encrypted inside the
access and refresh tokens the host keeps.

```
MCP host ──(OAuth 2.1 + PKCE, sealed tokens)──> MCP server ──(app password or OAuth2 token)──> Nextcloud
```

Use it when you want `multi_user_basic`'s operational profile (read-only root
filesystem, nothing to back up, revocation in Nextcloud) with an OAuth "connect"
button in the host. Use [Login Flow v2](login-flow-v2.md) (`login_flow`)
instead if you need per-app scope consent, semantic search or background sync.
Design and security rationale: [ADR-045](ADR-045-stateless-oauth-facade.md).

## Choose an upstream

| `MCP_STATELESS_UPSTREAM` | What the user sees | Credential | Needs |
|---|---|---|---|
| `login_flow_v2` (default) | A "Connect Nextcloud" page; Nextcloud's login and "Grant access" open in a new window | App password, never expires | Nothing in Nextcloud |
| `nc_oauth2` | A redirect to Nextcloud's login and "Grant access", then back | OAuth2 access token (1 h) + rotating refresh token | An OAuth 2.0 client registered in Nextcloud |

Both work with stock Nextcloud: no `oidc` app, no `user_oidc`, no AppAPI.

## Configuration

Required:

| Variable | Value |
|---|---|
| `MCP_DEPLOYMENT_MODE` | `login_flow_stateless` |
| `NEXTCLOUD_HOST` | Nextcloud as the server reaches it |
| `NEXTCLOUD_MCP_SERVER_URL` | The server's public URL; the issuer, and the audience is `<url>/mcp` |
| `TOKEN_ENCRYPTION_KEY` | Fernet key that seals every token (see [Key handling](#key-handling)) |
| `ALLOWED_MCP_CLIENTS` or `CIMD_ALLOWED_HOSTS` | Which MCP clients may connect, as in `login_flow` |

Optional:

| Variable | Default | Meaning |
|---|---|---|
| `MCP_STATELESS_UPSTREAM` | `login_flow_v2` | `login_flow_v2` or `nc_oauth2` |
| `STATELESS_ACCESS_TOKEN_TTL` | `3600` | Access token lifetime in seconds (≥ 60). With `nc_oauth2` it never outlives the Nextcloud token |
| `STATELESS_REFRESH_TOKEN_TTL` | `2592000` (30 days) | Refresh token lifetime in seconds (≥ 60) |
| `NEXTCLOUD_PUBLIC_URL` | `NEXTCLOUD_HOST` | Nextcloud as the user's browser reaches it, if different |
| `NC_OAUTH2_CLIENT_ID`, `NC_OAUTH2_CLIENT_SECRET` | – | Required for `nc_oauth2` |

Rejected in this mode (the server refuses to start): `TOKEN_STORAGE_DB`, `DATABASE_URL`,
`ENABLE_SEMANTIC_SEARCH` / vector sync, background operations, webhooks,
`NEXTCLOUD_USERNAME` / `NEXTCLOUD_PASSWORD`, `NEXTCLOUD_OIDC_CLIENT_ID` /
`_SECRET`, `OIDC_DISCOVERY_URL` and `ENABLE_DCR=true`.

A starting point is [`env.sample.stateless`](../env.sample.stateless).

### Login Flow v2 (default)

```bash
MCP_DEPLOYMENT_MODE=login_flow_stateless
NEXTCLOUD_HOST=https://cloud.example.com
NEXTCLOUD_MCP_SERVER_URL=https://mcp.example.com
TOKEN_ENCRYPTION_KEY=<fernet key>
ALLOWED_MCP_CLIENTS=librechat|https://chat.example.com/api/mcp/nextcloud/oauth/callback
```

The app password appears in the user's **Settings → Security → Devices &
sessions** as "Nextcloud MCP Server".

### Nextcloud OAuth 2.0 clients (`nc_oauth2`)

1. In Nextcloud, go to **Administration settings → Security → OAuth 2.0
   clients**.
2. Add a client named e.g. "MCP server" with the redirect URI
   `https://<mcp server>/oauth/callback` — exactly `NEXTCLOUD_MCP_SERVER_URL`
   followed by `/oauth/callback`. Nextcloud ignores any other redirect URI.
   (`occ oauth2:add-client --output=json "MCP server"
   https://mcp.example.com/oauth/callback` does the same.)
3. Copy the client identifier and secret into the server's environment:

```bash
MCP_DEPLOYMENT_MODE=login_flow_stateless
MCP_STATELESS_UPSTREAM=nc_oauth2
NEXTCLOUD_HOST=https://cloud.example.com
NEXTCLOUD_MCP_SERVER_URL=https://mcp.example.com
TOKEN_ENCRYPTION_KEY=<fernet key>
ALLOWED_MCP_CLIENTS=librechat|https://chat.example.com/api/mcp/nextcloud/oauth/callback
NC_OAUTH2_CLIENT_ID=<client identifier>
NC_OAUTH2_CLIENT_SECRET=<secret>
```

Nextcloud's OAuth2 app does not support PKCE; the MCP server enforces PKCE
towards the MCP host itself.

## Endpoints

| Endpoint | Purpose |
|---|---|
| `GET /.well-known/oauth-protected-resource/mcp` | RFC 9728; points at this server |
| `GET /.well-known/oauth-authorization-server` | RFC 8414; no `registration_endpoint` (no DCR) |
| `GET /oauth/authorize` | Authorization code + PKCE S256 |
| `POST /oauth/lf2/poll` | `login_flow_v2` only; polled by the connect page |
| `GET /oauth/callback` | `nc_oauth2` only; return from Nextcloud |
| `POST /oauth/token` | `authorization_code` and `refresh_token` grants |
| `POST /oauth/revoke` | RFC 7009; deletes the credential in Nextcloud |

## Revocation

- A user deletes the app password (or, for `nc_oauth2`, the "MCP server"
  entry) under **Settings → Security → Devices & sessions**; an admin can run
  `occ user:auth-tokens:delete` or disable the account. Access ends within
  **70 seconds** at most: the server re-checks a credential after 60 seconds,
  and Nextcloud caches tokens for 10. Refreshing then fails with
  `invalid_grant`, and the host must connect the user again.
- `POST /oauth/revoke` with the access or refresh token deletes the
  credential in Nextcloud and takes effect at once on the replica that
  served it.

## Key handling

- **`TOKEN_ENCRYPTION_KEY` is equivalent to access to every connected
  account.** Anyone who holds it can decrypt any token the server issued and
  read the Nextcloud credential inside. Keep it in a secret store, not in an
  image or a repository.
- Generate one with
  `python -c "from cryptography.fernet import Fernet; print(Fernet.generate_key().decode())"`.
- **Rotating the key invalidates every token.** All users have to connect
  again; the old app passwords stay in Nextcloud until they are deleted.
- All replicas must share the key. Nothing else needs to be shared: there is
  no session affinity and no database.

## Scopes

Every access token carries all scopes the server supports, so every tool is
available. The credential is a full-account credential either way, and
Nextcloud enforces the user's own permissions on every call. If you need the
host to request per-app scopes, use `login_flow`.

## Running read-only

The mode writes nothing. In a container, run with a read-only root filesystem
and a `tmpfs` at `/tmp`, without a volume; the `mcp-stateless` service in
`docker-compose.yml` does exactly that:

```bash
docker compose --profile stateless up --build -d   # http://localhost:8006
```

## Limits

- Authorization codes are single use per process. With several replicas a
  code could in theory be redeemed once per replica within its 60 seconds;
  PKCE bounds that (the redeemer also needs the verifier).
- No semantic search, vector sync or background jobs: those need stored
  credentials.
- No browser UI at `/app` and no management API routes that need storage.
