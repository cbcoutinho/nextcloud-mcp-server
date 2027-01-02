# Configuration

The Nextcloud MCP server requires configuration to connect to your Nextcloud instance. Configuration is provided through environment variables, typically stored in a `.env` file.

> **Note:** Configuration was significantly simplified in v0.58.0. If you're upgrading from v0.57.x, see the [Configuration Migration Guide](configuration-migration-v2.md).

## Quick Start

We provide mode-specific configuration templates for quick setup:

```bash
# Choose a template based on your deployment mode:
cp env.sample.single-user .env         # Simplest - one user, local dev
cp env.sample .env                     # Full reference with all options

# For multi-user Login Flow v2 (recommended), see the dedicated guide:
# docs/login-flow-v2.md#setup

# Edit .env with your Nextcloud details
```

> **Note:** `env.sample.oauth-multi-user` is a Login Flow v2 quick-start template for multi-user setups. See [Login Flow v2](login-flow-v2.md).

Then choose your deployment mode:

- [Single-User BasicAuth](#single-user-basicauth-mode) - Simplest for personal instances
- [Multi-User BasicAuth](#multi-user-basicauth-mode) - Internal deployments with credential pass-through
- [Login Flow v2](#login-flow-v2-mode) - Recommended for hosted / OAuth-based MCP clients
- [Deployment Mode Selection](#deployment-mode-selection) - Explicit mode declaration

---

## Deployment Mode Selection

The server supports three deployment modes. See [Authentication](authentication.md) for the full comparison and [Login Flow v2](login-flow-v2.md) for the recommended multi-user setup.

| Mode | When to use |
|------|-------------|
| `single_user_basic` | Personal use, dev — credentials in env vars |
| `multi_user_basic` | Internal deployments — clients send credentials via `Authorization: Basic` header |
| `login_flow` | Hosted / OAuth-based MCP clients (claude.ai, Astrolabe Cloud) — recommended for multi-user |

You can declare the mode explicitly:

```dotenv
MCP_DEPLOYMENT_MODE=login_flow
```

If `MCP_DEPLOYMENT_MODE` is not set, the server auto-detects from the other env vars below.

---

## Single-User BasicAuth Mode

The simplest mode. Use for personal instances, local development, and testing.

```dotenv
NEXTCLOUD_HOST=https://your.nextcloud.instance.com
NEXTCLOUD_USERNAME=your_nextcloud_username
NEXTCLOUD_PASSWORD=your_app_password
```

| Variable | Required | Description |
|----------|----------|-------------|
| `NEXTCLOUD_HOST` | ✅ Yes | Full URL of your Nextcloud instance |
| `NEXTCLOUD_USERNAME` | ✅ Yes | Your Nextcloud username |
| `NEXTCLOUD_PASSWORD` | ✅ Yes | Use a dedicated [Nextcloud app password](https://docs.nextcloud.com/server/latest/user_manual/en/session_management.html#managing-devices), not your login password |

---

## Multi-User BasicAuth Mode

Each MCP client sends its own Nextcloud credentials in an `Authorization: Basic` header. The server passes them through per-request and never persists them.

```dotenv
NEXTCLOUD_HOST=https://your.nextcloud.instance.com
MCP_DEPLOYMENT_MODE=multi_user_basic

# Optional: enable per-user app-password storage for background sync
TOKEN_ENCRYPTION_KEY=<fernet-key>
TOKEN_STORAGE_DB=/app/data/tokens.db
```

`NEXTCLOUD_USERNAME` and `NEXTCLOUD_PASSWORD` must NOT be set in this mode.

---

## Login Flow v2 Mode

The recommended multi-user mode. MCP clients authenticate to the MCP server via OAuth; the server holds per-user Nextcloud app passwords (encrypted) obtained via Login Flow v2.

```dotenv
NEXTCLOUD_HOST=https://your.nextcloud.instance.com
MCP_DEPLOYMENT_MODE=login_flow

# App-password storage (required)
TOKEN_ENCRYPTION_KEY=<fernet-key>
TOKEN_STORAGE_DB=/app/data/tokens.db

# Static OIDC client for the MCP server's own IdP registration.
# Strongly recommended — with Nextcloud's built-in oidc app the DCR
# fallback expires after ~1h (see the warning below). Create the client
# under Administration settings → OpenID Connect provider.
NEXTCLOUD_OIDC_CLIENT_ID=<client-id-from-nextcloud>
NEXTCLOUD_OIDC_CLIENT_SECRET=<client-secret-from-nextcloud>

# Public URLs for browser redirects
NEXTCLOUD_MCP_SERVER_URL=https://mcp.example.com
NEXTCLOUD_PUBLIC_ISSUER_URL=https://your.nextcloud.instance.com
```

| Variable | Required | Description |
|----------|----------|-------------|
| `NEXTCLOUD_HOST` | ✅ Yes | Internal URL of your Nextcloud instance (server-to-server) |
| `MCP_DEPLOYMENT_MODE` | ✅ Yes | Set to `login_flow` to select this mode. The Login Flow v2 browser-app-password layer is derived from the mode automatically — no separate flag needed. |
| `TOKEN_ENCRYPTION_KEY` | ✅ Yes | Fernet key for app-password encryption — generate with `python -c "from cryptography.fernet import Fernet; print(Fernet.generate_key().decode())"` |
| `TOKEN_STORAGE_DB` | ✅ Yes | Path to SQLite DB for stored app passwords (use a persistent volume) |
| `NEXTCLOUD_MCP_SERVER_URL` | ✅ Yes | Public URL of the MCP server (used as the audience claim and for browser redirects) |
| `NEXTCLOUD_PUBLIC_ISSUER_URL` | ✅ Yes | Public URL used as the OAuth issuer for JWT validation **and** (by default) the browser-reachable Nextcloud URL for Login Flow v2 redirects. When Nextcloud is its own IdP these coincide. |
| `NEXTCLOUD_PUBLIC_URL` | Optional (required for external IdPs) | Browser-reachable public URL of **Nextcloud** for Login Flow v2 login pages, elicitation links, and the `url` deep link that notes/files/deck tool responses carry (ADR-035) — when none of the three fallbacks resolves to something a browser can open, those responses simply omit the link. Only needed when the OAuth issuer is a *separate* IdP (e.g. Keycloak/Cognito): there `NEXTCLOUD_PUBLIC_ISSUER_URL` points at the IdP, so set this to Nextcloud's own URL or the Login Flow v2 login page is built on the IdP origin and 404s. Falls back to `NEXTCLOUD_PUBLIC_ISSUER_URL` then `NEXTCLOUD_HOST` when unset. |
| `NEXTCLOUD_OIDC_CLIENT_ID` | ✅ Strongly recommended | OIDC client ID for the MCP server's relying-party registration with the IdP (Nextcloud's built-in OIDC by default; Keycloak / Cognito / etc. via `OIDC_DISCOVERY_URL`). If unset and the IdP advertises a `registration_endpoint`, the server falls back to RFC 7591 Dynamic Client Registration (DCR) — **but with Nextcloud's built-in `oidc` app this fallback breaks after ~1 hour** (see warning below). Create a static client and set this instead. |
| `NEXTCLOUD_OIDC_CLIENT_SECRET` | ✅ Strongly recommended | OIDC client secret paired with `NEXTCLOUD_OIDC_CLIENT_ID`. |
| `ENABLE_DCR` | Optional (default `false`) | Lets MCP clients register themselves through the server's `/oauth/register` (RFC 7591), which forwards to the IdP's registration endpoint. Off, only `ALLOWED_MCP_CLIENTS` entries and CIMD clients can sign in, and the AS metadata advertises no `registration_endpoint` unless a static client exists. Turn it on for clients such as Claude Code that register on first connect. Unrelated to the server's own relying-party DCR fallback above. |
| `OIDC_DISCOVERY_URL` | Optional | Override the IdP discovery URL. Defaults to `${NEXTCLOUD_HOST}/.well-known/openid-configuration` (Nextcloud's built-in OIDC). Set to a Keycloak realm or AWS Cognito user-pool discovery URL to use an external IdP. |
| `OIDC_DISCOVERY_MAX_ATTEMPTS` | Optional (default `10`) | Number of attempts in the *foreground burst* of startup OIDC discovery, before the server starts serving. Transport errors (e.g. connect timeouts), 5xx responses and malformed bodies are retried with capped exponential backoff + full jitter. When the burst is spent on such failures the server **does not exit**: it starts, the routes that need OAuth answer `503` with `Retry-After: 30`, and discovery continues in the background without a retry limit until it succeeds (see [Starting while Nextcloud or the IdP is down](#starting-while-nextcloud-or-the-idp-is-down)). A `4xx` during the burst (real misconfiguration) still fails startup immediately in LOGIN_FLOW mode. |
| `OIDC_DISCOVERY_BACKOFF_BASE` | Optional (default `1.0`) | Base delay in seconds for the first discovery retry; subsequent retries grow exponentially (`base * 2**n`) with full jitter. Applies to the foreground burst and to the background loop. |
| `OIDC_DISCOVERY_BACKOFF_MAX` | Optional (default `15.0`) | Per-retry cap in seconds for the discovery backoff, in the foreground burst and in the background loop. With the defaults the burst blocks startup for at most ~90s of backoff (`1+2+4+8+15×5`) plus the per-attempt timeouts; after that the server serves and keeps retrying every ≤15s. |

> **⚠️ Use a static OIDC client with Nextcloud's built-in `oidc` app.** If you
> don't set `NEXTCLOUD_OIDC_CLIENT_ID` / `NEXTCLOUD_OIDC_CLIENT_SECRET`, the MCP
> server registers its own relying-party client via DCR. Nextcloud's `oidc` app
> treats DCR clients as **ephemeral** and deletes them after `client_expire_time`
> (default **3600s = 1 hour**), pruning on every `/authorize`. Once it's gone,
> authorization and token refresh fail and users hit an **"Access forbidden"**
> page — permanently, because the server keeps reusing the deleted client.
> Register a permanent client in **Administration settings → OpenID Connect
> provider** and set the two env vars. See
> [Login Flow v2 → Troubleshooting](login-flow-v2.md#troubleshooting) and
> [issue #907](https://github.com/cbcoutinho/nextcloud-mcp-server/issues/907).

See [Login Flow v2](login-flow-v2.md) for full setup, scope reference, and troubleshooting.

### Starting while Nextcloud or the IdP is down

OIDC discovery runs at startup in LOGIN_FLOW mode (Nextcloud OIDC or an
external IdP) and in the multi-user BasicAuth hybrid (semantic search with
background operations). A Nextcloud or IdP outage no longer stops the server
from starting:

1. **Foreground burst.** Before the server serves, discovery is tried up to
   `OIDC_DISCOVERY_MAX_ATTEMPTS` times with the backoff above. When it
   succeeds, setup completes before the first request, as before.
2. **Hand-off.** When every burst attempt failed transiently (transport error,
   timeout, 5xx, malformed body), the server starts anyway and serves
   `/health/live` and `/health/ready`. Discovery continues in a background task
   with the same backoff and no retry limit. Once it succeeds, setup completes
   in place (token verifier, client registration, OAuth routes, background
   sync); no restart is needed.
3. **While pending**, every route that needs OAuth answers `503` with
   `Retry-After: 30` and a JSON body
   `{"error": "oidc_setup_pending", ...}`: the MCP endpoint (LOGIN_FLOW only),
   `/oauth/*`, `/.well-known/oauth-authorization-server`,
   `/.well-known/oauth-protected-resource[/mcp]` (also when
   `NEXTCLOUD_PUBLIC_ISSUER_URL` is set), and the bearer-authenticated
   `/api/v1/*` routes. `/health/*`,
   `/api/v1/status` and `/api/v1/vector-sync/status` are not affected. In the
   hybrid, BasicAuth MCP operations keep being served.

**Which errors fail fast.** Only a `4xx`, or a configuration problem in the
document (a missing `issuer`, no client credentials and
no DCR), found *during the foreground burst in LOGIN_FLOW mode* ends startup.
After the hand-off the same errors are logged at error level, reported as
`error`, and retried; a later success still completes setup. The hybrid never
ends startup over discovery.

**`/health/ready`** keeps answering `200` (it does not gate on Nextcloud, see
Deck #302) and reports
`checks.oidc_discovery` as `pending: <last transient cause>`,
`error: <HTTP status and URL, or the configuration problem>`, `ok`, or
`not_applicable` in modes without startup discovery. The Prometheus gauge
`mcp_oidc_discovery_state{state="pending|ok|error|not_applicable"}` is 1 on the
current state and 0 on the others.

**Log lines to expect:**

- `OIDC discovery attempt N failed: HTTP 503 from <url>; retrying in Xs`
  (warning), one per failed attempt;
- `OIDC setup failed (attempt N): HTTP 404 from <url>; retrying in Xs`
  (error), for a 4xx or configuration problem after the hand-off;
- `OIDC setup pending: retrying <url> in the background; ...` (warning), once
  at the hand-off;
- `OIDC setup completed after N attempts` (info), once, when it succeeds after
  a failure.

No `startupProbe` or longer `livenessProbe` is needed for discovery: the
process stays up and live while it retries.

---

## Centralized Token Storage (DATABASE_URL, Optional)

By default the MCP server stores tokens / sessions / app passwords in a
local SQLite file (`TOKEN_STORAGE_DB`, falling back to a per-process
tempfile). For HA Kubernetes deployments where you need multiple
stateless pods to share state, point the server at a centralized
database via `DATABASE_URL`.

```env
# Centralized Postgres backend (HA k8s deployments)
DATABASE_URL=postgresql+psycopg://mcp:secret@postgres.svc.cluster.local:5432/mcp?sslmode=require&connect_timeout=10
TOKEN_ENCRYPTION_KEY=<fernet-key>
```

| Variable | Required | Description |
|----------|----------|-------------|
| `DATABASE_URL` | Optional | SQLAlchemy async URL for any supported backend. When set, wins over `TOKEN_STORAGE_DB`. Primary supported targets: `postgresql+psycopg://...` (recommended for HA) and `sqlite+aiosqlite:///...` (development). **Passed through verbatim** — the server never rewrites it. |
| `TOKEN_STORAGE_DB` | Optional | Legacy SQLite-only path. Used when `DATABASE_URL` is unset. Falls back to a per-process ephemeral tempfile when both are unset. |
| `DATABASE_POOL_SIZE` | Deprecated, no-op | Was per-pod SQLAlchemy pool size for the Postgres backend. The engine now uses `NullPool` (one fresh psycopg connection per checkout) to avoid cross-event-loop crashes under anyio TaskGroups — see [ADR-026 § Connection pool](ADR-026-pluggable-database-backend.md) and [#799](https://github.com/cbcoutinho/nextcloud-mcp-server/pull/799). Still accepted for backward compatibility; setting it has no effect. |
| `DATABASE_MAX_OVERFLOW` | Deprecated, no-op | Was per-pod burst connection cap on top of `DATABASE_POOL_SIZE`. Now ignored (see above). |

**Set `DATABASE_URL` or `TOKEN_STORAGE_DB` if MCP clients sign in through the
server's OAuth proxy.** The store also records which client each refresh token belongs to. With the
tempfile fallback every restart loses that record and reopens the 30-day window
in which a refresh token without one is accepted and claimed by the first client
that uses it. See [ADR-023 § 6](ADR-023-oauth-as-proxy.md#6-refresh-tokens-are-bound-to-their-client).

**TLS is configured in the URL, not via env vars.** The server uses
psycopg3 (libpq) for both the app engine and the procrastinate queue and
hands `DATABASE_URL` through untouched, so add libpq parameters directly to
the URL: `?sslmode=require` (encrypt), `?sslmode=verify-full&sslrootcert=/path/ca.pem`
(verify against a private CA). Omitting `sslmode` leaves libpq's default
(`prefer`). There are no `DATABASE_VERIFY_SSL` / `DATABASE_CA_BUNDLE` settings.

**Set `connect_timeout` for production.** Because the server passes
`DATABASE_URL` through verbatim, it no longer injects a default connect
timeout. Add `?...&connect_timeout=10` (seconds) to a production `DATABASE_URL`
so worker/API startup fails fast against an unreachable Postgres instead of
hanging indefinitely — libpq reads it directly (as it does `sslmode`).

The psycopg engine is `NullPool`-only: each `engine.connect()` opens
and tears down a fresh psycopg connection in the caller's current
event loop. On LAN-local Postgres the per-connection overhead is a
single round-trip (~5 ms), so the throughput cost is negligible for
the MCP server's traffic shape (low concurrency, bursty per-user
requests).

Homelab example (self-signed Postgres with a private CA):

```env
DATABASE_URL=postgresql+psycopg://mcp:secret@pg.lan:5432/mcp?sslmode=verify-full&sslrootcert=/etc/ssl/certs/homelab-ca.pem
TOKEN_ENCRYPTION_KEY=<fernet-key>
```

Notes:

- **PyPI extra required.** The `psycopg` driver is an optional extra so
  the default `pip install nextcloud-mcp-server` stays lean. Install
  with `pip install 'nextcloud-mcp-server[postgres]'` when using a
  Postgres URL. The Docker image bundles it by default. When
  `DATABASE_URL=postgresql+psycopg://...` is set without the extra,
  the server fails fast with a clear actionable error.
- **Bring-your-own DB.** The MCP server doesn't provision the database;
  it just consumes the URL. Use CNPG, RDS, your existing Helm chart's
  Postgres sub-chart, etc.
- **Encryption stays in the app.** `TOKEN_ENCRYPTION_KEY` (Fernet) is
  applied in Python; the database only ever sees ciphertext for
  sensitive columns. You don't need `pgcrypto`.
- **Schema is managed automatically.** On startup the server runs
  Alembic migrations against the configured backend. Existing SQLite
  deployments are stamped at the current revision and skip re-execution.
- **No data migration tool.** Moving from SQLite to Postgres is a clean
  cutover — tokens are reissued on the next login, webhooks
  re-register on the next sync tick.
- **Testing a Postgres backend locally:** `docker compose --profile
  postgres up -d postgres-test` then export
  `DATABASE_URL=postgresql+psycopg://mcp:mcp@localhost:5433/mcp`.

See [ADR-026 Pluggable database backend](ADR-026-pluggable-database-backend.md)
for the architecture rationale.

---

## SSL/TLS Configuration (Optional)

If your Nextcloud instance uses a self-signed certificate or a private CA (common with reverse proxies like Traefik or Caddy), the MCP server will reject the connection by default. Use these settings to configure certificate verification.

### Custom CA Bundle (Recommended)

Point the server at your CA certificate file:

```dotenv
NEXTCLOUD_CA_BUNDLE=/etc/ssl/certs/my-ca.pem
```

With Docker, mount the certificate as a read-only volume:

```bash
docker run \
  -v /path/to/my-ca.pem:/etc/ssl/certs/my-ca.pem:ro \
  -e NEXTCLOUD_CA_BUNDLE=/etc/ssl/certs/my-ca.pem \
  -e NEXTCLOUD_HOST=https://nextcloud.local \
  --env-file .env \
  ghcr.io/cbcoutinho/nextcloud-mcp-server:latest
```

### Disable Verification (Development Only)

> [!WARNING]
> Disabling TLS verification is insecure. Only use this for local development or testing.

```dotenv
NEXTCLOUD_VERIFY_SSL=false
```

### Environment Variables Reference

| Variable | Required | Default | Description |
|----------|----------|---------|-------------|
| `NEXTCLOUD_VERIFY_SSL` | ⚠️ Optional | `true` | Set to `false` to disable TLS certificate verification |
| `NEXTCLOUD_CA_BUNDLE` | ⚠️ Optional | - | Path to a PEM CA bundle file for custom certificate authorities |
| `NEXTCLOUD_HTTP_KEEPALIVE` | ⚠️ Optional | `true` | Reuse pooled keep-alive connections for the Nextcloud httpx client. Set to `false` to open a fresh connection per request. See the note below. |

> **`NEXTCLOUD_HTTP_KEEPALIVE`** — With the default (`true`) the httpx client pools
> and reuses connections. Setting it to `false` builds the transport with
> `max_keepalive_connections=0`, so every request opens (and closes) its own
> connection. This is recommended for deployments behind a flaky CDN/WAN path,
> where a truncated/interrupted response can poison a pooled connection and make
> later reads silently return empty bytes — see
> [#965](https://github.com/cbcoutinho/nextcloud-mcp-server/issues/965). It
> mirrors the `DATABASE_POOL_SIZE`→`NullPool` precedent at the HTTP layer. The
> trade-off is a TLS handshake per request, which is negligible for a background
> indexer.

### Scope

These settings apply to **all** outbound connections to Nextcloud and its OIDC endpoints, including:

- Nextcloud API calls (Notes, Calendar, Contacts, WebDAV, etc.)
- OIDC discovery and token endpoints
- OAuth client registration (DCR)
- Health checks

They do **not** affect connections to internal services (Ollama, Qdrant, Unstructured) which have their own SSL configuration.

---

## Health & Readiness Probes

The server exposes two Kubernetes probe endpoints:

- `GET /health/live` — liveness. Returns `200` whenever the process is running. It does **not** check external dependencies, so it never restarts the Pod on an upstream blip.
- `GET /health/ready` — readiness. Gates **only** on local configuration (`NEXTCLOUD_HOST` set, auth mode configured). External-dependency reachability (Nextcloud `status.php`, Qdrant `/readyz`) is reported in the response body for observability but is **non-gating**.
  With `VECTOR_BACKEND=lance` it also answers 503 while the Lance index preload runs (`checks.lance_preload: pending`), read from memory; see `LANCE_PRELOAD_TIMEOUT_SECONDS`.

> **Why non-gating (Deck #302):** the server typically runs as a single replica per tenant. If readiness failed whenever Nextcloud or Qdrant had a transient blip, the only Pod would be pulled from its Service, leaving the gateway with no upstream — turning a *degraded* dependency into a *total* outage and dropping every MCP client's streamable-HTTP session. Dependency health is instead refreshed by a background loop and cached, so the probe path performs no external I/O.

```dotenv
# Cadence (seconds) for the background dependency-health refresh loop (default: 15)
HEALTH_READY_REFRESH_INTERVAL=15
```

```dotenv
# Seconds between checks of Nextcloud's brute-force allowlist, multi-user modes only
# (default: 900, minimum: 60). See "Nextcloud brute-force protection" below.
NEXTCLOUD_BRUTEFORCE_CHECK_INTERVAL=900
```

The probe reports each dependency under `checks` (`ok` / `embedded` / `pending` / `error: ...`); a non-`ok` dependency no longer flips the overall `status` to `not_ready`.

---

## Semantic Search Configuration (Optional)

**New in v0.58.0:** Simplified semantic search configuration with automatic dependency resolution.

The MCP server includes semantic search capabilities powered by vector embeddings. This feature requires a vector database (Qdrant) and an embedding service.

> **Install the `semantic` extra.** A PyPI install needs `pip install 'nextcloud-mcp-server[semantic]'` (the Docker image already includes it). With `ENABLE_SEMANTIC_SEARCH=true` and the extra missing, the server refuses to start and names this command. See [Installation → Optional features](installation.md#optional-features-extras).

### Quick Start

**Single-User Mode:**
```dotenv
NEXTCLOUD_HOST=http://localhost:8080
NEXTCLOUD_USERNAME=admin
NEXTCLOUD_PASSWORD=password

# Enable semantic search
ENABLE_SEMANTIC_SEARCH=true

# Vector database
QDRANT_LOCATION=:memory:

# Embedding provider
OLLAMA_BASE_URL=http://ollama:11434
```

**Multi-User Login Flow v2 Mode:**
```dotenv
NEXTCLOUD_HOST=https://nextcloud.example.com
MCP_DEPLOYMENT_MODE=login_flow

# Enable semantic search
# In multi-user modes, this AUTOMATICALLY enables background operations!
ENABLE_SEMANTIC_SEARCH=true

# Required for background operations (auto-enabled by semantic search)
TOKEN_ENCRYPTION_KEY=your-key-here
TOKEN_STORAGE_DB=/app/data/tokens.db

# Vector database
QDRANT_URL=http://qdrant:6333

# Embedding provider
OLLAMA_BASE_URL=http://ollama:11434
```

> **Note:** In multi-user modes (Login Flow v2, Multi-User BasicAuth), enabling `ENABLE_SEMANTIC_SEARCH` automatically enables background operations and refresh token storage. You don't need to set `ENABLE_BACKGROUND_OPERATIONS` separately!

### Indexing a subset of mail — `MAIL_INDEX_TAG`

Mail is indexed for semantic search whenever vector sync is on. By default that
means **every message in every mailbox** (up to 100 per mailbox — the Mail API's
per-request maximum). `MAIL_INDEX_TAG` narrows it to the messages a user has
tagged, the mail analogue of `VECTOR_SYNC_TAG` for files.

| Value | Behaviour |
|-------|-----------|
| `""` (default) | Index every message. Unchanged from before this setting existed. |
| a tag display name | Index only messages carrying that Mail tag. |

```dotenv
MAIL_INDEX_TAG=vector-index
```

The tag is created for each user automatically on the first scan, so it shows up
in their Mail tag picker — applying it there **is** the opt-in. Tag names
normalise (`"AI Index"`, `"ai index"` and `"ai_index"` are one tag), and tagging
follows a message's `Message-ID`, so it applies to copies in other mailboxes too.

Notes:

- **Turning it on makes untagged mail unsearchable immediately.** Verify-on-read
  drops untagged results on the next query; the index storage is reclaimed within
  a couple of scan cycles by the usual grace-period eviction. No purge needed.
- **Turning it off is lossy.** Messages indexed *because* they were tagged but
  older than the unfiltered 100-message window fall out of discovery and are
  evicted, then re-embedded if they come back. "Just unset it" is not free.
- **The cap becomes 100 *tagged* messages per mailbox**, which reaches much
  further back in a mailbox than the unfiltered window does — that coverage is
  the main win, beyond simply indexing less. Exceeding it logs a warning naming
  the mailbox.
- If the tag can't be resolved (Mail app down), the mail scan is skipped for that
  cycle rather than falling back to indexing everything, and search keeps
  returning already-indexed mail unverified.
- Max 128 characters (validated at startup — the Mail app rejects longer names).

### Which file types get indexed — `VECTOR_SYNC_INDEXABLE_MIME_TYPES`

By default, tagged-file discovery enqueues **every type an enabled processor can
read**: PDF, `.docx`/`.xlsx`/`.pptx` (ADR-036/038), Outlook `.msg`, plain text,
Markdown and CSV, plus legacy Office and ODF when Collabora is configured
(`COLLABORA_URL`, ADR-039). Enabling a processor is what opts its types in; a
tagged file of a type no processor reads is ignored. That includes the optional
processors: configuring Unstructured, Tesseract, Docling or a custom HTTP
processor also indexes the types they claim (images, EPUB, RTF, …) in tagged
folders, with the OCR and embedding cost that brings. Set the variable below to
keep them to the types you want.

Plain text, Markdown and CSV files are picked up by the polling scanner only,
not on the change webhook: editors such as Text save them on every few
keystrokes. Collectives pages are the exception: with Astrolabe's
`collectives_sync` preset enabled, a page written in a collective's folder
(in the Collectives app, over WebDAV or by desktop sync) arrives on the
webhook as a `collective_page` task, and a burst of saves is coalesced (see
`VECTOR_SYNC_WEBHOOK_COALESCE_SECONDS` below).

Set `VECTOR_SYNC_INDEXABLE_MIME_TYPES` to a comma-separated list to narrow that,
for example to PDF only:

```dotenv
VECTOR_SYNC_INDEXABLE_MIME_TYPES=application/pdf
```

> **Upgrading changes what you pay to embed.** Previously the default was PDF and
> `.docx`/`.xlsx`/`.pptx` only. On upgrade, `.msg`, `.txt`, `.md` and `.csv` files
> (and ODF/legacy Office with Collabora) already under a `vector-index` or
> `keyword-index` tag, including everything beneath a tagged folder, are indexed
> on the next scan. Set the list above before upgrading to keep the old scope.
>
> Setting it **empty** does not mean "no filter" — it means *index nothing*, and
> discovery logs a warning saying so.

Reading `.doc`/`.docx` and legacy `.xls` needs LibreOffice in the image. Where
it is absent those types are simply not claimed, and each discovered file logs
one "no processor for type" failure rather than failing mid-parse.

### Per-document keyword vs hybrid indexing — `VECTOR_SYNC_KEYWORD_TAG`

Documents are indexed **hybrid** (dense semantic + BM25 sparse) or
**keyword-only** (BM25 sparse) **per document**, chosen by which Nextcloud system
tag the file carries (ADR-031). Both live in **one collection** and are returned
by a single unified search.

| Tag | Env var (override the tag name) | Mode | Embedding endpoint |
|-----|---------|------|--------------------|
| `vector-index` | `VECTOR_SYNC_TAG` (default `vector-index`) | hybrid (dense + BM25 sparse) | **Required** (Ollama/Bedrock/OpenAI/Mistral/gateway) |
| `keyword-index` | `VECTOR_SYNC_KEYWORD_TAG` (default `keyword-index`) | keyword (BM25 sparse only) | **None** for those docs |

Both tags are **on by default** — create the `vector-index` and/or `keyword-index`
system tag in Nextcloud and apply it; no env var needed. The env vars only
**rename** a tag, or set `VECTOR_SYNC_KEYWORD_TAG=""` to disable the keyword tag.

Tag a PDF `keyword-index` to lexically index it **without** paying embedding
cost; tag it `vector-index` to also get conceptual/semantic matching. **Hybrid
wins** if a file carries both tags. Discovery is PDF-only, mirroring the
`vector-index` path (tagged folders expand to their PDF descendants).

```dotenv
ENABLE_SEMANTIC_SEARCH=true
QDRANT_URL=http://qdrant:6333
# Both tags work out of the box; vector-index (hybrid) needs an embedding
# endpoint, e.g.:
OLLAMA_BASE_URL=http://ollama:11434
```

Notes:

- Requires `ENABLE_SEMANTIC_SEARCH=true` (both tags use the Qdrant index).
- **Unified search:** `nc_semantic_search` fuses dense + sparse. Keyword-only
  documents contribute only their BM25 (sparse) match, so they appear in
  bm25/hybrid results and are naturally absent from a pure-`semantic` query.
- **Hybrid requires embeddings:** a `vector-index` document whose embedding
  endpoint is unavailable **errors and retries** (then dead-letters) rather than
  silently degrading to keyword-only. Only the `keyword-index` tag produces
  sparse-only points.
- **Fully airgapped:** the `keyword-index` tag is on by default, so just configure
  **no** embedding provider and tag everything `keyword-index` — nothing ever
  contacts an embedding endpoint (the local `SimpleProvider` only sizes the
  dense slot the keyword points never populate). Note the collection is always
  dense-sized from the *configured* provider, so if you set e.g. `OLLAMA_BASE_URL`
  while intending to use only the keyword tag, collection creation still probes
  that provider's dimension at startup — leave the provider env unset for a truly
  offline stack.
- **Retagging** a file between the two tags (unchanged content) reprocesses it:
  keyword→`vector-index` adds a dense vector; the reverse is absorbed by the
  dedup no-downgrade rule while any user still holds `vector-index`.
- **Provisioning:** the `keyword-index` tag is created/exposed by the Astrolabe
  Nextcloud app (or `occ tag:add` / the server's own `get_or_create_tag`).
- **System tags only:** Collectives page tags (Collectives 3.1.0+) are separate
  from system tags, so a Collectives tag named `vector-index` or
  `keyword-index` does not index the page.

#### BM25 languages (stemming and stopwords)

The BM25 sparse vectors behind keyword-only documents, `algorithm="bm25"` and
the sparse half of hybrid search reduce each word to its stem and drop
stopwords. By default both are English. Words in other languages are matched
only in the exact form written, so a Russian document containing `контекста`
is not found by `контекст` or `контексту`.

Set `BM25_LANGUAGES` to the languages your content is written in:

```dotenv
BM25_LANGUAGES=russian,english
```

- **One language** uses that language's stemmer and stopwords for every word.
- **Several languages** stem each word by its **script**: Cyrillic words with
  the Russian stemmer, Latin words with the English one. Stopwords of all listed
  languages are dropped. Text that mixes languages within one document works.
  Words in a script no listed language uses (and words with no letters) are
  kept unstemmed, and identifiers like `file_id` stay searchable as written.
- **At most one language per script.** Because the script picks the stemmer,
  two Latin-script languages (e.g. `german,english`) cannot both apply and are
  rejected at startup, as is any unsupported language.
- Supported: `arabic`, `danish`, `dutch`, `english`, `finnish`, `french`,
  `german`, `greek`, `hungarian`, `italian`, `norwegian`, `portuguese`,
  `romanian`, `russian`, `spanish`, `swedish`, `tamil`, `turkish`. Order and
  case do not matter.

**Changing it requires a re-index.** Stored sparse vectors keep the stems they
were indexed with, and queries would no longer match them. With an
auto-generated collection name, a non-default `BM25_LANGUAGES` is part of the
name (e.g. `my-deployment-nomic-embed-text-bm25-english-russian`), so a change
starts a fresh collection that background sync fills from scratch, the same as
an embedding-model change. The previous collection is not deleted: once the
new one is filled, remove it (e.g. `DELETE /collections/<old-name>` on Qdrant)
to reclaim its storage. With an explicit `QDRANT_COLLECTION`, change the
name or delete the collection and restart, or old documents stay matched by the
old stems. Every process that writes or searches the index (server and ingest
workers) must use the same value.

### Vector store backend — `VECTOR_BACKEND`

`VECTOR_BACKEND` selects the store that holds the search index: `qdrant` (the
default) or `lance`. Any other value stops startup with an error naming the
setting. The store protocol behind it is described in
[ADR-047](ADR-047-vector-store-protocol.md).

#### Lance — `VECTOR_BACKEND=lance`

Lance keeps the index in a folder on the server's local disk or on
S3-compatible object storage. Storage with conditional writes commits
directly; storage that ignores or does not support them commits through the
Postgres commit store (`LANCE_COMMIT=postgres`, below). It
needs the `lance` extra (`pip install "nextcloud-mcp-server[lance]"`);
without it, startup fails with a message naming the extra. Lance stores
image vectors but does not search them, and does not offer DBSF fusion (such a
search answers 422 `unsupported_by_store`).

| Setting | Default | Meaning |
| --- | --- | --- |
| `LANCE_TABLE_URI` | — (required) | Where the tables live: a local path, a `file://` URI or an `s3://bucket/prefix` URI. Each collection is `<uri>/<collection>.lance`. Any other scheme stops startup. |
| `LANCE_EXACT_SCAN_MAX_ROWS` | `1000` | Two roles. A table of at most this many live rows gets no vector index, so its searches always scan exactly. On an indexed table, a search whose filter allows at most this many rows (a narrow filter) probes every index partition when the vector index fits `LANCE_INDEX_CACHE_SIZE_BYTES`, and scans those rows exactly otherwise. A wider filter uses the index with `LANCE_NPROBES`. |
| `LANCE_NPROBES` | `auto` | Minimum index partitions probed when the vector index is used. `auto` is ceil(partitions / 5) of the built index, at least 1 (7 for 32 partitions); the store reads the partition count from the index itself, so an index built elsewhere or with other settings is probed correctly. A positive integer sets it. Provisional, see *Index defaults*. |
| `LANCE_SEARCH_CANDIDATES` | `40` | Candidates the vector index hands to the exact re-rank of an indexed dense search: Lance's `refine_factor` is `max(1, ceil(candidates / limit))`, so results always carry full-vector distances. `0` turns the re-rank off (approximate distances of the compressed index, lower recall). |
| `LANCE_WRITE_BATCH_MAX_ROWS` | `1000` | Chunks per `upsert_chunks` call when the processor writes a document. Each call is at least one commit, so a document of N chunks takes ceil(N / 1000) upsert commits. It also caps the rows of a batch the store's writer shares among calls that wait for a running commit. Must be a positive integer. |
| `LANCE_WRITE_MAX_WAIT` | `10s` | Longest time an ingest worker's write may wait in the store's writer so that the writes of several documents share one commit (a duration such as `10s`, `1m`, or seconds). A batch of such writes commits as soon as `LANCE_WRITE_MIN_ROWS` rows are queued, its oldest write has waited this long, or every document the process is working on is already queued; a lone document commits at once. Writes from the scanner, the API server and the `vector-store` commands never wait. `0` turns waiting off. Negative or malformed values stop startup. |
| `LANCE_WRITE_MIN_ROWS` | `500` | Queued rows that end the wait of `LANCE_WRITE_MAX_WAIT` at once. A positive integer, at most `LANCE_WRITE_BATCH_MAX_ROWS`. |
| `LANCE_WRITE_QUEUE_MAX_ROWS` | `5000` | Rows the writer's queue may hold. An ingest write that would exceed it waits, before it is queued, until a commit frees room; a single larger write is admitted alone into an empty queue, and other writes are never held back. A queued row of a document with a 768-dimension dense vector, a 2,000-character excerpt and 150 sparse terms takes about 31 KB of memory (about 39 KB at 1024 dimensions, measured with `tracemalloc` on the built points), so the default holds about 150 to 200 MB. Documents held back still hold their built points, so the total is bounded by this limit plus the job concurrency times one document's points. A positive integer, at least `LANCE_WRITE_BATCH_MAX_ROWS`. |
| `LANCE_WRITE_CONFLICT_ROUNDS` | `5` | Commits one payload update step may make on Lance when other processes write the same table at the same time. A payload update whose values come from a read (a JSON payload key, or rows chosen by a filter) never replays its old values after a commit conflict: it reads again and commits anew, up to this many commits, and then fails its callers. Must be a positive integer. Ignored by Qdrant. |
| `LANCE_WRITE_RETRY_TIMEOUT_SECONDS` | `120` | Seconds a Lance write that keeps Lance's own conflict retries (an upsert, a delete, a payload update of typed columns only) may spend retrying after commit conflicts with other processes. Lance always makes one attempt and starts no new one after this time; its own default of 30 s allows only a few attempts when commits are slow (for example a distant commit store database), and the write then fails with "Too many concurrent writers". Writes whose values come from a read are bounded by `LANCE_WRITE_CONFLICT_ROUNDS` instead. Must be a positive number; startup stops otherwise. Ignored by Qdrant. |
| `LANCE_VECTOR_INDEX_TYPE` | `IVF_PQ` | One of `IVF_FLAT`, `IVF_PQ`, `IVF_SQ`, `IVF_RQ`, `IVF_HNSW_PQ`, `IVF_HNSW_SQ`. |
| `LANCE_VECTOR_INDEX_PARTITIONS` | `auto` | IVF partitions of the vector index. `auto` is resolved from the table's row count when the index is built: the power of two nearest to rows / 3072, at least 16 and at most 1024 (32 for about 100,000 rows, 256 for about a million, 1024 from about 5 million). A positive integer sets it, with no cap. For `IVF_PQ` the number of sub-vectors is the largest divisor of the dimension that is at most dimension / 8 (128 for 1024 dimensions). Provisional, see *Index defaults*. |
| `LANCE_VECTOR_INDEX_NUM_BITS` | `8` | Bits per code, for the PQ and RQ types. |
| `LANCE_VECTOR_INDEX_SAMPLE_RATE` | `64` | Training sample rate of the vector index. |
| `LANCE_INDEX_CACHE_SIZE_BYTES` | `536870912` (512 MiB) | Index cache of the store's shared Lance session. Lance's own default is 6 GiB. After the preload the store logs the cap and the cache's size at INFO, and a WARNING naming this setting when the size reaches 90% of the cap. It also decides the narrow-filter method of `LANCE_EXACT_SCAN_MAX_ROWS`: every partition when the vector index's estimated cache count is at most this cap, the exact scan otherwise (logged once per index at INFO). The preload and the index watcher load an index only when it fits this cap together with the indexes before it (see `LANCE_PRELOAD_TIMEOUT_SECONDS`). The estimate of the vector index comes from its stats (about twice the PQ codebook per partition plus the codes; disk size × 8 without stats); a text index is its disk size × the ratio measured at its last load in this process, × 3 before that. The cap is Lance's count, not the process memory. See *Memory*. |
| `LANCE_METADATA_CACHE_SIZE_BYTES` | `67108864` (64 MiB) | Metadata cache of the shared session. Lance's own default is 1 GiB. |
| `LANCE_PRELOAD_TIMEOUT_SECONDS` | `120` | At start the API server's store loads its indexes into its session cache, in the background, in a fixed priority order: the vector index (when one exists), `keyword` (both used by every hybrid search), `excerpt` and `file_path` (used only by `exact` search). An index is loaded only when its estimated cache count plus that of the indexes accepted before it fits `LANCE_INDEX_CACHE_SIZE_BYTES`; otherwise one WARNING names it, it counts as `skipped_too_large` in `mcp_vector_store_index_warmups_total`, and searches read it from storage on use. Each index is loaded on its own: a failure is logged and the next index is still loaded, and one log line names the loaded, skipped and failed indexes. `checks.lance_preload` ends `done` (every index loaded), `partial` (some failed or were skipped), `failed` (none loaded) or `timed_out`, and each of them is ready. Meanwhile the server already answers requests (with a cold cache), and `/health/ready` answers 503 (`checks.lance_preload: pending`) until the load is done. When the load fails or reaches this limit, the store logs it and becomes ready with a cold cache. The ingest `worker` opens the store at start (its checks still stop it) but does not preload: it only writes. |
| `LANCE_INDEX_WATCH_SECONDS` | `60` | Seconds between the API server's checks for a new or updated search index (built by `vector-store maintain` or updated by the upkeep, in any process). A changed index is loaded into the session cache in the background, one at a time in the preload order, by the preload's rule: when its estimated cache count plus that of the current indexes before it in the order fits `LANCE_INDEX_CACHE_SIZE_BYTES`; otherwise one WARNING names it and it is skipped until it changes again. Counted in `mcp_vector_store_index_warmups_total{store,result}` (`done`, `failed`, `skipped_too_large`). `0` turns the watcher off. The ingest `worker` never runs it, and it never changes `checks.lance_preload`. See ADR-047 §13. |
| `LANCE_COMMIT` | `auto` | `auto`, `conditional` or `postgres`; see *Commit method and probe* and *Postgres commit store*. |
| `LANCE_VERSION_STORE_DSN` | `DATABASE_URL` when it is a PostgreSQL URL | The PostgreSQL database of the commit store. A SQLAlchemy driver tag (`postgresql+psycopg://`) is removed. Needs the `postgres` extra. |

##### Postgres commit store — `LANCE_COMMIT=postgres`

Lance commits a version by creating its manifest only if it does not exist.
Storage that ignores that condition (or answers 501) can lose a commit when
two writers race. With `LANCE_COMMIT=postgres` each version is claimed with a
unique row in PostgreSQL instead, and only the claimed manifest is copied
into place. It works on any storage (a local folder, MinIO, AWS S3 or any
S3-compatible service) and through PgBouncer in transaction mode: no prepared
statements and no session state are used.

- **Database.** `LANCE_VERSION_STORE_DSN`, or `DATABASE_URL` when that is a
  PostgreSQL URL. When neither is, a `postgres` start fails naming both.
  Without psycopg it fails naming the `postgres` extra
  (`pip install "nextcloud-mcp-server[lance,postgres]"`).
- **Tables.** The startup migrations create them in `DATABASE_URL`. When
  `LANCE_VERSION_STORE_DSN` names another database, run
  `nextcloud-mcp-server db upgrade --database-url <that URL>` first; startup
  fails naming that command when the tables are missing.
- **`auto`.** A new table on storage the probe finds *ignores* or *not
  supported* gets `postgres` when a version store is set; without one,
  startup fails naming `LANCE_VERSION_STORE_DSN`. An *unclear* probe still
  chooses nothing. An existing table follows the method it records
  (`nextcloud_mcp.commit_method`); a server resolving another method refuses
  to write to it, and a `postgres` table is never opened without a version
  store. With `postgres` set, no probe runs.
- **Writes must be safe to repeat.** When the database connection drops after
  a claim, a write can be committed although its call reported an error.
  Every write the store makes can be repeated without duplicates (upserts on
  the primary key, deletes by predicate, metadata replacement), so a caller
  may simply retry.
- **Back up and restore the database and the bucket together.** The version
  rows and the table folder are one table. A database restored to an older
  point than the bucket hands out version numbers again, and the commits that
  follow overwrite the newer manifests. Restore both to the same point, or
  build the index again.
- **A removed table folder.** At startup the store first looks up the
  newest recorded manifest of the registered table (one `HEAD`). Only when
  it is missing is the table's `_versions/` folder listed, page by page to
  the last page. Only when that complete listing finds nothing is the
  registry row retired (its rows are kept) and a new table with a new id
  created. A listing that cannot finish (a failed call, a truncated page
  without a continuation token, or more pages than the store's limit of 50)
  and a manifest lookup that fails with anything but "not found" stop
  startup with `StorageListingInconclusive` and change nothing: the pod's
  restart retries the check. A folder whose recorded table id differs from
  the registry's stops startup.
- **A table retired by mistake.** When the location has no live row, but its
  folder records the id of the most recently retired row and that row's
  newest manifest exists, the server clears the row's `retired_at` (one
  conditional `UPDATE`), logs `table id <id> was retired although its
  manifests exist; it is restored` at WARNING and opens the table. Otherwise
  startup stops with `CommitMethodMismatch`; its message names the retired
  id and the `UPDATE lance_tables SET retired_at = NULL WHERE table_id =
  '<id>' AND retired_at IS NOT NULL` that restores it by hand, valid only
  while the location has no other live row. The index build never retires
  or restores a row. Find either warning in Loki:

  ```logql
  {namespace="<namespace>"} |~ "no manifest under its location|was retired although its manifests exist"
  ```

Example for S3-compatible storage without conditional writes:

```bash
VECTOR_BACKEND=lance
LANCE_TABLE_URI=s3://my-bucket/index
LANCE_ENDPOINT=https://s3.example.com
LANCE_ACCESS_KEY_ID=...
LANCE_SECRET_ACCESS_KEY=...
LANCE_COMMIT=auto            # or postgres, to skip the probe
DATABASE_URL=postgresql+psycopg://mcp:secret@pgbouncer:6432/mcp
# LANCE_VERSION_STORE_DSN=postgresql://lance:secret@pg:5432/lance  # optional
```

Used only with an `s3://` table:

| Setting | Default | Meaning |
| --- | --- | --- |
| `LANCE_ENDPOINT` | — | Endpoint URL (for MinIO and other S3-compatible storage). An `http://` endpoint also allows plain HTTP. |
| `LANCE_REGION` | — | Region of the bucket. |
| `LANCE_ACCESS_KEY_ID` / `LANCE_SECRET_ACCESS_KEY` | — | Fixed keys. Set both or neither. |
| `LANCE_PATH_STYLE` | `false` | Path-style addressing (`http://host/bucket/key`), as MinIO usually needs. |
| `LANCE_S3_UNSIGNED_PAYLOAD` | `false` | Sends `aws_unsigned_payload=true`: request bodies are not hashed into the signature. |

All of them reach Lance through one `storage_options` dict, and the probe
client uses the same settings and the same login.

**Credentials.** With both `LANCE_*` keys set, Lance and the probe use them.
With neither, login is left to the standard AWS credential chain (for example
web identity from `AWS_ROLE_ARN` and `AWS_WEB_IDENTITY_TOKEN_FILE`, renewed by
Lance). Because that chain reads `AWS_ACCESS_KEY_ID` /
`AWS_SECRET_ACCESS_KEY` first, and those may belong to another service such
as the Bedrock provider, **startup fails when either `AWS_*` key is set
without the `LANCE_*` keys**: set `LANCE_ACCESS_KEY_ID` and
`LANCE_SECRET_ACCESS_KEY`, or remove the `AWS_*` keys.

**Redirects.** A read may be answered with a redirect (HTTP 307); Lance
follows it for reads.

**Commit method and probe.** Lance commits to `s3://` with put-if-absent and
trusts the storage to honour it. So before a table is created (`auto`), or at
every start (`conditional`), the server writes a new object
`<table uri>/_probe/<random uuid>` with `If-None-Match: *` and tries the same
create again. A refusal with 412 means the storage honours conditional writes.
An accepted second create, or a 501, stops startup. Any other answer (409, a
5xx, a timeout, a network or login error) stops startup without choosing a
method and without creating a table. The probe deletes only its own object; a
failed clean-up is only logged. An existing table follows the commit method it
records; a local folder never probes.

**Memory.** The store keeps one Lance session for its lifetime, so the index
and metadata caches survive between searches. The defaults (512 MiB and
64 MiB) are meant for a 1 GiB pod. Measured for about 100,000 chunks of 1024
dimensions, the indexes take about 190 MB of real memory (mostly the
full-text indexes), and the process about 540 MB after the preload and about
620 MB after 150 searches. The cap is not the real memory: pylance 15 counts
the PQ codebook (1 MiB for 1024 dimensions) once for every cached partition,
about 2.5 MB per partition in total, so with the default 32 partitions the
vector index needs a cap of about 96 MB to stay fully cached. Tables larger
than about 100,000 chunks were not tested, and a table of about a million
chunks does not fit a 1 GiB pod. To keep more of a
large vector index in memory, raise `LANCE_INDEX_CACHE_SIZE_BYTES` together
with the pod's memory limit, leaving at least about 600 MiB for the rest of
the process.

**Pod sizing for large tables.** `LANCE_INDEX_CACHE_SIZE_BYTES` caps Lance's
own count, not the process memory, and the indexes differ in how the two
compare. Measured 2026-12-31 with server 0.311.0 and pylance 15.0.0 (one index
loaded per fresh process, 9 GB cache, 1,024 dimensions):

- The vector index takes less process memory than Lance counts: 208 MB of
  process growth against 678 MB counted at 1 million chunks. In the 10 million
  chunk benchmark of the same date (1,024 partitions, object storage, one pod
  of 8 CPUs, 4 GB cache) Lance counted 3.4 GB while the whole process used
  1.9 GB after loading only the vector index.
- A loaded text index takes more: about 1.3 to 1.7 times its count from 1
  million chunks up. Leave room above the cache setting for the text indexes
  the store loads.
- `excerpt` is the largest: about 5.0 GB of process memory at 10 million
  chunks (3.6 GB counted), and only `exact` search uses it. `keyword` took
  about 2.5 GB and `file_path` about 0.5 GB at that size.
- In that benchmark hybrid search times were about the same with only the
  vector index loaded as with all of them (median 1.86 s against 1.74 s, 4
  searches at once).
- Before the fit rule, a text index that did not fit could still grow the
  process well past the cap while it failed to load: 6.5 GB with a 2 GB cache
  at 10 million chunks. The preload now skips it instead.
- Not measured: the vector index at 10 million chunks loaded on its own in
  the per-index setup, and how much slower an `exact` search is with a cold
  `excerpt` index.

The cache size also decides how a narrow filter (at most
`LANCE_EXACT_SCAN_MAX_ROWS` allowed rows) searches an indexed table. When the
store's estimate of the vector index's cache count (about twice the codebook
per partition plus the PQ codes) is at most `LANCE_INDEX_CACHE_SIZE_BYTES`,
it probes every partition; otherwise it scans the allowed rows exactly, which
on object storage costs one read per row. The default stays 512 MiB. A large
deployment raises the cache, with the pod's memory limit, to switch to the
faster path: for 1 million chunks of 1024 dimensions (256 partitions) the
estimate is about 690 MB (657 MiB), so 512 MiB keeps the exact scan (median 5.46 s for
a user with about 500 chunks, 4 searches at once), while 768 MB was measured
at a median of 1.16 s with recall@10 of 0.998 (ADR-047, *Search method*).

**Index defaults.** `LANCE_VECTOR_INDEX_PARTITIONS=auto`, the PQ sub-vector
rule, `LANCE_NPROBES=auto` and `LANCE_SEARCH_CANDIDATES=40` are provisional,
until a quantization benchmark decides the final index type and compression.
For about 100,000 chunks of 1024 dimensions (32 partitions, 7 searched, 40
candidates) they measured recall@10 of 0.993. `auto` partitions stop at 1024:
at 10 million chunks (measured 2026-12-31, 1024 dimensions, S3-compatible
storage, one pod with 7 to 8 CPUs and 13 GiB) 1024 partitions with `auto`
nprobes (205) gave recall@10 of 0.98 to 0.985, and warm searches with a 4 GB
cache, 4 at once, took a median of 1.71 s (p95 3.00 s) for vector search and
1.80 s (p95 3.20 s) for hybrid search. Lance counts that index as about 3.6 GB
of cache, against about 10 GB with 4096 partitions, and its training sample
reads 65,536 rows instead of 262,144. Recall and search time with 4096
partitions were not measured. A table already built with more partitions is
not rebuilt on growth; an explicit `LANCE_VECTOR_INDEX_PARTITIONS` integer
keeps any value.

The numeric settings must be positive integers (`LANCE_SEARCH_CANDIDATES` may
be `0`; `LANCE_NPROBES` and `LANCE_VECTOR_INDEX_PARTITIONS` may be `auto`). `LANCE_*` settings set while `VECTOR_BACKEND=qdrant` are ignored with
a warning.

**Maintenance: compaction, index updates and version cleanup.** Deleting a
document only marks its rows as deleted; its text stays in the table's files
until maintenance rewrites them and removes the old versions. Maintenance
runs these steps, in this order:

1. open the table (a `postgres` table first completes a version a writer
   claimed but did not finish; if that fails, nothing is removed);
2. compact the files, rewriting every fragment with a deleted row;
3. add new rows to the existing full-text, scalar and vector indexes (no
   retraining);
4. on a `postgres` table, remove the version rows older than
   `LANCE_VERSION_RETENTION` (never the latest);
5. remove the files of the versions older than `LANCE_VERSION_RETENTION`.
   Files left by a write that never committed are removed only once Lance
   considers them at least 7 days old. When the storage refuses deletes, the
   cleanup is tried up to 3 times, then the run fails.

| Variable | Default | Meaning |
| --- | --- | --- |
| `LANCE_VERSION_RETENTION` | `1d` | Versions older than this are removed; the latest never is. |
| `LANCE_MAINTENANCE_INTERVAL` | `1d` | How often the in-process schedule runs; `0` turns it off. |
| `LANCE_UPKEEP_SMALL_FRAGMENTS` | `32` | Small fragments (under 50,000 live rows) that start an upkeep during imports; `0` turns this trigger off. See *Upkeep during imports* below. |
| `LANCE_UPKEEP_UNINDEXED_ROWS` | `10000` | Rows not yet in the scalar and full-text indexes that start an upkeep; `0` turns this trigger off. |
| `LANCE_KEY_INDEX_UNINDEXED_ROWS` | `2000` | Rows the `id` index misses that start a key-index refresh (only the write-path BTREEs, checked at most every 10 s); `0` turns it off. Runs in the upkeep's runner, so `LANCE_UPKEEP_MIN_INTERVAL=0` turns it off too. |
| `LANCE_INDEX_BUILD_STALL_TIMEOUT` | `15m` | The stall watchdog of `vector-store build-index` and `vector-store maintain`, in the duration format below; `0` turns it off. The command ends with exit code 1 and one ERROR line when, for this long, neither the CPU time averaged over the whole window reached 5% of one core nor Lance reported a build progress event. A hung build was measured at 0.3 to 1% of one core. Invalid values stop the command with exit code 2. See *Stall watchdog of the commands*. |
| `LANCE_PAYLOAD_REWRITE_MAX_ROWS` | `5000` | Rows per commit of a payload update (a share, an unshare, a rename or a move) that changes an indexed field. The update is written in pieces of at most this many rows, filled with whole documents; a document with more chunks gets pieces of its own. Each piece rewrites its rows whole, so only they leave the indexes until the next index update. An update that needs more than 10 pieces patches the columns in place as one commit, which takes every fragment it touches out of the changed field's index, and asks for one list-index update. Until the last piece commits, some chunks of a document may hold the old readers; verify-on-read still blocks a removed reader. A failed piece leaves the earlier ones committed and the next scan writes the rest. `0` turns the rewrite off. See ADR-047 §11. |
| `LANCE_UPKEEP_MIN_INTERVAL` | `10m` | The shortest time between two upkeeps of one process, in the duration format below; `0` turns the upkeep off. |
| `LANCE_UPKEEP_SETTLE` | `60s` | Quiet time after this process's last commit before the settled trigger checks the table, in the duration format below; `0` turns the settled trigger off. Keep it well below the worker's scale-down time. See *Upkeep during imports* below. |
| `LANCE_UPKEEP_SETTLED_UNINDEXED_ROWS` | `2000` | Unindexed rows at which the settled trigger starts an upkeep once the commits are quiet; `0` turns the settled trigger off. See *Upkeep during imports* below. |
| `LANCE_UPKEEP_VECTOR_BUILD_MAX_ROWS` | `200000` in the worker, `50000` in the API server | The largest table the upkeep builds a missing vector index on; `0` turns the upkeep's build off. The lower default applies where the API server runs the upkeep (no `INGEST_QUEUE=postgres`). See *Upkeep during imports* below. |
| `LANCE_INDEX_BUILD_MAX_ROWS` | `1000000` | The largest table `vector-store maintain` builds indexes on; `0` turns its builds off. See *Index builds of the command* below. |

The two durations take a number of seconds or a number with `s`, `m`, `h` or `d`
(`90s`, `30m`, `12h`, `1d`). An invalid value stops the server at startup
(and makes the command exit 2).

*Where it runs.* By default the server maintains its own table once per
interval: in the ingest worker with `INGEST_QUEUE=postgres`, and in the API
server otherwise. Every replica schedules it; a claim row in the server's
database (`DATABASE_URL`) lets only one run at a time. The claim lasts 15
minutes and the running process renews it every minute, so a crashed run
blocks the next one for at most 15 minutes. The table is due when no success
is recorded yet, or when the last success recorded in the database is at
least one interval old, so a server that restarts often still maintains its
table. After a failed run (or a run skipped because another one held the
claim) the schedule waits 1 hour before it tries again; a restarted process
may try once right away. **An API server with `INGEST_QUEUE=postgres` and
no worker running never maintains its table.** Maintenance never runs inside
`/health/ready`, and it never holds the store's write lock: writes keep
committing while it runs.

*From an external scheduler.* Set `LANCE_MAINTENANCE_INTERVAL=0` on the
server and worker, and run the command as a scheduled job with the same
`LANCE_*`, `VECTOR_BACKEND` and `DATABASE_URL` settings:

```bash
nextcloud-mcp-server vector-store maintain
```

The command runs whenever it is called (it does not check whether the table
is due), but takes the same claim. Exit codes: `0` the table was maintained
(a build skipped above `LANCE_INDEX_BUILD_MAX_ROWS` included), or the run was
skipped because another run holds the claim; `1` the run failed (deletes
still failing after 3 tries included), or maintenance succeeded and was
recorded but an index build failed (the message says so and names
`vector-store build-index` to repeat the build); `2` invalid usage or
settings, for example a store other than Lance or an invalid
`LANCE_VERSION_RETENTION` or `LANCE_INDEX_BUILD_MAX_ROWS`.

*Index builds of the command.* The in-process schedule never builds
indexes; besides `vector-store maintain`, only the upkeep builds, and only a
missing vector index up to `LANCE_UPKEEP_VECTOR_BUILD_MAX_ROWS` (see *Upkeep
during imports*). After
steps 1–4 and the recorded success, still under the claim, the command:

1. leaves a table of at most `LANCE_EXACT_SCAN_MAX_ROWS` rows without a
   vector index (searches scan it anyway);
2. otherwise builds the vector index when it is **missing**, or on
   **growth**: with `LANCE_VECTOR_INDEX_PARTITIONS=auto`, when the partition
   count `auto` gives for the current row count is at least **2×** the
   partition count of the built index (one power-of-two step, so about one
   rebuild per doubling of the table). With a fixed partition count growth
   never triggers a rebuild, and at the 4096 cap of `auto` no further growth
   rebuild happens. Between rebuilds new rows join the index through the
   index update of step 2;
3. builds the scalar and full-text indexes the table lacks, after the vector
   step, also when the vector step failed.

A table too small to train the vector index (see `build-index` below) is
skipped with an INFO line. **`LANCE_INDEX_BUILD_MAX_ROWS`** (default
`1000000`; `0` turns the command's builds off) caps the row count the command
builds on: above it, nothing is built and one WARNING line gives the row
count, the limit and the indexes wanted, says that the job's memory may not
hold the build, and names `nextcloud-mcp-server vector-store build-index`
(run as a job with more memory) and `LANCE_INDEX_BUILD_MAX_ROWS`; the run
still exits 0. Because the builds run after the success is recorded, a build
that fails, or a job killed for memory or stopped at its deadline during
the build, still leaves the maintenance done; Lance commits an index
atomically, so the previous index stays, and files of a build that never
committed go by the 7-day rule of the cleanup.

Each build logs one line: `Lance index build done: kind=vector reason=missing
source=command rows=… partitions=… seconds=…` (or `kind=text` with the
columns, or `reason=growth`) on success, and `Lance index build failed:
kind=… reason=… source=command <error type>: <first line> seconds=…` at
ERROR on a failure. The upkeep's builds say `source=upkeep`.
Skips above the limit start with `Lance index build skipped`. The job
exposes no metrics endpoint, so count these lines in your log store, for
example with Loki, selecting the job's pods by their labels (Kubernetes sets
`job-name` on a Job's pods; use the label name your log collector maps it to):

```logql
sum by (job_name) (
  count_over_time({namespace="<namespace>", job_name=~"<cronjob-name>-.*"} |= "Lance index build done" [1d])
)
```

Replace the filter text with `Lance index build failed` or `Lance index
build skipped` to count failures or skips.

*I/O buffer of the commands.* `vector-store maintain` and `vector-store
build-index` set `LANCE_DEFAULT_IO_BUFFER_SIZE=268435456` (256 MiB) in their
own process when it is unset, instead of Lance's default of 2 GiB that its
scans and compaction use. Lance reads the variable once per process, at its
first read, so the commands set it before they open the table. Set
`LANCE_DEFAULT_IO_BUFFER_SIZE` in the job's environment to use another value;
it is kept as given. The process that runs the in-process schedule and the
upkeep (the worker with `INGEST_QUEUE=postgres`, otherwise the API server)
sets the same default at its start and logs the value in effect; it then
applies to that process's searches too. So does the API server when it runs
the vector sync scans, also with `INGEST_QUEUE=postgres`: a sharing step of
256 documents peaked at 4.8 GB with Lance's default and at 2.5 GB with
256 MiB (1 million chunks, object storage, 2027-01-01, ADR-047 §11), and
searches met their target with 256 MiB (2026-12-31). `LANCE_IO_THREADS` stays
unset there. Other processes (ingest workers that run no scan) never set it.

*Read threads of the commands.* The two commands also set `LANCE_IO_THREADS=8`
in their own process when it is unset, and log the value in effect at INFO.
With Lance's default (64 parallel reads on object storage) and 4096
partitions, the vector build of a 10 million chunk table hung in 4 runs of 4;
with 8 it finished in 4 of 4 (2026-12-31). This is a workaround, not a fix of
the cause. Lance reads the variable on every call, not once per process, so
the server and the worker keep Lance's default of 64: there it would also slow
searches (one run at 1 million chunks had a vector median of 1.09 s with 8
against 0.76 s with the default). A value set in the job's environment is kept
as given; one that is not a positive integer stops the command with exit code
2.

*Stall watchdog of the commands.* A hung build raises nothing and never
returns, so both commands run a watchdog from before the first Lance read.
It samples the process's CPU time and counts as progress either CPU use of at
least 5% of one core averaged over the whole trailing window of
`LANCE_INDEX_BUILD_STALL_TIMEOUT`, or a progress event of Lance's index build
in that window. Any smaller growth is not progress: the hung build measured
0.3 to 1% of one core, from background threads. After a full window without
progress it logs one ERROR line (the command, the last stage, the window, the
CPU share measured, the threshold and the setting), and ends the process with
exit code 1. The previous index stays, since the index commit is atomic; a
stalled `maintain`'s claim lapses. How much CPU a healthy build uses while it
waits on throttled reads is not measured: if the ERROR line ever shows a
healthy build, raise the timeout.

*Build memory.* Peak memory of the commands' builds, as measured:

| Table | Build | Setup | Peak | Time |
|---|---|---|---|---|
| 1 million rows | vector index, 256 partitions | 2026-12-30, 256 MiB I/O buffer, default read threads, 1 core, synthetic 1024-dimension vectors with ids only; 1 run | 908 MB | 642 s |
| 10 million rows | vector index, 1024 partitions | 2026-12-31, 1024 dimensions, S3-compatible storage, 7 to 8 CPUs, 13 GiB, 8 read threads; 2 runs | 2,292 to 2,671 MB | 556 to 1,836 s |
| 10 million rows | vector index, 4096 partitions | same setup; 1 script run and 1 command run | 4,398 MB (script), at least 4.4 GB (command) | 2,181 s (script), 797 s (command) |
| 10 million rows | text and filter indexes, one at a time | same setup, `LANCE_MEM_POOL_SIZE` 6 GB; 1 run (all at once failed with "Resources exhausted" under the default pool) | 5,088 MB | 572 s |

*Upkeep during imports.* While documents are imported, the process that runs
the schedule checks the table at most once a minute after its writes. When it
has `LANCE_UPKEEP_SMALL_FRAGMENTS` small fragments or
`LANCE_UPKEEP_UNINDEXED_ROWS` unindexed rows, and no upkeep ran within
`LANCE_UPKEEP_MIN_INTERVAL`, it compacts up to 200,000 rows of small
fragments and brings the indexes up to date, without blocking writes. It
removes no version and does not replace the daily run. It shares the daily
run's claim: the daily run waits for a running upkeep. The gauges
`mcp_vector_store_fragments` and `mcp_vector_store_unindexed_rows` and the
counter `mcp_vector_store_upkeep_runs_total{result}` show how it keeps up.

*Settled trigger.* An import that ends below both thresholds commits nothing
more, so no check would run and the rows would stay unindexed until the daily
run. The same process therefore also starts one upkeep once its commits have
been quiet for `LANCE_UPKEEP_SETTLE` (default `60s`) and one table-state read
finds at least `LANCE_UPKEEP_SETTLED_UNINDEXED_ROWS` (default 2,000) unindexed
rows. Every commit of the process arms it and records its time, also while an
upkeep runs (the quiet time then counts from that commit); a compaction start
disarms it, and so does a read below the value. Either setting at `0`, or
`LANCE_UPKEEP_MIN_INTERVAL=0`, turns it off. The upkeep is the same as a
threshold upkeep (parse gate, claim, bounds, vector build), and its result line
ends with `trigger=settled` (`trigger=threshold` for a threshold run,
`trigger=build` for a run that only builds the vector index).

- *Why 2,000.* The value must be above what one changed document leaves
  unindexed (about 18 chunks on average on a measured import of 983
  documents, a few hundred for a large document). A share is different since
  payload steps are split into rewrite pieces of up to
  `LANCE_PAYLOAD_REWRITE_MAX_ROWS` rows (default 5,000): a typical scanner
  flush of 1,700 to 2,200 rows already passes 2,000, and so does a larger
  in-place update, so a large share can start a threshold upkeep run that
  puts the changed rows back into the indexes. That is intended: the value
  was not raised to stay above one share. It must also stay well below
  the 7,895 unindexed rows that gave a median search of about 1 s against
  0.35 s after maintenance (dev tenant, server 0.315.0, 2027-01-01, 17,388
  chunks of 1,024 dimensions on object storage, 40 queries). How search time
  grows between 0 and 7,895 unindexed rows is not measured, so 2,000 (the
  value of `LANCE_KEY_INDEX_UNINDEXED_ROWS`) is a design choice, to revisit
  once the Benchmarks page has that measurement.
- *Minimum interval.* A settled upkeep does not wait for
  `LANCE_UPKEEP_MIN_INTERVAL` after a threshold upkeep: an import usually ends
  within 10 minutes of one, and a worker would be gone first. Two settled
  upkeeps of one process are still at least the interval apart; a run held
  back by that stays armed and checks again once the interval has passed,
  without a new commit. Any compaction run, threshold or settled, that does
  not finish (held by the parse gate, the table claimed by another process, a
  conflict or a failure) leaves the trigger armed: after a threshold run the
  settled run follows once the quiet time has passed, after a settled run once
  the interval has passed. This needs the trigger to be on (neither setting at
  `0`). A settled start counts as the last start, so the next threshold upkeep
  keeps the interval.
- *Worker lifetime.* With `INGEST_QUEUE=postgres` the worker runs the upkeep,
  and an upkeep is not a job, so it does not keep a scaled worker alive. Keep
  `LANCE_UPKEEP_SETTLE` well below the scale-down time (a 300 s cooldown on
  hosted workers): with the default the upkeep starts about a minute after the
  last commit and has about 4 minutes left. At or above the cooldown the
  trigger never fires in a worker. An upkeep cut off by the scale-down leaves
  nothing half-applied; the daily run remains the backstop, and the next
  import's commits arm the trigger again. The API server is always on and has
  no such limit.

The upkeep also builds a **missing vector index**. The build belongs to the
process that runs the upkeep and does not depend on ingest jobs: when a check
finds more than `LANCE_EXACT_SCAN_MAX_ROWS` rows and no vector index, it
builds the index at once (no minimum interval), under the upkeep's claim,
after the compaction and index update when those are due. Writes keep
committing during the build. Where that process parses PDFs, the build runs
under the parse gate like the rest of the upkeep, and a `busy` result is
tried again at the next check. It never rebuilds an existing index (growth is
left to the daily run). Above `LANCE_UPKEEP_VECTOR_BUILD_MAX_ROWS` it logs one
WARNING and leaves the build to the daily `vector-store maintain` (up to
`LANCE_INDEX_BUILD_MAX_ROWS`) or `vector-store build-index`. A build start
with no recorded end (a process killed during a build), or a failed build,
less than an hour old stops another upkeep build; a conflict or a cancelled
build is tried again at the next check. That back-off and a table too small
to train are checked before the parse gate, so they hold back no PDF parse. **The index should exist within 10 minutes** of
the table passing the threshold, once that process is up; `busy` results
while PDFs are parsed, that back-off, and a process that stops first do not
count (a stopped process repeats the build at its next start, and the daily
run is the backstop). The gauge `mcp_vector_store_vector_index_missing` is 1
while the index is missing above the threshold, and
`mcp_vector_store_vector_builds_total{result}` counts `done`, `conflict`,
`failed`, `too_large`, `shortfall` and `backoff`. An index built this early
is trained on few rows and costs about 3 points of Recall@20 until the daily
run retrains it at the next growth step. A build at 200,000 rows of 1,024
dimensions peaked at about 1.5 GB of memory, so **where the API server runs
the upkeep** (no `INGEST_QUEUE=postgres`) the cap defaults to 50,000 rows,
which suits a 1Gi memory limit; raise it only with more memory. The worker
defaults to 200,000 rows within a 2.5Gi limit.

The gauge `mcp_vector_store_maintenance_last_success_timestamp_seconds`
(label `store`) exports the last success recorded in the database, from
every server and worker process, so a run of the command shows up too.

*How long deleted text stays in storage.*

- **Storage that keeps no hidden versions** (a local folder, or a bucket
  without versioning): about 2 days with the defaults (a daily run, versions
  kept 1 day).
- **A versioned bucket** with a lifecycle rule that permanently deletes
  hidden (noncurrent) versions after 1 day: 3 to 4 days.
- **Files left by a write that never committed** stay until Lance's 7-day
  limit has passed and the next run has run: up to 7 days longer than above,
  plus the lifecycle rule's delay on a versioned bucket.

A versioned bucket keeps every removed file as a hidden version. **It needs a
lifecycle rule that permanently deletes noncurrent versions**, or erased text
stays in them; see your storage provider's documentation on lifecycle rules
for noncurrent object versions. The server never lists or deletes hidden
versions itself.

**Building the indexes: `nextcloud-mcp-server vector-store build-index`.**
An index build on a large table needs more memory than the server has, so it
runs as a separate, short-lived job (for example a one-off or scheduled job
with its own memory limit), never inside the API server or the worker. It
reads the same `LANCE_*` settings and `VECTOR_BACKEND=lance`, opens the
existing table directly, and needs neither the embedding provider nor the
BM25 service. It resolves the commit method as the server does
(`LANCE_COMMIT`, the method the table records, the version store's registry
row and `LANCE_VERSION_STORE_DSN`), so a `postgres` table is opened and
committed to through the commit store. It never creates a table, and never
declares, registers or retires a table id in the version store.

```bash
nextcloud-mcp-server vector-store build-index                # missing text indexes, then the vector index
nextcloud-mcp-server vector-store build-index --only text    # only the missing scalar and full-text indexes
nextcloud-mcp-server vector-store build-index --only vector  # only the dense vector index
```

- The scalar and full-text indexes that exist are left alone; with none
  missing, the text step logs that there was nothing to build.
- The vector index is always rebuilt from the `LANCE_VECTOR_INDEX_*`
  settings and replaces the previous one.
- **A table too small to train the vector index is skipped.** Before the
  build, the command counts the rows with a dense vector and compares the
  count with the rows needed: the partition count the build uses (for
  `auto`, from the table's row count) and, for a `PQ` type,
  `2 ** LANCE_VECTOR_INDEX_NUM_BITS`, whichever is larger. Below that it
  logs a warning with both numbers. Without `--only` it still builds the
  text indexes and exits 0 (searches scan a small table anyway); with
  `--only vector` it exits 1.
- **Exit codes:** `0` every requested index was built (or the vector index
  was skipped as too small, without `--only`); `1` a failure (no table, a
  table that records another commit method than the settings resolve, a
  `postgres` table without a version store (the message names
  `LANCE_VERSION_STORE_DSN`), `--only vector` on a table
  too small, a build error, or a commit conflict that outlasted the
  retries); `2` invalid usage or settings (an unknown `--only` value, an
  invalid `LANCE_*` setting, `VECTOR_BACKEND` not `lance`, or the `lance`
  extra not installed).

**When to run it.** At start the server builds the scalar and full-text
indexes only on a table that holds no rows (a new table, or one left empty by
a server that stopped before indexing it). On a table that holds rows and
lacks any of them, the server builds nothing, logs one warning naming
`vector-store build-index` and the missing index columns, and serves without
them (searches scan). The upkeep of the process that runs it builds a
missing vector index up to `LANCE_UPKEEP_VECTOR_BUILD_MAX_ROWS` rows, and the
daily `vector-store maintain` job builds missing indexes up to
`LANCE_INDEX_BUILD_MAX_ROWS` rows (see above). For a larger table, run the
command after the first bulk load, and again after many writes: rows written
after a build are still found, by a scan beside the index, which gets slower
as they accumulate.

**Beside a running server.** The server keeps answering searches and
committing writes during a build, and uses the new index on its next search
without a restart. The command takes no lock a server's write waits on, and
rows written during the build are found by search. When its index commit
loses to a concurrent change (for example a compaction, or a second build),
the command reopens the latest version and builds the vector index again, up
to 3 attempts in all, then exits 1 with a message saying it can be run again.
A failed build leaves the previous index in place.

**Memory of the job.** Measured on a table of one million rows holding only
ids and 1024-dimension dense vectors, with `IVF_PQ` (cosine, 8 bits, 128
sub-vectors), `LANCE_VECTOR_INDEX_SAMPLE_RATE=64`, `auto` partitions and the
commands' 256 MiB I/O buffer: the vector index build peaked at about 0.9 GB
of resident memory under a 1536Mi memory and 1-core limit, in about 11
minutes. With Lance's default 2 GiB I/O buffer, a build at 300,000 rows was
killed for memory at the same 1536Mi limit. With the 256 MiB buffer,
compaction and the index update also used about a third less memory. Not
measured: tables with text, sparse vectors and scalar indexes; more than one
million rows; a rebuild over an existing index; compaction of a large
backlog. Size the job's memory limit with headroom.

Qdrant (the default; no `LANCE_*` setting):

```bash
VECTOR_BACKEND=qdrant
QDRANT_URL=http://qdrant:6333
```

Lance on a local folder:

```bash
VECTOR_BACKEND=lance
LANCE_TABLE_URI=/app/data/lance
# Optional, shown with their defaults:
LANCE_EXACT_SCAN_MAX_ROWS=1000
LANCE_NPROBES=200
LANCE_VECTOR_INDEX_TYPE=IVF_PQ
```

Lance on MinIO (fixed keys):

```bash
VECTOR_BACKEND=lance
LANCE_TABLE_URI=s3://search-index/lance
LANCE_ENDPOINT=http://minio:9000
LANCE_REGION=us-east-1
LANCE_PATH_STYLE=true
LANCE_ACCESS_KEY_ID=example-access-key
LANCE_SECRET_ACCESS_KEY=example-secret-key
```

Lance on S3 without a key (web identity from the standard variables, which
the platform usually sets; no `AWS_ACCESS_KEY_ID` / `AWS_SECRET_ACCESS_KEY`):

```bash
VECTOR_BACKEND=lance
LANCE_TABLE_URI=s3://search-index/lance
LANCE_REGION=eu-central-1
AWS_ROLE_ARN=arn:aws:iam::123456789012:role/search-index
AWS_WEB_IDENTITY_TOKEN_FILE=/var/run/secrets/tokens/aws
```

### Which store the server uses — `GET /internal/vector-store/status`

An internal endpoint for an operator or a control plane to ask which vector
store the server uses and whether it answers.

- **Access.** Set `VECTOR_STORE_STATUS_TOKEN` (a secret). The route is
  registered only when `VECTOR_SYNC_ENABLED=true` **and** the token is set;
  otherwise it does not exist and answers **404**. A request must carry
  `Authorization: Bearer <token>` (compared with `hmac.compare_digest`); a
  missing or wrong bearer gets **401** with an empty body.
- **No store is built.** The endpoint reads only through a store the process
  has already opened. It never creates a client, collection or table, runs no
  setup (`ensure_ready`, provisioning, backfills), takes no store lock and
  never starts a Lance preload. Before the store is opened (startup failed, or
  nothing has used it yet) it answers `read: "error"`, `error: "StoreNotOpen"`.
- **One bounded read.** With an opened store it makes one
  `get_collection_metadata()` read, and the whole request stays within 5 s,
  also when a Lance read blocks in a worker thread (the thread is abandoned,
  not waited for, and the read is not retried).
- **No probe calls it.** No Kubernetes probe, compose healthcheck or chart uses
  it; `/health/ready` and `/health/live` still make no store call.

The answer is always HTTP 200 with this JSON body:

| Field | Value |
| --- | --- |
| `backend` | `"qdrant"` or `"lance"` (from `VECTOR_BACKEND`) |
| `location` | Lance: `LANCE_TABLE_URI`; Qdrant: `QDRANT_URL` or `QDRANT_LOCATION`. URI userinfo, query string and fragment are stripped, so no key or secret appears. |
| `collection` | The Qdrant collection name; `null` on Lance |
| `read` | `"ok"`, `"error"` or `"timeout"` |
| `error` | With `read: "error"`: the exception's class name, or `StoreNotOpen`. Otherwise `null`. Never an exception message. |
| `elapsed_ms` | Duration of the store read in milliseconds (`0` when no store was open) |

A table or collection removed after the store was opened gives
`read: "error"` with the exception's class name; the endpoint does not
recreate it.

```bash
VECTOR_STORE_STATUS_TOKEN=<a long random secret>
curl -H "Authorization: Bearer $VECTOR_STORE_STATUS_TOKEN" \
  http://localhost:8000/internal/vector-store/status
```

### Clear failed documents — `POST /internal/vector-store/failed-documents/clear`

The control plane calls this route, inside the cluster, to retry a tenant's
failed documents. It clears terminal dead-letter markers and failed
placeholders, so the next scan queues those documents again through its normal
gate. It queues nothing itself, and it never touches indexed chunks or soft
markers that are still counting failures. See the recovery procedure in
[observability](observability.md#recovering-documents-dead-lettered-by-an-outage).

- **Access.** Set `VECTOR_STORE_FAILURES_TOKEN` (a secret). The route is
  mounted only when vector sync is enabled and this token is set; otherwise
  the path answers 404. A request must send `Authorization: Bearer <token>`.
- **Why a separate token.** The status route only reads, but this one deletes
  failure state. With a shared secret, anyone holding the read token could
  also clear failures. Two secrets can each be issued, rotated or withdrawn on
  their own. The status token is **not** accepted here.
- **Request body.** `{"dry_run": true, "reasons": ["timeout", "placeholder_failed"]}`.
  `dry_run` defaults to `true` (count only). Without `reasons`, every reason is
  cleared. `placeholder_failed` selects failed placeholders, which carry no
  reason of their own. An unknown reason is accepted and matches nothing.
- **Response.** `{"dry_run", "complete", "matched", "cleared", "by_reason"}`,
  where `by_reason` maps each reason that matched something to
  `{"matched", "cleared"}`. The response holds no document ids.
- **Status codes.** 200 on success. 400 for an unknown key, a body that is not
  an object, a non-boolean `dry_run`, an empty `reasons` list or a reason that
  is not a non-empty string. 401 (empty body) for a missing or wrong bearer.
  404 when the route is not mounted. 503 when the store fails partway; the
  body then carries the counts cleared so far and `"complete": false`.

```bash
curl -X POST -H "Authorization: Bearer $VECTOR_STORE_FAILURES_TOKEN" \
  -H 'Content-Type: application/json' -d '{"dry_run": true}' \
  http://localhost:8000/internal/vector-store/failed-documents/clear
```

### Qdrant Vector Database Modes

The server supports three Qdrant deployment modes:

1. **In-Memory Mode** (Default) - Simplest for development and testing
2. **Persistent Local Mode** - For single-instance deployments with persistence
3. **Network Mode** - For production with dedicated Qdrant service

#### 1. In-Memory Mode (Default)

No configuration needed! If neither `QDRANT_URL` nor `QDRANT_LOCATION` is set, the server defaults to in-memory mode:

```dotenv
# No Qdrant configuration needed - defaults to :memory:
ENABLE_SEMANTIC_SEARCH=true
```

**Pros:**
- Zero configuration
- Fast startup
- Perfect for testing

**Cons:**
- Data lost on restart
- Limited to available RAM

#### 2. Persistent Local Mode

For single-instance deployments that need persistence without a separate Qdrant service:

```dotenv
# Local persistent storage
QDRANT_LOCATION=/app/data/qdrant  # Or any writable path
ENABLE_SEMANTIC_SEARCH=true
```

**Pros:**
- Data persists across restarts
- No separate service needed
- Suitable for small/medium deployments

**Cons:**
- Limited to single instance
- Shares resources with MCP server

#### 3. Network Mode

For production deployments with a dedicated Qdrant service:

```dotenv
# Network mode configuration
QDRANT_URL=http://qdrant:6333
QDRANT_API_KEY=your-secret-api-key  # Optional
QDRANT_COLLECTION=nextcloud_content  # Optional
ENABLE_SEMANTIC_SEARCH=true
```

**Pros:**
- Scalable and performant
- Can be shared across multiple MCP instances
- Supports clustering and replication

**Cons:**
- Requires separate Qdrant service
- More complex deployment

### Qdrant Collection Naming

Collection names are automatically generated to include the embedding model, ensuring safe model switching and preventing dimension mismatches.

#### Auto-Generated Naming (Default)

**Format:** `{deployment-id}-{model-name}`

**Components:**
- **Deployment ID:** `OTEL_SERVICE_NAME` (if configured) or `hostname` (fallback)
- **Model name:** `OLLAMA_EMBEDDING_MODEL`

**Examples:**

```bash
# With OTEL service name configured
OTEL_SERVICE_NAME=my-mcp-server
OLLAMA_EMBEDDING_MODEL=nomic-embed-text
# → Collection: "my-mcp-server-nomic-embed-text"

# Simple Docker deployment (OTEL not configured)
# hostname=mcp-container
OLLAMA_EMBEDDING_MODEL=all-minilm
# → Collection: "mcp-container-all-minilm"
```

#### Switching Embedding Models

When you change `OLLAMA_EMBEDDING_MODEL`, a new collection is automatically created:

```bash
# Initial setup
OLLAMA_EMBEDDING_MODEL=nomic-embed-text
# Collection: "my-server-nomic-embed-text" (768 dimensions)

# Change model
OLLAMA_EMBEDDING_MODEL=all-minilm
# Collection: "my-server-all-minilm" (384 dimensions)
# → New collection created, full re-embedding occurs
```

**Important:**
- **Collections are mutually exclusive** - vectors cannot be shared between different embedding models
- **Switching models requires re-embedding** all documents (may take time for large note collections)
- **Old collection remains** in Qdrant and can be deleted manually if no longer needed

#### Startup migrations on existing collections

On the first call to `get_qdrant_client()` against an existing collection, the
server runs two idempotent migrations:

1. **Payload-index creation** — adds `KEYWORD` payload indexes for `doc_id`,
   `user_id`, and `doc_type`. Required by Qdrant for any `FieldCondition`
   filter. Cheap; runs even on healthy collections.
2. **`doc_id` backfill** — scans the collection once and rewrites any
   legacy integer `doc_id` payloads to strings so they match the keyword
   index. Idempotent: on a clean collection (all `doc_id` values already
   `str`), the scroll runs but emits zero writes. On the first start after
   the upgrade, expect a delay proportional to total point count for the
   scroll itself, plus an additional delay proportional to any `int`-typed
   `doc_id` points found while their payloads are rewritten.

Both steps emit INFO-level log lines so operators can track progress.

> **Operator note:** if the server logs `TypeError: SemanticSearchResult.id
> must be int-convertible` after upgrading, this indicates a `doc_type`
> with non-numeric ids has been indexed but the public response model
> (`SemanticSearchResult.id: int`) has not been widened to accept strings.
> Semantic search itself is not broken — the boundary cast in
> `server/semantic.py` is failing loudly on purpose so the discrepancy is
> caught early. Either widen the public model's `id` field or convert the
> id at the verifier layer.

> **Degraded-migration signals:** both startup steps swallow non-fatal
> failures so the server still starts, but each leaves a distinct ERROR
> log line that operators should treat as a "restart needed" signal:
>
> - `Unexpected error creating payload index on '<field>' (status 5xx)` —
>   the index was not created. Searches filtering on that field will keep
>   returning HTTP 400 (`Index required but not found`) until a subsequent
>   restart succeeds in creating it.
> - `doc_id backfill scroll failed on '<collection>'; will retry on next restart` —
>   the migration sentinel was not written. Legacy integer `doc_id`
>   payloads remain invisible to the keyword index in the meantime; the
>   scroll re-runs from scratch on the next process start.
>
> Neither prevents the server from accepting requests, but both indicate
> that vector search is operating in a degraded state on the affected
> collection until the next clean restart.

#### Explicit Override

Set `QDRANT_COLLECTION` to use a specific collection name:

```bash
QDRANT_COLLECTION=my-custom-collection  # Bypasses auto-generation
```

**Use cases:**
- Backward compatibility with existing deployments
- Custom naming schemes
- Sharing a collection across deployments (advanced)

#### Multi-Server Deployments

Each server should have a unique deployment ID to avoid collection collisions:

```bash
# Server 1 (Production)
OTEL_SERVICE_NAME=mcp-prod
OLLAMA_EMBEDDING_MODEL=nomic-embed-text
# → Collection: "mcp-prod-nomic-embed-text"

# Server 2 (Staging)
OTEL_SERVICE_NAME=mcp-staging
OLLAMA_EMBEDDING_MODEL=nomic-embed-text
# → Collection: "mcp-staging-nomic-embed-text"

# Server 3 (Different model)
OTEL_SERVICE_NAME=mcp-experimental
OLLAMA_EMBEDDING_MODEL=bge-large
# → Collection: "mcp-experimental-bge-large"
```

**Benefits:**
- Multiple MCP servers can share one Qdrant instance safely
- No naming collisions between deployments
- Clear collection ownership (can see which deployment and model)

#### Dimension Validation

The server validates collection dimensions on startup:

```
Dimension mismatch for collection 'my-server-nomic-embed-text':
  Expected: 384 (from embedding model 'all-minilm')
  Found: 768
This usually means you changed the embedding model.
Solutions:
  1. Delete the old collection: Collection will be recreated with new dimensions
  2. Set QDRANT_COLLECTION to use a different collection name
  3. Revert OLLAMA_EMBEDDING_MODEL to the original model
```

**What this prevents:**
- Runtime errors from dimension mismatches
- Data corruption in Qdrant
- Confusing error messages during indexing

### Background Indexing Configuration

Control background indexing behavior:

```dotenv
# Semantic search (ADR-007, ADR-021)
ENABLE_SEMANTIC_SEARCH=true           # Enable background indexing

# Tuning parameters (advanced - only modify if needed)
VECTOR_SYNC_SCAN_INTERVAL=300         # Scan interval in seconds (default: 5 minutes)
VECTOR_SCAN_PLACEHOLDER_GROUP_SIZE=100      # Placeholders written per store call by the scanner (default: 100)
VECTOR_SCAN_PLACEHOLDER_MAX_WAIT_SECONDS=5 # Longest a scanned document waits for its group's write (default: 5)
VECTOR_SYNC_PROCESSOR_WORKERS=3       # Concurrent indexing workers (default: 3)
VECTOR_SYNC_MAX_INDEX_FAILURES=5      # Failed index attempts before a document is parked
# Optional per-tier concurrency overrides (unset = inherit PROCESSOR_WORKERS).
# Precedence: worker --concurrency flag > tier override > PROCESSOR_WORKERS.
VECTOR_SYNC_FAST_CONCURRENCY=         # Fast-tier worker concurrency (default: unset)
VECTOR_SYNC_STRUCTURED_CONCURRENCY=   # Structured-tier worker concurrency (default: unset)
VECTOR_SYNC_QUEUE_MAX_SIZE=10000      # Max queued documents (default: 10000)
VECTOR_SYNC_WEBHOOK_COALESCE_SECONDS=5 # Quiet period before a webhook Collectives page is queued (default: 5, 0 = off)
EMBEDDING_EXTRA_CONCURRENT_REQUESTS=  # Extra embedding requests per process, shared by all documents (default: unset = 4, Ollama 0)

# Document chunking settings (for vector embeddings)
DOCUMENT_CHUNK_SIZE=2048              # Characters per chunk (default: 2048)
DOCUMENT_CHUNK_OVERLAP=200            # Overlapping characters between chunks (default: 200)
DOCUMENT_CHUNK_PAGE_PACK=false        # Merge consecutive sub-budget PDF pages into one chunk (default: false)
CHUNKING_CONFIG_VERSION=1             # Chunker config generation; bump on any chunker behaviour change (default: 1)
```

#### Concurrent embedding requests per document

A document's chunk texts are embedded in batches (100 texts for OpenAI-compatible
endpoints and the gateway, 64 for Mistral, Ollama's character-bounded batches).
On the indexing path, each document always has **one request of its own**: it
takes no slot and never waits. `EMBEDDING_EXTRA_CONCURRENT_REQUESTS` counts the
**extra** requests a process may run on top of those, shared by every document
the process indexes:

- A document takes a free slot only without waiting, when it starts and each
  time one of its requests finishes while it still has unstarted batches. It
  never holds more slots than it has unstarted batches. When no slot is free it
  simply goes on with its own request, so a document never waits for a slot.
- Each request (the document's own and each slot's) sends the next unstarted
  batch until none is left; vectors come back in input order and the token
  count is the sum of the batches, as before.
- Defaults when unset: **4** for the OpenAI-compatible, gateway and Mistral
  providers, **0** for Ollama (it embeds serially, and large batches already
  approach the read timeout). An explicit value applies to all of them. **0**
  means one request at a time per document, the behaviour before this setting.
  Bedrock is not affected. Negative values are rejected at startup.
- **Upper bound:** the most embedding requests one process has in flight is the
  number of documents embedding at the same time (at most the worker
  concurrency) **plus** this setting.
- Search queries (`embed()` / `embed_with_usage()`) never count toward the limit
  and never wait for it. The upstream embedding service is still shared, so a
  query can still queue *there* behind indexing work.
- The limit is per process: each worker process and each replica has its own,
  and they add up. An organisation-wide budget can only be enforced by the
  embedding service itself. The limiter is sized once, so a change needs a
  restart.

**Memory.** For a process with D documents embedding at once, the setting at E,
1,024-dimension vectors and batches of 100:

- Results: each document's result list is held today already, about 33 MB per
  1,000 chunks (1,000 × 1,024 floats at about 32 bytes per Python float in a
  list). It does not grow: batches that finish early hold the same vectors that
  end up in the final list.
- Responses: what grows is the response being read and parsed, about
  100 × 1,024 floats per request: about 2 MB of JSON text plus about 3 MB of
  parsed lists while decoding, so about 5 MB per request in flight.
- The peak is D × 5 MB without extra requests and at most (D + E) × 5 MB with
  them, so the extra is at most E × 5 MB: about 20 MB with E = 4 (about 60 MB
  with 3,072-dimension vectors). It depends only on E, not on the number or size
  of documents, because the slots are shared by the whole process. With D = 8
  and E = 4: about 40 MB before, at most about 60 MB after.
- Request bodies are chunk texts that are already in memory (well under 1 MB per
  batch).

`VECTOR_SYNC_WEBHOOK_COALESCE_SECONDS` applies to `collective_page` tasks that
arrive on the change webhook (Astrolabe's `collectives_sync` preset). The
webhook is answered `queued` at once; the server then waits until no event for
that page has arrived for this many seconds and queues one task with the
latest modification time, keeping a collective id from any event in the
burst. It works the same with `INGEST_QUEUE=memory` and `postgres`. Held tasks
are kept in memory, so a restart inside the window loses them and the scanner
indexes the page on its next pass. `0` queues every write as it arrives.

> **Note:** The `VECTOR_SYNC_*` tuning parameters keep their names as they're implementation details. Only the user-facing feature flag was renamed to `ENABLE_SEMANTIC_SEARCH`.

#### Reading documents — a per-call decision, not a server switch

**There is no master switch.** Whether to extract text from a document is decided
by the caller, per read, through `nc_webdav_read_file`'s `parse_document`
argument — the server cannot know whether an agent wants a PDF's text or its
bytes. (`ENABLE_DOCUMENT_PROCESSING` was removed in **0.151.0**; it is ignored if
still set.)

| `parse_document` | What you get |
|---|---|
| `"auto"` (default) | The document's text via the tiered pipeline: `fast` (text layer) → `structured` or `ocr` when the classifier says the text layer is unusable. |
| `"markdown"` | Reconstructed structure (headings, tables) via the `structured` tier, bounded by `DOCUMENT_MARKDOWN_MAX_PAGES`. |
| `"raw"` | No parse: text files decoded, anything else base64. |

The built-in PDF tiers (`pypdfium2_fast` → `fast`, `pymupdf` → `structured`, and
the `ocr` tier) are always available. The optional processors — `unstructured`,
`tesseract`, `custom`, **docling** — are each registered from their own
`ENABLE_*` flag at startup; configuring none of them means the parse stack is not
even imported.

Every read reports what it actually produced, so a degraded extraction is never
presented as the whole document:

- `parse_status` — `parsed` / `failed` / `skipped` / `not_applicable`
- `parse_tier`, `parse_processor` — which tier produced the content
- `content_format` — `markdown`, `text` or `base64`
- `parse_notes` — plain statements when something degraded: OCR not enabled,
  markdown structure not reconstructed (with the page count and the ceiling), the
  size cap, a failed or timed-out parse.

What still bounds an interactive read: `DOCUMENT_MAX_PDF_SIZE_MB` (parse cap; the
download is aborted at twice that), `DOCUMENT_READ_TIMEOUT_SECONDS` (wall-clock
cap on the synchronous parse), `DOCUMENT_OCR_ENABLED` (the expensive tier stays
opt-in) and `DOCUMENT_MARKDOWN_MAX_PAGES=0` (disables markdown outright). The
document is streamed to a spool file and parsed from there, so a large read does
not scale the server's memory.

#### Document parsing robustness (PDF)

These guard the parse/OCR tiers against pathological PDFs. Defaults are safe;
tune per tenant when a corpus has very large scans or a gateway with its own
shorter OCR ceiling:

```dotenv
DOCUMENT_PARSE_TIMEOUT_SECONDS=120    # Wall-clock cap per isolated parse (default: 120)
DOCUMENT_OCR_TIMEOUT_SECONDS=180      # OCR backend request timeout (default: 180)
DOCUMENT_MAX_PDF_SIZE_MB=50           # Pre-parse size cap for EVERY indexed document, not only PDFs; 0 disables (default: 50)
DOCUMENT_PARSE_PAGE_WINDOW=100        # Pages per extraction window; 0 disables (default: 100)
DOCUMENT_PARSE_PROCESS_SLOTS=2        # Concurrent isolated parse subprocesses (default: 2)
DOCUMENT_MARKDOWN_MAX_PAGES=150       # Structured-tier markdown page ceiling; 0 disables markdown (default: 150)
PYMUPDF_EXTRACT_IMAGES=true           # Extract embedded images during markdown reconstruction (default: true)
PYMUPDF_IMAGE_DIR=                    # Where extracted images are written; empty = system temp dir
```

`PYMUPDF_*` tune the built-in `structured` tier, which is always available — there
is no enable flag for it. Image extraction only happens on the markdown path, so
a document past `DOCUMENT_MARKDOWN_MAX_PAGES` writes no images regardless.

Every isolated parse, for ingest and for interactive reads alike, runs in a new
process that exits when that parse ends. A worker never parses a second document,
so a memory failure on one document cannot leave the next one short of address
space. Starting the process costs about a third of a second, small next to a
markdown parse.

`DOCUMENT_PARSE_PROCESS_SLOTS` bounds how many of those parse processes run at
once. Without a bound, concurrent parses would be constrained by neither the
worker's `--concurrency` nor the pod memory limit: on an 8-core node anyio's
default would permit `8 × DOCUMENT_PARSE_MEM_LIMIT_MB` (~12 GiB of address
space) inside a 3 GiB pod. `RLIMIT_AS` caps virtual address space rather than
resident memory, so that is a ceiling rather than a reservation — but it is still
well beyond what the pod can survive. Keep
`DOCUMENT_PARSE_PROCESS_SLOTS × DOCUMENT_PARSE_MEM_LIMIT_MB` within the pod's
memory limit. The limiter is created once per worker, so a change needs a restart.

**Don't set `DOCUMENT_PARSE_MEM_LIMIT_MB` much below 1024.** The parse worker uses
about 250 MiB of address space on imports alone, before it reads a page:
pymupdf4llm loads onnxruntime even in classic mode. When the cap is too low for a
document, markdown promotion fails and falls back to the plain text layer (#1635).
The server logs a startup warning below 1024. The
default, 1536, leaves room for the parse itself. Size the container memory
limit to hold `DOCUMENT_PARSE_PROCESS_SLOTS ×` the parse's resident memory on top
of the server, not the full cap, since the cap is virtual address space.

**A MuPDF allocation failure is reported as `oom`.** When MuPDF cannot allocate
memory under the cap (`malloc`, `calloc` or `realloc ... failed`), the parse fails
with reason `oom`, like a Python `MemoryError`, rather than `error`. Other MuPDF
errors, such as a JPEG 2000 (JPX) image that cannot be decoded, stay `error`.
At the terminal tier both are dead-lettered.

**After upgrading to this release, `error` and `oom` dead letters are tried once
more.** Dead-letter markers now record the parse revision that wrote them. An
`error` or `oom` marker from an older release no longer holds, so the scanner
queues each such document once more, without a re-upload. A new failure writes a
current marker that holds; a success clears it. Only documents the scanner still
visits are retried: a document whose index tag was removed stays parked until it
is tagged again. Dead letters with other reasons (`timeout`, `oversize`,
`worker_died`, ...) stay parked. The dead-lettered-documents gauge keeps counting
an old marker until its retry rewrites or clears it.

**The name says PDF; the cap does not.** `DOCUMENT_MAX_PDF_SIZE_MB` guards every
indexed document — `.docx`, `.doc`, `.xlsx`, `.xls` and `.msg` included — since
discovery stopped being PDF-only. The setting keeps its original name so
existing deployments are not silently re-tuned by a rename. If a large `.docx`
is being rejected as `oversize`, this is the knob, despite the name.

A document larger than `DOCUMENT_MAX_PDF_SIZE_MB` fails fast with reason `oversize`
(exported on `astrolabe_document_parse_failed_total{reason="oversize"}`) instead
of being handed to the tiers, where a 40+ MB scan would otherwise burn the full
OCR timeout for zero recovered text.

**Sizing the cap for a tenant.** Two metrics make the corpus visible instead of
requiring a manual crawl:

- `astrolabe_document_ingest_size_bytes{doc_type}` — a histogram of source sizes,
  observed **before** the cap is applied, so the over-cap tail is included.
  Buckets run to 2 GiB.
- `astrolabe_document_ingest_rejected_total{doc_type,reason="oversize"}` — how
  many documents the cap turned away.

The fraction of a tenant's corpus blocked by the cap is then a query rather than
an investigation, e.g.:

```promql
sum(rate(astrolabe_document_ingest_rejected_total{reason="oversize"}[1h]))
  / sum(rate(astrolabe_document_ingest_size_bytes_count[1h]))
```

> **Changing `DOCUMENT_MAX_PDF_SIZE_MB` re-drives dead-lettered documents.** The
> cap is part of the escalation-tier signature that keys the document dead-letter
> marker, so raising it makes previously-oversize documents retryable without
> waiting for their etag to change (which, for an archive of scanned documents,
> never happens). The trade-off is that a cap change invalidates *all* dead
> letters for the tenant, not just oversize ones, so genuinely corrupt files are
> re-attempted once too. On a large tenant that is a thundering herd — roll the
> change out one tenant at a time and watch ingest queue depth.
>
> To re-drive only some dead letters (for example those an OCR outage left
> behind), use the targeted admin endpoint instead:
> `POST /api/v1/admin/dead-letters/redrive`, filtered by reason, failure
> window, document type or path prefix. See
> [Recovering documents dead-lettered by an outage](observability.md#recovering-documents-dead-lettered-by-an-outage).

#### Markdown page ceiling (structured tier)

`DOCUMENT_MARKDOWN_MAX_PAGES` bounds the **structured** tier. Above it, the tier
skips `pymupdf4llm.to_markdown` and returns the raw text layer instead; `0`
disables markdown entirely. A negative value is rejected at startup, so a typo
cannot quietly turn markdown off across the fleet.

`to_markdown` is **superlinear in page count** — the per-page rate itself grows
with document size. Measured across an 866-file corpus of scanned documents:

| Pages | to_markdown | Whole document |
|---|---|---|
| 22–31 | 0.48–1.48 s/page | 13–33 s |
| 136–158 | 0.60–0.94 s/page | 95–149 s |
| 364–419 | 0.91–1.06 s/page | 331–444 s |
| 1111–1898 | 1.48–3.11 s/page | 27–98 min |
| 4003 | 5.92 s/page | **6.6 hours** |

Raw `get_text` is ~4.5 ms/page and flat. On that corpus it recovered 116,375 of
the 145,199 characters markdown produced — markdown's value is structure, not
completeness.

Without a ceiling, a large document burns the whole
`DOCUMENT_PARSE_TIMEOUT_SECONDS` and then dead-letters `reason="timeout"`,
discarding a text layer that was extractable in under a second.

The gate is expressed in **pages rather than predicted seconds** deliberately:
seconds depend on node CPU, so a seconds-based threshold drifts silently between
node types and needs recalibration, while a page count is deterministic and
reviewable. Pick it from the tier's real budget — at ~1 s/page on a throttled
2-core pod, a 120 s timeout is roughly 120 pages.

Above the ceiling no images are written either, since markdown reconstruction is
what emits them — so `has_images` is `False` for a gated document even when the
processor was constructed with `extract_images=True`.

Which path ran is exported on `astrolabe_document_parse_mode_total{mode}`
(`markdown` | `text_only`) and recorded on the result as `parse_mode`. Skipping
markdown is a **successful** parse, so it is deliberately not counted as a parse
failure:

```promql
sum by (mode) (rate(astrolabe_document_parse_mode_total[1h]))
```

> **Changing `DOCUMENT_MARKDOWN_MAX_PAGES` also re-drives dead letters.** Like
> the size cap it is part of the escalation-tier signature: lowering it lets a
> previously-timing-out document take the raw-text path and succeed, so the
> documents dead-lettered under the old value must become retryable. The same
> thundering-herd caveat applies.

`DOCUMENT_PARSE_PAGE_WINDOW` bounds the **fast** tier's peak memory. PDFium keeps
parsed page objects for the lifetime of the open document and `page.close()` does
not give them back, so extracting a long document in one open makes peak RSS scale
with page count — measured at ~0.5 MB/page, i.e. 1.9 GB for a real 4003-page
document, enough to OOM a 3 GiB worker on its own. The extractor therefore
re-opens the document every `DOCUMENT_PARSE_PAGE_WINDOW` pages; the freed arena is
reused by the next window, so peak stays flat at roughly one window's worth
(100 pages ≈ 85 MB) with byte-identical output and no measurable slowdown.

Lower it for very memory-constrained workers, raise it to trade memory for fewer
re-opens. Note the cost is per *page*, not per byte — a 500 MB / 70-page scan is
far cheaper than a 100 MB / 4000-page one, so page count, not file size, is what
this setting tracks.

#### OCR tier configuration

OCR is a single configurable escalation tier. Enable it and choose the backend,
model, and execution mode:

```dotenv
DOCUMENT_OCR_ENABLED=true              # route scanned/no-text-layer PDFs to OCR (default: false)
DOCUMENT_OCR_PROVIDER=auto            # "auto" | "gateway" | "mistral" | "docling" | "none"
DOCUMENT_OCR_MODEL=mistral/mistral-ocr-latest  # provider-namespaced model id
```

- **`DOCUMENT_OCR_PROVIDER`** selects the backend: `gateway` posts to the Astrolabe
  Cloud model gateway's `POST /v1/ocr` (no provider keys in the pod; the gateway
  routes on the model's `<provider>/` prefix, so it serves Mistral, surya, etc.);
  `mistral` calls the Mistral OCR API directly (`MISTRAL_API_KEY`); `docling`
  posts scanned/no-text-layer PDFs to a self-hosted docling-serve instance
  (`DOCLING_API_URL`); `auto` prefers the gateway (if `EMBEDDING_GATEWAY_URL` is
  set) then direct Mistral (`auto` never selects docling — it needs an explicit
  self-hosted URL); `none` disables OCR.
- **`DOCUMENT_OCR_MODEL`** is the provider-namespaced model id — e.g.
  `mistral/mistral-ocr-latest` (Mistral) or `surya/surya-ocr-2` (surya, via the
  gateway). The gateway routes on the prefix; the direct Mistral backend strips it.
  (Ignored by the `docling` backend, which uses the docling-serve instance's own
  OCR engine.)

#### OCR for standalone images — `DOCUMENT_OCR_IMAGES`

```dotenv
DOCUMENT_OCR_IMAGES=true               # also OCR PNG/JPEG/WebP files (default: false)
```

With `DOCUMENT_OCR_ENABLED=true`, setting `DOCUMENT_OCR_IMAGES=true` makes the OCR
tier also read standalone `image/png`, `image/jpeg` and `image/webp` files
(screenshots, photos of documents) through the configured OCR backend, so a
tagged image is indexed as text like a scanned PDF (#1882). It does nothing while
`DOCUMENT_OCR_ENABLED` is off (a startup warning says so).

- **Cost:** every tagged image becomes one OCR call — billed per page by Mistral, or
  GPU time for surya. It is off by default for that reason; narrow
  `VECTOR_SYNC_INDEXABLE_MIME_TYPES` if only some folders should pay for it.
- **Priority:** OCR is the lowest-priority processor, so an image processor that
  is already configured (the images-only Docling processor, Tesseract, …) keeps
  handling images. The flag only covers images nothing else reads.
- **Per-tier deployments** (Postgres ingest queue): an image skips the
  `fast`/`structured` tiers and hops straight to the `ingest-ocr` queue (escalation
  reason `image`), so it runs where the GPU scales and where `DOCUMENT_OCR_MODE=batch`
  can defer its poll. The in-process pipeline OCRs it inline.
- Images carry no PDF text layer, so no highlight bounding boxes are stored for
  them; search results still cite the text.

#### Docling (docling-serve) — photographed / scanned / handwritten text

[docling](https://github.com/docling-project/docling) has notably stronger OCR
than `unstructured` for photographed, scanned and **handwritten** documents. The
MCP server talks to an external
[docling-serve](https://github.com/docling-project/docling-serve) instance over
HTTP — no ML dependencies are added to the server image. Run one via the
`docling` docker-compose profile (`docker compose --profile docling up -d`).

```dotenv
ENABLE_DOCLING=false                  # master switch for the docling touchpoints
DOCLING_API_URL=http://docling:5001   # docling-serve base URL (required)
DOCLING_TIMEOUT=120                   # INTERACTIVE image/force read timeout (nc_webdav_read_file); keep client-friendly
DOCLING_OCR_LANG=en,de                # engine-dependent codes (EasyOCR: en,de; Tesseract: eng,deu)
DOCLING_DO_OCR=true                   # run OCR (vs. text-layer extraction only)
DOCLING_PIPELINE=standard             # "standard" (classic OCR) | "vlm" (vision-language model)
DOCLING_VLM_PRESET=                   # VLM preset name when DOCLING_PIPELINE=vlm (unset = docling-serve default)
DOCUMENT_READ_TIMEOUT_SECONDS=        # opt-in cap on the interactive read parse; empty = disabled (see VLM note)
```

**Required configuration per use case** (`auto` never selects docling — it needs
an explicit self-hosted URL):

| Use case | Minimal env |
|---|---|
| Images auto-route to docling | `ENABLE_DOCLING=true` + `DOCLING_API_URL` |
| Scanned / no-text-layer PDFs auto-OCR via docling | `DOCUMENT_OCR_ENABLED=true` + `DOCUMENT_OCR_PROVIDER=docling` + `DOCLING_API_URL` |
| **VLM** for bulk PDF indexing (async, recommended) | scanned-PDF row + `DOCLING_PIPELINE=vlm` (+ `DOCLING_VLM_PRESET`) + raise `DOCUMENT_OCR_TIMEOUT_SECONDS` (e.g. 600–900) |
| **VLM** for interactive image reads | image row + `DOCLING_PIPELINE=vlm` (+ `DOCLING_VLM_PRESET`); expect long blocking — see the VLM note below |

The scanned-PDF row omits `ENABLE_DOCLING`: that path rides the
always-registered `ocr` tier rather than the standalone image processor. When it
runs during **indexing** it also needs `ENABLE_SEMANTIC_SEARCH=true`; on an
interactive `nc_webdav_read_file` it needs nothing further.

Docling plugs in at two points — it is an **OCR provider**, never a tier of its
own, so a PDF reaches it through the OCR tier and nowhere else:

- **Images (automatic).** With `ENABLE_DOCLING=true` + `DOCLING_API_URL` set,
  image files (`image/jpeg`, `image/png`, `image/tiff`, `image/bmp`, `image/gif`,
  `image/webp`) always route to docling — it registers at a higher priority than
  `unstructured`. `DOCLING_DO_OCR` toggles OCR on this image path only (the scanned-PDF
  OCR backend always OCRs). If `DOCLING_API_URL` is unset the processor is
  not registered, so a bare `ENABLE_DOCLING` never shadows other image processors
  with a dead endpoint.
- **Scanned PDFs (automatic).** Set `DOCUMENT_OCR_ENABLED=true` +
  `DOCUMENT_OCR_PROVIDER=docling`. PDFs whose text layer the tier-0 classifier
  finds missing/unusable escalate to the OCR tier and are transcribed by docling.
  Born-digital (text-layer) PDFs still use the cheap local `fast`/`structured`
  tiers — docling is only paid for genuine scans. This applies to both indexing
  and an interactive `nc_webdav_read_file`.

  For a text-layer PDF whose layer misses tables or figures, ask the read for
  `parse_document="markdown"`: the `structured` tier (pymupdf4llm) reconstructs
  table structure locally, without a docling round-trip. (Before 0.151.0 this was
  `force_processor="docling"`, which asked the caller to name an extraction
  engine it had no basis to choose.)

Office formats never route through docling for their text — docling is scoped
to the image/scan/handwriting use case here. `.pptx` has a native `python-pptx`
reader (ADR-036), and `.docx`/`.xlsx` native `python-docx`/`openpyxl` readers
(ADR-038); all three can optionally send the *pictures* they find to docling
for captioning — see
"Office picture captioning" below. OCR language codes are
engine-dependent: the docling-serve default engine (EasyOCR) uses two-letter
codes (`en,de`); a Tesseract-backed instance wants `eng,deu`. The synchronous
convert endpoint has an observed ~2 min practical ceiling (from our testing, not a
hard server-enforced limit), so a larger `DOCLING_TIMEOUT` (e.g. 300s for slow CPU
OCR) simply lets a slow conversion finish; very large scans are future work (async
submit/poll). See `docs/ADR-031-docling-document-parsing-backend.md`.

**VLM pipeline (opt-in).** docling-serve can also transcribe with a
vision-language model instead of classic OCR — often markedly better on messy
scans, handwriting and complex layouts. The pipeline is **client-selected**: set
`DOCLING_PIPELINE=vlm` and the docling client sends `pipeline=vlm` (plus
`DOCLING_VLM_PRESET`, if set, and a lean `image_export_mode=placeholder`) on
**both** the image and scanned-PDF touchpoints. Presets are defined by the
docling-serve instance (e.g. `glm_ocr` backed by a local Ollama), so the client
does not validate the name — an unknown preset surfaces as a docling error. Under
`vlm` the classic `DOCLING_DO_OCR`/`DOCLING_OCR_LANG` knobs are inert and not sent.
The default `standard` is byte-identical to the pre-VLM request, so leaving it
unset changes nothing. The chosen pipeline is recorded in
`parsing_metadata.docling_pipeline` while `parsing_method` stays `docling`.

**VLM is much slower than classic OCR (~90–200s/page), so where you run it
matters — and the two touchpoints have independent timeouts:**

- **Bulk indexing (recommended for VLM):** with `DOCUMENT_OCR_PROVIDER=docling`,
  scanned PDFs are transcribed on the **async ingest pipeline** (`mcp_role=worker`,
  the `ingest-ocr` queue) and written to the search index. That path uses
  **`DOCUMENT_OCR_TIMEOUT_SECONDS`** and never blocks a tool call — raise it freely
  (e.g. 600–900s) for VLM.
- **Interactive reads (`nc_webdav_read_file` on images):**
  these parse **synchronously** and block for up to **`DOCLING_TIMEOUT`**. Raising
  `DOCLING_TIMEOUT` for VLM directly lengthens that block, and MCP clients usually
  enforce a much shorter per-tool timeout (~30–60s) — so the client typically kills
  the call before docling responds and you see a client timeout, not the tool's
  base64 fallback. **Do not inflate `DOCLING_TIMEOUT` to force interactive VLM.**
  Images are interactive-only (the ingest scanner is PDF-only), so interactive VLM
  image reads inherently block.

**`DOCUMENT_READ_TIMEOUT_SECONDS` (opt-in cap).** Set it to bound the synchronous
parse inside `nc_webdav_read_file` (via `anyio.fail_after`), independent of
`DOCLING_TIMEOUT` and of the worker path: when the cap trips, the tool returns
base64 **fast** instead of hanging until the client times out. Default is empty
(disabled) — no behavior change for existing reads. Set a client-friendly bound
(e.g. 45–60s) if you want graceful fallback; leave it unset (and expect long calls)
if you deliberately want interactive VLM with a tolerant client. It never affects
the async ingest/worker path. See `docs/ADR-032-docling-vlm-pipeline.md`.

#### Legacy and ODF office formats via Collabora Online (opt-in)

`.doc`/`.xls`/`.ppt` and `.odt`/`.ods`/`.odp` have no pure-Python reader. Point
the server at a Collabora Online (coolwsd) instance, for example the one serving
Nextcloud Office, and these files are converted to OOXML by its stateless
`convert-to` API and read by the native `.docx`/`.xlsx`/`.pptx` readers (ADR-039):

```dotenv
COLLABORA_URL=http://collabora:9980   # coolwsd base URL; unset = these types are not claimed
COLLABORA_TIMEOUT_SECONDS=60          # per-file convert-to request timeout
```

coolwsd answers `convert-to` only for clients in its `net.post_allow` list. The
default list covers loopback and the private ranges (compose networks, cluster
pod CIDRs); a denied client gets HTTP 403. Check with
`curl $COLLABORA_URL/hosting/capabilities`, which reports
`"convert-to":{"available":true}` for an allowed client. For local development:
`docker compose --profile collabora up -d collabora` and
`COLLABORA_URL=http://collabora:9980`.

Outlook `.msg` needs none of this: it is read in-process.

#### Office picture captioning (opt-in)

The native OOXML readers (`.pptx`, ADR-036; `.docx`/`.xlsx`, ADR-038) extract
text/tables without docling. They can *additionally* send each raster picture
they find to the same docling-serve instance for a short caption, added as
`*Image: <caption>*` — under the slide for `.pptx`, right after the paragraph
holding the picture for `.docx`, and in a trailing `## Images` section for
`.xlsx`:

```dotenv
OFFICE_CAPTION_IMAGES=false          # explicit opt-in, on top of DOCLING_API_URL
OFFICE_CAPTION_MAX_IMAGES=8          # cap on docling round trips per file
OFFICE_CAPTION_TIMEOUT_SECONDS=15    # per-picture request timeout (independent of DOCLING_TIMEOUT)
```

These were `PPTX_CAPTION_*` in 0.193.0. The old names still apply, with a
deprecation warning, wherever the new name is left at its default.

Requires `DOCLING_API_URL` (does **not** require `ENABLE_DOCLING` — that flag
only gates the images-auto-select processor on the `find_processor` path,
a different touchpoint). `OFFICE_CAPTION_IMAGES` is its own explicit toggle
rather than riding the bare URL, for the same reason `DOCUMENT_OCR_PROVIDER`
needs its own selection: a deployment that only wants docling for scanned-PDF
OCR shouldn't start captioning every picture in every document for free.

Only *raster* picture shapes are captioned, and only above
`MIN_CAPTION_PICTURE_PX` (80px on either native axis) — small pictures are
treated as decorative (a logo, a bullet icon) and skipped. **Native vector
diagrams (SmartArt, freeform/connector shapes) are not pictures in the OOXML
sense and are not affected by this setting at all** — the readers have no
rendering engine to turn them into pixels, so they still produce no text. The
result's `parsing_metadata.pictures_found` / `.pictures_captioned`
report what was found/described, surfaced as a `parse_notes` entry on
`nc_webdav_read_file` whenever a document has pictures that were not (fully)
captioned. `DOCLING_PIPELINE=vlm` also affects captions (better descriptions,
much slower per picture — raise `OFFICE_CAPTION_TIMEOUT_SECONDS` accordingly).
See `docs/ADR-037-pptx-picture-captioning.md`.

#### OCR execution mode: synchronous vs batch (Deck #332)

The OCR tier has two execution modes, selected by `DOCUMENT_OCR_MODE`:

```dotenv
DOCUMENT_OCR_MODE=sync                 # "sync" (default) | "batch"
DOCUMENT_OCR_BATCH_POLL_SECONDS=120    # re-poll cadence for a batch job (default: 120)
```

- **`sync`** (default) — transcribe the document inline via the backend's
  synchronous path (`POST /v1/ocr` for the gateway, or the direct Mistral OCR
  API). The document is parsed in a single call.
- **`batch`** — submit the document to the **gateway's async Batch OCR** job
  (`POST /v1/ocr/batch`) and re-poll `GET /v1/ocr/batch/{job_id}` until it
  finishes. This trades latency (a batch job runs minutes–hours) for roughly
  **half the OCR cost**, so it suits large-corpus backfill rather than
  interactive ingest.

Batch mode is **opt-in and gateway-routed**: the embedding gateway is the
batching layer, so batch OCR always routes *through* the gateway's batch routes
(no provider keys in the pod). This is how batch works even when the chosen *sync*
backend is direct Mistral — we leverage the gateway to batch for backends that
have no native batch path from the pod. Because it needs a gateway, `DOCUMENT_OCR_MODE=batch`
**requires `EMBEDDING_GATEWAY_URL`**: the server rejects the combination at startup
rather than silently downgrading to synchronous OCR. Batch also requires the
Postgres ingest queue (the per-tier procrastinate workers); the in-process
(`INGEST_QUEUE=memory`) pipeline can't defer a poll, so use `DOCUMENT_OCR_MODE=sync`
there.

Mechanics: the OCR tier submits the job, records its id in the `batch_ocr_jobs`
app-DB table (keyed on the document + its etag), and raises a re-poll deferral so
procrastinate re-runs the tier after `DOCUMENT_OCR_BATCH_POLL_SECONDS` (or the
gateway's `Retry-After` when longer, so a large pending backlog can't storm it —
capped at an internal 1h ceiling, `_BATCH_POLL_MAX_DEFER_SECONDS`, or the poll
interval if that is set higher, so a malformed/absurd header can't stall a poll
unboundedly) —
releasing the worker slot between polls (a long batch never pins a worker or is
reclaimed as stalled). On completion the per-page markdown is indexed exactly like
the sync path. A pending job is polled **indefinitely**: once the gateway accepts a
document it owns the OCR lifecycle (Deck #523), so there is no worker-side give-up
deadline — a transient backend/GPU outage only delays completion, never fails the
document. Only a job-level failure (or a per-document error inside a succeeded job)
marks the document parse-failed. Each poll re-fetches + re-classifies the PDF (a known v1
inefficiency, bounded by the poll cadence); one batch job is submitted per
document (coalescing many documents per job is a planned follow-up).

#### Upgrade notes: OCR-tier consolidation

The two OCR rungs (`ocr-incluster` / `ocr-upstream`) were merged into one `ocr`
tier. When upgrading from a deployment that used the split tiers:

- **`DOCUMENT_OCR_INCLUSTER_ENABLED` / `DOCUMENT_OCR_INCLUSTER_MODEL` are removed.**
  Configure the single tier with `DOCUMENT_OCR_PROVIDER` + `DOCUMENT_OCR_MODEL`
  (the gateway routes on the model's `<provider>/` prefix, so surya is reached by
  setting e.g. `DOCUMENT_OCR_PROVIDER=gateway` + `DOCUMENT_OCR_MODEL=surya/surya-ocr-2`).
- **Dead-letter retry burst.** The dead-letter signature dropped its `ocric=`
  component, so a deployment that had `DOCUMENT_OCR_INCLUSTER_ENABLED=true` will see
  its signature change on upgrade and **automatically re-attempt** documents that
  were dead-lettered while the in-cluster rung was on. This is intended (those docs
  can OCR via the unified tier) but can produce a burst of OCR jobs on
  scanned-doc-heavy instances right after deploy — expect it and scale the OCR
  worker fleet accordingly.
- **Batch mode now fails loud instead of downgrading to sync.** `DOCUMENT_OCR_MODE=batch`
  requires the embedding gateway (rejected at startup without `EMBEDDING_GATEWAY_URL`)
  and the Postgres ingest queue. On the in-process (`INGEST_QUEUE=memory`) path —
  which can't defer a poll — batch raises at ingest time rather than silently
  transcribing synchronously; use `DOCUMENT_OCR_MODE=sync` there.
- **In-flight jobs are drained.** Jobs still parked on the old `ingest-ocr-incluster`
  / `ingest-ocr-upstream` queues during a rolling upgrade are processed by the new
  `ocr` worker and routed back to the single `ocr` tier — nothing is stranded.

### Redaction viewer (SAR plugin)

Redaction is the SAR plugin's MCP App view, `ui://sar/redaction-viewer.html`
(ADR-044 §7). It is served only when the plugin is available, i.e. with
`SAR_ENABLED=true`. A host that reads launch tools offers it as **Redact** on
PDFs, beside the core document viewer's **Open**, which only reads. The view
stages redactions (the model's `redact_text` proposals, boxes the user draws or
selected text), previews them, and saves a redacted **copy**; the original is
never changed.

Its **Find personal data** button (`sar_detect_personal_data`) runs the SAR
export's detector (ADR-040) over the PDF's text layer.

- **Page text goes to the gateway.** Names and addresses come from the gateway's
  `/v1/ner`, so every page's text is sent to it. Point `EMBEDDING_GATEWAY_URL` only
  at a gateway you trust with the documents' personal data. Emails, phone numbers,
  NI numbers and UK postcodes are matched locally.
- **Best-effort.** A scanned page with no text layer yields nothing, and dates of
  birth and staff/student IDs are not detected. The viewer says so next to the
  result; the user reviews every group before anything is saved.
- At most 5000 regions are staged, keeping or dropping each person/type group whole.

### Embedding Service Configuration

The server picks an embedding provider via auto-detection. Priority order
(see `nextcloud_mcp_server/providers/registry.py`):

1. **Bedrock** — if `AWS_REGION` or `BEDROCK_EMBEDDING_MODEL` is set
2. **OpenAI** — if `OPENAI_API_KEY` is set
3. **Mistral** — if `MISTRAL_API_KEY` is set
4. **Ollama** — if `OLLAMA_BASE_URL` is set
5. **Simple** — fallback when nothing else is configured

#### Ollama (Recommended for self-hosted)

Use a local Ollama instance for embeddings:

```dotenv
OLLAMA_BASE_URL=http://ollama:11434
OLLAMA_EMBEDDING_MODEL=nomic-embed-text  # Default model
OLLAMA_VERIFY_SSL=true                   # Verify SSL certificates
```

#### OpenAI

Hosted OpenAI embeddings (or any OpenAI-compatible API via `OPENAI_BASE_URL`):

```dotenv
OPENAI_API_KEY=sk-...
OPENAI_EMBEDDING_MODEL=text-embedding-3-small  # default
# OPENAI_BASE_URL=https://models.github.ai/inference  # optional
```

There is no dimension setting: the vector size is read from the model itself.
Known OpenAI models use a built-in lookup; any other model (a local
llama.cpp / LM Studio / vLLM endpoint behind `OPENAI_BASE_URL`) is probed with
a single test embedding at startup. The same applies to Ollama, Bedrock and
Mistral. The model must therefore be reachable when vector sync starts.

#### Mistral

Hosted Mistral embeddings. Requires a Mistral API key from
[console.mistral.ai](https://console.mistral.ai). Currently embeddings only
(no text generation).

```dotenv
MISTRAL_API_KEY=...
MISTRAL_EMBEDDING_MODEL=mistral-embed   # default; produces 1024-dim vectors
# MISTRAL_BASE_URL=https://api.mistral.ai  # optional override (proxies, on-prem)
```

Switching to or from Mistral forces a new Qdrant collection because the
collection name encodes the model (see "Qdrant Collection Naming" above).

#### Amazon Bedrock

Bedrock provides hosted embedding models (Titan, Cohere) and uses the AWS
credential chain (env vars, profiles, or IAM role):

```dotenv
AWS_REGION=us-east-1
BEDROCK_EMBEDDING_MODEL=amazon.titan-embed-text-v2:0
# AWS_ACCESS_KEY_ID / AWS_SECRET_ACCESS_KEY are optional — boto3 will use
# the standard credential chain if not set.
```

#### Simple Embedding Provider (Fallback)

If no provider env var is set, the server falls back to a simple deterministic
embedding provider for testing. This is **not suitable for production** as
its embeddings have no semantic meaning.

```dotenv
SIMPLE_EMBEDDING_DIMENSION=384  # optional; default 384
```

#### Matryoshka Truncation (`EMBEDDING_DIMENSIONS`)

Some embedding models are trained with Matryoshka Representation Learning (MRL):
information is front-loaded, so a **prefix** of the vector is itself a valid
embedding. Truncating cuts storage and vector RAM linearly — the dense-vector
footprint is `chunks × dimension × 4 bytes × HNSW overhead`, so 3072 → 512 is a
6× reduction.

`EMBEDDING_DIMENSIONS` requests a narrower output width from whichever provider
is active (OpenAI, Ollama, or the gateway). Unset (the default) leaves the model
at its full width.

```dotenv
OPENAI_EMBEDDING_MODEL=text-embedding-3-large
EMBEDDING_DIMENSIONS=512   # 3072 -> 512
```

**Only set this for a model documented as MRL-capable.** Nothing upstream
validates it: Ollama will truncate a non-MRL model (e.g.
`snowflake-arctic-embed:110m`) just as readily as an MRL one, with no error and
silent recall loss.

MRL-capable models: `text-embedding-3-small`/`-large`, `nomic-embed-text-v1.5`,
`Qwen3-Embedding-*`, `jina-embeddings-v3`, `snowflake-arctic-embed-v2`, and
`amazon.titan-embed-text-v2:0` (256/512/1024). Fixed-width — do **not** set this:
`mistral-embed`, `bge-m3`, `text-embedding-ada-002`, `snowflake-arctic-embed` v1.

Being MRL-capable is a property of the *model*; whether this server can request
it also depends on the provider. `EMBEDDING_DIMENSIONS` is wired through the
**OpenAI**, **Ollama** and **gateway** providers. The **Bedrock** provider does
not send it yet, so `amazon.titan-embed-text-v2:0` runs at full width when
reached directly through Bedrock (it can still be truncated when served via a
gateway that forwards the parameter).

Behaviour worth knowing:

- **The width is part of the collection identity.** The collection name and the
  stored `embedding_identity` become `{model}-{dimensions}`, so changing the
  width behaves exactly like changing the model: a new collection, and a dedup
  miss that forces a re-embed. Vectors at two widths are different lengths and
  cannot share a collection.
- **An endpoint that ignores the parameter is a startup error, not a silent
  fallback.** Some services accept `dimensions` and return the full width
  anyway — as the Astrolabe embedding gateway currently does on every backend
  path. The server refuses to continue rather than index at a width its
  collection name misreports. Unset `EMBEDDING_DIMENSIONS` to run at full width.
- Quality retention is model- and corpus-dependent. Published benchmarks
  (~98–99% at 512-of-1536) are measured on far smaller corpora than a
  production index; measure recall on your own data before narrowing.

#### Image Embeddings (`IMAGE_EMBEDDING_MODEL`) — in progress

> **Indexed, not yet searchable.** Tagged images are embedded at ingest
> ([ADR-042](ADR-042-image-embeddings.md) §5), but search does not query the
> `image` vector until the query step ships in a later release.
>
> **`IMAGE_SEARCH_SCORE_THRESHOLD` is required.** No validated per-model score
> floors ship yet. Without a floor the feature stays off and startup logs a
> warning saying so; that is expected, not a broken setup.

Image embeddings place images and text queries in one joint vector space, so a
text query can find a photo that contains no words. The image model is served
by **the same provider as text embeddings**, so the settings name no vendor:

```bash
IMAGE_EMBEDDING_MODEL=cohere.embed-v4:0   # model id on the active provider
IMAGE_EMBEDDING_DIMENSIONS=1024           # optional; must be a width the model supports
IMAGE_SEARCH_SCORE_THRESHOLD=0.3          # required; cosine floor for image hits
IMAGE_EMBEDDING_MAX_SOURCE_BYTES=52428800 # optional; larger files are skipped (default 50 MB)
```

The feature is enabled only once the provider **confirms** that the model
takes images, never from configuration alone. At startup the server decides,
once, whether the collection is ready for images, and logs every reason it is
not in a single line:

- the provider did not confirm the model (error);
- `IMAGE_SEARCH_SCORE_THRESHOLD` is not set (warning);
- the `image` vector could not be added, e.g. on a Qdrant server older than
  **1.18** (error; text search is unaffected, restart to retry);
- the collection's `image` vector has a different size than the model
  produces (error).

**What gets embedded.** Images in a `vector-index`-tagged folder whose type the
model accepts (and the worker can decode for downscaling) are discovered even
when no text processor reads them. `keyword-index` files are never embedded:
that tag opts out of paid embeddings. Each image is downscaled to the model's
pixel and byte limits, and an animated GIF/WebP is embedded from its first
frame. When `VECTOR_SYNC_INDEXABLE_MIME_TYPES` is set explicitly, list the image
types there too; an explicit list is taken as given. HEIC/HEIF is not supported.

**Skips and retries.** A file over `IMAGE_EMBEDDING_MAX_SOURCE_BYTES`, or one the
model rejects as unusable (corrupt, unsupported encoding), is skipped and not
retried until its content or the image model changes. If text was extracted
from it (e.g. by OCR), the text is still indexed. Any other failure, such as a
timeout or an unavailable provider, retries the whole document: its text and
image are written together or not at all.

**Cost.** Turning the feature on, or switching the image model, re-queues every
tagged hybrid image once, one paid embedding call per image. Tag a small folder
first to see the volume: `nc_get_vector_sync_status` and
`GET /api/v1/vector-sync/status` report `image_pending` (queued, not yet
paid for), `image_embedded` and `image_skipped`. A file whose only point is its
image counts in `indexed_documents`.

**Search.** `hybrid` search (the default) adds an image prefetch that embeds the
query into the image model's space, one extra embedding call per search, run
alongside the text one. Images scoring below `IMAGE_SEARCH_SCORE_THRESHOLD` are
dropped before fusion, so a query no image matches returns text only. Image
results carry `match: "image"` (`metadata.match` on the REST routes) and no
excerpt, so `rerank` leaves them in retrieval order after the scored rows.
`semantic`, `bm25`, `exact` and `fusion="dbsf"` stay text-only.
`GET /api/v1/status` reports `image_search: true` when this is active.

**Tuning the floor.** A floor set too high hides every image without an error.
Compare `mcp_image_search_hits_total` (image results returned, by model) with
`mcp_vector_sync_image_points` (images indexed): hits flat at zero across many
queries while images are indexed means the floor is too high. A hit counts only
when the image makes the returned page, so a low `limit` lowers it too.

Existing collections gain the `image` vector in place; notes and files are not
re-indexed. To switch to a model of a different width, delete the vector with
Qdrant's `delete_vector_name(<collection>, "image")` and restart.

| Provider | Image models |
|---|---|
| Amazon Bedrock | `amazon.titan-embed-image-v1` (PNG/JPEG; 256/384/1024) and `cohere.embed-v4:0` (PNG/JPEG/WebP/GIF; 256/512/1024/1536), optionally behind a cross-region inference profile such as `eu.cohere.embed-v4:0` |
| Embedding gateway (`EMBEDDING_PROVIDER=gateway`) | Any model the gateway advertises with `"image"` in `input_modalities` on `GET /v1/models` (e.g. `bedrock/amazon.titan-embed-image-v1`). Accepted MIME types, width and MRL widths come from that advertisement. If the catalogue is unreachable, the feature stays off. |
| OpenAI-compatible, Mistral, Ollama | Not supported; a configured model logs a warning and stays off |

**Data egress:** once indexing is wired, image bytes are sent to the
configured embedding upstream. Images leave the deployment unless that
provider is self-hosted.

### Document Chunking Configuration

The server chunks documents before embedding to handle documents larger than the embedding model's context window. Chunk size and overlap can be tuned based on your embedding model and content type.

#### Choosing Chunk Size

**Smaller chunks (1024-1536 characters)**:
- More precise matching
- Less context per chunk
- Better for finding specific information
- Higher storage requirements (more vectors)

**Larger chunks (3072-4096 characters)**:
- More context per chunk
- Less precise matching
- Better for understanding broader topics
- Lower storage requirements (fewer vectors)

**Default (2048 characters)**:
- Balanced approach suitable for most use cases
- Works well with typical note lengths
- Good compromise between precision and context

> For PDFs, `DOCUMENT_CHUNK_PAGE_AWARE` (default `true`) overrides this trade-off by chunking one page at a time — see the entry below.

#### Choosing Overlap

Overlap preserves context across chunk boundaries. Recommended settings:

- **10-20% of chunk size** (e.g., 200-400 characters for 2048-character chunks)
- **Too small** (<10%): May lose context at boundaries
- **Too large** (>20%): Redundant storage, diminishing returns

**Examples**:
```dotenv
# Precise matching for short notes
DOCUMENT_CHUNK_SIZE=1024
DOCUMENT_CHUNK_OVERLAP=100

# Default balanced configuration
DOCUMENT_CHUNK_SIZE=2048
DOCUMENT_CHUNK_OVERLAP=200

# More context for long documents
DOCUMENT_CHUNK_SIZE=4096
DOCUMENT_CHUNK_OVERLAP=400
```

**Important**: Changing chunk size requires re-embedding all documents. The collection naming strategy (see "Qdrant Collection Naming" above) helps manage this by creating separate collections for different configurations.

### Verify-on-Read Latency Budget

Every semantic search request runs an access-control verification pass over its
results before returning them, to filter out documents the user can no longer
access (deleted, unshared, permissions changed). See
[ADR-019](ADR-019-verify-on-read-for-semantic-search.md) for the full design.

This adds Nextcloud round-trips to the search path that operators should be
aware of:

- **Per-search cost**: one Nextcloud round-trip per *unique* `(doc_id, doc_type)`
  in the result set — except `file` and `news_item`, which each batch into a
  single call per search regardless of how many results they contribute (see
  the Files and News caveats below). Chunking means a 10-result page typically
  references 3-5 unique documents, so verification adds 3-5 round-trips. With
  the default 20-way concurrency this is one parallel batch — usually under
  100 ms on a healthy connection.
- **Concurrency**: all verifications of a search fan out under a shared
  semaphore, which also limits the evictions of the documents it dropped.
  Tunable via the `VERIFICATION_CONCURRENCY` env var (settings field
  `verification_concurrency`, default 20) — lower it if your Nextcloud
  backend struggles with the parallel fan-out, or raise it on a healthy
  connection to speed up large result pages.
- **News API caveat**: the News app has no per-item endpoint, so the news
  verifier issues a single `news.get_items(batch_size=-1, get_read=True)` call
  per search that contains any news result, then intersects locally. The
  payload is **unbounded** — for users with very large feed backlogs this can
  dominate verification latency. As a rough guide on a healthy LAN connection:
  a typical purged backlog (1k–5k items) returns in ~200–500 ms; very large
  backlogs (>20k items) can exceed 2 s and become the dominant cost of any
  search that surfaces news results. Disabling News in the indexer or running
  with a smaller backlog mitigates this; per-item paginated verification is
  tracked as a future improvement.
- **Files caveat**: `file` results are gated on current **index-tag
  membership** (`VECTOR_SYNC_TAG` / `VECTOR_SYNC_KEYWORD_TAG`), not bare access.
  A file counts as tagged if it carries the tag itself or sits under a tagged
  folder. For each search that contains a file result, the verifier issues one
  tag REPORT per index tag (directly-tagged items only, no folder walk) plus one
  batched SEARCH-by-fileid for the results that are not directly tagged. It
  then matches those results against the tagged folders by path. Its cost
  therefore follows the result page, not the size of the tagged corpus. This
  matches what the scanner indexes, so a file removed from the tag (or deleted,
  unshared, or moved under an excluded folder) drops out of results immediately
  rather than waiting for the scanner sweep. The `EXCLUDED_TAGS` lookup (run
  only when some file survives) fans out ~2 WebDAV calls (1 PROPFIND + 1
  REPORT) *per excluded tag*, concurrently, while holding a single verification
  slot. A deployment with a long `EXCLUDED_TAGS` list may want to **lower
  `VERIFICATION_CONCURRENCY`** so that fan-out does not overwhelm the backend.
  While `EXCLUDED_TAGS` or `ALLOWED_TAGS` is set, verifying a search with a
  surviving `file` result also applies
  [Collectives tags](#collectives-pages): it lists the user's collectives,
  then each collective's pages, plus one tag-list request per collective with
  tagged pages, all inside the same verification slot. This happens whether or
  not any result is a Collectives page, once per search in either mode, and
  nothing is cached across searches.
- **Shared files**: a file an owner tagged and shared with the searcher only
  survives verification if the owner's tag is user-visible (access level
  `public` or `restricted`) and so surfaces in the *searcher's* tag REPORT.
  The MCP server's own tag-creation path (`WebDAVClient.get_or_create_tag`)
  defaults to `user_visible=True`, so tags it creates are fine. **Migration
  caveat**: if the `vector-index` tag was created some other way — manually
  via `occ tag:add vector-index invisible`, or in a deployment predating this
  release — it may be `invisible` (the Nextcloud default for system-managed
  tags). In that case an owner's tag will **not** surface in a recipient's
  systemtag REPORT, so every shared-file result is *silently dropped* for
  recipients after upgrading — no error, just a narrower result set. Check the
  tag's access level (Administration → *Collaborative tags*, or
  `occ tag:list`) and, if it is `invisible`, change it with
  `occ tag:edit --access=public --color="" <id>` so shared search keeps
  working (`--color=""` works around a known `tag:edit` issue and clears the
  tag's color).
- **Eviction**: when verification finds a definitive miss (a 404 / 403, or — for
  files — absence from the tag set), the corresponding Qdrant points are deleted
  in the background on a lifespan-owned task group — fire-and-forget, does
  **not** block the search response. Eviction failures are logged but never
  propagated; the next query will re-verify and re-attempt (self-healing).
- **Failure modes**: when access cannot be checked (5xx, 401, network, a failed
  file tag REPORT), the caller's own documents stay visible. Documents that
  belong to or were indexed by someone else are withheld until a later search can
  check them, so shared results can be missing during a Nextcloud outage. Nothing
  is evicted for a failed check; only *definitive* misses (404 / 403, or a file no
  longer in the tag set) are dropped and evicted.

If eviction ever needs to be disabled (debugging, benchmarking), the
`evict_on_missing=False` keyword argument on `verify_search_results()` skips
the Qdrant deletes without changing what is returned to the caller. **This
is a developer/test flag, not an operator knob — it has no env-var
equivalent.** Operators who need a runtime toggle should open an issue.

### Environment Variables Reference

| Variable | Required | Default | Description |
|----------|----------|---------|-------------|
| `ENABLE_SEMANTIC_SEARCH` | ⚠️ Optional | `false` | Enable semantic search with background indexing (replaces `VECTOR_SYNC_ENABLED`) |
| `VECTOR_SYNC_TAG` | ⚠️ Optional | `vector-index` | Nextcloud tag marking files for **hybrid** (dense + BM25 sparse) indexing (ADR-031) |
| `VECTOR_SYNC_KEYWORD_TAG` | ⚠️ Optional | `keyword-index` | Nextcloud tag marking files for **keyword-only** (BM25 sparse) indexing into the same collection; on by default, set empty to disable. Hybrid wins if a file carries both tags (ADR-031) |
| `BM25_LANGUAGES` | ⚠️ Optional | `english` | Comma-separated languages for BM25 stemming and stopwords, at most one per script (e.g. `russian,english`). Changing it requires a re-index; see [BM25 languages](#bm25-languages-stemming-and-stopwords) |
| `VECTOR_SYNC_INDEXABLE_MIME_TYPES` | ⚠️ Optional | *(unset)*: every type a registered processor reads | Comma-separated MIME types that tagged-file discovery will enqueue. Unset, it is every type an enabled processor can read (PDF, `.docx`/`.xlsx`/`.pptx`, `.msg`, plain text, Markdown, CSV, plus ODF and legacy Office with `COLLABORA_URL` and whatever an optional processor claims), so enabling a processor opts its types in. Set it to narrow that, e.g. `application/pdf` for PDF only; set it empty to index no files. See "Which file types get indexed" above. |
| `QDRANT_URL` | ⚠️ Optional | - | Qdrant service URL (network mode) - mutually exclusive with `QDRANT_LOCATION` |
| `QDRANT_LOCATION` | ⚠️ Optional | `:memory:` | Local Qdrant path (`:memory:` or `/path/to/data`) - mutually exclusive with `QDRANT_URL` |
| `QDRANT_API_KEY` | ⚠️ Optional | - | Qdrant API key (network mode only) |
| `QDRANT_COLLECTION` | ⚠️ Optional | Auto-generated | Qdrant collection name |
| `QDRANT_INIT_MAX_ATTEMPTS` | ⚠️ Optional | `30` | Attempts for the startup Qdrant-collection init. Transient connection failures (Qdrant briefly unreachable during a rolling deploy) are retried with capped exponential backoff + jitter instead of crashlooping with a full traceback; genuine errors (auth/config, e.g. a 4xx) fail immediately. Set to `1` to restore fail-fast. |
| `QDRANT_INIT_BACKOFF_BASE` | ⚠️ Optional | `1.0` | Base delay (seconds) for the first Qdrant-init retry; subsequent retries grow exponentially (`base * 2**n`) with full jitter. |
| `QDRANT_INIT_BACKOFF_MAX` | ⚠️ Optional | `10.0` | Per-retry cap (seconds) for the Qdrant-init backoff. Size your k8s `startupProbe` accordingly (worst case ≈ `max_attempts × backoff_max` of waiting on a persistently-down Qdrant before startup finally fails). |
| `VECTOR_SYNC_SCAN_INTERVAL` | ⚠️ Optional | `300` | Document scan interval (seconds) |
| `VECTOR_SCAN_PLACEHOLDER_GROUP_SIZE` | ⚠️ Optional | `100` | The scanner writes placeholders in groups, one store call (one commit on Lance) per group; a group is written once it holds this many documents. Positive integer. Applies to every `VECTOR_BACKEND`. |
| `VECTOR_SCAN_PLACEHOLDER_MAX_WAIT_SECONDS` | ⚠️ Optional | `5` | A placeholder group is also written once its oldest document has waited this many seconds, also while the scan waits for Nextcloud, and always at the end of a document type's scan or before a delete task. Its tasks are queued after the write. Positive number; fractions allowed. |
| `VECTOR_SYNC_EMPTY_DISCOVERY_DELETE_THRESHOLD` | ⚠️ Optional | `3` | Fail-safe against a flaky/empty tag-discovery read. A scan deletes indexed points whose files a tag-discovery no longer returns; if a Nextcloud intermittently answers the systemtag `REPORT` with an empty result, that would wrongly purge (then re-index) the whole corpus each cycle. This is the number of **consecutive** scan cycles an index mode's discovery must return zero, or fewer than half of the points Qdrant holds for it (a partial read, e.g. one tagged folder's walk failing), before deletions for that mode are believed — a transient empty deletes nothing; a sustained empty or partial read (a genuine bulk untag) still deletes once the streak is reached. Worst-case deletion latency for a real mass-untag ≈ `(threshold-1) × VECTOR_SYNC_SCAN_INTERVAL + 1.5 × VECTOR_SYNC_SCAN_INTERVAL`. Set `≤1` to restore immediate deletion. |
| `VECTOR_SYNC_PROCESSOR_WORKERS` | ⚠️ Optional | `3` | Concurrent indexing workers |
| `VECTOR_SYNC_MAX_INDEX_FAILURES` | ⚠️ Optional | `5` | Consecutive failed **index** attempts before a document is dead-lettered instead of re-queued by the next scan (GH #1345). A hard *parse* failure at the deepest tier is terminal on its first attempt; an embedding / Qdrant / transport failure is treated as transient at first, so parking it takes this many rounds — otherwise a backend outage would drop every in-flight document. The count is per content-version (`etag` + escalation-tier signature) and is cleared by a successful index, so it bounds only *persistent* failure. Each attempt already costs the in-process retries, so the default spans roughly 5 scan cycles. Must be `>= 1`; `1` parks on the first exhausted-retry round. |
| `VECTOR_SYNC_FAST_CONCURRENCY` | ⚠️ Optional | unset | Per-tier override for the **fast** ingest worker's concurrency. Unset inherits `VECTOR_SYNC_PROCESSOR_WORKERS`. Must be `>= 1` when set. Resolution precedence: the worker `--concurrency` flag > this tier override > `VECTOR_SYNC_PROCESSOR_WORKERS`. |
| `VECTOR_SYNC_STRUCTURED_CONCURRENCY` | ⚠️ Optional | unset | Per-tier override for the **structured** ingest worker's concurrency. Unset inherits `VECTOR_SYNC_PROCESSOR_WORKERS`. Must be `>= 1` when set. Same precedence as `VECTOR_SYNC_FAST_CONCURRENCY`. |
| `EMBEDDING_EXTRA_CONCURRENT_REQUESTS` | ⚠️ Optional | unset (4; Ollama 0) | Extra concurrent embedding requests per process on the indexing path, on top of each document's own request, shared by all documents. A document never waits for a slot. Unset: 4 for OpenAI-compatible, gateway and Mistral, 0 for Ollama; an explicit value applies to all of them; 0 = one request at a time per document. Upper bound per process: documents embedding at once + this value. Search queries do not count toward it. Per process and replica; needs a restart. Must be `>= 0`. Memory: see [Concurrent embedding requests per document](#concurrent-embedding-requests-per-document). |
| `VECTOR_SYNC_QUEUE_MAX_SIZE` | ⚠️ Optional | `10000` | Max queued documents |
| `OLLAMA_BASE_URL` | ⚠️ Optional | - | Ollama API endpoint for embeddings |
| `OLLAMA_EMBED_MAX_BATCH_CHARS` | ⚠️ Optional | `16000` | Character budget for one `/api/embed` request. Ollama embeds a batch serially, so a request's wall clock tracks the batch's **total text**, not its item count — a fixed 32-item batch carried up to ~65k chars at the default `DOCUMENT_CHUNK_SIZE` and could not complete inside the read timeout on a CPU-only instance (GH #1345). Lower it if large documents still time out; raise it on a GPU instance to cut request overhead. The 32-item cap still applies as a second bound (Ollama issue #6262 reports quality degradation above it). A single chunk larger than this budget is sent on its own rather than split. |
| `OLLAMA_EMBED_TIMEOUT` | ⚠️ Optional | `120` | Request timeout (seconds) for `/api/embed` — applied to the read, write and pool phases alike (the connect timeout stays at 5s), matching the previously-hardcoded `httpx.Timeout(120, connect=5)`. Prefer lowering `OLLAMA_EMBED_MAX_BATCH_CHARS` over raising this: a longer timeout makes a slow document block an ingest worker for longer, whereas a smaller batch makes each request cheaper. Note a timed-out request is retried (up to 5 attempts, 2s→60s backoff, like the other embedding providers), so this bounds one attempt, not the total. Must be `>= 1`. |
| `OLLAMA_EMBEDDING_MODEL` | ⚠️ Optional | `nomic-embed-text` | Embedding model to use |
| `OLLAMA_GENERATION_MODEL` | ⚠️ Optional | - | Ollama model for text generation |
| `OLLAMA_VERIFY_SSL` | ⚠️ Optional | `true` | Verify SSL certificates |
| `OPENAI_API_KEY` | ⚠️ Optional | - | OpenAI API key (selects OpenAI provider) |
| `OPENAI_BASE_URL` | ⚠️ Optional | - | OpenAI base URL override (for compatible APIs) |
| `OPENAI_EMBEDDING_MODEL` | ⚠️ Optional | `text-embedding-3-small` | OpenAI embedding model |
| `OPENAI_GENERATION_MODEL` | ⚠️ Optional | - | OpenAI model for text generation |
| `MISTRAL_API_KEY` | ⚠️ Optional | - | Mistral API key (selects Mistral provider) |
| `MISTRAL_EMBEDDING_MODEL` | ⚠️ Optional | `mistral-embed` | Mistral embedding model (1024-dim) |
| `MISTRAL_BASE_URL` | ⚠️ Optional | - | Mistral base URL override (proxies, on-prem) |
| `AWS_REGION` | ⚠️ Optional | - | AWS region (selects Bedrock provider) |
| `AWS_ACCESS_KEY_ID` | ⚠️ Optional | - | AWS access key (boto3 credential chain fallback) |
| `AWS_SECRET_ACCESS_KEY` | ⚠️ Optional | - | AWS secret key (boto3 credential chain fallback) |
| `BEDROCK_EMBEDDING_MODEL` | ⚠️ Optional | - | Bedrock embedding model ID |
| `BEDROCK_GENERATION_MODEL` | ⚠️ Optional | - | Bedrock generation model ID |
| `SIMPLE_EMBEDDING_DIMENSION` | ⚠️ Optional | `384` | Dimension for the fallback Simple provider |
| `IMAGE_EMBEDDING_MODEL` | ⚠️ Optional | - | Image embedding model id on the active provider (ADR-042). Unset = image embeddings off. Enabled only once the provider confirms the model takes images. See *Image Embeddings* above. |
| `IMAGE_EMBEDDING_DIMENSIONS` | ⚠️ Optional | - | Output width for the image model, if it supports truncation. Must be one of the model's supported widths, or the feature stays off. |
| `IMAGE_SEARCH_SCORE_THRESHOLD` | ⚠️ Optional | - | Cosine score floor for image hits, within [-1, 1]. Required for image embeddings to turn on (no default floors ship yet). |
| `IMAGE_EMBEDDING_MAX_SOURCE_BYTES` | ⚠️ Optional | `52428800` | Image files larger than this many bytes are skipped, not embedded (ADR-042 §5). |
| `EMBEDDING_DIMENSIONS` | ⚠️ Optional | - | Matryoshka output width requested from the active embedding provider (OpenAI/Ollama/gateway). Unset = the model's full width. Only valid for MRL-trained models — nothing upstream validates this, and truncating a non-MRL model silently degrades recall. The width joins the collection name and embedding identity, so changing it forces a new collection and a re-embed; an endpoint that ignores the parameter fails at startup rather than indexing at the wrong width. See *Matryoshka Truncation* above. |
| `DOCUMENT_CHUNK_SIZE` | ⚠️ Optional | `2048` | Characters per chunk for document embedding |
| `DOCUMENT_CHUNK_OVERLAP` | ⚠️ Optional | `200` | Overlapping characters between chunks (must be < chunk size) |
| `DOCUMENT_CHUNK_PAGE_AWARE` | ⚠️ Optional | `true` | Split PDFs on page boundaries first (one chunk per page; oversized pages split within the page). Exact page numbers, clean snippets, and a predictable ~1 chunk/page when chunk size ≥ the largest page. Set `false` for the legacy char-based path. |
| `DOCUMENT_CHUNK_PAGE_PACK` | ⚠️ Optional | `false` | Greedy page-packing (requires page-aware): merge consecutive sub-budget PDF pages into one chunk (page-range citation via `page_number`/`page_end`) instead of one-per-page. Cuts dense-vector density on lean-page/born-digital PDFs. Enabling it re-scales density fleet-wide — re-calibrate the storage rate first (Deck #636/#626). |
| `CHUNKING_CONFIG_VERSION` | ⚠️ Optional | `1` | Chunker config generation stamped on the collection sentinel. Bump on any chunker behaviour change (size, overlap, page-aware, page-pack) so the pricing density reference can't silently go stale. |
| `VECTOR_SEARCH_RRF_K` | ⚠️ Optional | `60` | Ranking constant for Reciprocal Rank Fusion in hybrid search: the fused score is `1/(rank + k)`, summed across the dense and sparse prefetches. Must be `>= 1`. Lower values make a single retriever's top hit dominate (Qdrant's own default of `2` lets a rank-0 hit from one retriever outrank a rank-3 hit both agree on); `60` is the standard value and makes cross-retriever agreement decide the ordering. Applies only when `fusion="rrf"` — DBSF has no such constant. Note the resulting scores are small (~`2/k`) and are a rank artifact, not a relevance percentage, so don't use them as an absolute `score_threshold` — use the `relevance` field and the `min_relevance` request parameter instead (ADR-034), which map every result onto a stable `[0, 1]` regardless of `k`, fusion or reranker. |
| `SEARCH_EMBEDDING_TIMEOUT_SECONDS` | ⚠️ Optional | `10.0` | How long a search waits for its query embedding. On expiry, or on an embedding error, the search fails fast: `POST /api/v1/search` and `/api/v1/vector-viz/search` return `503` with `code: "embedding_unavailable"`, and `nc_semantic_search` returns an error saying so. Keyword search (`algorithm: "bm25"`) never embeds the query and keeps working. The embedding provider's own timeout and retries are sized for ingest and are not used by search. Hitting the limit cancels the provider call, including any retries in progress. The gateway may still finish the abandoned request, which costs a little backend work but delays no other request. Must be `> 0`. |
| `SEARCH_RERANK_ENABLED` | ⚠️ Optional | `false` | Enable the optional cross-encoder rerank stage. When enabled, callers may pass `rerank: true` to `POST /api/v1/search`, `POST /api/v1/vector-viz/search`, or the `nc_semantic_search` tool to have retrieved candidates re-scored against the query before being returned — generally the largest available improvement to result ordering. Requires a rerank endpoint: `SEARCH_RERANK_URL` **or** `EMBEDDING_GATEWAY_URL` (startup fails with neither). Off by default: it adds an upstream round-trip to every search, and what that costs depends on how the reranker is deployed. Measure on your own deployment before enabling it broadly. Servers advertise this as `rerank_available` on `GET /api/v1/status` so clients can gate their UI instead of probing. See [docs/reranking.md](reranking.md) for self-hosting setup. |
| `SEARCH_RERANK_URL` | ⚠️ Optional | - | **Full URL** of a Cohere-protocol rerank endpoint — path included, nothing is appended or normalised. Backends disagree on the path and a wrong guess degrades silently to retrieval order, so it is spelled out: Infinity `http://infinity:7997/rerank`, vLLM `http://vllm:8000/v1/rerank`, Cohere `https://api.cohere.com/v2/rerank`. Unset = derive it from `EMBEDDING_GATEWAY_URL` (`<gateway>/v1/rerank`), which is what existing gateway deployments do. Set it to rerank **without** an embedding gateway — the self-hosting path, since Ollama serves no rerank models at all. Setting it also means the gateway's M2M OIDC token is never sent to that host; use `SEARCH_RERANK_API_KEY` for its auth. |
| `SEARCH_RERANK_API_KEY` | ⚠️ Optional | - | Static bearer token for `SEARCH_RERANK_URL` (a Cohere API key, an Infinity `--api-key`). Sent as `Authorization: Bearer <value>`. Takes precedence over the gateway's M2M credentials when both are present. Unset = no `Authorization` header, which is correct for a local Infinity/vLLM on a private network. |
| `SEARCH_RERANK_MODEL` | ⚠️ Optional | `local/BAAI/bge-reranker-v2-m3` | Rerank model, addressed the way the configured endpoint expects. **Against the embedding gateway the `<provider>/` prefix is required** — the gateway splits on the FIRST slash to pick a backend, so a bare `BAAI/bge-reranker-v2-m3` resolves to a provider named `BAAI` and 503s (the search then degrades to retrieval order with `reranked: false`, which looks like "reranking does nothing" rather than an error); `local/` selects a self-hosted cross-encoder, `bedrock/` or `openrouter/` a hosted one. **Against a direct `SEARCH_RERANK_URL` there is no such routing** — use the bare model id the server serves, e.g. `BAAI/bge-reranker-v2-m3` for Infinity/vLLM or `rerank-v3.5` for Cohere. The relevance calibration (ADR-034) strips the known provider prefixes (`local/`, `bedrock/`, `openrouter/`, `mistral/`, `vllm/`), so both spellings map to the same curve. |
| `SEARCH_RERANK_POOL_SIZE` | ⚠️ Optional | `200` | Candidates handed to the reranker. Reranking can only reorder what retrieval supplied, so this depth — not the caller's `limit` — bounds how much it can improve; reranking only the rows a normal search returns captures little of the available gain. Treat as a ceiling rather than a starting point: under `granularity="document"` the grouped prefetch is bounded, and requesting more groups than it can fill makes Qdrant reorder the head of the result set before the reranker sees it. Never drops below the request's own over-fetch. Must be `>= 1`. |
| `SEARCH_RERANK_TIMEOUT_SECONDS` | ⚠️ Optional | `30.0` | Per-request rerank timeout. Generous headroom rather than a target — on expiry the search returns retrieval ordering with `reranked: false` rather than failing. Must be `> 0`. |
| `SEARCH_RERANK_MAX_CONCURRENCY` | ⚠️ Optional | `1` | Concurrent rerank calls in flight, process-wide. Bounds how many rerank requests this process keeps in flight against the reranker, so a burst of searches cannot queue unbounded work on a service that may also serve this server's embedding traffic and other callers. A client-side courtesy rather than a throughput control — raise it if yours has headroom, which a CPU cross-encoder almost certainly does not. Must be `>= 1`. |
| `SAR_ENABLED` | ⚠️ Optional | `false` | Serve subject access requests and redacted export (ADR-040): the `sar_request_*` tools and their page, which a host such as Astrolabe offers in its menu, and the `sar.read`/`sar.write` scopes. See [subject-access-requests.md](subject-access-requests.md). Opt-in per deployment. **Needs the SAR plugin installed**: the published image includes it, and an image you build needs `PLUGINS="sar"` (see installation.md). Without the plugin, for example with a `pip` install, the setting does nothing. Requires semantic search (`ENABLE_SEMANTIC_SEARCH`) and `EMBEDDING_GATEWAY_URL`; the server refuses to start with it set and either missing. |
| `EXACT_MATCH_INDEX_ENABLED` | ⚠️ Optional | `true` | Build a TEXT payload index (word tokenizer, lowercased, phrase matching) on chunk text (`excerpt`) for `algorithm: "exact"` on `POST /api/v1/search`: every document containing the query as a phrase, unranked, with a true `total_found`. This is how a subject access request finds every document that mentions the subject. Created in the background at startup (not awaited). The index is kept **on disk** and paged in on demand: it costs disk (about 3.8 kB per chunk in a benchmark of 500,000 generated chunks), little resident memory (about 0.2 kB per chunk there, against about 4 kB held in memory), and a slower exact search, mostly the first one after a restart, which reads from disk (2.5 s against 2.1 s in memory in that run; later searches 0.75 s against 0.45 s). With it off, exact searches still work by scanning, more slowly, except on Qdrant in strict mode, which refuses a filter on an unindexed field. Phrase matching needs **Qdrant 1.15 or later** (the bundled compose stack runs 1.21); on an older server the index is not created and exact searches fail. |
| `NER_MODEL` | ⚠️ Optional | `local/urchade/gliner_multi_pii-v1` | Name-detection model for SAR export redaction and the redaction viewer's "Find personal data" (ADR-040), addressed the gateway way (`<provider>/<model>`). Names are detected by the embedding gateway's `POST /v1/ner`, so SAR export needs `EMBEDDING_GATEWAY_URL`. |
| `NER_TIMEOUT_SECONDS` | ⚠️ Optional | `120` | Per-request NER budget. Export runs in the background, so this only has to cover one batch on the slowest backend. A document whose detection fails is reported as failed in the archive, never exported unredacted. |
| `NER_BATCH_SIZE` | ⚠️ Optional | `8` | Texts (up to 2,000 characters each) per `/v1/ner` request. Keep it small on a CPU backend, which must finish a batch inside the gateway's own upstream timeout; raise it (e.g. `32`) on a GPU. Must be `>= 1`. |
| `NER_THRESHOLD` | ⚠️ Optional | `0.5` | Minimum model confidence, in `(0, 1]`, for a span to count as a person name. Lower it to raise recall; the cost is over-redaction, which is the safe direction for a disclosure. |

**Recovering a payload index** that startup reports as wrong (a wrong schema
type, or `excerpt` without phrase matching): startup never replaces an existing
index, so drop it and restart. The next startup creates it as it should be.

```bash
curl -X DELETE "$QDRANT_URL/collections/<collection>/index/<field>" \
  -H "api-key: $QDRANT_API_KEY"
```

Until it is rebuilt, filters on that field scan (or, on Qdrant in strict mode,
are refused); `excerpt` is rebuilt in the background.
Dropping the index means a full rebuild; as an upper bound, building `excerpt`
from scratch over 500,000 generated chunks took about 31 s on disk. Until then
the field has no index, and a first exact search scanned for over a minute in
that benchmark.

**An `excerpt` index kept in memory** (created by earlier releases) is moved to
disk automatically. At startup the server logs, once per collection, the WARNING
`Text index on 'excerpt' in '<collection>' is kept in memory; moving it to disk
in the background`, and sends one `create_payload_index` call with
`on_disk: true`. The old index is not dropped first. On Qdrant 1.18.2 to 1.21
this is an in-place transition: sealed segments reload their index files on
disk, and only the small appendable segments rebuild from payload. Exact
searches return the same results throughout and are not refused, even in strict
mode; an appendable segment scans its points until its rebuild ends, so they
may be slower meanwhile. How long the switch takes is not measured; it is at
most a full build (see above). On Qdrant older than 1.18 the switch may rebuild
the whole index instead (unverified). If the call fails, a WARNING says the
index stays in memory, and the next start retries. Repeating the call, for
example from several workers, does nothing once the index is on disk. An index
with `memory` set explicitly is left as it is (one INFO line).

**Moving the index back to memory** is manual: reverting to an earlier release
does **not** move existing indexes back, since earlier releases do not look at
where the index is kept. Send the same index definition with `on_disk: false`
for each collection (also an in-place transition on Qdrant 1.18.2 to 1.21):

```bash
curl -X PUT "$QDRANT_URL/collections/<collection>/index?wait=false" \
  -H "api-key: $QDRANT_API_KEY" -H "Content-Type: application/json" \
  -d '{"field_name": "excerpt", "field_schema": {"type": "text",
       "tokenizer": "word", "lowercase": true, "phrase_matching": true,
       "on_disk": false}}'
```

Note that releases with the on-disk index move it back to disk at their next
start.

**Deprecated variables (still functional):**
- `VECTOR_SYNC_ENABLED` - Use `ENABLE_SEMANTIC_SEARCH` instead (will be removed in v1.0.0)

### Docker Compose Example

Enable network mode Qdrant with docker-compose:

```yaml
services:
  mcp:
    environment:
      - QDRANT_URL=http://qdrant:6333
      - ENABLE_SEMANTIC_SEARCH=true

  qdrant:
    image: qdrant/qdrant:latest
    ports:
      - 127.0.0.1:6333:6333
    volumes:
      - qdrant-data:/qdrant/storage
    profiles:
      - qdrant  # Optional service

volumes:
  qdrant-data:
```

Start with Qdrant service:
```bash
docker-compose --profile qdrant up
```

Or use default in-memory mode (no `--profile` needed):
```bash
docker-compose up
```

---

## Decomposition Hook Points (Optional, Advanced)

The server can optionally offload embeddings to an external gateway and split
ingest into a separate scale-to-zero worker process (Deck #183). These are
**opt-in**; every default reproduces the in-process monolith behavior, so
self-hosters can ignore this section.

```bash
# Embeddings via an OpenAI-compatible gateway (else: autodetect — see above)
EMBEDDING_PROVIDER=gateway
EMBEDDING_GATEWAY_URL=https://embedding-gateway.internal
# Gateway M2M OIDC client (its own realm; leave unset to call it unauthenticated)
EMBEDDING_GATEWAY_TOKEN_URL=...
EMBEDDING_GATEWAY_CLIENT_ID=...
EMBEDDING_GATEWAY_CLIENT_SECRET=...
# ...or a bearer read from a file on every request (Kubernetes projected
# ServiceAccount token, audience astrolabe-gateway). Mutually exclusive with
# the three settings above. A missing, unreadable or empty file fails each
# gateway call (logged with the path); it never falls back to unauthenticated,
# so mount the volume in the same change that sets this variable.
EMBEDDING_GATEWAY_TOKEN_FILE=/var/run/secrets/astrolabe-gateway/token

# Ingest queue backend. Default (unset) is "memory" — the in-process anyio
# queue — *regardless of DATABASE_URL*. procrastinate is strictly opt-in: set
# INGEST_QUEUE=postgres to split ingest into a separate worker (requires a
# PostgreSQL DATABASE_URL). A Postgres DATABASE_URL alone never enables it.
INGEST_QUEUE=postgres         # memory | postgres
# Process role (informational; the worker is launched via the `worker` command):
MCP_ROLE=all                  # api | worker | all (default)
```

### Postgres ingest queue + worker (api/worker split)

This is **opt-in**. By default (`INGEST_QUEUE=memory`) the scanner processes
changed documents in-process via anyio task groups in the API pod — no
procrastinate, no separate worker, even when `DATABASE_URL` is Postgres.

When you explicitly set `INGEST_QUEUE=postgres` (against a PostgreSQL
`DATABASE_URL`), the scanner instead **defers** one job per changed document
into the app's Postgres via
[procrastinate](https://procrastinate.readthedocs.io); a separate **worker**
process drains the queue (fetch → chunk → embed → upsert Qdrant). Run the two
roles as separate Deployments from the same image:

```bash
# API pod (always-on): serves MCP/query + runs the scanner (defers jobs)
nextcloud-mcp-server run

# Ingest worker (scale-to-zero on queue depth via KEDA): drains the queue
nextcloud-mcp-server worker -c 4
```

Notes:

- **procrastinate manages its own tables** (`procrastinate_jobs`, …) in the same
  database. They are created on a fresh DB by the API pod at startup and by
  `nextcloud-mcp-server db upgrade` — a migration lineage independent of the
  app's Alembic schema. procrastinate is Postgres-only (psycopg3); it ships in
  the `[postgres]` extra and is imported lazily.
- KEDA scales the worker on
  `SELECT count(*) FROM procrastinate_jobs WHERE queue_name='ingest' AND status='todo'`.
- `INGEST_QUEUE=postgres` with a SQLite `DATABASE_URL` is rejected at startup.
- **Teardown:** because procrastinate's schema is a separate lineage,
  `nextcloud-mcp-server db downgrade` (Alembic) does **not** drop the
  `procrastinate_*` tables. To fully revert (e.g. back to NATS or SQLite-only),
  drop them manually after downgrading:
  `DROP TABLE IF EXISTS procrastinate_jobs, procrastinate_events,
  procrastinate_periodic_defers, procrastinate_workers CASCADE;` (plus the
  `procrastinate_*` types/functions if removing the extension entirely).
- **Prepare slots.** `INGEST_PREPARE_SLOTS` (a positive integer, unset by
  default) limits the documents of one worker process that fetch, parse,
  chunk and embed at once; unset means no limit beyond the job concurrency.
  The slot is taken before a job's first fetch and released before its store
  writes, so an operator can raise the worker's job concurrency (more
  documents waiting for a shared commit, see `LANCE_WRITE_MAX_WAIT`) while
  preparation stays as limited as before. PDF parses stay limited by
  `DOCUMENT_PARSE_PROCESS_SLOTS`, and waiting for a slot counts against no
  parse timeout. A job that gets no slot within
  `INGEST_PREPARE_WAIT_SECONDS` (a positive number, default `600`; it has an
  effect only with `INGEST_PREPARE_SLOTS`) is deferred on its own queue for
  30 s plus up to 30 s of jitter, logged as `outcome=deferred` and counted in
  `mcp_ingest_prepare_deferrals_total`. It leaves `doing`, so the stalled-job
  sweep never re-queues it. Each deferral is a procrastinate retry and
  advances the job's attempt count, which the transient-retry cap
  (`INGEST_TRANSIENT_MAX_ATTEMPTS`) also reads; with the default wait
  deferrals are rare.
- **Bound on time in `doing`.** Startup refuses settings where
  `INGEST_PREPARE_WAIT_SECONDS` (counted only with `INGEST_PREPARE_SLOTS`)
  plus 2 × `LANCE_WRITE_MAX_WAIT` (Lance only) exceeds half of
  `INGEST_DOING_MAX_SECONDS`; the other half is left for preparation and
  commits.

---

## Capability-Gated Tools

Some tools need an upstream Nextcloud app that may be missing, disabled for the
account, or too old to serve them — Deck's card dependencies, for instance, only
exist from Deck 1.18.0. Rather than let the model discover that as a 404, the
server reads what the instance advertises on
`GET /ocs/v2.php/cloud/capabilities` and:

- **hides** the tool from `tools/list`, and
- **refuses** `tools/call` with the reason, for clients holding a stale list.

Nothing to configure — it is on by default and applies per user, so a Talk
account with Talk disabled sees no Talk tools while their colleague does.

### Behaviour

- The lookup is cached for 30 seconds per user, so enabling or upgrading an app
  makes its tools appear **without restarting the server**.
- It **fails open**: if capabilities can't be read (OCS error, unexpected
  payload, unparseable version), the tool stays listed. Availability beats
  precision — an instance we can't interrogate behaves exactly as before.
- Only apps that actually publish a capability block are gated: **Notes, Tables,
  Deck, Cookbook, Talk** (`spreed`), **Activity and Pantry**. Calendar and Contacts tools speak
  CalDAV/CardDAV and keep working with those web apps uninstalled, so they are
  never gated; Collectives, News, Mail, Shopping List, Whiteboard and Lucarne (an
  AppAPI external app, which publishes no capability block) have nothing to gate on.
- Version floors follow PEP 440, so a pre-release (`1.18.0-beta.3`) sorts
  *below* the release it precedes and stays gated out.

### Escape hatch

```bash
MCP_DISABLE_CAPABILITY_GATING=true    # list and run every registered tool
```

Set this if tools you expect are missing; it restores the pre-gating behaviour
so you can confirm gating is the cause (and please open an issue).

### Verifying it

```bash
docker compose exec app php occ app:disable cookbook
sleep 31                       # outlive the capability cache
# re-list tools -> nc_cookbook_* are gone; calling one returns the reason
docker compose exec app php occ app:enable cookbook
sleep 31                       # they come back, no restart
```

(Kept as a manual check rather than an automated one: the integration lane runs
tests in parallel against a shared Nextcloud, where disabling an app would race
whatever else is exercising it.)

### Adding a gate to a new tool

```python
from nextcloud_mcp_server.capabilities import require_capability

@mcp.tool()
@require_capability("deck", min_version="1.18.0")
async def deck_assign_dependent_card(ctx: Context, ...): ...
```

Where the app publishes a feature flag, gate on that instead — it states what
the tool needs, checked against what the instance says about itself rather than
against a version floor someone has to look up and keep correct:

```python
@mcp.tool()
@require_capability("spreed", feature="reactions")
async def talk_react(ctx: Context, ...): ...
```

`app` is the OCS capability key (the app id for most apps — Talk's is `spreed`),
`min_version` is compared against the `version` the app advertises, and
`feature` must appear in its advertised `features` list. Both may be given
together, in which case both must hold. Each check is independently fail-open:
an app that advertises no `version`, or no readable `features`, is not gated on
that condition. Whole-app
presence gates are applied automatically from `APP_CAPABILITY_KEY` in
`nextcloud_mcp_server/server/__init__.py`; only add an app there after confirming
it publishes a capability block, because a missing key is what closes the gate.

## Disabling Individual Tools (Optional)

`--enable-app` limits tools per app, and OAuth scopes per read/write family.
Neither removes a single tool: every mutating file tool shares `files.write`,
and a user can re-grant a scope with `nc_auth_update_scopes`, so scopes are not
an operator guarantee. `MCP_DISABLED_TOOLS` removes the tools you name:

```bash
MCP_DISABLED_TOOLS=nc_webdav_delete_resource,nc_notes_delete_note
# or the TOML spelling
MCP_DISABLED_TOOLS='["nc_webdav_delete_resource", "nc_notes_delete_note"]'
```

A disabled tool is missing from `tools/list`, and `tools/call` answers
`Unknown tool`, for every user, token and deployment mode, on both the HTTP and
stdio transports. This covers every tool: app tools, semantic search tools,
plugin tools, auth/provisioning tools and MCP App tools (`open_document`,
`read_document_bytes`, ...). Removing tools also cuts what each client pays in
tokens for the tool list. Empty (the default) changes nothing.

It works alongside the OAuth scope filter and capability gating, which still
apply to the tools that remain. When every tool that needs a scope is
disabled, that scope is no longer advertised in `scopes_supported`.

### Things to know

- **Restart to apply.** The list is read once at startup.
- **Check the startup log after a change or an upgrade.** Removed tools are
  logged at INFO. A name that matches no registered tool logs a WARNING and is
  ignored, without stopping the server or the other names. The name may belong
  to an app that is not enabled here, but it may also be a typo or a tool that
  was renamed, and in that case the tool you meant is **still available**.
- **List every tool with a similar effect.** Only the tools you name are
  removed. For example, disabling `open_document` does not disable
  `read_document_bytes`, and disabling `nc_webdav_delete_resource` leaves
  `nc_webdav_move_resource` and `nc_webdav_write_file`, which can overwrite a
  file's content. Review the tool list for the app before you rely on the setting.
- **Astrolabe features depend on tools.** If the Astrolabe Nextcloud app calls
  a tool you disable, that Astrolabe feature stops working.

Wildcards, an allowlist and per-user lists are not supported.

## Tag-Based File Exclusion (Optional)

Some files (contracts, medical records, credentials, private notes) should
never be exposed to an LLM, even when the assistant has valid credentials
for the account. The MCP server can hide such files from all WebDAV tools
based on **Nextcloud system tags** (the same collaborative tags users
manage from the Nextcloud UI).

### Setup

Set `EXCLUDED_TAGS` to a comma-separated list of system tag names:

```bash
EXCLUDED_TAGS=confidential,no-ai,private
```

Then create the tags in Nextcloud (one-time, as admin):

```bash
docker compose exec app php occ tag:add no-ai restricted
```

`tag:add` takes the tag name and its access level, which is required:

| Access level | Users see it | Users can assign it |
|--------------|--------------|---------------------|
| `public`     | yes          | yes                 |
| `restricted` | yes          | no (only admins and members of the tag's groups) |
| `invisible`  | no (only admins) | no (only admins) |

`occ tag:list` shows the tags with their ids. To change a tag's access level
later, run `occ tag:edit --access=restricted --color="" <id>`
(`--color=""` works around a known `tag:edit` issue and clears the tag's
color).

The `restricted` level is **strongly recommended** for the threat model this
feature is designed to address — see *Security considerations* below. Do not
use `invisible`. Tag any file or folder with one of these tags from the
Nextcloud UI to hide it from the MCP tools.

Empty (`EXCLUDED_TAGS=""`, the default) disables the feature entirely.

### Behaviour

When `EXCLUDED_TAGS` is set, every WebDAV MCP tool resolves the configured
tag names to file paths and applies the following:

| Tool | Effect on `EXCLUDED_TAGS` paths | Effect on paths outside `ALLOWED_TAGS` |
|------|------------------------|------------------------|
| `nc_webdav_list_directory` | Excluded files/folders are omitted from listings | Omitted; navigation ancestors stay listable |
| `nc_webdav_read_file` | Raises `ToolError` (access denied) | Raises `ToolError` ("File not found") |
| `nc_webdav_download_file` | Raises `ToolError` (access denied) | Raises `ToolError` ("File not found") |
| `nc_webdav_grep_file` | Raises `ToolError` (access denied) | Raises `ToolError` ("File not found") |
| `nc://Files/{file_id}/{etag}` resource | Refused as "not found or not accessible", checked again on every read | Same |
| `nc_webdav_view_image`, whiteboard tools | Raises `ToolError` (access denied); filtered from `nc_whiteboard_list` | "File not found"; filtered |
| `nc_webdav_write_file`, `nc_webdav_edit_file` | Raises `ToolError` (access denied) | "File not found" |
| `nc_webdav_create_directory` | Blocked inside excluded paths | Blocked unless inside an allowed folder |
| `nc_webdav_delete_resource` | Raises `ToolError` (access denied) | "File not found" |
| `nc_webdav_move_resource` | Blocked when source **or** destination is excluded | Blocked unless both are allowed |
| `nc_webdav_copy_resource` | Blocked when source **or** destination is excluded | Blocked unless both are allowed |
| `nc_webdav_search_files` | Excluded files are filtered from results | Filtered; `scope` must be allowed or a navigation ancestor |
| `nc_webdav_find_by_name` | Excluded files are filtered from results | Same |
| `nc_webdav_find_by_type` | Excluded files are filtered from results | Same |
| `nc_webdav_list_favorites` | Excluded files are filtered from results | Same |
| `nc_webdav_find_by_tag_name` | Excluded files are filtered from results | Filtered |
| Comment, version and tag tools | Raise `ToolError` (access denied) | "File not found" |
| `nc_webdav_list_trash`, `nc_webdav_restore_from_trash` | Filtered / refused by original location | Filtered; restore answers like an unknown id |
| `nc_share_*` | Not covered | Create and public link refused; list filtered; get, update and delete answer like an unknown share |
| `nc_activity_list` | An activity naming any excluded file (in `objects`, `object_name` or its rich subject) is left out whole; `excluded_count` says how many | Same, for any file outside the allowlist |
| `open_document`, `read_document_chunks`, `read_document_bytes`, `read_document_text` (document viewer), and `sar_open_redaction`, `sar_read_document_*`, `sar_preview_changes` (redaction viewer) | Raise an access-denied error naming only the file id; no content, indexed passages or path are returned | Raise "not found or not accessible" |
| `sar_detect_personal_data`, `sar_apply_changes` (redaction viewer) | Return an access-denied error result; `sar_apply_changes` shows no save prompt and writes nothing | Same, as "not found or not accessible" |
| Semantic search | Excluded files are not indexed and are dropped (and evicted) at read time | Not indexed; withheld at read time without eviction |

The document viewer tools take a file id rather than a path. A file reachable
at several paths (for example shared to the user twice) is denied when **any**
of those paths is excluded.

Tagging a **folder** hides the folder itself **and** every descendant
recursively, via path-prefix match.

A Collectives page whose Collectives tag has an excluded name behaves in every
row above like a file with an excluded system tag, and a page that has
subpages hides its folder and the subpages in it (see *Collectives pages*
below).

#### Collectives pages

`EXCLUDED_TAGS` also covers Collectives pages. A page's tags come from two
sources, and a tag name from either one counts the same way:

- the Nextcloud **system tags** on the page's `.md` file or a folder above it
  (a parent page's folder, the collective's folder), set by anyone who can
  tag the file;
- the page's **Collectives tags** (Collectives 3.1.0+, managed with the
  `collectives_*_tag` tools), set in the collective by a member with edit
  rights and applying to the page for every member. The tag IDs on the page
  are resolved to names through the collective's tag list; IDs of deleted
  tags are ignored.

Names are compared exactly, as system tag names are. A page carrying an
excluded name from either source is refused by `collectives_get_page`
("Access denied ...
excluded tag"), left out of `collectives_search_pages`, refused by
`collectives_move_page` (as the source or the target parent),
`collectives_trash_page`, `collectives_restore_page` (checked on the path and
tags the trash listing reports), `collectives_set_page_emoji`,
`collectives_assign_tag`, `collectives_remove_tag` (so a client cannot un-hide
a page by removing the Collectives tag that hides it) and
`collectives_delete_collective` (when any of the collective's pages is
denied), and kept out of semantic search: the scanner
does not index it, and an already indexed page is removed from the index for
every reader. `collectives_get_pages` and `collectives_get_trashed_pages`
return page metadata only and are unchanged.

**The page's file, through the file tools.** Every member of a collective can
also reach a page as a file under `.Collectives/<collective>/` in their own
files. So while `EXCLUDED_TAGS` or `ALLOWED_TAGS` is set, the WebDAV file tools,
`nc_search` and every other path- or id-based file tool in the *Behaviour*
table above apply Collectives tags too. Each call lists the user's collectives
and their pages, resolves the Collectives tags of every tagged page, and
treats each matching page like a file with that system tag:

- A leaf page, stored as `<Page>.md`, covers its file.
- A page with subpages, stored as `<Page>/Readme.md`, covers the folder
  `<Page>`, and with it every subpage, the same way a system tag on that folder
  does.
- The collective's landing page (`Readme.md` at the collective's root) covers
  only its own file, not the collective.

An excluded name hides the page; with `ALLOWED_TAGS`, an allowed name admits
it, and exclusion still wins. A `files` or `fulltextsearch` hit on a hidden
page's file is withheld by `nc_search` and counted in `withheld_count`.

If a lookup fails (listing the collectives, a collective's pages or its tag
list), the server logs a warning and:

- with `EXCLUDED_TAGS` only, fails open for that collective: its
  Collectives-tagged pages stay visible to the file tools, as with a system tag
  that cannot be resolved;
- with `ALLOWED_TAGS` set, denies every file for that call, as a failed
  `ALLOWED_TAGS` lookup does.

A server without the Collectives app (its API answers 404) is not a failure:
nothing changes.

Semantic search of indexed `file` documents applies Collectives tags too:

- The scanner does not index the `.md` file of a page a Collectives tag hides
  (or a file under the folder of such a page with subpages), and its sweep
  removes one indexed before the tag was added.
- The search verifier withholds such a file in both modes. With
  `EXCLUDED_TAGS` only, it drops the result and evicts it from the index, as
  for a system-tagged file. With `ALLOWED_TAGS` set, it withholds the result
  without eviction, and the scanner's sweep removes it later.
- The indexing tags `VECTOR_SYNC_TAG` / `VECTOR_SYNC_KEYWORD_TAG` still match
  system tags only (see below).

The Collectives tools and semantic search of `collective_page` documents check
each page's Collectives tags themselves.

While `EXCLUDED_TAGS` or `ALLOWED_TAGS` is set, the Collectives tools fail
closed: a page whose file path Nextcloud does not report, a tag lookup that
fails, a collective whose tag list cannot be fetched, or a collective whose
pages cannot be listed (for `collectives_delete_collective`) refuses the call.
Each collective's tag list is fetched at most once per call or scan, and only
for pages that carry Collectives tags; with neither setting set, no tag or tag
list request is made. Semantic search then
withholds every Collectives page result, without removing anything from the
index, and the scanner indexes no pages that pass.

> **Both kinds of tag count.** A member of a collective reaches the same page
> both as a file and through the collective, so the policy treats a system
> tag on the page's file and a Collectives tag on the page alike. The indexing
> tags `VECTOR_SYNC_TAG` / `VECTOR_SYNC_KEYWORD_TAG` are different: they match
> system tags only.

### Security considerations

The threat model is **preventing accidental data exfiltration via the LLM
tool surface**, not hiding files from a determined operator. Specifically:

- Create exclusion tags as `restricted` so the credentials the MCP server
  uses cannot remove the tag from a file (and thereby bypass the exclusion),
  unless that account is an admin or in one of the tag's groups. With a
  `public` tag, any user — including the one whose credentials the MCP server
  uses — can untag a file.
- **Do not use `invisible` tags for `EXCLUDED_TAGS` or `ALLOWED_TAGS`.**
  Nextcloud shows an invisible tag only to admins. For any other account the
  server's tag lookup does not find the tag, so an invisible `EXCLUDED_TAGS`
  tag silently excludes nothing, and an invisible `ALLOWED_TAGS` tag grants
  nothing. If the tag name itself is sensitive, choose a neutral name
  instead of hiding the tag.
- The exclusion is enforced at the MCP tool layer only. Direct WebDAV /
  Nextcloud client access still sees the files; this feature does not
  alter Nextcloud's underlying access control.
- **A tag on a shared item applies to everyone who can see it.** A tag on a
  collective page, a group folder or a shared file is one tag on one item:
  there is no per-user copy, so it hides or admits the item for every user the
  server acts for.
- **Collectives tags are a convenience control.** They have no access level:
  any member of the collective with edit rights can assign, remove, rename or
  delete them in the Collectives app, outside the MCP tools. For a guarantee
  that the server's account cannot undo, put a `restricted` system tag on the
  page's file or on the collective's folder instead.

### Performance note

The excluded path set is resolved per WebDAV tool call (1 PROPFIND for
each tag name + 1 REPORT per tag). For typical setups (a handful of
tagged files under one or two tag names) the overhead is negligible.

While `EXCLUDED_TAGS` or `ALLOWED_TAGS` is set, each file tool call also lists
the user's collectives (one request) and each collective's pages (one request
per collective), plus one tag-list request per collective that has pages with
Collectives tags. With neither setting set, no Collectives request is made.
The Collectives tools skip this listing, as they check each page's tags
themselves.

Nothing is cached between calls yet; caching may be added in a future release.

### Scope

`EXCLUDED_TAGS` covers the WebDAV file tools, download and the
`nc://Files` resource, image and whiteboard tools, activity, the document
viewer, Collectives pages (see *Collectives pages* above), Photos albums,
semantic search and the chunk text served by `GET /api/v1/chunk-context`.
`ALLOWED_TAGS` covers the same surface plus the sharing tools. Neither covers Notes (including a shared note read
through WebDAV), Deck, Mail or Collectives attachments, Talk, Calendar,
Contacts or other ID-based app tools: they do not go through file paths.

### Allowlist mode (`ALLOWED_TAGS`)

`EXCLUDED_TAGS` is a denylist and fails open: a forgotten tag or a failed
lookup exposes files. In a deployment where the LLM should only see selected
folders, set `ALLOWED_TAGS` instead (or as well):

```bash
ALLOWED_TAGS=ai-ok
```

```bash
docker compose exec app php occ tag:add ai-ok restricted
```

Choose the tag's access level (see the table under *Setup* above) by who
should decide which folders the LLM may see:

- **`restricted`**: only admins (and members of the tag's groups) can assign
  the tag, so they pick the folders. An admin can only tag files and folders
  they can access themselves, which suits group folders or folders shared
  with the admin, but not users' personal folders.
- **`public`**: every user can tag their own folders, so each user chooses
  what the LLM may see in their account. The account the server uses can then
  assign the tag too, outside the MCP tools.
- **Never `invisible`**: for any non-admin account the lookup does not find
  the tag, so it grants nothing (see *Security considerations* above).

Either way, the MCP tag tools refuse to set or remove an allowed tag (see
*Tag tools* below), so the LLM cannot widen its own access.

Then tag the folders (or single files) the LLM may use. With `ALLOWED_TAGS`
set, the file tools only list, read and return entries that carry an allowed
tag themselves or through an ancestor folder. Empty (the default) turns the
mode off: behaviour and request counts are then unchanged. At startup the
server logs one line naming the allowed tags.

`ALLOWED_TAGS` covers Collectives pages the same way (see *Collectives pages*
above): a page is usable only when its `.md` file or a folder above it carries
an allowed system tag, or the page carries a Collectives tag with an allowed
name. Exclusion still wins: an excluded name from either source denies the
page. A page outside the allowlist gets the same "File not found" as a missing
page, and after a failed allowlist lookup every page is refused, whatever its
Collectives tags.

- **Fail closed.** If any allowed-tag lookup fails (network error, non-2xx
  answer, unparseable response, a tag without an id), every path is denied
  for that call. An allowed tag that does not exist grants nothing and logs a
  warning; with no existing allowed tag, nothing is visible.
- **Navigation ancestors.** The folders above an allowed folder (the root
  included) can be listed, and listing them shows only allowed entries and
  other ancestors, so a client can walk down to the allowed folders. They are
  never returned by search, find, favorites, find-by-tag, activity or
  semantic search, and can never be read, written, deleted, moved, copied,
  tagged, commented on or versioned.
- **Precedence.** `EXCLUDED_TAGS` keeps its behaviour and wins: a path that is
  both allowed and excluded is denied.
- **No leaks.** A path outside the allowlist gets the same "File not found"
  error as a missing path; the error never names a tag. Listings, results and
  counters carry no denied names. Paths are compared in the same canonical form
  as `EXCLUDED_TAGS` (backslashes, doubled slashes and `.` segments fold).
- **Writes are refused** outside allowed folders: write, edit, create
  directory, delete, move and copy (source and destination), restore from
  trash and restore version. A new file or folder must lie inside an allowed
  folder.
- **Tag tools.** While `ALLOWED_TAGS` is set, `nc_webdav_tag_file` and
  `nc_webdav_untag_file` refuse any tag named in `ALLOWED_TAGS` or
  `EXCLUDED_TAGS` (case-insensitively) and never create such a tag, so the
  LLM cannot widen its own access. With a `restricted` allowed tag, the
  account the server uses cannot tag files itself either, unless it is an
  admin or in one of the tag's groups.
- **Files with several paths.** A file looked up by id (download resource,
  document viewer, semantic search) is allowed when any of its paths is
  allowed and none is excluded; it is read through an allowed path.
- **Shared files.** System tags belong to the file, not to a user: a tag the
  owner puts on a shared folder shows up in the recipient's lookup, at the
  recipient's mount path (checked by
  `tests/integration/test_allowed_tags.py`). A recipient therefore sees a
  shared folder the owner tagged as allowed.
- **Sharing tools.** `nc_share_create` and `nc_share_create_public_link`
  refuse a path outside the allowlist, `nc_share_list` drops such shares, and
  `nc_share_get`, `nc_share_update` and `nc_share_delete` answer as for an
  unknown share.
- **Semantic search.** The scanner and webhook-triggered indexing index only
  allowed files. If the allowlist lookup fails, that scan pass or webhook event
  indexes no files and evicts nothing.
  Verify-on-read withholds file results outside the allowlist, and every file
  result when the lookup fails, without evicting them. Changing the list
  leaves already-indexed points in place until verify-on-read hides them and
  the scanner sweep removes them.
- **Cost.** Each file-tool call adds 2 requests per allowed tag (1 PROPFIND +
  1 REPORT), on top of the `EXCLUDED_TAGS` lookup.
- **Not covered:** see *Scope* above.

---

## Plugins

A plugin is an optional feature installed as a Python package next to the
server (ADR-044). The server loads every installed plugin at startup and, for
each one whose own settings turn it on, adds its MCP tools, its MCP App views,
its HTTP routes and its OAuth scopes. `/api/v1/status` reports
`<name>_available` for each installed plugin (`sar_available` is always false, for
Astrolabe versions whose own SAR page this server no longer serves).

**Everything a plugin adds is named after it**: view URIs `ui://<name>/…`, tool
names `<name>_…` and scopes `<name>.…` (`sar.read`, `sar_request_home`). The
server refuses to start, naming the plugin, when:

- a plugin registers a view, tool or scope outside its namespace, or adds a
  tool to a view it doesn't own;
- a plugin's name prefixes a core tool (a plugin named `nc` against
  `nc_notes_get_note`), or another plugin's name (`ex` and `ex_tra`).

A startup failure after installing or upgrading a plugin therefore points at the
plugin, not at your configuration. `MCP_DISABLED_TOOLS` applies to plugin tools
like any other.

### Entry points for hosts (`nextcloud-mcp/launch`)

An MCP App view's launch tool can carry `_meta["nextcloud-mcp/launch"]`, which
tells a host such as Astrolabe where to offer it: `navigation` (a page of its
own), `file_action` (on a file) or `record_action` (on a note, Deck card, mail
message, …). Core's `open_document` (`file_action`) and `open_record`
(`record_action`) publish it. Hosts that don't read the key keep working. See
ADR-043 §4 for the key's fields.

## Loading Environment Variables

After creating your `.env` file, load the environment variables:

### On Linux/macOS

```bash
# Load all variables from .env
export $(grep -v '^#' .env | xargs)
```

### On Windows (PowerShell)

```powershell
# Load variables from .env
Get-Content .env | ForEach-Object {
    if ($_ -match '^\s*([^#][^=]*)\s*=\s*(.*)$') {
        [Environment]::SetEnvironmentVariable($matches[1].Trim(), $matches[2].Trim(), "Process")
    }
}
```

### Via Docker

```bash
# Docker automatically loads .env when using --env-file
docker run -p 127.0.0.1:8000:8000 --env-file .env --rm \
  ghcr.io/cbcoutinho/nextcloud-mcp-server:latest
```

### Misspelled variables

Only the variables documented here are read; anything else in the environment is
ignored. To keep a typo from failing silently, startup warns when an unknown
variable closely resembles a real one:

```
WARNING  VECTOR_SYNC_ENABLE is not a recognized setting and was ignored;
         did you mean VECTOR_SYNC_ENABLED?
```

It is only a warning — an unrecognized variable never stops the server — so check
the logs after changing configuration if a setting does not seem to apply.

---

## Running Behind a Reverse Proxy

When a proxy (nginx, Traefik, Caddy, an ingress controller, Envoy) sits in front of
the server, every log line shows the *proxy's* address instead of the client's:

```
WARNING  /mcp request WITHOUT Authorization header from Address(host='172.16.0.7', port=44832)
INFO     172.16.0.7:44832 - "POST /mcp HTTP/1.1" 401
```

The server reads `X-Forwarded-For` / `X-Forwarded-Proto`, but only from proxies it
has been told to trust — the default trust list is `127.0.0.1`, so a proxy on
another host or container is ignored and its headers are discarded. Name the proxy
with `FORWARDED_ALLOW_IPS` (a comma-separated list of IP addresses and CIDR
networks, or `*` on its own to trust everything):

```bash
# Environment variable
FORWARDED_ALLOW_IPS=172.16.0.7
```

```toml
# settings.toml — equivalent, and what the Helm chart mounts as a ConfigMap
[default]
forwarded_allow_ips = "172.16.0.7"
```

The address to trust is the one the server currently logs — the proxy as seen from
the server, not the proxy's public address. Examples:

| Deployment | Value |
|------------|-------|
| docker compose, proxy in the same network | the proxy container's IP, e.g. `172.16.0.7` |
| Kubernetes, nginx-ingress or Envoy Gateway | the cluster **pod** CIDR, e.g. `10.42.0.0/16` |
| Proxy on the same host (`--net=host`, local dev) | `127.0.0.1` (already the default) |

This affects more than log readability. While the real address is unknown, every
client behind the proxy counts as one caller for these limits:

- OAuth dynamic client registration, limited per client address.
- Failed passwords on the app-password, access and scope routes under
  `/api/v1/users/`, limited per client address and user. Without the real address,
  a stranger's wrong guesses can lock a user out of these routes for an hour.
- Failed passwords for any user, on those routes and in multi-user BasicAuth mode,
  limited per client address (see [below](#nextcloud-brute-force-protection)).

If only the Astrolabe app uses `/api/v1/users/`, also allow that path only from your
Nextcloud server's address at the proxy.

### Nextcloud brute-force protection

Nextcloud counts failed logins per address, and every login this server checks comes
from the server's own address. After more than 10 failures in 30 minutes, Nextcloud 32
and later answer 429 to that address for **all** users. Older versions delay each
login instead.

To keep one client from causing that, the server stops checking passwords from a
client address after 7 rejected ones in 30 minutes and answers 429 with `Retry-After`.
This covers `/api/v1/users/` and multi-user BasicAuth mode. It applies to everyone
behind that address, including users with a valid password, so set
`FORWARDED_ALLOW_IPS` if clients reach the server through a proxy.

Failures from several client addresses still add up in Nextcloud. To rule the block
out, add this server's address, as Nextcloud sees it, to the brute-force allowlist:

```bash
# Use a free number if whitelist_1 is taken
occ config:app:set bruteForce whitelist_1 --value=203.0.113.5/32
```

Nextcloud then no longer slows down password guessing through this server, so keep
`/api/v1/users/` restricted as described above.

In multi-user deployments (OAuth, Login Flow v2 or multi-user BasicAuth) the server
checks whether its address is on the allowlist: once at startup, then every
`NEXTCLOUD_BRUTEFORCE_CHECK_INTERVAL` seconds (default 900, minimum 60; a lower value
is raised to 60 with a warning). The check asks Nextcloud's capabilities endpoint
without a login. Each check sets the gauge
`mcp_nextcloud_bruteforce_allowlist_state{state}` on the metrics port to 1 on the
current state and 0 on the other two:

| `state` | Meaning |
|---|---|
| `allowlisted` | Nextcloud reports this server's address on the allowlist |
| `not_allowlisted` | Nextcloud reports it is not on the allowlist |
| `unknown` | The check failed (no connection, timeout, non-2xx answer, unreadable or unexpected answer), or Nextcloud does not report the allowlist |

The server logs only on a change of state (and at the first check): INFO for
`allowlisted`, WARNING for `not_allowlisted` and for `unknown` (with the reason).

Nextcloud reports the allowlist whether or not brute-force protection is switched on.
With protection off and no entry, the state is therefore `not_allowlisted`; adding the
entry is harmless then. Nextcloud 26 and older do not report the allowlist, so the
state there is always `unknown`.

### Prefer a CIDR over `*`

`*` trusts *any* source and takes the **left-most** `X-Forwarded-For` entry, which
is attacker-controlled — a client can then claim any address it likes and evade
per-IP rate limiting. With an explicit list, the header is walked from the right
past each trusted hop, which cannot be spoofed past a proxy that appends honestly.
Use `*` only where the server is unreachable except through the proxy, and prefer a
CIDR even then.

`*` is a wildcard **only as the entire value**. Anywhere else it is inert — it
matches nothing, so `10.0.0.0/8,*` trusts the `/8` alone, narrowing the list
rather than widening it. Startup warns when a `*` is used this way.

Entries that are not valid IP addresses or networks (a hostname, or a CIDR with
host bits set such as `10.0.0.1/8`) are never matched. Startup reports the trust
list and warns about such entries:

```
INFO [2026-08-11 18:40:33] nextcloud_mcp_server.cli - Trusting X-Forwarded-* headers from: 10.0.0.1/8
WARNING [2026-08-11 18:40:33] nextcloud_mcp_server.cli - FORWARDED_ALLOW_IPS entries are not IP addresses or networks and will only ever match a client address literally: 10.0.0.1/8
```

---

## CLI Configuration

Some configuration options can also be provided via CLI arguments. CLI arguments take precedence over environment variables.

### OAuth-related CLI Options

```bash
uv run nextcloud-mcp-server --help

Options:
  --oauth / --no-oauth            Force OAuth mode (if enabled) or
                                  BasicAuth mode (if disabled). By default,
                                  auto-detected based on environment
                                  variables.
  --oauth-client-id TEXT          OAuth client ID (can also use
                                  NEXTCLOUD_OIDC_CLIENT_ID env var)
  --oauth-client-secret TEXT      OAuth client secret (can also use
                                  NEXTCLOUD_OIDC_CLIENT_SECRET env var)
  --mcp-server-url TEXT           MCP server URL for OAuth callbacks (can
                                  also use NEXTCLOUD_MCP_SERVER_URL env
                                  var)  [default: http://localhost:8000]
```

### Server Options

```bash
Options:
  -h, --host TEXT                 Server host  [default: 127.0.0.1]
  -p, --port INTEGER              Server port  [default: 8000]
  -w, --workers INTEGER           Number of worker processes
  -r, --reload                    Enable auto-reload
  -l, --log-level [critical|error|warning|info|debug|trace]
                                  Logging level  [default: info]
  -t, --transport [sse|streamable-http|http]
                                  MCP transport protocol  [default: sse]
```

### App Selection

```bash
Options:
  -e, --enable-app [notes|tables|webdav|calendar|contacts|deck]
                                  Enable specific Nextcloud app APIs. Can
                                  be specified multiple times. If not
                                  specified, all apps are enabled.
```

### Example CLI Usage

```bash
# OAuth mode with custom client and port
uv run nextcloud-mcp-server --oauth \
  --oauth-client-id abc123 \
  --oauth-client-secret xyz789 \
  --port 8080

# BasicAuth mode with specific apps only
uv run nextcloud-mcp-server --no-oauth \
  --enable-app notes \
  --enable-app calendar
```

---

## Configuration Best Practices

### For Development

- Use Single-User BasicAuth for the fastest local setup (one user, one app password)
- Store `.env` file in your project directory
- Add `.env` to `.gitignore`

### For Production

Pick the mode that matches your deployment topology — there is no single "always" answer:

- **Multi-user / hosted** — use [Login Flow v2](login-flow-v2.md). The MCP server registers with the chosen IdP (Nextcloud's built-in OIDC by default; Keycloak, AWS Cognito, etc. via `OIDC_DISCOVERY_URL`) using static `NEXTCLOUD_OIDC_CLIENT_ID` / `NEXTCLOUD_OIDC_CLIENT_SECRET` (generic OIDC creds, preferred) or RFC 7591 DCR (fallback). MCP clients authenticate via OAuth 2.1 + PKCE; per-user Nextcloud access is stored as encrypted app passwords.
- **Internal multi-user** — Multi-User BasicAuth pass-through (clients send `Authorization: Basic` headers) is fully supported when users manage their own Nextcloud credentials.
- **Personal / self-hosted** — Single-User BasicAuth with a Nextcloud app password is the simplest production setup.

In all modes:

- Use environment variables from your deployment platform (Docker secrets, Kubernetes ConfigMaps, etc.)
- Never commit credentials to version control
- SQLite *file* permissions are handled automatically by the server (it chmods
  `tokens.db` to `0600` on startup). *Directory* ownership is yours to get right
  on any host directory you bind-mount — see [For Docker](#for-docker) below.

### For Docker

Mount **one** volume for OAuth-mode deployments:

- `/app/data` — the SQLite store (`TOKEN_STORAGE_DB=/app/data/tokens.db`), holding
  the encrypted app-password store under Login Flow v2 *and* DCR-registered
  MCP-client state.

```bash
docker run \
  -v $(pwd)/data:/app/data \
  --env-file .env \
  ghcr.io/cbcoutinho/nextcloud-mcp-server:latest --oauth
```

> **Host directory ownership.** The container runs as uid 1000, so any host
> directory you bind-mount must be writable by that uid:
> `mkdir -p data && sudo chown -R 1000:0 data`. Docker-managed named volumes
> get this automatically. If you are upgrading from a release that ran as
> root, existing volumes hold root-owned files and the server will fail to
> start until they are re-owned (or recreated with `docker compose down -v`).

Use Docker secrets for sensitive values in production (`TOKEN_ENCRYPTION_KEY`, `NEXTCLOUD_OIDC_CLIENT_SECRET`, `NEXTCLOUD_PASSWORD`, etc.)

---

## See Also

- [Configuration Migration Guide v2](configuration-migration-v2.md) - **New in v0.58.0:** Migrate from old variable names
- [Authentication](authentication.md) - Authentication modes comparison
- [Login Flow v2](login-flow-v2.md) - Recommended multi-user setup
- [Unified Search](unified-search.md) - `nc_search` over Nextcloud's own search providers (no vector sync needed)
- [Running the Server](running.md) - Starting the server with different configurations
- [Troubleshooting](troubleshooting.md) - Common configuration issues
- [ADR-021](ADR-021-configuration-consolidation.md) - Configuration consolidation architecture decision
- [ADR-022](ADR-022-deployment-mode-consolidation.md) - Deployment mode consolidation

## Transport security

### Origin check (always on)

`/mcp` refuses with 403 any request whose `Origin` header is not on the
allowlist, as the MCP Streamable HTTP transport requires. The allowlist is
`MCP_ALLOWED_ORIGINS` plus `CORS_ALLOW_ORIGINS`, and **both are empty by
default**, so no web page can call `/mcp` from a browser. Clients that send no
`Origin` (Claude Code, Python and CLI clients, Astrolabe's server-side calls)
are unaffected. This closes cross-site and DNS-rebinding requests, which matter
most in single-user BasicAuth mode, where `/mcp` has no client authentication.

To use a browser-based client such as MCP Inspector, list its origin:

```bash
CORS_ALLOW_ORIGINS=http://localhost:6274
```

A `:*` suffix allows any port (`http://localhost:*`). `*` allows every origin,
logs a warning, and is never combined with CORS credentials. It cannot be
combined with `MCP_DNS_REBINDING_PROTECTION` (startup fails), because the SDK
has no origin wildcard.

### Host check (opt-in)

The MCP SDK's DNS-rebinding protection also validates the `Host` header.
It is **off by default**: MCP SDK 1.23+ auto-enables localhost-only host
checking, and that breaks Kubernetes/Docker service DNS names (see
`docs/MCP-1.23-DNS-REBINDING-FIX.md`).

The `Origin` check above already refuses browser POSTs to `/mcp`, so this is an
extra layer. Consider turning it on when the server runs on a workstation or a
LAN in single-user BasicAuth mode, where `/mcp` has no client authentication.
Behind a reverse proxy or ingress that only routes known hostnames, it adds
little.

| Variable | Default | Meaning |
|---|---|---|
| `MCP_DNS_REBINDING_PROTECTION` | `false` | Enable `Host` validation |
| `MCP_ALLOWED_HOSTS` | *(empty)* | Comma-separated `Host` allowlist. **Required** when the protection is on |
| `MCP_ALLOWED_ORIGINS` | *(empty)* | Comma-separated `Origin` allowlist for `/mcp`, always enforced |
| `CORS_ALLOW_ORIGINS` | *(empty)* | Comma-separated CORS origin allowlist; also allowed by the `Origin` check |

```bash
MCP_DNS_REBINDING_PROTECTION=true
MCP_ALLOWED_HOSTS=mcp.example.com,mcp.svc.cluster.local,localhost:*
```

**Enabling the protection without `MCP_ALLOWED_HOSTS` fails at startup**, on
purpose. The SDK rejects any `Host` not in the allowlist, and the default list is
empty — so the flag alone would produce a server that rejects every request,
which presents as a total outage rather than a misconfiguration.

Setting `MCP_ALLOWED_HOSTS` while the protection is off logs a warning, since
the value has no effect.

### CORS

`CORS_ALLOW_ORIGINS` is empty by default: no origin gets CORS headers. Listed
origins get credentialed CORS. Only `mcp-session-id`, `mcp-protocol-version`
and `www-authenticate` are exposed to the page.
