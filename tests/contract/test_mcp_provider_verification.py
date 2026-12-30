"""Provider verification: astrolabe -> nextcloud-mcp-server /api/v1 API.

The astrolabe Nextcloud app consumes this server's ``/api/v1/*`` HTTP API
(``lib/Service/McpServerClient.php``: ``search``, ``apps``,
``status``, ``vector-sync/status``, ``chunk-context``,
``vector-viz/search``). This test plays the **provider** role: it pulls the
pacts astrolabe published to the broker and replays each interaction against a
running MCP server, failing if a response no longer matches the contract.

It is **environment-gated** and skips unless a running provider and a pact
source are configured, so it is a no-op in the consumer-only job and in local
unit runs. Wire it into CI against the integration docker stack (see
``.github/workflows/pact.yml``).

Required environment:
- ``PACT_PROVIDER_URL`` — base URL of the running MCP server to verify against
  (e.g. ``http://localhost:8000``).
- One pact source, either:
  - ``PACT_BROKER`` (+ ``PACT_USERNAME`` / ``PACT_PASSWORD``) — verify against
    pacts in the broker, or
  - ``PACT_PROVIDER_PACT_DIR`` — verify against a local directory of pacts.

Optional:
- ``PACT_WEBHOOK_SECRET`` — the provider's ``WEBHOOK_SECRET``, defaulting to
  the one the compose ``mcp`` service uses when ``WEBHOOK_SECRET`` is not
  overridden (what the ``provider`` job starts). Every replayed request
  carries ``Authorization: Bearer <secret>`` so the webhook ingress
  interactions (``POST /webhooks/nextcloud``) are verified for real; the
  public endpoints ignore the header.
- ``PACT_PROVIDER_VERSION`` — provider version (git SHA) to publish results under.
- ``PACT_PROVIDER_BRANCH`` — provider branch for the published results.
- ``PACT_PUBLISH_RESULTS=true`` — publish verification results to the broker.

See ADR-029.
"""

import logging
import os
import time
from collections.abc import Callable

import httpx2
import pytest
from pact import Verifier

logger = logging.getLogger(__name__)

PROVIDER_NAME = "nextcloud-mcp-server"

_PROVIDER_URL = os.environ.get("PACT_PROVIDER_URL")
_BROKER_URL = os.environ.get("PACT_BROKER")
_BROKER_USERNAME = os.environ.get("PACT_USERNAME")
_BROKER_PASSWORD = os.environ.get("PACT_PASSWORD")
_LOCAL_PACT_DIR = os.environ.get("PACT_PROVIDER_PACT_DIR")
# docker-compose.yml: WEBHOOK_SECRET=${WEBHOOK_SECRET:-dev-webhook-secret-change-me}.
# A dev-only placeholder already public in that file, not a credential.
_COMPOSE_WEBHOOK_SECRET = "dev-webhook-secret-change-me"  # noqa: S105
_WEBHOOK_SECRET = os.environ.get("PACT_WEBHOOK_SECRET") or _COMPOSE_WEBHOOK_SECRET

# A usable broker source needs the URL *and* its basic-auth credentials; gating
# on all three keeps a misconfigured CI (broker set, creds missing) a clean skip
# rather than a confusing KeyError at verify time.
_BROKER_READY = bool(_BROKER_URL and _BROKER_USERNAME and _BROKER_PASSWORD)

# Skip the whole module unless we have a provider to hit AND a pact source.
pytestmark = [
    pytest.mark.contract,
    pytest.mark.skipif(
        not _PROVIDER_URL or not (_BROKER_READY or _LOCAL_PACT_DIR),
        reason=(
            "Provider verification needs PACT_PROVIDER_URL and a pact source: "
            "PACT_BROKER (+ PACT_USERNAME/PACT_PASSWORD) or "
            "PACT_PROVIDER_PACT_DIR. Skipped outside CI."
        ),
    ),
]


# Map astrolabe-side provider-state strings -> setup callables. astrolabe's
# consumer pacts declare the ``given(...)`` provider states; add one handler per
# state name here as those pacts are written (seeding qdrant fixtures, etc.). Keep the keys identical to the astrolabe ``given(...)``
# strings. Unhandled states fall through to ``_dispatch_state`` which logs and
# no-ops, so state-less interactions still verify.
def _state_admin_can_purge() -> None:
    """Provider state for astrolabe's consent-purge pact
    (``POST /api/v1/vector-sync/purge``).

    Full verification of this authenticated endpoint (admin OAuth token +
    Nextcloud admin-group check + Qdrant delete) needs the live-stack auth
    test-hook that is the ADR-029 phase-4 follow-up. Until then the interaction
    rides the broker's pending flow (see ``include_pending`` below); this handler
    is registered so the dispatcher recognises the state by name rather than
    logging an "unhandled state" warning.
    """
    # Intentionally empty: no live-stack state to set up yet (phase 4).


def _state_search_mode_hybrid() -> None:
    """Provider state for astrolabe's status pact when it expects the full search
    advertisement (``supported_search_types == ["semantic", "bm25", "hybrid", "exact"]``).

    The integration stack runs with vector sync enabled, so the running server
    already advertises all three types — no setup needed. Registered (not relying
    on the no-op fallback) so the dispatcher recognises the state by name and a
    future config-injection hook has a home. See ADR-031.
    """
    # Default integration server has vector sync enabled; nothing to set up.


def _state_vector_sync_disabled() -> None:
    """Provider state for astrolabe's status pact when it expects no search
    support (``supported_search_types == []``).

    Verifying this against a live server needs the server started with
    ENABLE_SEMANTIC_SEARCH=false (a dedicated provider instance / the ADR-029
    phase-4 config-injection hook); until then the interaction rides the broker's
    pending flow. Registered so the state is recognised by name rather than warned
    about. See ADR-031.
    """
    # No in-process injection into the separate provider yet (phase 4).


def _state_reranking_configured() -> None:
    """Provider state for astrolabe's reranked-search pacts (search page and
    unified search): ``POST /api/v1/search`` with ``rerank: true``, answered
    with ``relevance``.

    Both are bearer-authenticated, and a 200 needs a server with a reranker
    configured, which the integration stack does not run. Seeding both is the
    ADR-029 phase-4 test hook; until then these ride the broker's pending flow
    like the purge pact. Registered so the state is recognised by name.
    """
    # Intentionally empty: no reranker in the provider stack yet (phase 4).


def _state_missing_search_folder() -> None:
    """Provider state for astrolabe's folder-scope pact: ``POST /api/v1/search``
    with a ``path_prefixes`` folder that does not exist, answered 400
    ``folder_not_found`` (GH #1982).

    A 400 needs a provisioned caller (only they resolve folders) behind a bearer
    token, which is the ADR-029 phase-4 test hook. Until then this rides the
    broker's pending flow like the reranked-search pacts. Registered so the
    state is recognised by name.
    """
    # Intentionally empty: no bearer/provisioning hook in the provider yet (phase 4).


def _state_no_app_password() -> None:
    """Provider state for astrolabe's pact on ``POST /api/v1/search`` by a user
    with no stored app password, answered 428.

    Bearer-authenticated, so it rides the broker's pending flow like the other
    search pacts until the ADR-029 phase-4 test hook. Registered so the state is
    recognised by name.
    """
    # Intentionally empty: no bearer hook in the provider yet (phase 4).


#: How long the webhook state waits for vector sync to come up on the provider.
_WEBHOOK_READY_TIMEOUT_SECONDS = 60.0


def _state_webhook_ingress_configured() -> None:
    """Provider state for astrolabe's sync-event delivery pacts
    (``POST /webhooks/nextcloud``, Deck card #2239 and the Notes delivery).

    The ingress answers ``queued`` only when it is mounted (``WEBHOOK_SECRET``
    set) and vector sync is running (a task producer is wired). Probe it with
    an event class the parser ignores, which queues nothing: a ``200 ignored``
    proves both. A 503 means vector sync is still starting, so retry until the
    timeout; anything else (404 unmounted, 401 secret mismatch) fails the
    state, since the interactions could not pass.
    """
    probe = {
        "event": {"class": "OCA\\PactProbe\\Event\\NothingEvent"},
        "user": {"uid": "pact-probe", "displayName": "Pact probe"},
        "time": 0,
    }
    deadline = time.monotonic() + _WEBHOOK_READY_TIMEOUT_SECONDS
    while True:
        resp = httpx2.post(
            f"{_PROVIDER_URL}/webhooks/nextcloud",
            json=probe,
            headers={"Authorization": f"Bearer {_WEBHOOK_SECRET}"},
            timeout=10.0,
        )
        if resp.status_code == 200 and resp.json().get("status") == "ignored":
            return
        if resp.status_code != 503 or time.monotonic() > deadline:
            raise RuntimeError(
                f"Webhook ingress is not ready: HTTP {resp.status_code} {resp.text}"
            )
        time.sleep(2)


#: The provider's VECTOR_STORE_STATUS_TOKEN. Every replayed request carries
#: ``Bearer <webhook secret>`` (``add_custom_header`` below), so the compose
#: ``mcp`` service defaults the token to the same value.
_STATUS_TOKEN = os.environ.get("PACT_VECTOR_STORE_STATUS_TOKEN") or _WEBHOOK_SECRET
_STATUS_PATH = "/internal/vector-store/status"
_STATUS_READY_TIMEOUT_SECONDS = 60.0


def _get_store_status() -> httpx2.Response:
    return httpx2.get(
        f"{_PROVIDER_URL}{_STATUS_PATH}",
        headers={"Authorization": f"Bearer {_STATUS_TOKEN}"},
        timeout=10.0,
    )


def _state_status_token_configured() -> None:
    """Provider state for ``GET /internal/vector-store/status`` (Deck #2699):
    the route is mounted and accepts the bearer the replayed request carries.
    404 (no token or vector sync off) or 401 (another token) fails the state."""
    if _STATUS_TOKEN != _WEBHOOK_SECRET:
        raise RuntimeError(
            "PACT_VECTOR_STORE_STATUS_TOKEN must equal the replayed bearer "
            "(PACT_WEBHOOK_SECRET)"
        )
    resp = _get_store_status()
    if resp.status_code != 200:
        raise RuntimeError(f"Vector store status route: HTTP {resp.status_code}")


_FAILURES_TOKEN = os.environ.get("PACT_VECTOR_STORE_FAILURES_TOKEN") or _WEBHOOK_SECRET
_FAILURES_PATH = "/internal/vector-store/failed-documents/clear"


def _state_failures_token_configured() -> None:
    """Provider state for ``POST /internal/vector-store/failed-documents/clear``
    (Deck #2826): the route is mounted and accepts the replayed bearer, and a
    dry run answers 200.

    The compose provider keeps its vector store inside the ``mcp`` container,
    so this process cannot seed failure records there: the store holds none.
    A consumer interaction must therefore match ``matched``/``cleared`` by
    type and ``by_reason`` as an object with no required keys."""
    if _FAILURES_TOKEN != _WEBHOOK_SECRET:
        raise RuntimeError(
            "PACT_VECTOR_STORE_FAILURES_TOKEN must equal the replayed bearer "
            "(PACT_WEBHOOK_SECRET)"
        )
    resp = httpx2.post(
        f"{_PROVIDER_URL}{_FAILURES_PATH}",
        headers={"Authorization": f"Bearer {_FAILURES_TOKEN}"},
        json={"dry_run": True},
        timeout=10.0,
    )
    if resp.status_code != 200:
        raise RuntimeError(f"Failed-documents clear route: HTTP {resp.status_code}")


def _state_vector_store_opened() -> None:
    """Provider state: the server has opened its vector store and the status
    read answers ``read: "ok"``. Retries while vector sync starts up."""
    deadline = time.monotonic() + _STATUS_READY_TIMEOUT_SECONDS
    while True:
        resp = _get_store_status()
        if resp.status_code == 200 and resp.json().get("read") == "ok":
            return
        if time.monotonic() > deadline:
            raise RuntimeError(
                f"Vector store not opened: HTTP {resp.status_code} {resp.text}"
            )
        time.sleep(2)


_PROVIDER_STATES: dict[str, Callable[[], None]] = {
    "the vector store status token is configured": _state_status_token_configured,
    "the vector store is opened and reachable": _state_vector_store_opened,
    "the failed-documents clear token is configured": _state_failures_token_configured,
    "the webhook ingress is configured": _state_webhook_ingress_configured,
    "the requested search folder does not exist": _state_missing_search_folder,
    "the calling user has no stored app password": _state_no_app_password,
    "the server has reranking configured": _state_reranking_configured,
    "an admin can purge indexed documents": _state_admin_can_purge,
    # Search advertisement states for GET /api/v1/status (ADR-031); the astrolabe
    # UI consumer pact declares one of these to assert supported_search_types.
    # Keys must match the consumer ``given(...)`` strings in
    # test_mcp_status_search_types_consumer.py / astrolabe's published pact.
    "the server advertises hybrid search support": _state_search_mode_hybrid,
    "the server has vector sync disabled": _state_vector_sync_disabled,
    # "vector sync has indexed documents": _state_vector_sync_ran,
    # "the search index returns a hit for 'budget'": _state_search_has_hit,
}


def _dispatch_state(state: str, **kwargs) -> None:
    """Provider-state dispatcher passed to the verifier.

    Looks up a registered handler by state name; logs and no-ops for unknown
    states so contracts that don't require seeded state (``/api/v1/status``,
    ``/api/v1/vector-sync/status``) verify without a handler.
    """
    if kwargs.get("action") == "teardown":
        # Every handler only sets up (or checks) state; nothing to undo.
        return
    handler = _PROVIDER_STATES.get(state)
    if handler is None:
        # Log any params astrolabe passed so they're visible once real handlers
        # need them (e.g. given("user X exists", params={"user_id": ...})).
        logger.warning(
            "No provider-state handler registered for %r (params=%s); no-op",
            state,
            kwargs,
        )
        return
    handler()


def test_verify_astrolabe_consumer_pacts() -> None:
    """Verify the MCP server honours every interaction astrolabe published."""
    verifier = Verifier(PROVIDER_NAME).add_transport(url=_PROVIDER_URL)
    verifier.state_handler(_dispatch_state, teardown=True)
    # The webhook ingress authenticates with the shared secret; the public
    # endpoints ignore the header, and the OAuth-authenticated ones ride the
    # pending flow until the phase-4 token hook exists.
    verifier.add_custom_header("Authorization", f"Bearer {_WEBHOOK_SECRET}")

    if _BROKER_READY:
        # selector=True to opt into pending pacts: a new/authenticated contract
        # (e.g. the consent-purge endpoint) reports as *pending* instead of
        # failing this build until provider verification of the authenticated
        # surface is stood up (ADR-029 phase 4). Already-verified interactions
        # (GET /api/v1/status) stay blocking.
        #
        # Selectors: astrolabe's main branch plus whatever astrolabe version is
        # deployed/released. The latter is what can-i-deploy checks this build
        # against, so without it the matrix has no row for production (Deck
        # #1457).
        broker = verifier.broker_source(
            _BROKER_URL,
            username=_BROKER_USERNAME,
            password=_BROKER_PASSWORD,
            selector=True,
        )
        broker.include_pending()
        broker.consumer_version(main_branch=True)
        broker.consumer_version(deployed_or_released=True)
        provider_branch = os.environ.get("PACT_PROVIDER_BRANCH")
        if provider_branch:
            broker.provider_branch(provider_branch)
        broker.build()
    else:
        assert _LOCAL_PACT_DIR is not None  # guaranteed by module skipif
        verifier.add_source(_LOCAL_PACT_DIR)

    if os.environ.get("PACT_PUBLISH_RESULTS", "").lower() == "true":
        version = os.environ.get("PACT_PROVIDER_VERSION", "dev")
        verifier.set_publish_options(
            version=version,
            branch=os.environ.get("PACT_PROVIDER_BRANCH"),
        )

    # Raises (failing the test) if any interaction does not match.
    verifier.verify()
