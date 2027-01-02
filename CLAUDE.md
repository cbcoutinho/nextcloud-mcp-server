# CLAUDE.md

This file provides guidance to Claude Code (claude.ai/code) when working with code in this repository.

## Coding Conventions

### async/await Patterns
- **Use anyio for all async operations** - Provides structured concurrency
  - pytest runs in `anyio` mode (`anyio_mode = "auto"` in pyproject.toml)
  - Use `anyio.create_task_group()` for concurrent execution (NOT `asyncio.gather()`).
    To collect results in order, use `anyio.gather()` / `anyio.amap()`, or the handle
    `tg.start_soon()` returns (`.return_value` once the group has exited). Neither
    helper limits concurrency: cap a fan-out over user data with a `CapacityLimiter`
  - Use `anyio.Lock()` for synchronization primitives (NOT `asyncio.Lock()`)
  - Use `anyio.run()` for entry points (NOT `asyncio.run()`)
  - Prefer standard async/await syntax without explicit library imports when possible
  - Examples: app.py, search/hybrid.py, search/verification.py, auth/token_broker.py

### Type Hints
- **Use Python 3.10+ union syntax**: `str | None` instead of `Optional[str]`
- **Use lowercase generics**: `dict[str, Any]` instead of `Dict[str, Any]`
- **Type all function signatures** - Parameters and return types
- **Type checker**: `ty` is configured for static type checking
  ```bash
  uv run ty check -- nextcloud_mcp_server packages/nextcloud-client/src plugins/example/src plugins/sar/src
  ```

### Code Quality
- **Before committing or pushing, invoke the `pre-push-review` skill**:
  - Runs `ruff check`, `ruff format --check`, `ty check`, and only the unit tests related to the
    diff (GitHub CI is authoritative for the full suite), then audits the
    branch diff against this repo's recurring PR-review patterns (mined from PRs #733–#750).
  - Output is a labelled punch list (🔴 blocking / 🟡 important / 🟢 nit). The main loop
    fixes; the skill reports.
  - Skill location: `.claude/skills/pre-push-review/SKILL.md`. Invoke via the `Skill` tool
    with `skill="pre-push-review"`, or when the user types `/pre-push-review`.
  - Skip only for tiny diffs (typo, README tweak, single-line dependency bump) or when the
    user explicitly says "just push it".
- **Manual fallback** (if the skill is unavailable):
  ```bash
  uv run ruff check
  uv run ruff format
  uv run ty check -- nextcloud_mcp_server packages/nextcloud-client/src plugins/example/src plugins/sar/src
  uv run pytest -m unit -q <tests related to the diff>  # skip if none — never unscoped; GitHub CI runs the full suite
  ```
- **Ruff configuration** in pyproject.toml (extends select: ["I"] for import sorting)

#### SonarCloud quality gate (the `sonar` CLI)

CI runs a **required `SonarCloud Code Analysis` check** with a Quality Gate
(new-code **Reliability Rating ≥ A**, etc.). It catches issues `ruff`/`ty`
never will — e.g. `python:S1244` (float `==`, use `pytest.approx`),
`python:S5778` (a `pytest.raises` block with more than one statement that can
throw — hoist setup calls out of the `with`), `python:S8572`
(`logging.error(..., exc)` in an `except` → `logging.exception(...)`). **A green
`ruff`/`ty` says nothing about the Sonar gate**, so check it explicitly rather
than guessing (a wrong guess cost a review round on PR #996).

Use the authenticated **SonarQube CLI** (`sonar`, on `PATH` via
`~/.local/share/sonarqube-cli/bin`; confirm with `sonar auth status` → org
`cbcoutinho`). Project key: **`cbcoutinho_nextcloud-mcp-server`**.

- **Pre-push (local, no network gate):** scan changed files for hardcoded
  secrets — the one local scan available on our plan:
  ```bash
  sonar analyze secrets $(git diff --name-only origin/master...HEAD)
  ```
  `sonar verify --file` / `sonar analyze sqaa` (server-side Agentic Analysis)
  are a **paid feature not enabled** on this org — they 403, so don't rely on
  them for a local quality scan.

- **After pushing a PR (SonarCloud analyzes in CI):** list exactly what Sonar
  flagged on the PR's new code and read the gate — do this *inside the review
  loop*, before merge, and fix the findings:
  ```bash
  sonar list issues --project cbcoutinho_nextcloud-mcp-server \
    --pull-request <PR#> --statuses OPEN --format table
  sonar api GET "/api/qualitygates/project_status?projectKey=cbcoutinho_nextcloud-mcp-server&pullRequest=<PR#>"
  ```
  (`sonar api` endpoints **must start with `/`**.) This is faster and more
  precise than reading the SonarCloud dashboard or the reviewer's guess at
  which line tripped the gate.

### Error Handling
- **Use custom decorators**: `@retry_on_429` for rate limiting (see base_client.py)
- **Standard exceptions**: `HTTPStatusError` from httpx2 (not `httpx` — see the note below), `MCPError` for MCP-specific errors
- **MCP error codes: name a standard constant from `mcp.types`, never `-1` or a
  bare number.** This applies to every tool, resource and decorator:
  - `INVALID_PARAMS` (-32602): the caller can fix it by changing the arguments
    (bad input, target not found, conflict, stale etag, content too large).
  - `INTERNAL_ERROR` (-32603): everything else (access denied, network error,
    other upstream status, missing setup).
  - One `raise` that covers several HTTP statuses uses
    `error_code_for_status(status)` from `nextcloud_mcp_server/errors.py`.
  - In a **tool**, raise `MCPError(code=..., message=...)` or the SDK's
    `ToolError`. Both reach the model as an `is_error` result holding only the
    message: tool results have no code field in the MCP spec, so put what the
    model needs in the message.
  - In a **resource**, raise the SDK's `ResourceNotFoundError` (sent as -32602)
    or `ResourceError` (sent as -32603). Here the client does see the code.

  `tests/unit/test_mcp_error_codes.py` scans the server and plugin sources, so a
  new tool is checked without adding a test for it.
- **Logging patterns**:
  - `logger.debug()` for expected 404s and normal operations
  - `logger.warning()` for retries and non-critical issues
  - `logger.error()` for actual errors
- **A handler that turns an exception into `None`, `False`, `continue` or `pass`
  must log what happened**, unless the fallback value is itself the answer, as in
  a validation predicate or an optional import. A broad `except Exception` needs
  `exc_info=True`. Otherwise a bug in the guarded code disappears into a silent
  default.
- **HTTP client is `httpx2`, not `httpx`.** `httpx` stays installed (qdrant-client
  and huggingface-hub depend on it), so `import httpx` still works. But
  `except httpx.X` never matches the `httpx2.X` that our clients, mcp, openai and
  mistralai raise, and nothing reports the miss. Only qdrant/huggingface traffic
  uses legacy `httpx`, and qdrant wraps it in `ResponseHandlingException`.

### Testing Patterns
- **Read `docs/testing.md` before adding tests.** It has the tier costs, the
  rule for which tier a test belongs in (push checks to the cheapest tier that
  catches the bug), unit-tier speed rules, and how to benchmark the suite.
- **Use existing fixtures** from `tests/conftest.py` (2888 lines of test infrastructure)
- **Session-scoped fixtures** handle anyio/pytest-asyncio incompatibility
- **Mocked unit tests** use `mocker.AsyncMock(spec=httpx2.AsyncClient)`
- **pytest-timeout**: 180s default per test
- **Mark tests appropriately**: `@pytest.mark.unit`, `@pytest.mark.integration`, `@pytest.mark.oauth`, `@pytest.mark.smoke`

### Architectural Patterns
- **The Nextcloud clients are a separate package: `nextcloud_client`.** The
  source is `packages/nextcloud-client/src/nextcloud_client/`, a uv workspace
  member published to PyPI as `nextcloud-client` in lockstep with the server
  (Deck card #1484). It must not import `nextcloud_mcp_server` or server-only
  libraries (mcp, dynaconf, prometheus, OpenTelemetry, sqlalchemy, …). A new
  third-party import there goes in *its* `pyproject.toml`.
  `tests/unit/test_client_import_boundary.py` enforces this. Consequences:
  - Settings arrive as arguments. `NextcloudClient(..., verify=, keepalive=)`.
    Server code builds clients with `**nextcloud_client_kwargs()` or
    `nextcloud_client_from_env()` (both in `nextcloud_mcp_server/http.py`). A
    bare `NextcloudClient(...)` in server code ignores `NEXTCLOUD_VERIFY_SSL`,
    `NEXTCLOUD_CA_BUNDLE` and `NEXTCLOUD_HTTP_KEEPALIVE`.
  - Metrics and traces go through `nextcloud_client.instrumentation.hooks` (no-op by
    default). `observability/metrics.py` installs the server's implementation.
    Add a hook method rather than importing `observability` from a client.
  - Data models a client returns live in `nextcloud_client.models`. The MCP
    `BaseResponse` envelopes stay in `nextcloud_mcp_server/models/`.
- **Base classes**: **All app API clients MUST extend `BaseNextcloudClient`** and
  issue requests through its `_make_request`. That method centralizes `_resolve_url`
  (prepends `/index.php` to bare `/apps/...` paths — the universal entry point that
  works without pretty-URL rewriting, issue #732), `@retry_on_429`, tracing, and
  `raise_for_status`. Consequences:
  - **Write bare `/apps/<app>/...` paths — never hardcode `/index.php`.** The base
    class adds it; `/ocs/...` and `/remote.php/dav/...` paths pass through unchanged.
  - Don't reimplement `_make_request` in a subclass — a private copy silently skips
    `_resolve_url`/retry/tracing (and, if it omits `raise_for_status`, breaks 429
    retry). Override only for a genuinely different transport.
  - **Never pass `OCS-APIRequest` yourself.** Every Nextcloud-bound httpx2 client
    sends it as a client default (`nextcloud_client.http.NEXTCLOUD_DEFAULT_HEADERS`, applied by
    `nextcloud_httpx_client`, which `NextcloudClient` also uses). Build any new
    Nextcloud-bound `httpx2.AsyncClient` through that factory (server code:
    `nextcloud_mcp_server.http.nextcloud_httpx_client`, which adds the
    configured TLS settings). Pass only
    request-specific headers (`OCS_REQUEST_HEADERS` for OCS JSON, `Depth`,
    `Content-Type`, …). `tests/unit/test_ocs_headers_are_shared.py` enforces
    both rules (GH #1664: the per-call opt-in left the Tables v1 routes without
    the header, and Nextcloud 33 answers those with an empty 404).
  - **Outbound `User-Agent` is `Nextcloud MCP Server/<version>`**, spelled only
    in `nextcloud_mcp_server/user_agent.py` (`USER_AGENT`). Nextcloud-bound
    clients get it from `nextcloud_client_kwargs()` / the server's
    `nextcloud_httpx_client` (the client package takes it as `user_agent=`;
    without one it sends its own `nextcloud-client/<version>`). Build clients
    for other services with `user_agent.service_httpx_client`, never a raw
    `httpx2.AsyncClient`. `tests/unit/test_user_agent.py` and
    `tests/unit/test_ocs_headers_are_shared.py` enforce this.
  - **Known exception**: `CalendarClient` talks CalDAV via its own `caldav` session,
    not the shared Nextcloud HTTP client, so it does not extend `BaseNextcloudClient`.
    This is intentional — do not "fix" it.
- **Pydantic responses**: All MCP tools return Pydantic models inheriting from `BaseResponse`
- **Decorators**: `@require_scopes`, `@require_provisioning` for access control
- **Context pattern**: `await get_client(ctx)` to access authenticated NextcloudClient (async!)
- **MCPServer decorators**: `@mcp.tool()`, `@mcp.resource()`
- **Token acquisition**: `get_client()` resolves credentials per deployment mode (see Deployment Modes below)

#### Getting a `Context` where the SDK does not inject one

**Declare `ctx: Context` as a parameter.** That is the only supported route in
mcp 2.x, and it works for `@mcp.tool()` handlers and *template* resources
(`@mcp.resource("nc://Notes/{note_id}")`).

It does **not** work for two places, and both fail *silently* rather than
raising, so reaching for the wrong thing here is expensive:

- a **static** `@mcp.resource("nc://capabilities")` — the SDK refuses to
  register one whose function declares a `Context` parameter;
- `MCPServer.list_tools()`, which capability gating overrides and which takes no
  context.

For those, and only those, use
`nextcloud_mcp_server.request_context.current_context(mcp)`. It reads a
contextvar that `NextcloudMCPServer` publishes from a middleware for the
duration of every inbound message.

```python
from nextcloud_mcp_server.request_context import current_context


@mcp.resource("nc://capabilities")  # static: no ctx parameter allowed
async def nc_get_capabilities():
    client = await get_client(current_context(mcp))
    return await client.capabilities()
```

`mcp.get_context()` and `mcp.server.lowlevel.server.request_ctx` were both
**removed in mcp 2.x** — don't reach for either. `current_context()` raises
`LookupError` outside a request served through the middleware (a direct
`mcp.call_tool()` in a unit test), which is why the capability-gating callers
fail open.

### Version-dependent API surface: gate, don't try/except

When a tool wraps an endpoint that **does not exist on every supported version**
of the upstream app, declare it — do not discover it as a 404 at call time:

```python
from nextcloud_mcp_server.capabilities import require_capability

@mcp.tool()
@require_capability("deck", min_version="1.18.0")   # dependentCards landed in Deck 1.18.0
async def deck_assign_dependent_card(ctx: Context, ...) -> DeckCardResponse: ...
```

`NextcloudMCPServer` then hides the tool from `tools/list` and refuses
`tools/call` with the reason, per user, from the OCS capabilities the instance
advertises (`capabilities.<app>.version`). Notes/Tables/Deck/Cookbook/Talk are
additionally gated on the app being installed at all, via `APP_CAPABILITY_KEY`
in `server/__init__.py`.

Rules that matter:

- **Fail-open is the contract.** Unknown capability ⇒ tool stays visible. Never
  make a gate strict "to be safe" — that hides working tools on instances we
  can't interrogate.
- Only gate on an app that **publishes a capability block** (absence of the key
  is what closes the gate). Verified set is the map above; CalDAV/CardDAV tools
  must never be gated on the Calendar/Contacts web apps.
- `MCP_DISABLE_CAPABILITY_GATING=true` is the operator escape hatch.
- See `docs/configuration.md` → *Capability-Gated Tools*.

### MCP Tool Annotations (ADR-017)

**All tools MUST include annotations** following these patterns:

```python
from mcp.types import ToolAnnotations

# Read-only tools (list, search, get)
@mcp.tool(
    title="Human Readable Name",
    annotations=ToolAnnotations(
        read_only_hint=True,
        open_world_hint=True,  # Nextcloud is external to MCP server
    ),
)

# Create operations
@mcp.tool(
    title="Create Resource",
    annotations=ToolAnnotations(
        idempotent_hint=False,  # Creates new resources each time
        open_world_hint=True,
    ),
)

# Update operations (with etag/version control)
@mcp.tool(
    title="Update Resource",
    annotations=ToolAnnotations(
        idempotent_hint=False,  # ETag changes = different inputs
        open_world_hint=True,
    ),
)

# Delete operations
@mcp.tool(
    title="Delete Resource",
    annotations=ToolAnnotations(
        destructive_hint=True,   # Permanently deletes data
        idempotent_hint=True,    # Same end state if called repeatedly
        open_world_hint=True,
    ),
)

# HTTP PUT without version control (special case)
@mcp.tool(
    title="Write File",
    annotations=ToolAnnotations(
        idempotent_hint=True,  # Same content = same end state
        open_world_hint=True,
    ),
)
```

**Key Principles**:
- **Idempotency**: Same inputs → same result. ETags change after updates, making them non-idempotent
- **Destructive**: Operations that permanently delete/overwrite data
- **Open World**: All Nextcloud tools access external service (open_world_hint=True)
- **Titles**: Use human-readable names, not snake_case function names

**See**: `docs/ADR-017-mcp-tool-annotations.md` for detailed rationale and examples

### Project Structure
- `packages/nextcloud-client/src/nextcloud_client/` - HTTP clients for Nextcloud APIs
- `nextcloud_mcp_server/server/` - MCP tool/resource definitions
- `nextcloud_mcp_server/auth/` - OAuth/OIDC authentication
- `nextcloud_mcp_server/models/` - Pydantic response models
- `nextcloud_mcp_server/providers/` - Unified embedding provider infrastructure
- `tests/` - Layered test suite (unit, smoke, integration, load)

### Provider Architecture (ADR-015)

**Unified Provider System** for embeddings:

**Location:** `nextcloud_mcp_server/providers/`
- `base.py` - `Provider` ABC
- `registry.py` - Auto-detection and factory pattern
- `ollama.py` - Ollama provider
- `bedrock.py` - Amazon Bedrock provider
- `simple.py` - Simple in-memory provider (embeddings only, fallback)

**Usage:**
```python
from nextcloud_mcp_server.providers import get_provider

provider = get_provider()  # Auto-detects from environment

# Check capabilities
if provider.supports_embeddings:
    embeddings = await provider.embed_batch(texts)
```

**Environment Variables:**

Bedrock:
- `AWS_REGION` - AWS region (e.g., "us-east-1")
- `BEDROCK_EMBEDDING_MODEL` - Embedding model ID (e.g., "amazon.titan-embed-text-v2:0")
- `AWS_ACCESS_KEY_ID`, `AWS_SECRET_ACCESS_KEY` - Optional, uses AWS credential chain

Ollama:
- `OLLAMA_BASE_URL` - API URL (e.g., "http://localhost:11434")
- `OLLAMA_EMBEDDING_MODEL` - Embedding model (default: "nomic-embed-text")
- `OLLAMA_VERIFY_SSL` - SSL verification (default: "true")

Simple (fallback, no config needed):
- `SIMPLE_EMBEDDING_DIMENSION` - Dimension (default: 384)

**Auto-Detection Priority:** Bedrock → Ollama → Simple

**Note:** the legacy `nextcloud_mcp_server.embedding` package and its
`get_embedding_service()` wrapper were removed — call `get_provider()` directly.
`BM25SparseEmbeddingProvider` / `get_bm25_service()` and the embedding-gateway
clients live under `providers/` (`bm25.py`, `gateway.py`, `gateway_batch.py`).

**For Details:** See `docs/ADR-015-unified-provider-architecture.md`

## Development Commands (Quick Reference)

### Testing
```bash
# Fast feedback (recommended)
# Select unit tests by MARKER, not by directory: ~250 unit-marked tests live
# outside tests/unit/ (tests/client/, tests/test_models.py, ...), so
# `pytest tests/unit/` silently skips them.
uv run pytest -m unit -q                        # Unit tests (~3min)
uv run pytest -m unit -n auto -q                # Same, across all cores (~1.5min)
uv run pytest -m smoke -v                       # Smoke tests (~30-60s)

# Integration tests
uv run pytest -m "integration and not oauth" -v # Without OAuth (~2-3min)
uv run pytest -m oauth -v                       # OAuth only (~3min)
uv run pytest                                   # Full suite (~4-5min)

# Contract tests (Pact — ADR-029; broker-gated, skip without PACT_BROKER)
uv run pytest -m contract tests/contract/ -v

# Coverage
uv run pytest --cov

# Specific tests after changes
uv run pytest tests/server/test_mcp.py -k "notes" -v
uv run pytest tests/client/notes/test_notes_api.py -v
```

**Important**: With Docker available, rebuild the correct container after code
changes before running integration tests against it:
- Single-user tests: `docker compose up --build -d mcp`
- Login Flow tests: `docker compose up --build -d mcp-login-flow`
- Keycloak tests: `docker compose up --build -d mcp-keycloak`

Without Docker, skip this step and follow *Working without Docker* below.

### Working without Docker

Coding agents and sandboxes often have no Docker daemon. There:

- **Don't** try to start, build or rebuild containers, and don't run the
  `integration`, `oauth`, `smoke` or other stack-backed tests: they need the
  compose stack and will only error or time out.
- **Do** run the unit tests related to your change: the test files for the
  modules you touched (`uv run pytest -m unit <those test files> -q`), plus
  the repository-wide guard tests at the root of `tests/`
  (`uv run pytest -m unit tests/test_*.py tests/unit/test_*boundary*.py -q`).
  Contract tests (`uv run pytest -m contract tests/contract/`) run without
  Docker too; run them when you touch a pact.
- Run the linters and the `pre-push-review` skill as usual (see *Code Quality*
  above); none of them need Docker.
- **Leave the full suite to CI**: the unit, integration and Pact workflows run
  on every PR. Say in the PR which tests you ran locally and which you left to CI.

### Running the Server
```bash
# Local development
export $(grep -v '^#' .env | xargs)
uv run mcp run --transport sse nextcloud_mcp_server.app:mcp

# Docker development (rebuilds after code changes)
docker compose up --build -d mcp        # Single-user (port 8000)
docker compose up --build -d mcp-login-flow  # Login Flow v2 (port 8004)
docker compose up --build -d mcp-keycloak  # Keycloak OAuth (port 8002)
```

### Astrolabe submodule mount (do NOT mount by default)

The `third_party/astrolabe` submodule mount in `docker-compose.yml`
(`./third_party/astrolabe:/opt/apps/astrolabe:ro`) is **commented out by
default and should stay that way**. With it unmounted, the stack installs the
most recently **published** Astrolabe version from the Nextcloud app store —
which is the correct baseline for almost all work, including CI.

Only uncomment the mount when developing features that are **tightly coupled**
to unreleased Astrolabe changes and need the local submodule build integration-
tested in CI. Re-comment it before the change is considered done — a left-on
mount silently pins CI to the local checkout instead of the published app, and
breaks for anyone without the submodule built. (See PR #872.)

### Environment Setup
```bash
uv sync                # Install dependencies
uv sync --group dev    # Install with dev dependencies
```

### Load Testing
```bash
# Quick test (default: 10 workers, 30 seconds)
uv run python -m tests.load.benchmark

# Custom concurrency and duration
uv run python -m tests.load.benchmark -c 20 -d 60

# Export results for analysis
uv run python -m tests.load.benchmark --output results.json --verbose
```

**Expected Performance**: 50-200 RPS for mixed workload, p50 <100ms, p95 <500ms, p99 <1000ms.

## Signing in locally

- **Start the stack**: `docker compose up -d app` (see *Running the Server* above
  for the MCP services).
- **Address**: Nextcloud at `http://localhost:8080` (sign-in page
  `http://localhost:8080/index.php/login`).
- **User**: the admin `admin` / `admin` (`NEXTCLOUD_ADMIN_USER` /
  `NEXTCLOUD_ADMIN_PASSWORD` in `docker-compose.yml`). The default stack has no
  second Nextcloud user. For the user of the optional `ldap` profile, see
  [LDAP Testing](#ldap-testing-gh-980-reproduction).
- **What to type**: the user name in "Account name or email", the password in
  "Password", then click "Log in".
- **Wrong sign-in**: the browser stays on the login page and Nextcloud shows its
  wrong-login message. Brute-force protection and rate limiting are off in this
  stack (`app-hooks/post-installation/01-disable-security-protections.sh`), so you
  can try again right away.
- **Keycloak** (only with the `keycloak` service, see [Keycloak OAuth Testing](#keycloak-oauth-testing)
  below), two separate logins:
  - Realm `nextcloud-mcp` user: `admin` / `admin` (from
    `keycloak/realm-export.json`). This is the login for the OAuth sign-in on
    `http://localhost:8888/realms/nextcloud-mcp/`.
  - Keycloak admin console: `http://localhost:8888/admin/` with the bootstrap admin
    `admin` / `admin` (`KC_BOOTSTRAP_ADMIN_USERNAME` /
    `KC_BOOTSTRAP_ADMIN_PASSWORD` in `docker-compose.yml`).

## Database Inspection

**Credentials**: root/password, nextcloud/password, database: `nextcloud`

**Do NOT use `docker compose exec db mariadb` or `docker compose exec <service> sqlite3` directly.** Use the wrapper scripts below instead -- they handle credentials, output formatting, and avoid repeated docker exec approvals.

### MariaDB (Nextcloud)

Use `scripts/dbquery.py` for all MariaDB queries:

```bash
# Basic query
./scripts/dbquery.py "SELECT COUNT(*) FROM oc_users"

# Vertical output (one column per line) - useful for wide tables
./scripts/dbquery.py -E "SELECT * FROM oc_oidc_clients LIMIT 1"

# With different credentials
./scripts/dbquery.py -u nextcloud -p nextcloud "SHOW TABLES"
```

**Important Tables**:
- `oc_oidc_clients` - OAuth client registrations (DCR)
- `oc_oidc_client_scopes` - Client allowed scopes
- `oc_oidc_access_tokens` - Issued access tokens
- `oc_oidc_authorization_codes` - Authorization codes
- `oc_oidc_registration_tokens` - RFC 7592 registration tokens
- `oc_oidc_redirect_uris` - Redirect URIs

### SQLite (MCP Services)

Use `scripts/sqlitequery.py` for all SQLite queries:

```bash
# List tables
./scripts/sqlitequery.py ".tables"

# Query specific service
./scripts/sqlitequery.py -s oauth "SELECT * FROM refresh_tokens"
./scripts/sqlitequery.py -s keycloak "SELECT * FROM oauth_clients"
./scripts/sqlitequery.py -s basic "SELECT * FROM app_passwords"

# With column headers
./scripts/sqlitequery.py --column "SELECT * FROM audit_logs LIMIT 5"

# JSON output
./scripts/sqlitequery.py --json "SELECT * FROM oauth_sessions"

# View schema
./scripts/sqlitequery.py -s oauth ".schema refresh_tokens"
```

**Services**: `mcp` (default), `oauth`, `keycloak`, `basic`

**SQLite Tables**:
- `refresh_tokens` - OAuth refresh tokens with user profiles
- `audit_logs` - Security audit trail
- `oauth_clients` - DCR OAuth client credentials
- `oauth_sessions` - OAuth flow session state
- `app_passwords` - Multi-user BasicAuth passwords
- `alembic_version` - Migration tracking

## Architecture Quick Reference

**For detailed architecture, see:**
- `docs/comparison-context-agent.md` - Overall architecture
- `docs/login-flow-v2.md` - OAuth/OIDC integration patterns and architecture
- `docs/ADR-004-progressive-consent.md` - Progressive consent implementation

**Core Components**:
- `nextcloud_mcp_server/app.py` - MCPServer entry point
- `packages/nextcloud-client/src/nextcloud_client/` - HTTP clients (Notes, Calendar, Contacts, Tables, WebDAV)
- `nextcloud_mcp_server/server/` - MCP tool/resource definitions
- `nextcloud_mcp_server/auth/` - OAuth/OIDC authentication

**Supported Apps**: Notes, Calendar (CalDAV + VTODO tasks), Contacts (CardDAV), Tables, WebDAV, Deck, Cookbook

**Key Patterns**:
1. `NextcloudClient` orchestrates all app-specific clients
2. `BaseNextcloudClient` provides common HTTP functionality + retry logic
3. MCP tools use context pattern: `get_client(ctx)` → `NextcloudClient`
4. All operations are async using httpx2

### Deployment Modes

The server supports three deployment modes, controlled by environment variables and docker compose profiles:

**1. Single-User** (profile: `single-user`)
- Set `NEXTCLOUD_USERNAME` + `NEXTCLOUD_PASSWORD` (app password)
- One shared Nextcloud identity for all MCP requests
- Stateless, no persistent storage needed
- Best for: personal instances, local development

**2. Multi-User BasicAuth** (profile: `multi-user-basic`)
- Set `MCP_DEPLOYMENT_MODE=multi_user_basic`
- Each MCP client provides credentials via HTTP Authorization header
- Per-request client creation from extracted credentials
- Best for: internal deployments where users manage their own Nextcloud credentials

**3. Login Flow v2** (profile: `login-flow`)
- Browser-based app password acquisition via Nextcloud's native Login Flow v2 API
- Per-user app passwords stored encrypted in SQLite
- Application-level scope enforcement (defense-in-depth)
- Works with any Nextcloud 16+ instance (no special apps required)
- Best for: production multi-user deployments, OAuth MCP integration
- See `docs/ADR-022-login-flow-v2.md` for architecture details

## Breaking changes: gate on versions, never on merge order

This service is **0.x**, so breaking changes are allowed. What is required is
that a breaking change is **discoverable by version** — not that deploys happen
in a particular sequence.

**Do not write "merge X first" / "deploy A before B" in a PR description.** Merge
order is a property of one moment; it is invalidated by a rollback, a staged
rollout, a hotfix branch, or anyone deploying the two services independently —
which is the normal case, since `astrolabe` ships through the Nextcloud App
Store on its own cadence. A version recorded against the change stays true
forever; an instruction about ordering is stale the day after it merges.

### What is required

1. **A `BREAKING CHANGE:` footer on the commit that lands it**, naming what was
   removed or changed. release-please is configured with
   `bump-minor-pre-major` (`release-please-config.json`), so that footer bumps
   the **minor** version and writes the entry into `CHANGELOG.md` keyed to the
   released version. That CHANGELOG entry is the contract.
2. **State the version in the PR description** — "removed in 0.142.0", from the
   open release PR — rather than naming another PR to merge first. Cross-repo
   PRs may still link each other for context; they must not claim an ordering
   requirement.
3. **Where a consumer needs to adapt at runtime**, gate on an advertised
   capability rather than an assumed deployment. `GET /api/v1/status` already
   returns `management_api_version` and `supported_search_types` for exactly
   this; astrolabe's `SearchCapabilities` is the existing precedent for reading
   them and hiding UI the server cannot serve.

### Why this matters here

The two services are versioned and released independently. A consumer running an
older release must degrade — a removed endpoint returns 404, and the caller
handles it — rather than depend on having been upgraded first. If a change
genuinely cannot degrade, that is a signal the endpoint needed a deprecation
window (keep it, log on use, remove a version later), not a merge-order note.

## MCP Response Patterns (CRITICAL)

**Every MCP tool MUST return a Pydantic model that inherits from `BaseResponse`
(`nextcloud_mcp_server/models/base.py`) — never a raw `dict`, `list`, or
`List[Dict]`.** Raw `list`/`List[Dict]` returns are mangled by MCPServer into dicts
with numeric string keys; raw `dict` returns silently bypass the typed schema and
the `success`/`timestamp` envelope every other tool provides, so clients can't rely
on a consistent contract. This applies to **all** tools — list/search *and*
single-resource reads, writes, and status results alike.

**This is a review gate.** A new or modified `@mcp.tool` that returns a bare
`dict`/`list` — or that lacks a `-> <SomeResponse>` return annotation — is a
required-changes finding (reviewers, including the Claude review bot, must flag it).

**Correct Pattern**:
1. Client methods return raw data (`dict` / `list[dict]`).
2. MCP tools convert that into a Pydantic model and return it.
3. The model inherits from `BaseResponse` — list/search tools expose a `results`
   field + metadata; single-resource tools return a purpose-built model (e.g.
   `ReadFileResponse`, `WriteFileResponse`, `UpdateNoteResponse`).
4. The tool's signature carries the `-> <Model>` return annotation.

**Reference implementations**:
- `nextcloud_mcp_server/models/notes.py` - `SearchNotesResponse`, `UpdateNoteResponse`
- `nextcloud_mcp_server/models/webdav.py` - `SearchFilesResponse`, `ReadFileResponse`, `WriteFileResponse`
- `nextcloud_mcp_server/server/{notes,webdav}.py` - Tool examples

**Testing**:
- Through the MCP client the response is JSON — extract the field you need
  (`data["results"]`, `data["content"]`, ...) from the parsed object, not `data`.
- Calling a tool's `.fn` directly in a unit test returns the **model instance** —
  use attribute access (`result.content`), not `result["content"]`.

> Any remaining tools that still return raw dicts are pre-existing debt being
> migrated to typed `BaseResponse` models (tracked on Deck board 12). New code must
> not add to that debt.

## Testing Best Practices (MANDATORY)

### Always Run Tests
- **Run tests to completion** before considering any task complete: the tests
  your environment can run. Without Docker that is the related unit tests, and
  CI runs the rest (see *Working without Docker* above)
- **Rebuild the correct container** after code changes when Docker is available
  (see Development Commands above); without Docker, skip it
- **If tests require modifications**, ask for permission before proceeding

### End-to-end + contract coverage for API surface (MANDATORY — review gate)

Any PR that **adds or changes API surface** — an MCP tool, an HTTP `/api/v1/*`
route, or a cross-service provider/consumer boundary — MUST ship, in the same PR,
with:

- **End-to-end** coverage exercising the real flow against a running stack
  (`tests/integration/` full-stack Docker tests, or `tests/smoke/`; there is no
  dedicated `e2e` marker yet — extend the integration tier), and
- **Contract (Pact)** coverage for every cross-service boundary it touches.

This service participates in Pact contract tests (ADR-029) under
`tests/contract/` — run `uv run pytest -m contract tests/contract/`. It is:

- a **consumer** of `astrolabe-cloud-gateway` (sync `POST /v1/ocr` and batch
  `POST /v1/ocr/batch` + `GET /v1/ocr/batch/{job_id}`) and of `astrolabe` (OCS
  capabilities + credentials-status),
- a **provider** of the `/api/v1/*` API that the `astrolabe` Nextcloud app
  consumes (verified via `test_mcp_provider_verification.py`), and
- a **provider** of the `POST /mcp` JSON-RPC surface astrolabe drives for the
  MCP App viewer. It is a separate pacticipant, `nextcloud-mcp-server-mcp`,
  verified by `test_mcp_jsonrpc_provider_verification.py` against an
  in-process stateless server with faked provider states (ADR-043 §9A).
  Locally: `PACT_MCP_PACT_DIR=<dir with astrolabe's pact> uv run pytest -m
  contract tests/contract/test_mcp_jsonrpc_provider_verification.py`.

**Upstream Nextcloud is not a Pact participant.** The Nextcloud server and its
apps that we don't own (Mail, WebDAV, `/core/preview`, Notes, Deck, Tables, …)
can't run a provider verifier, and a consumer pact nobody verifies would never
fail when they change. For those boundaries the **integration lanes against a
real Nextcloud are the contract** (e.g. `tests/integration/test_mail_greenmail.py`).
A tool that only calls upstream Nextcloud needs e2e coverage, not a pact. See
ADR-029 → *Upstream Nextcloud apps*.

**Reviewers (including the Claude review bot) must flag any API-surface PR that
lacks e2e + contract coverage** as a required change under "Test coverage". If a
tier does not exist yet, say so explicitly in the PR and open/track a follow-up
card (Deck board 11) — never leave the gap silent.

Known gaps (tracked on board 11):

- Provider verification currently covers only the **public** endpoints
  (`/api/v1/status`, `/api/v1/vector-sync/status`) and the webhook ingress
  (`POST /webhooks/nextcloud`, state `the webhook ingress is configured`; the
  verifier sends `PACT_WEBHOOK_SECRET` as the bearer). The authenticated surface
  (`/search`, `/apps`, `/chunk-context`,
  `/vector-sync/purge`, per-user app-password/session routes) is **unverified**
  pending the ADR-029 phase-4 Bearer-token/provider-state hook.
- The gateway **embeddings** consumer pact covers one interaction: a *truncated*
  request (`dimensions`), pinning the base64 wire format and the returned width
  (`test_gateway_embeddings_consumer.py`). The full-width request, batch input,
  and the 400 for an unsupported width are not pacted. (`/v1/models`, rerank and
  OCR have their own consumer pacts. Image embeddings are covered in
  `test_gateway_image_embeddings_consumer.py`: catalogue confirmation, image
  items, text into image space, and the coded `unsupported_mime_type` and
  `invalid_image` 422s.)
- There is **no dedicated `e2e` tier** (no `e2e` marker/dir); full-stack behavior
  is spread across `tests/integration/` + `tests/smoke/`.
- `can-i-deploy` fails on a failed verification, but only warns when production
  has not verified a changed pact yet (Deck #1462).
- Mail **send** (`/apps/mail/api/outbox`) has no passing e2e test:
  `test_send_message_via_outbox` is `xfail`, because Mail returns a 500 for a
  CLI-provisioned GreenMail account. Only the outbox *create* step is
  exercised.

### Use Existing Fixtures
See `tests/conftest.py` for 2888 lines of test infrastructure:
- `nc_mcp_client` - MCP client for tool/resource testing (uses `mcp` container)
- `nc_mcp_oauth_client` - MCP client for OAuth testing (uses `mcp-login-flow` container)
- `nc_client` - Direct NextcloudClient for setup/cleanup
- `temporary_note`, `temporary_addressbook`, `temporary_contact` - Auto-cleanup

### Writing Mocked Unit Tests
For client-layer response parsing tests, use mocked HTTP responses:

```python
async def test_notes_api_get_note(mocker):
    """Test that get_note correctly parses the API response."""
    mock_response = create_mock_note_response(
        note_id=123,
        title="Test Note",
        content="Test content",
        category="Test",
        etag="abc123",
    )

    mock_make_request = mocker.patch.object(
        NotesClient, "_make_request", return_value=mock_response
    )

    client = NotesClient(mocker.AsyncMock(spec=httpx2.AsyncClient), "testuser")
    note = await client.get_note(note_id=123)

    assert note["id"] == 123
    mock_make_request.assert_called_once_with("GET", "/apps/notes/api/v1/notes/123")
```

**Mock helpers in `tests/conftest.py`**: `create_mock_response()`, `create_mock_note_response()`, `create_mock_error_response()`

**When to use**: Response parsing, error handling, request parameter building
**When NOT to use**: CalDAV/CardDAV/WebDAV protocols, OAuth flows, end-to-end MCP testing

### Property-based tests (Hypothesis)

Unit tier only. When a test's inputs form a family, test a property instead of
listing cases in `@pytest.mark.parametrize`. A property needs fewer tests, and it
has found real bugs here that the hand-picked lists missed: CRLF splitting in
`apply_edits`, non-idempotent `normalize_etag`, vCard N slot shifting, and
parsers that raised on `Infinity` or an unknown XML encoding.

- **Couple input and expected output in a composite strategy.** An
  `@st.composite` returns `(input, expected)`, built together, so the test does
  not re-derive the answer. Examples: `transported_etags` in
  `tests/unit/client/test_webdav.py` and `statuscodes` in
  `tests/unit/client/test_ocs.py`.
- **Never discard an input with an early `return`.** Hypothesis counts a
  returned example as a *pass*, so a `return` on an input the test does not
  cover inflates the run with examples that checked nothing. Prefer, in order:
  1. a strategy that only generates what the test covers (a composite, or
     required keys in `fixed_dictionaries`);
  2. `assume(...)` inside the test for a condition across several drawn values.
     Hypothesis then discards the example and raises a `filter_too_much`
     health check if it discards too many;
  3. `.filter` only for a condition on a single strategy.

  A `return` is fine only to **end a branch whose outcome was already
  asserted**: `except InvalidBoardError: return` in a "raises only X"
  property, or `pytest.raises(...)` followed by `return`.
- **Check that generation reaches the asserted branch.** A branching property
  (`if result is None: return`) is only as good as the share of draws reaching
  the other branch. Mutation-style strategies (every key optional *and*
  wrong-typed) can reach it on ~0% of draws, leaving those assertions run only
  by `@example`s. When a new property branches, sample the strategy once, e.g.
  by recording the branch in a counter over 500 draws. If one side is starved,
  add a strategy for the well-formed shape, either mixed in with `|` or as its
  own property. Example: `note_payloads` beside `webhook_payloads` in
  `tests/unit/test_webhook_parser.py`. Use `hypothesis.event("…")` to make the
  split visible in `--hypothesis-show-statistics`.
- **Draw text that the code can encode.** `st.characters()` without
  `codec="utf-8"` can yield lone surrogates, which raise `UnicodeEncodeError`
  in `.encode()`. CI's derandomized `ci` profile can miss this for months, so
  it surfaces only as a local flake.
- **Pin every bug a property found as an `@example`** on that property. The
  regression is then replayed on every run, independent of generation.
- **Parsers of untrusted input** (webhook payloads, OCS/DAV bodies, provider
  responses) get a "never raises" property over arbitrary JSON or bytes, with
  floats left in. `json.loads` accepts `Infinity` and `NaN`.
- **Keep an example test when it pins a single decision**, not a family of
  inputs. For example, the 997 wording, or absent `meta` being treated as
  success.
- **Profiles:** Hypothesis loads its built-in `ci` profile automatically in CI
  (derandomized, no deadline). Do not re-register it, or its health-check
  suppression is lost. `tests/conftest.py` loads a local `dev` profile that only
  disables the deadline.
- **Version cap:** `hypothesis` is capped below the next minor version in the
  dev group, so every bump arrives as a Renovate PR.

### OAuth Testing
OAuth tests use **Playwright browser automation** to complete flows programmatically.

**Test Environment**:
- Three MCP containers: `mcp` (single-user), `mcp-login-flow` (Login Flow v2), `mcp-keycloak` (external IdP)
- OAuth tests require `NEXTCLOUD_HOST`, `NEXTCLOUD_USERNAME`, `NEXTCLOUD_PASSWORD` environment variables
- Playwright configuration: `--browser firefox --headed` for debugging
- Install browsers: `uv run playwright install firefox`

**OAuth fixtures**: `nc_oauth_client`, `nc_mcp_oauth_client`, `alice_oauth_token`, `bob_oauth_token`, etc.

**Shared OAuth Client**: All test users authenticate using a single OAuth client (created via DCR, deleted at session end via RFC 7592). Matches production behavior.

**Run OAuth tests**:
```bash
uv run pytest -m oauth -v                        # All OAuth tests
uv run pytest tests/server/oauth/ --browser firefox -v
uv run pytest tests/server/oauth/test_oauth_core.py --browser firefox --headed -v
```

### Keycloak OAuth Testing
**Validates ADR-002 architecture** for external identity providers and offline access patterns.

**Architecture**: `MCP Client → Keycloak (OAuth) → MCP Server → Nextcloud user_oidc (validates token) → APIs`

**Setup**:
```bash
docker compose up -d keycloak app mcp-keycloak
curl http://localhost:8888/realms/nextcloud-mcp/.well-known/openid-configuration
docker compose exec app php occ user_oidc:provider keycloak
```

**Logins**: see [Signing in locally](#signing-in-locally).

**For detailed Keycloak setup, see**:
- `docs/login-flow-v2.md` - OAuth/OIDC configuration (set `OIDC_DISCOVERY_URL` to a Keycloak realm)
- `docs/ADR-002-vector-sync-authentication.md` - Offline access architecture
- `docs/keycloak-multi-client-validation.md` - Realm-level validation

### LDAP Testing (GH #980 reproduction)

The `ldap` lane reproduces GH #980 (DAV paths built from the loginName instead
of the canonical Nextcloud UID). It runs an OpenLDAP server (`vegardit/openldap`)
whose user `alice` logs in as `alice` but is mapped by `user_ldap` to a UID
derived from the LDAP `entryUUID` — so `loginName != UID` **and**
`/remote.php/dav/files/alice/` does not resolve to her real home. This is the
only backend that reproduces #980 live: login-by-email resolves to the real home
(email is a path alias) and `user_oidc` hardcodes `loginName == UID`.

The bug is exercised in **two deployment modes**, each its own CI lane and
marker (the markers are mutually exclusive so the lanes don't overlap):

- **`ldap`** (`-m ldap`) — drives the **multi-user BasicAuth** MCP service
  (port 8003) as `alice`; no browser needed.
- **`login_flow_ldap`** (`-m login_flow_ldap`) — drives the **login-flow** MCP
  service (port 8004): identity via OIDC, API access via a per-user app password
  obtained by completing Login Flow v2 as `alice` (Playwright). Proves the same
  principal resolution holds when the username comes from the OIDC/app-password
  path rather than a BasicAuth header.

Both assert the same WebDAV round-trip lands in alice's real home via
`BaseNextcloudClient._ensure_principal_id` (`current-user-principal` discovery).

**Setup**:
```bash
# ldap lane: openldap + the multi-user-basic MCP service (port 8003).
# user_ldap is auto-configured by app-hooks/post-installation/15-setup-ldap-backend.sh
# (gated on the openldap service; a no-op for every other profile).
docker compose --profile ldap --profile multi-user-basic up --build -d
uv run pytest -m ldap -v

# login_flow_ldap lane: openldap + the login-flow MCP service (port 8004).
docker compose --profile ldap --profile login-flow up --build -d
uv run playwright install chromium --with-deps
uv run pytest -m login_flow_ldap -v
```

> The post-installation hook only runs on a **fresh** Nextcloud install. If you
> add the `ldap` profile to an already-installed dev stack, run the hook by hand:
> `docker compose exec app bash /docker-entrypoint-hooks.d/post-installation/15-setup-ldap-backend.sh`

**Credentials**: LDAP admin `uid=admin,dc=example,dc=org` / `ldap_admin_pw`;
user `alice` / `AlicePass123!` (see `ldap/bootstrap.ldif`).

**Status**: #980's fix (`BaseNextcloudClient._ensure_principal_id`) has landed, so
both `tests/server/ldap/test_ldap_dav_principal.py` and
`tests/server/login_flow/test_ldap_dav_principal.py` are **passing regression
guards** (not xfail) — a failure means the principal-discovery fix regressed in
that deployment mode.

## Integration Testing with Docker

**Nextcloud**: `docker compose exec app php occ ...` for occ commands
**MariaDB**: Use `./scripts/dbquery.py` for queries (see Database Inspection above)
**SQLite**: Use `./scripts/sqlitequery.py` for MCP service databases

### Querying Nextcloud Application Logs

**Use this pattern** to inspect Nextcloud application logs during debugging:

```bash
# View recent log entries
docker compose exec app cat /var/www/html/data/nextcloud.log | jq | tail

# Filter by app
docker compose exec app cat /var/www/html/data/nextcloud.log | jq 'select(.app == "astrolabe")' | tail

# Filter by log level (0=DEBUG, 1=INFO, 2=WARN, 3=ERROR, 4=FATAL)
docker compose exec app cat /var/www/html/data/nextcloud.log | jq 'select(.level >= 3)' | tail

# Search for specific messages
docker compose exec app cat /var/www/html/data/nextcloud.log | jq 'select(.message | contains("OAuth"))' | tail -20

# View full exception traces
docker compose exec app cat /var/www/html/data/nextcloud.log | jq 'select(.exception != null)' | tail -5
```

**Log Structure**: Each entry is a JSON object with fields: `reqId`, `level`, `time`, `remoteAddr`, `user`, `app`, `method`, `url`, `message`, `userAgent`, `version`, `exception`

**For detailed setup, see**:
- `docs/installation.md` - Installation guide
- `docs/configuration.md` - Configuration options
- `docs/authentication.md` - Authentication modes
- `docs/running.md` - Running the server

**For additional information regarding MCP during development, see**:
- `../../Software/modelcontextprotocol/` - MCP spec
- `../../Software/python-sdk/` - Python MCP SDK
