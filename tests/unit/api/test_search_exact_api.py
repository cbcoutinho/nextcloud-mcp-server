"""``algorithm="exact"`` on POST /api/v1/search: the real handler, pinning
the contract Astrolabe pages through (true total, stable non-overlapping
pages, nothing cut by the ranked paths' candidate budgets)."""

from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from starlette.applications import Starlette
from starlette.routing import Route
from starlette.testclient import TestClient

from nextcloud_mcp_server.api.visualization import unified_search
from nextcloud_mcp_server.search.algorithms import SearchResult
from nextcloud_mcp_server.search.exact import ExactMatchAlgorithm

pytestmark = [pytest.mark.unit, pytest.mark.usefixtures("provisioned_searcher")]


def _docs(n: int, doc_type: str = "file") -> list[SearchResult]:
    return [
        SearchResult(
            id=str(i), doc_type=doc_type, title=f"d{i:04}", excerpt="x", score=1.0
        )
        for i in range(n)
    ]


def _post(body: dict, search: AsyncMock, *, truncated: bool = False):
    settings = MagicMock()
    settings.vector_sync_enabled = True
    app = Starlette(routes=[Route("/api/v1/search", unified_search, methods=["POST"])])
    app.state.oauth_context = {"config": {"nextcloud_host": "https://nc.example"}}

    async def run(self, *args, **kwargs):
        self.truncated = truncated
        return await search(*args, **kwargs)

    with (
        patch(
            "nextcloud_mcp_server.api.visualization.get_settings", return_value=settings
        ),
        patch(
            "nextcloud_mcp_server.api.management.get_settings", return_value=settings
        ),
        patch(
            "nextcloud_mcp_server.api.visualization.validate_token_and_get_user",
            new=AsyncMock(return_value=("alice", {})),
        ),
        patch.object(ExactMatchAlgorithm, "search", run),
    ):
        return TestClient(app).post(
            "/api/v1/search", json={"algorithm": "exact", **body}
        )


def test_total_is_every_match_and_pages_do_not_overlap():
    search = AsyncMock(return_value=_docs(250))
    pages = [
        _post({"query": "Jane Doe", "limit": 100, "offset": o}, search).json()
        for o in (0, 100, 200)
    ]

    assert [p["total_found"] for p in pages] == [250, 250, 250]
    ids = [r["id"] for p in pages for r in p["results"]]
    assert len(ids) == 250 and len(set(ids)) == 250
    assert pages[0]["granularity"] == "document"
    assert pages[0]["truncated"] is False
    assert {r["relevance_source"] for r in pages[0]["results"]} == {"exact_match"}


def test_several_doc_types_are_one_query_not_cut_to_a_candidate_budget():
    # One store query for both types (ADR-047 §14); every match is counted.
    search = AsyncMock(side_effect=lambda **kw: _docs(300, "note") + _docs(300, "file"))
    pages = [
        _post(
            {
                "query": "Jane Doe",
                "limit": 10,
                "offset": o,
                "doc_types": ["note", "file"],
            },
            search,
        ).json()
        for o in (0, 300)
    ]

    assert search.await_count == 2  # one per page, not one per type
    for call in search.await_args_list:
        assert call.kwargs["doc_types"] == ["note", "file"]
        assert "doc_type" not in call.kwargs
    assert [p["total_found"] for p in pages] == [600, 600]
    # Stable (doc_type, title, id) order: files first, then notes.
    assert [r["doc_type"] for r in pages[0]["results"]] == ["file"] * 10
    assert [r["doc_type"] for r in pages[1]["results"]] == ["note"] * 10
    assert [r["id"] for r in pages[1]["results"]] == [str(i) for i in range(10)]


def test_an_offset_past_the_end_is_an_empty_page_with_the_true_total():
    body = _post(
        {"query": "Jane Doe", "limit": 10, "offset": 50},
        AsyncMock(return_value=_docs(30)),
    ).json()

    assert body["results"] == []
    assert body["total_found"] == 30


def test_truncation_is_reported():
    body = _post(
        {"query": "Jane Doe"}, AsyncMock(return_value=_docs(3)), truncated=True
    )

    assert body.json()["truncated"] is True


def test_min_relevance_keeps_exact_matches():
    body = _post(
        {"query": "Jane Doe", "min_relevance": 0.99}, AsyncMock(return_value=_docs(5))
    )

    assert body.json()["total_found"] == 5


def test_rerank_is_rejected():
    resp = _post({"query": "Jane Doe", "rerank": True}, AsyncMock(return_value=[]))

    assert resp.status_code == 400
    assert "exact" in resp.json()["error"]


def test_collective_id_is_flattened_for_astrolabe():
    """Astrolabe's unified-search provider reads it at the top level."""
    page = SearchResult(
        id="12",
        doc_type="collective_page",
        title="Plan",
        excerpt="x",
        score=1.0,
        metadata={"collective_id": 9},
    )

    resp = _post({"query": "Plan"}, AsyncMock(return_value=[page]))

    [result] = resp.json()["results"]
    assert result["collective_id"] == 9
