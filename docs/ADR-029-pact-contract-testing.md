# ADR-029: Pact contract testing with astrolabe

> **Note (2026-12-21):** the server-rendered `/app` web UI and the browser
> login (`/oauth/login`, `/oauth/login-callback`, `/oauth/logout`) described
> below were removed because Astrolabe is the UI. Besides MCP, the server now
> offers only the `/api/v1` management API and the MCP App views; provisioning
> goes through the MCP tools (`nc_auth_provision_access` / `nc_auth_check_status`
> or Flow 2). The text below is kept as written.

## Status

Accepted — 2026-06-10

## Context

`nextcloud-mcp-server` (Python/FastMCP) and the `astrolabe` Nextcloud app (PHP)
integrate over HTTP **in both directions**:

- **MCP server → astrolabe** (one call): the background vector-sync reads a
  user's provisioning **status** via
  `GET /apps/astrolabe/api/v1/background-sync/credentials/{user_id}`
  (`nextcloud_mcp_server/auth/astrolabe_client.py`). This returns status only —
  `{success, user_id, has_background_access, sync_type, provisioned_at}`, always
  HTTP 200, and **never the password**. The app password itself flows the other
  way: astrolabe pushes it to the MCP server's `/api/v1/users/{uid}/app-password`.
- **astrolabe → MCP server** (~10 calls): astrolabe's `McpServerClient` consumes
  this server's `/api/v1/*` HTTP API — `status`, `vector-sync/status`, `search`,
  `vector-viz/search`, `webhooks` (GET/POST/DELETE), `apps`, `chunk-context`
  (`nextcloud_mcp_server/app.py` route table, `api/apps.py`).

Today nothing guarantees the two stay wire-compatible. A renamed JSON field or a
changed status code on either side is only caught — if at all — by the heavy
integration matrix (docker-compose, real Nextcloud, minutes per run). We want a
fast, focused signal that fails the moment the contract drifts, runnable in
unit-style CI on either repo independently.

## Decision

Adopt **consumer-driven contract testing with Pact**, with a self-hosted **Pact
Broker in the homelab** as the system of record. GitHub Actions reach the broker
**over Tailscale** (the broker is not publicly exposed).

Because the integration is bidirectional, each repo plays **both** Pact roles:

| Contract | Consumer | Provider | Consumer tooling | Provider tooling |
|----------|----------|----------|------------------|------------------|
| credentials API | nextcloud-mcp-server | astrolabe | `pact-python` | `pact-php` verifier |
| `/api/v1/*` API | astrolabe | nextcloud-mcp-server | `pact-php` | `pact-python` `Verifier` |

### This repo (Python side)

- `pact-python` (v3 API, `from pact import Pact, Verifier, match`) is a **dev**
  dependency.
- Contract tests live under `tests/contract/` behind a `contract` pytest marker,
  kept out of the default `unit` run.
  - **Consumer** (`test_astrolabe_credentials_consumer.py`): drives the real
    `AstrolabeClient` against a Pact mock server, pinning the request shape and
    the two status responses it branches on — provisioned
    (`has_background_access: true`, `sync_type: "app_password"`, integer
    `provisioned_at`) and unprovisioned (`has_background_access: false`). The
    OAuth token fetch is stubbed so only the credentials call is exercised.
    Interactions merge into `tests/contract/pacts/` (git-ignored — pacts are
    published to the broker, not committed).
  - **Provider** (`test_mcp_provider_verification.py`): a `Verifier` harness that
    replays the pacts against `nextcloud-mcp-server` on an **in-process** server
    it starts itself (uvicorn in a thread on a self-bound port). No compose
    stack, Nextcloud, IdP or Qdrant. The routes are the production ones:
    `nextcloud_mcp_server.app.management_routes(settings, mode)`, the function
    `get_app()` calls, built in `login_flow` mode (Astrolabe's deployment mode)
    by `tests/support/provider_app.build_provider_app` from a mutable provider
    world. `get_app()` and its lifespan do not run; the app state the lifespan
    publishes (`oauth_context`, `task_producer`) comes from the world.
    - Real: the handlers and their validation, the bearer check against a fake
      `verify_token_for_management_api`, search-algorithm selection, the rerank
      gate and the reranking itself, the folder resolution, `purge_doc_types`,
      PCA, the webhook parser with its secret check, and a real
      `QdrantVectorStore` over an in-memory Qdrant client seeded with invented
      points.
    - Faked: what lies behind them (token verifier, stored credentials, the
      Nextcloud client with its sharing scope, verify-on-read and the purge's
      admin-group read, the query embedder, the reranker client, the task
      producer). No response body is faked.
    - `_PROVIDER_STATES` is a `dict` (one per surface, merged) passed to
      `state_handler`. Each handler resets the world, then makes its name true.
      A state with no handler fails by name: before `verify()` for a local pact
      dir, as a failed state change in broker mode.
    - Gate: `PACT_PROVIDER_PACT_DIR`, or the broker with `PACT_VERIFY_API=true`.
    - `include_pending()`: the broker decides pending status per pact content
      version, so a pact that has never verified as a whole is pending in full.

### CI (`.github/workflows/pact.yml`)

Three jobs, each joining the tailnet with the shared `tag:github-runner` OAuth
client before touching the broker:

1. **consumer** — generate pacts, publish to the broker tagged with the branch
   and commit SHA.
2. **provider** — verify the pacts against the in-process provider (see
   above), publish verification results, from PRs too.
3. **can-i-deploy** — check `nextcloud-mcp-server` and
   `nextcloud-mcp-server-mcp` against `production`, on PRs and `master`
   (`.github/scripts/can-i-deploy.sh`). A failed verification fails the job. A
   pact that production has not verified yet only warns (Deck #1462).

A broker webhook also starts the **provider** job (`workflow_dispatch`) when a
consumer publishes a changed pact. It verifies only that pact, once with the
latest `master` version and once with the version in production.

Broker-dependent steps are skipped when `PACT_BROKER` is unset (forks).

### Infrastructure (other repos / sessions)

- **Broker**: `pactfoundation/pact-broker` deployed via ArgoCD
  (`homelab-argocd`), backed by the shared Zalando Postgres, reachable at
  `pact-broker.internal.coutinho.io`. Single basic-auth credential from AWS
  Secrets Manager via external-secrets.
- **CI access**: jobs join the tailnet (`tag:github-runner`) and reach the
  broker via the `PACT_BROKER` secret (its Tailscale host). No new Terraform is
  required.

### Required secrets (this repo)

`TS_OAUTH_CLIENT_ID`, `TS_OAUTH_SECRET` (Tailscale github-runner OAuth client),
`PACT_BROKER` (base URL), `PACT_USERNAME`, `PACT_PASSWORD` (broker basic auth).

### Upstream Nextcloud apps (decided 2026-10-29)

Pact covers only boundaries where **both sides are ours**: astrolabe and
astrolabe-cloud-gateway. The Nextcloud server and the upstream apps the MCP
tools wrap (Mail, WebDAV, `/core/preview.png`, Notes, Deck, Tables, …) are
**not** Pact participants:

- Nobody can run a provider verifier for them. A consumer pact on its own only
  restates our client's assumptions, so it would stay green when Mail or core
  changes its API. That is the failure we would want it to catch.
- Making such a pact bite would mean verifying it against the docker-compose
  Nextcloud, with provider states that seed accounts, mail, drafts and files.
  That is the integration matrix again, with extra machinery on top.

For these boundaries the **integration lanes against a real Nextcloud are the
contract**. Examples are `tests/integration/test_mail_greenmail.py` (drafts,
attachment download and image view against Mail + GreenMail) and
`tests/server/test_webdav_*_mcp.py` (conditional `If-Match` writes, previews).
A tool that only calls upstream Nextcloud satisfies the review gate with e2e
coverage. It needs a pact only if it also crosses an astrolabe or gateway
boundary.

## Consequences

- **Fast, independent signal**: either side detects an incompatible change in a
  ~seconds-long job instead of waiting on the integration matrix.
- **Participant names are load-bearing**: the consumer/provider names
  (`nextcloud-mcp-server`, `astrolabe`) must match exactly across both repos and
  the broker. They live in `tests/contract/conftest.py` here and must mirror the
  astrolabe pact tests.
- **Provider states live in the test**: every `given(...)` string needs a
  handler in `_PROVIDER_STATES` that sets up the provider world; a new consumer
  state without one fails the provider job by name.
- **Broker is a homelab dependency**: contract publication/verification needs the
  tailnet and the broker up. Steps degrade to skipped (not failed) on forks,
  where the broker secrets are absent. Everywhere they do run — any non-fork PR
  as well as `master` — a broker outage fails all three jobs.
- **Transient tailnet blips are absorbed, outages are named**: `tailscale up`
  returning does not mean MagicDNS/routes have settled, and the pact FFI reports
  a *transport* failure as the misleading `No pacts found for provider ...
  matching the given consumer version selectors` — i.e. a network blip reads as a
  contract break (this reddened `master` once; a re-run of the same commit was
  green). Each broker-touching job therefore runs
  `.github/scripts/wait-for-pact-broker.sh` after joining the tailnet, and the
  two calls that gate a build — pact publication and provider verification — are
  each retried once. A real outage fails with an explicit "NOT a contract
  failure" annotation; a real contract mismatch is deterministic and still gates.
