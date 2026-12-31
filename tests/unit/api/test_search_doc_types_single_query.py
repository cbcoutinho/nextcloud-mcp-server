"""Several doc_types are ONE ``search_algo.search`` call (ADR-047 §13), on
POST /api/v1/search, /api/v1/vector-viz/search and the MCP tool's candidate
retrieval; results are ranked once across the types, by relevance only."""

from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from starlette.applications import Starlette
from starlette.routing import Route
from starlette.testclient import TestClient

from nextcloud_mcp_server.api.visualization import unified_search, vector_search
from nextcloud_mcp_server.search.algorithms import SearchResult
from nextcloud_mcp_server.server.semantic import (
    _consent_narrowed_doc_types,
    _retrieve_candidates,
)

pytestmark = pytest.mark.unit

_TYPES = ["note", "file", "deck_card"]
_ALL = [*_TYPES, "calendar", "news_item"]


def _fake_index(**kwargs) -> list[SearchResult]:
    """An invented index of every type; honours the type filter like a store."""
    wanted = kwargs.get("doc_types") or _ALL
    rows = [
        SearchResult(
            id=str(i), doc_type=t, title=f"{t}-{i}", excerpt="x", score=0.9 - i / 100
        )
        for i, t in enumerate(_ALL * 3)
    ]
    return [r for r in rows if r.doc_type in wanted][: kwargs.get("limit", 10)]


def _post(path: str, endpoint, body: dict) -> tuple[dict, AsyncMock]:
    settings = MagicMock()
    settings.vector_sync_enabled = True
    settings.usage_metering_enabled = False
    settings.search_rerank_enabled = False

    algo = MagicMock()
    algo.search = AsyncMock(side_effect=_fake_index)
    algo.query_token_count = 0
    algo.query_embedding = None

    client = MagicMock()
    client.sharing = MagicMock()
    client.__aenter__ = AsyncMock(return_value=client)
    client.__aexit__ = AsyncMock(return_value=False)
    scope = MagicMock(owners=["alice"], share_root_ids=[])

    async def _verify(nc_client, results, **kwargs):
        return results, 0

    app = Starlette(routes=[Route(path, endpoint, methods=["POST"])])
    app.state.oauth_context = {"config": {"nextcloud_host": "https://nc.example"}}
    mod = "nextcloud_mcp_server.api.visualization"
    with (
        patch(f"{mod}.get_settings", return_value=settings),
        patch(
            f"{mod}.validate_token_and_get_user",
            new=AsyncMock(return_value=("alice", {})),
        ),
        patch(f"{mod}.build_search_algorithm", return_value=algo),
        patch(f"{mod}.list_accessible_scope", new=AsyncMock(return_value=scope)),
        patch(f"{mod}.verify_search_results", new=_verify),
        patch(f"{mod}.get_user_client_basic_auth", new=AsyncMock(return_value=client)),
    ):
        resp = TestClient(app).post(path, json=body)
    assert resp.status_code == 200, resp.text
    return resp.json(), algo.search


def test_unified_search_runs_one_query_for_three_types():
    body, search = _post(
        "/api/v1/search",
        unified_search,
        {"query": "q", "limit": 20, "doc_types": _TYPES},
    )

    assert search.await_count == 1
    assert search.await_args.kwargs["doc_types"] == _TYPES
    assert "doc_type" not in search.await_args.kwargs
    assert {r["doc_type"] for r in body["results"]} == set(_TYPES)


def test_vector_search_runs_one_query_for_three_types():
    body, search = _post(
        "/api/v1/vector-viz/search",
        vector_search,
        {"query": "q", "limit": 20, "doc_types": _TYPES, "include_pca": False},
    )

    assert search.await_count == 1
    assert search.await_args.kwargs["doc_types"] == _TYPES
    assert {r["doc_type"] for r in body["results"]} == set(_TYPES)


_ENDPOINTS = [
    ("/api/v1/search", unified_search, {}),
    ("/api/v1/vector-viz/search", vector_search, {"include_pca": False}),
]


@pytest.mark.parametrize(("path", "endpoint", "extra"), _ENDPOINTS)
def test_a_list_naming_no_type_returns_nothing_without_a_store_search(
    path, endpoint, extra
):
    body, search = _post(
        path, endpoint, {"query": "q", "limit": 20, "doc_types": [""], **extra}
    )

    assert search.await_count == 0
    assert body["results"] == []


@pytest.mark.parametrize(("path", "endpoint", "extra"), _ENDPOINTS)
def test_an_empty_list_still_means_every_type(path, endpoint, extra):
    body, search = _post(
        path, endpoint, {"query": "q", "limit": 20, "doc_types": [], **extra}
    )

    assert search.await_count == 1
    assert not search.await_args.kwargs["doc_types"]
    assert {r["doc_type"] for r in body["results"]} == set(_ALL)


async def test_mcp_candidates_one_query_after_consent_narrowing():
    # No requested type, but the admin allow-set turns None into a list.
    narrowed = _consent_narrowed_doc_types(None, frozenset(_TYPES))
    assert narrowed is not None and len(narrowed) == 3
    algo = MagicMock()
    algo.search = AsyncMock(side_effect=_fake_index)

    results = await _retrieve_candidates(
        algo, doc_types=narrowed, query="q", user_id="alice", limit=20
    )

    assert algo.search.await_count == 1
    assert algo.search.await_args.kwargs["doc_types"] == narrowed
    assert {r.doc_type for r in results} == set(_TYPES)


async def test_mcp_candidates_list_naming_no_type_finds_nothing():
    algo = MagicMock()
    algo.search = AsyncMock(side_effect=_fake_index)

    assert await _retrieve_candidates(algo, doc_types=[""], query="q") == []
    algo.search.assert_not_awaited()


async def test_a_weak_lone_note_is_ranked_on_its_merits():
    """Q-1 (relevance only): one weak note among many better files is not
    pinned near the top, as the per-type RRF merge did (each type's best hit
    scored about 1/(k+1)); it falls off a first page smaller than the files."""
    files = [
        SearchResult(
            id=str(i), doc_type="file", title=f"f{i}", excerpt="x", score=0.9 - i / 1000
        )
        for i in range(30)
    ]
    note = SearchResult(id="1", doc_type="note", title="n", excerpt="x", score=0.1)

    async def store(**kwargs):
        # The store ranks once over every requested type.
        ranked = sorted([*files, note], key=lambda r: r.score, reverse=True)
        return ranked[: kwargs["limit"]]

    algo = MagicMock()
    algo.search = AsyncMock(side_effect=store)
    page = await _retrieve_candidates(
        algo, doc_types=["note", "file"], query="q", limit=10
    )

    assert len(page) == 10
    assert all(r.doc_type == "file" for r in page)
