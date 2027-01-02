"""Provider verification: astrolabe -> nextcloud-mcp-server /api/v1 API.

The astrolabe Nextcloud app consumes this server's ``/api/v1/*`` HTTP API, the
webhook ingress (``POST /webhooks/nextcloud``) and, from the control plane,
``/internal/vector-store/*``. This test plays the **provider** role: it replays
every interaction of the pacts against ``nextcloud-mcp-server`` and fails if a
response no longer matches the contract.

**In-process, in ``login_flow`` mode** (ADR-029). The test starts the server
itself (a self-bound socket, uvicorn in a thread, ``http://localhost:<port>``)
and needs no compose stack, no Nextcloud, no IdP and no Qdrant. Its routes are
the production ones: ``nextcloud_mcp_server.app.management_routes`` in
``login_flow`` mode, the function ``get_app()`` calls, built by
``tests/support/provider_app.build_provider_app`` from a mutable
``ProviderWorld``. ``get_app()`` and its lifespan do not run; the app state the
lifespan would publish is set from the world.

What is real: the handlers and their validation, the bearer check
(``validate_token_and_get_user`` against a fake verifier), the search
algorithm selection, the rerank capability gate and the webhook parser with
its secret check, ``purge_doc_types``, PCA, and a real ``QdrantVectorStore``
over an in-memory Qdrant client seeded with invented points. What is faked:
what lies behind them (the verifier, the stored credentials, the Nextcloud
client with its sharing scope, verify-on-read and the purge's admin-group
read, the query embedder, the reranker and the task producer). Nothing fakes
a response body. The ``test_state_*`` tests check, with no pact source, that
each state's name holds against the running server.

Every provider state has a handler that first resets the world and then makes
its name true. ``_PROVIDER_STATES`` is a plain ``dict`` (one dict per surface,
merged) handed to ``state_handler``, so a state with no handler fails by name:
- local pacts (``PACT_PROVIDER_PACT_DIR``): the test reads the pacts first and
  fails before ``verify()``, naming every unhandled state;
- broker: pact-python answers the unknown state with HTTP 500 and the pact
  core retries it for about two minutes per interaction before it fails.

Gate (see :func:`_gate`): the module runs with ``PACT_PROVIDER_PACT_DIR``, or
against the broker when ``PACT_BROKER`` (+ ``PACT_USERNAME`` /
``PACT_PASSWORD``) is set **and** ``PACT_VERIFY_API=true``, or the legacy
``PACT_PROVIDER_URL`` opt-in (its value is ignored). A plain
``pytest -m contract`` run (the consumer job) skips it.

Optional: ``PACT_PROVIDER_VERSION``, ``PACT_PROVIDER_BRANCH`` and
``PACT_PUBLISH_RESULTS=true`` publish the verification results.
"""

import os
import socket
import sys
import threading
import time
from collections.abc import Callable, Iterator, Mapping
from contextlib import ExitStack
from unittest.mock import AsyncMock, patch

import pytest
import uvicorn
from pact import Verifier

from tests.support.pact_states import unhandled_states
from tests.support.provider_app import (
    TEST_BEARER,
    FakeReranker,
    FakeTaskProducer,
    ProviderWorld,
    build_provider_app,
    provider_settings,
    seeded_store,
)

PROVIDER_NAME = "nextcloud-mcp-server"


def _gate(env: Mapping[str, str]) -> str | None:
    """The pact source to verify from: ``"local"``, ``"broker"``, or ``None``
    to skip."""
    if env.get("PACT_PROVIDER_PACT_DIR"):
        return "local"
    broker = bool(
        env.get("PACT_BROKER") and env.get("PACT_USERNAME") and env.get("PACT_PASSWORD")
    )
    opted_in = env.get("PACT_VERIFY_API", "").lower() == "true" or bool(
        env.get("PACT_PROVIDER_URL")  # legacy opt-in; the URL itself is unused
    )
    return "broker" if broker and opted_in else None


_SOURCE = _gate(os.environ)

pytestmark = [pytest.mark.contract]

_skip_without_source = pytest.mark.skipif(
    _SOURCE is None,
    reason=(
        "/api/v1 provider verification needs PACT_PROVIDER_PACT_DIR, or "
        "PACT_BROKER (+ PACT_USERNAME/PACT_PASSWORD) with PACT_VERIFY_API=true "
        "(or the legacy PACT_PROVIDER_URL opt-in)."
    ),
)


# --- the provider world ------------------------------------------------------

#: The world the running server reads. States mutate it in place.
_WORLD = ProviderWorld(settings=provider_settings())


def _reset() -> ProviderWorld:
    """Back to the defaults: vector sync and the webhook ingress on, the one
    test bearer accepted, a wired producer, a provisioned non-admin caller
    whose folders exist, no reranker, and a store holding three indexed
    points."""
    _WORLD.settings = provider_settings()
    # Reset in place: the app's oauth_context holds this instance.
    _WORLD.verifier.__init__()
    _WORLD.producer = FakeTaskProducer()
    _WORLD.reranker = None
    _WORLD.groups = []
    _WORLD.provisioned = True
    _WORLD.folder_exists = True
    _use_store(seeded_store())
    _WORLD.extras.clear()
    return _WORLD


def _use_store(store: object) -> None:
    """Make ``store`` the world's store and the one the server reads."""
    from nextcloud_mcp_server.vector.store.factory import (  # noqa: PLC0415
        set_vector_store_override,
    )

    _WORLD.store = store
    set_vector_store_override(store)


def _set(**fields: object) -> None:
    _WORLD.settings = provider_settings(**fields)


# --- /api/v1 and webhook states ---------------------------------------------


def _state_vector_sync_disabled(**_: object) -> None:
    """Vector sync is off: the status lists no search types and an explicit
    algorithm answers 422 ``unsupported_search_type``."""
    _reset()
    _set(vector_sync_enabled=False)


def _state_search_mode_hybrid(**_: object) -> None:
    """Vector sync is on, so every search type is advertised and served; the
    store holds at least two points the caller can read and the embedder
    gives a query embedding, so ``include_pca`` returns ``pca_data``."""
    _reset()
    _set(vector_sync_enabled=True)
    _use_store(seeded_store(points=3))


def _state_reranking_configured(**_: object) -> None:
    """Reranking is on (an invented endpoint) and the reranker scores every
    candidate, so a ``rerank`` request comes back reranked. The store holds
    file and note points, so a search restricted to ``doc_types: ["note"]``
    (the unified search interaction) also finds something to rerank."""
    _reset()
    _set(
        search_rerank_enabled=True,
        search_rerank_url="http://reranker.example.test/rerank",
    )
    _WORLD.reranker = FakeReranker()
    _use_store(seeded_store(points=3, notes=2))


def _state_missing_search_folder(**_: object) -> None:
    """A provisioned caller whose folder lookup finds nothing."""
    _reset()
    _WORLD.folder_exists = False


def _state_no_app_password(**_: object) -> None:
    """The caller has no stored app password: the client lookup raises
    ``NotProvisionedError`` (428)."""
    _reset()
    _WORLD.provisioned = False


def _state_admin_can_purge(**_: object) -> None:
    """The caller is in the ``admin`` group and the store holds file points to
    delete."""
    _reset()
    _WORLD.groups = ["admin"]
    _use_store(seeded_store(points=4))


def _state_webhook_ingress_configured(**_: object) -> None:
    """The secret is the replayed bearer and a task producer is wired."""
    _reset()
    _set(webhook_secret=TEST_BEARER)
    _WORLD.producer = FakeTaskProducer()


_API_STATES: dict[str, Callable[..., None]] = {
    "the server has vector sync disabled": _state_vector_sync_disabled,
    "the server advertises hybrid search support": _state_search_mode_hybrid,
    "the server has reranking configured": _state_reranking_configured,
    "the requested search folder does not exist": _state_missing_search_folder,
    "the calling user has no stored app password": _state_no_app_password,
    "an admin can purge indexed documents": _state_admin_can_purge,
    "the webhook ingress is configured": _state_webhook_ingress_configured,
}


# --- control-plane states (Deck #2699, #2826) --------------------------------


def _state_status_token_configured(**_: object) -> None:
    """``/internal/vector-store/status`` is mounted and accepts the bearer."""
    _reset()
    _set(vector_store_status_token=TEST_BEARER)


def _state_failures_token_configured(**_: object) -> None:
    """``/internal/vector-store/failed-documents/clear`` accepts the bearer."""
    _reset()
    _set(vector_store_failures_token=TEST_BEARER)


def _state_vector_store_opened(**_: object) -> None:
    """Vector sync is on and its store is open."""
    _reset()
    _set(vector_sync_enabled=True)


_CONTROL_PLANE_STATES: dict[str, Callable[..., None]] = {
    "the vector store status token is configured": _state_status_token_configured,
    "the vector store is opened and reachable": _state_vector_store_opened,
    "the failed-documents clear token is configured": _state_failures_token_configured,
}

_PROVIDER_STATES: dict[str, Callable[..., None]] = {
    **_API_STATES,
    **_CONTROL_PLANE_STATES,
}


# --- the in-process server --------------------------------------------------


def _patch_settings(stack: ExitStack) -> None:
    """Point every loaded ``get_settings`` of the server at the world's."""
    from nextcloud_mcp_server import config  # noqa: PLC0415

    original = config.get_settings
    for name, module in list(sys.modules.items()):
        if name.startswith("nextcloud_mcp_server") and (
            getattr(module, "get_settings", None) is original
        ):
            stack.enter_context(
                patch.object(module, "get_settings", lambda: _WORLD.settings)
            )


def _patch_client(stack: ExitStack) -> None:
    """Fake what lies behind the handlers: the Nextcloud client and its
    sharing scope and verify-on-read, the stored credentials, the purge's
    admin-group read, the query embedder and the reranker."""
    from nextcloud_mcp_server.api import vector_sync, visualization  # noqa: PLC0415
    from nextcloud_mcp_server.features import rerank_available  # noqa: PLC0415
    from nextcloud_mcp_server.search import bm25_hybrid, rerank  # noqa: PLC0415
    from nextcloud_mcp_server.search.access_filter import (  # noqa: PLC0415
        AccessibleScope,
    )
    from nextcloud_mcp_server.vector.oauth_sync import (  # noqa: PLC0415
        NotProvisionedError,
    )

    async def client_for(user_id: str, _host: str):
        if not _WORLD.provisioned:
            raise NotProvisionedError(user_id)
        client = AsyncMock()
        client.__aenter__.return_value = client
        client.username = user_id
        client.webdav.get_fileid = AsyncMock(
            return_value=4242 if _WORLD.folder_exists else None
        )
        return client

    async def scope_for(_sharing, user_id: str) -> AccessibleScope:
        return AccessibleScope(owners=[user_id], share_root_ids=[])

    async def verify(_client, results, **_kw):
        # Every indexed point is still readable by its owner.
        return results, 0

    async def basic_auth_for(user_id: str) -> tuple[str, str]:
        if not _WORLD.provisioned:
            raise NotProvisionedError(user_id)
        return user_id, "invented-app-password"

    class _Users:
        def __init__(self, *_a: object) -> None:
            pass

        async def get_user_groups(self, _user: str) -> list[str]:
            return list(_WORLD.groups)

    async def reranker_for(settings):
        return _WORLD.reranker if rerank_available(settings) else None

    async def bm25_service():
        return _WORLD.embedder

    for target, name, value in (
        (visualization, "get_user_client_basic_auth", client_for),
        (visualization, "list_accessible_scope", scope_for),
        (visualization, "verify_search_results", verify),
        (vector_sync, "get_basic_auth_for_user", basic_auth_for),
        (vector_sync, "UsersClient", _Users),
        (rerank, "_get_client", reranker_for),
        (bm25_hybrid, "get_provider", lambda: _WORLD.embedder),
        (bm25_hybrid, "get_bm25_service", bm25_service),
        (bm25_hybrid, "image_search_ready", lambda: False),
    ):
        stack.enter_context(patch.object(target, name, value))
    stack.enter_context(
        patch(
            "nextcloud_mcp_server.api.management._get_stored_scopes",
            AsyncMock(return_value="all"),
        )
    )


@pytest.fixture
def provider_url() -> Iterator[str]:
    """The in-process provider on a free local port (not 8000)."""
    _reset()
    with ExitStack() as stack:
        # Built before settings are patched: assembly reads the world's
        # defaults, with every gated route on.
        app = build_provider_app(_WORLD)
        _patch_settings(stack)
        _patch_client(stack)
        sock = socket.socket()
        sock.bind(("127.0.0.1", 0))
        port = sock.getsockname()[1]

        class _Live:
            async def __call__(self, scope, receive, send):
                app.state.task_producer = _WORLD.producer
                await app(scope, receive, send)

        server = uvicorn.Server(uvicorn.Config(_Live(), log_level="warning"))
        thread = threading.Thread(
            target=server.run, kwargs={"sockets": [sock]}, daemon=True
        )
        thread.start()
        deadline = time.monotonic() + 10
        while not server.started:
            if time.monotonic() > deadline or not thread.is_alive():
                pytest.fail("in-process provider did not start")
            time.sleep(0.05)
        try:
            yield f"http://localhost:{port}"
        finally:
            server.should_exit = True
            thread.join(timeout=10)
            sock.close()
            from nextcloud_mcp_server.vector.store.factory import (  # noqa: PLC0415
                set_vector_store_override,
            )

            set_vector_store_override(None)


def _verifier(url: str) -> Verifier:
    verifier = Verifier(PROVIDER_NAME).add_transport(url=url)
    verifier.state_handler(_PROVIDER_STATES, teardown=False)
    # One bearer on every replayed request: the webhook secret and the token
    # the fake verifier accepts.
    verifier.add_custom_header("Authorization", f"Bearer {TEST_BEARER}")
    return verifier


def _add_local_source(verifier: Verifier, pact_dir: str) -> None:
    """Fail before ``verify()`` when a local pact uses a state with no
    handler, naming them all."""
    if missing := unhandled_states(pact_dir, PROVIDER_NAME, _PROVIDER_STATES):
        pytest.fail(f"pact provider states without a handler: {missing}")
    verifier.add_source(pact_dir)


@_skip_without_source
def test_verify_astrolabe_consumer_pacts(provider_url: str) -> None:
    """The server honours every interaction published against it."""
    verifier = _verifier(provider_url)
    if _SOURCE == "local":
        _add_local_source(verifier, os.environ["PACT_PROVIDER_PACT_DIR"])
    else:
        broker = verifier.broker_source(
            os.environ["PACT_BROKER"],
            username=os.environ["PACT_USERNAME"],
            password=os.environ["PACT_PASSWORD"],
            selector=True,
        )
        # Pending status is decided per pact content version, not per
        # interaction: a pact that has never verified as a whole is pending in
        # full, so none of its failures block this build.
        broker.include_pending()
        # Astrolabe's main branch plus what is deployed or released, which is
        # what can-i-deploy checks this build against (Deck #1457).
        broker.consumer_version(main_branch=True)
        broker.consumer_version(deployed_or_released=True)
        provider_branch = os.environ.get("PACT_PROVIDER_BRANCH")
        if provider_branch:
            broker.provider_branch(provider_branch)
        broker.build()

    if os.environ.get("PACT_PUBLISH_RESULTS", "").lower() == "true":
        verifier.set_publish_options(
            version=os.environ.get("PACT_PROVIDER_VERSION", "dev"),
            branch=os.environ.get("PACT_PROVIDER_BRANCH"),
        )
    verifier.verify()


def test_rejected_bearer_is_401(provider_url: str) -> None:
    """A bearer the fake verifier rejects gets 401 from the real
    ``unified_search``. Needs no pact source."""
    import httpx2  # noqa: PLC0415

    resp = httpx2.post(
        f"{provider_url}/api/v1/search",
        json={"query": "budget"},
        headers={"Authorization": "Bearer another-bearer"},
        timeout=10,
    )
    assert resp.status_code == 401


def test_unhandled_state_fails_before_verify(tmp_path) -> None:
    """A local pact with a state nobody handles fails by name, before the
    verifier runs."""
    import json  # noqa: PLC0415

    (tmp_path / "invented.json").write_text(
        json.dumps(
            {
                "consumer": {"name": "astrolabe"},
                "provider": {"name": PROVIDER_NAME},
                "interactions": [
                    {
                        "description": "an invented request",
                        "providerStates": [
                            {"name": "an invented state nobody handles"}
                        ],
                        "request": {"method": "GET", "path": "/api/v1/status"},
                        "response": {"status": 200},
                    }
                ],
                "metadata": {"pactSpecification": {"version": "3.0.0"}},
            }
        )
    )
    verifier = AsyncMock(spec=Verifier)
    with pytest.raises(pytest.fail.Exception, match="an invented state nobody"):
        _add_local_source(verifier, str(tmp_path))
    verifier.add_source.assert_not_called()


@pytest.mark.parametrize(
    ("env", "expected"),
    [
        ({"PACT_PROVIDER_PACT_DIR": "/pacts"}, "local"),
        (
            {
                "PACT_BROKER": "https://broker.example.test",
                "PACT_USERNAME": "u",
                "PACT_PASSWORD": "p",
                "PACT_VERIFY_API": "true",
            },
            "broker",
        ),
        (
            {
                "PACT_BROKER": "https://broker.example.test",
                "PACT_USERNAME": "u",
                "PACT_PASSWORD": "p",
                "PACT_PROVIDER_URL": "http://localhost:8000",
            },
            "broker",
        ),
        (
            {
                "PACT_BROKER": "https://broker.example.test",
                "PACT_USERNAME": "u",
                "PACT_PASSWORD": "p",
            },
            None,
        ),
    ],
)
@pytest.mark.unit
def test_gate(env: dict[str, str], expected: str | None) -> None:
    assert _gate(env) == expected


# --- each state holds against the in-process server (no pact source) ---------


def _post(url: str, path: str, body: dict) -> "object":
    import httpx2  # noqa: PLC0415

    return httpx2.post(
        f"{url}{path}",
        json=body,
        headers={"Authorization": f"Bearer {TEST_BEARER}"},
        timeout=30,
    )


_SEARCH = {"query": "leadership award", "limit": 10, "include_pca": False}


def test_state_vector_sync_disabled_holds(provider_url: str) -> None:
    _state_vector_sync_disabled()
    resp = _post(provider_url, "/api/v1/search", {**_SEARCH, "algorithm": "semantic"})
    assert resp.status_code == 422, resp.text
    assert resp.json()["supported_search_types"] == []


def test_state_hybrid_serves_pca(provider_url: str) -> None:
    _state_search_mode_hybrid()
    resp = _post(
        provider_url,
        "/api/v1/search",
        {**_SEARCH, "algorithm": "hybrid", "include_pca": True},
    )
    assert resp.status_code == 200, resp.text
    pca = resp.json()["pca_data"]
    assert pca["coordinates_3d"] and pca["query_coords"], resp.text


def test_state_hybrid_refuses_semantic_documents(provider_url: str) -> None:
    _state_search_mode_hybrid()
    resp = _post(
        provider_url,
        "/api/v1/search",
        {**_SEARCH, "algorithm": "semantic", "granularity": "document"},
    )
    assert resp.status_code == 422, resp.text
    assert resp.json()["error"] == "granularity_unsupported_for_algorithm"


def test_state_reranking_holds(provider_url: str) -> None:
    _state_reranking_configured()
    resp = _post(
        provider_url,
        "/api/v1/search",
        {**_SEARCH, "algorithm": "hybrid", "rerank": True, "doc_types": ["file"]},
    )
    assert resp.status_code == 200, resp.text
    body = resp.json()
    assert body["reranked"] is True
    first = body["results"][0]
    assert isinstance(first["rerank_score"], float)
    assert isinstance(first["relevance"], float)
    assert "relevance_source" in first


def test_state_reranking_holds_for_notes(provider_url: str) -> None:
    """The pact's reranked unified search restricts to notes."""
    _state_reranking_configured()
    resp = _post(
        provider_url,
        "/api/v1/search",
        {
            **_SEARCH,
            "algorithm": "hybrid",
            "fusion": "rrf",
            "rerank": True,
            "doc_types": ["note"],
            "include_chunks": True,
            "offset": 0,
            "score_threshold": 0,
        },
    )
    assert resp.status_code == 200, resp.text
    body = resp.json()
    assert body["results"], resp.text
    assert body["total_found"] >= 1
    first = body["results"][0]
    assert first["doc_type"] == "note"
    assert isinstance(first["relevance"], float)
    assert isinstance(first["score"], float)
    assert first["title"]


def test_state_missing_folder_holds(provider_url: str) -> None:
    _state_missing_search_folder()
    resp = _post(
        provider_url,
        "/api/v1/search",
        {**_SEARCH, "algorithm": "hybrid", "path_prefixes": ["/Missing"]},
    )
    assert resp.status_code == 400, resp.text
    assert resp.json()["error"] == "folder_not_found"
    assert resp.json()["folders"] == ["/Missing"]


def test_state_no_app_password_holds(provider_url: str) -> None:
    _state_no_app_password()
    resp = _post(provider_url, "/api/v1/search", {**_SEARCH, "algorithm": "hybrid"})
    assert resp.status_code == 428, resp.text


def test_state_admin_can_purge_holds(provider_url: str) -> None:
    _state_admin_can_purge()
    resp = _post(provider_url, "/api/v1/vector-sync/purge", {"doc_types": ["file"]})
    assert resp.status_code == 200, resp.text
    assert resp.json()["purged"] == {"file": 4}


def test_default_world_is_not_admin(provider_url: str) -> None:
    _reset()
    resp = _post(provider_url, "/api/v1/vector-sync/purge", {"doc_types": ["file"]})
    assert resp.status_code == 403, resp.text


def test_default_world_queues_a_webhook_event(provider_url: str) -> None:
    """The state-less webhook interaction: the default world has the ingress
    configured, so a native file event is queued on the fake producer."""
    _reset()
    resp = _post(
        provider_url,
        "/webhooks/nextcloud",
        {
            "event": {
                "node": {"id": 42, "path": "/pact-user/files/Notes/todo.md"},
                "class": "OCP\\Files\\Events\\Node\\NodeWrittenEvent",
            },
            "user": {"uid": "pact-user", "displayName": "pact-user"},
            "time": 1720000000,
        },
    )
    assert resp.status_code == 200, resp.text
    assert resp.json()["status"] == "queued"
    assert _WORLD.producer is not None and _WORLD.producer.tasks


# --- the four interactions a maintainer replay found failing, as a pact -----

_TYPE = {"matchers": [{"match": "type"}]}
_NUMBER = {"matchers": [{"match": "number"}]}
_NON_EMPTY = {"matchers": [{"match": "type", "min": 1}]}
_RESULT_RULES = {
    "$.results": _NON_EMPTY,
    "$.results[*].doc_type": _TYPE,
    # Astrolabe's published pact pins an integer here; the server sends a
    # string on purpose (``SearchResult.id``). The consumer side is wrong and
    # is fixed in astrolabe, so this local pact uses the string form.
    "$.results[*].id": _TYPE,
    "$.results[*].score": _NUMBER,
    "$.results[*].title": _TYPE,
    "$.total_found": {"matchers": [{"match": "integer"}]},
}
_RESULT = {"doc_type": "note", "id": "12", "score": 0.0328, "title": "Award"}


def _interaction(
    description: str, state: str, path: str, request: dict, body: dict, rules: dict
) -> dict:
    return {
        "description": description,
        "providerStates": [{"name": state}],
        "request": {
            "method": "POST",
            "path": path,
            "headers": {"Content-Type": "application/json"},
            "body": request,
        },
        "response": {
            "status": 200,
            "headers": {"Content-Type": "application/json"},
            "body": body,
            "matchingRules": {"body": rules},
        },
    }


def _four_interactions() -> list[dict]:
    search = {
        "algorithm": "hybrid",
        "fusion": "rrf",
        "include_pca": False,
        "limit": 10,
        "query": "leadership award",
        "rerank": True,
    }
    reranked_rules = {
        **_RESULT_RULES,
        "$.results[*].relevance": _NUMBER,
        "$.results[*].relevance_source": _TYPE,
        "$.results[*].rerank_score": _NUMBER,
    }
    return [
        _interaction(
            "a reranked search request",
            "the server has reranking configured",
            "/api/v1/search",
            search,
            {
                "algorithm_used": "hybrid",
                "reranked": True,
                "results": [
                    {
                        **_RESULT,
                        "relevance": 0.87,
                        "relevance_source": "cross_encoder_calibrated",
                        "rerank_score": 0.91,
                    }
                ],
                "total_found": 1,
            },
            reranked_rules,
        ),
        _interaction(
            "a reranked unified search request",
            "the server has reranking configured",
            "/api/v1/search",
            {
                **search,
                "doc_types": ["note"],
                "include_chunks": True,
                "offset": 0,
                "score_threshold": 0,
            },
            {"results": [{**_RESULT, "relevance": 0.87}], "total_found": 1},
            {**_RESULT_RULES, "$.results[*].relevance": _NUMBER},
        ),
        _interaction(
            "a search page request with the 3D plot",
            "the server advertises hybrid search support",
            "/api/v1/search",
            {
                "algorithm": "hybrid",
                "fusion": "rrf",
                "include_pca": True,
                "limit": 10,
                "query": "leadership award",
            },
            {
                "pca_data": {"coordinates_3d": [[0.12]], "query_coords": [0.0]},
                "results": [_RESULT],
                "total_found": 2,
            },
            {
                **_RESULT_RULES,
                "$.pca_data.coordinates_3d": _NON_EMPTY,
                "$.pca_data.coordinates_3d[*]": _NON_EMPTY,
                "$.pca_data.coordinates_3d[*][*]": _NUMBER,
                "$.pca_data.query_coords": _NON_EMPTY,
                "$.pca_data.query_coords[*]": _NUMBER,
            },
        ),
        _interaction(
            "a request to purge a disabled source's doc types",
            "an admin can purge indexed documents",
            "/api/v1/vector-sync/purge",
            {"doc_types": ["file"]},
            {"purged": {"file": 4}},
            {"$.purged.file": {"matchers": [{"match": "integer"}]}},
        ),
    ]


def test_local_pact_verifies_the_four_replayed_interactions(
    provider_url: str, tmp_path
) -> None:
    """The reranked search, the reranked unified search, the 3D plot and the
    purge, written as a local pact with the request bodies Astrolabe sends,
    verify end to end through the same verifier, states and bearer as the
    real run. A handler that raises or a state that does not hold fails it."""
    import json  # noqa: PLC0415

    (tmp_path / "astrolabe-four.json").write_text(
        json.dumps(
            {
                "consumer": {"name": "astrolabe"},
                "provider": {"name": PROVIDER_NAME},
                "interactions": _four_interactions(),
                "metadata": {"pactSpecification": {"version": "3.0.0"}},
            }
        )
    )
    verifier = _verifier(provider_url)
    _add_local_source(verifier, str(tmp_path))
    verifier.verify()
