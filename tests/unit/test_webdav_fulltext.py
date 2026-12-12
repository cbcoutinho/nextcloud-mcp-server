"""Unit tests for full-text content search: client request/response + tool wiring."""

import json
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

import httpx2
import pytest
from hypothesis import example, given
from hypothesis import strategies as st
from mcp.server.mcpserver import MCPServer
from mcp.server.mcpserver.exceptions import ToolError
from nextcloud_client.fulltext import (
    FullTextSearchClient,
    build_search_request,
    parse_search_response,
)

from nextcloud_mcp_server.capabilities import get_required_capability
from nextcloud_mcp_server.server.tag_exclusion import FileAccessPolicy
from nextcloud_mcp_server.server.webdav import configure_webdav_tools
from nextcloud_mcp_server.server.webdav_fulltext import (
    configure_webdav_fulltext_tools,
)

pytestmark = pytest.mark.unit


def _body(docs, total=None):
    return {
        "result": [
            {
                "provider": {"id": "files"},
                "documents": docs,
                "meta": {"total": len(docs) if total is None else total},
            }
        ],
        "status": 1,
    }


def _doc(file_id, title="a.txt", score=1.5, excerpt="  x hit y \n"):
    return {
        "id": str(file_id),
        "providerId": "files",
        "title": title,
        "score": score,
        "excerpts": [{"excerpt": excerpt, "source": "content"}] if excerpt else [],
    }


# --- request building ---------------------------------------------------


def test_build_search_request_shape():
    req = build_search_request("invoice", page=3, size=50)
    assert req["providers"] == ["files"]
    assert req["search"] == "invoice"
    assert (req["page"], req["size"]) == (3, 50)
    assert req["options"] == {}


async def test_client_sends_json_request_param(mocker):
    client = FullTextSearchClient(mocker.AsyncMock(spec=httpx2.AsyncClient), "u")
    response = httpx2.Response(
        200,
        json=_body([]),
        request=httpx2.Request(
            "GET", "https://x/index.php/apps/fulltextsearch/v1/remote"
        ),
    )
    make = mocker.patch.object(client, "_make_request", return_value=response)
    await client.search_files("invoice", page=2, size=10)
    method, url = make.call_args.args
    assert (method, url) == ("GET", "/apps/fulltextsearch/v1/remote")
    sent = json.loads(make.call_args.kwargs["params"]["request"])
    assert sent == build_search_request("invoice", 2, 10)


# --- response mapping ---------------------------------------------------


def test_parse_keeps_score_and_trims_excerpt():
    out = parse_search_response(_body([_doc(7, score=2.25)]), page=1, size=20)
    assert out["hits"] == [
        {"file_id": 7, "title": "a.txt", "score": 2.25, "excerpt": "x hit y"}
    ]
    assert out["has_more"] is False


def test_parse_has_more_and_missing_excerpt_and_bad_ids():
    docs = [_doc(1, excerpt=""), {"id": "not-a-number"}, {"title": "no id"}]
    out = parse_search_response(_body(docs, total=45), page=1, size=20)
    assert [h["file_id"] for h in out["hits"]] == [1]
    assert out["hits"][0]["excerpt"] == ""
    assert out["has_more"] is True


#: Any JSON value. Floats include inf/nan: ``json.loads`` accepts ``Infinity``.
json_values = st.recursive(
    st.none() | st.booleans() | st.integers() | st.floats() | st.text(),
    lambda inner: (
        st.lists(inner, max_size=3) | st.dictionaries(st.text(), inner, max_size=3)
    ),
    max_leaves=10,
)

#: Bodies shaped like the real answer, with any JSON in every slot.
document_like = st.fixed_dictionaries(
    {},
    optional={
        "id": json_values | st.integers().map(str),
        "title": json_values,
        "score": json_values | st.sampled_from(["0", "1.5", "NaN", "INF", "x"]),
        "excerpts": json_values
        | st.lists(st.fixed_dictionaries({}, optional={"excerpt": json_values})),
    },
)
bodies = json_values | st.fixed_dictionaries(
    {},
    optional={
        "result": json_values
        | st.lists(
            st.fixed_dictionaries(
                {},
                optional={
                    "documents": json_values | st.lists(document_like, max_size=3),
                    "meta": json_values
                    | st.fixed_dictionaries({}, optional={"total": json_values}),
                },
            ),
            max_size=2,
        )
    },
)


@given(bodies)
@example(None)
@example({"result": "x"})
@example({"result": [None]})
@example({"result": [{"documents": [{"id": "1", "score": "NaN"}]}]})  # float("NaN")
@example({"result": [{"documents": [{"id": "1", "excerpts": ["str"]}]}]})
@example({"result": [{"documents": [{"id": 1e400}]}]})  # int(inf) -> OverflowError
@example({"result": [{"meta": {"total": True}}]})  # bool is an int in Python
def test_parse_never_raises(data):
    out = parse_search_response(data, 1, 20)
    assert isinstance(out["hits"], list)
    for hit in out["hits"]:
        assert isinstance(hit["file_id"], int)
        assert isinstance(hit["excerpt"], str)
        assert hit["score"] == hit["score"]  # finite, never NaN


def test_parse_score_is_php_string():
    """IndexDocument::$score is a string; the live index answers "0"."""
    docs = [_doc(1, score="1.25"), _doc(2, score="0"), _doc(3, score="nonsense")]
    scores = [h["score"] for h in parse_search_response(_body(docs), 1, 20)["hits"]]
    assert scores == pytest.approx([1.25, 0.0, 0.0])


def test_excerpt_keeps_angle_brackets_in_file_text():
    out = parse_search_response(_body([_doc(1, excerpt="if a < b and c > d")]), 1, 20)
    assert out["hits"][0]["excerpt"] == "if a < b and c > d"


# --- client errors ------------------------------------------------------


def _status_error(code, body=None):
    request = httpx2.Request("GET", "https://x/")
    response = (
        httpx2.Response(code, request=request)
        if body is None
        else httpx2.Response(code, json=body, request=request)
    )
    return httpx2.HTTPStatusError("boom", request=request, response=response)


async def test_404_means_app_disabled_empty_with_message(mocker):
    client = FullTextSearchClient(mocker.AsyncMock(spec=httpx2.AsyncClient), "u")
    mocker.patch.object(client, "_make_request", side_effect=_status_error(404))
    out = await client.search_files("invoice")
    assert out["hits"] == []
    assert "not enabled" in out["message"]


async def test_non_json_200_is_empty_with_message(mocker):
    client = FullTextSearchClient(mocker.AsyncMock(spec=httpx2.AsyncClient), "u")
    response = httpx2.Response(
        200, text="<html>login</html>", request=httpx2.Request("GET", "https://x/")
    )
    mocker.patch.object(client, "_make_request", return_value=response)
    out = await client.search_files("invoice")
    assert out["hits"] == [] and "unreadable" in out["message"]


async def test_401_propagates(mocker):
    client = FullTextSearchClient(mocker.AsyncMock(spec=httpx2.AsyncClient), "u")
    mocker.patch.object(client, "_make_request", side_effect=_status_error(401))
    with pytest.raises(httpx2.HTTPStatusError):
        await client.search_files("invoice")


# --- tool wiring --------------------------------------------------------


@pytest.fixture(autouse=True)
def basicauth_mode():
    with patch(
        "nextcloud_mcp_server.auth.scope_authorization.get_settings",
        return_value=SimpleNamespace(
            enable_login_flow=False, enable_bearer_passthrough=False
        ),
    ):
        yield


def _tool():
    mcp = MCPServer(name="t")
    configure_webdav_fulltext_tools(mcp)
    return {t.name: t for t in mcp._tool_manager.list_tools()}


@pytest.fixture
def wired(mocker):
    client = SimpleNamespace(fulltext=AsyncMock(), webdav=AsyncMock())

    async def fake_get_client(ctx):
        return client

    mocker.patch(
        "nextcloud_mcp_server.server.webdav_fulltext.get_client",
        side_effect=fake_get_client,
    )

    def policy(excluded=frozenset(), allowed=None):
        async def fake(*_a, **_k):
            return FileAccessPolicy(
                excluded=set(excluded),
                allowed=None if allowed is None else set(allowed),
            )

        mocker.patch(
            "nextcloud_mcp_server.server.webdav_fulltext.get_file_access_policy",
            side_effect=fake,
        )

    policy()
    client.excluded = lambda paths: policy(excluded=paths)
    client.policy = policy
    return client


def _ctx():
    return SimpleNamespace(request_context=SimpleNamespace())


def test_tool_is_gated_on_the_fulltextsearch_capability():
    """Hidden per user where the app is off (fail-open when unknown)."""
    tool = _tool()["nc_webdav_fulltext_search"]
    assert get_required_capability(tool.fn) == ("fulltextsearch", None, None)


def test_registered_with_the_webdav_tools():
    mcp = MCPServer(name="t")
    configure_webdav_tools(mcp)
    assert "nc_webdav_fulltext_search" in {
        t.name for t in mcp._tool_manager.list_tools()
    }


async def test_maps_ids_to_paths_and_drops_unresolvable_and_excluded(wired):
    wired.fulltext.search_files.return_value = {
        "hits": [
            {"file_id": 1, "title": "a", "score": 3.0, "excerpt": "e1"},
            {"file_id": 2, "title": "gone", "score": 2.0, "excerpt": ""},
            {"file_id": 3, "title": "secret", "score": 1.0, "excerpt": ""},
        ],
        "has_more": True,
        "message": None,
    }
    wired.webdav.find_files_by_ids.return_value = [
        {"file_id": 1, "path": "Docs/a.txt"},
        {"file_id": 3, "path": "Private/s.txt"},
    ]
    wired.excluded({"Private"})
    fn = _tool()["nc_webdav_fulltext_search"].fn
    res = await fn(_ctx(), query="hello", path="", limit=20, page=1)
    assert [(h.path, h.file_id, h.name, h.score, h.excerpt) for h in res.results] == [
        ("Docs/a.txt", 1, "a.txt", 3.0, "e1")
    ]
    assert res.has_more is True and res.page == 1


async def test_path_prefix_filters(wired):
    wired.fulltext.search_files.return_value = {
        "hits": [
            {"file_id": 1, "title": "a", "score": 1.0, "excerpt": ""},
            {"file_id": 2, "title": "b", "score": 1.0, "excerpt": ""},
        ],
        "has_more": False,
        "message": None,
    }
    wired.webdav.find_files_by_ids.return_value = [
        {"file_id": 1, "path": "Docs/a.txt"},
        {"file_id": 2, "path": "Docsx/b.txt"},
    ]
    fn = _tool()["nc_webdav_fulltext_search"].fn
    res = await fn(_ctx(), query="hello", path="/Docs", limit=20, page=1)
    assert [h.path for h in res.results] == ["Docs/a.txt"]


async def test_app_disabled_gives_empty_with_message(wired):
    wired.fulltext.search_files.return_value = {
        "hits": [],
        "has_more": False,
        "message": "Full-text search is not available",
    }
    fn = _tool()["nc_webdav_fulltext_search"].fn
    res = await fn(_ctx(), query="hello", path="", limit=20, page=1)
    assert res.results == [] and "not available" in res.message
    wired.webdav.find_files_by_ids.assert_not_called()


@pytest.mark.parametrize("code", [401, 403])
async def test_auth_failures_become_auth_tool_error(wired, code):
    wired.fulltext.search_files.side_effect = _status_error(code)
    fn = _tool()["nc_webdav_fulltext_search"].fn
    with pytest.raises(ToolError, match=f"Authentication failed.*{code}"):
        await fn(_ctx(), query="hello", path="", limit=20, page=1)


async def test_server_error_reports_controller_message(wired):
    """ApiController answers 500 + {status: -1, exception, message} on failure."""
    wired.fulltext.search_files.side_effect = _status_error(
        500,
        {"status": -1, "exception": "ConnectionException", "message": "ES is down"},
    )
    fn = _tool()["nc_webdav_fulltext_search"].fn
    with pytest.raises(ToolError, match="HTTP 500.*ConnectionException: ES is down"):
        await fn(_ctx(), query="hello", path="", limit=20, page=1)


@pytest.mark.parametrize(
    "error",
    [
        _status_error(500),
        httpx2.ConnectError("refused"),
        RuntimeError("SEARCH-by-fileid returned a full page"),
    ],
)
async def test_path_resolution_failure_fails_closed(wired, error):
    wired.fulltext.search_files.return_value = {
        "hits": [{"file_id": 1, "title": "a", "score": 1.0, "excerpt": "secret"}],
        "has_more": False,
        "message": None,
    }
    wired.webdav.find_files_by_ids.side_effect = error
    fn = _tool()["nc_webdav_fulltext_search"].fn
    with pytest.raises(ToolError, match="resolve"):
        await fn(_ctx(), query="hello", path="", limit=20, page=1)


async def test_search_transport_error_is_tool_error(wired):
    wired.fulltext.search_files.side_effect = httpx2.ConnectError("refused")
    fn = _tool()["nc_webdav_fulltext_search"].fn
    with pytest.raises(ToolError, match="request failed"):
        await fn(_ctx(), query="hello", path="", limit=20, page=1)


@pytest.mark.parametrize("rows_order", [0, 1])
async def test_file_mounted_twice_is_dropped_if_any_mount_is_excluded(
    wired, rows_order
):
    """The same file at an excluded and a plain path must not leak its excerpt."""
    wired.fulltext.search_files.return_value = {
        "hits": [{"file_id": 5, "title": "x", "score": 1.0, "excerpt": "secret"}],
        "has_more": False,
        "message": None,
    }
    rows = [
        {"file_id": 5, "path": "Tagged/x.txt"},
        {"file_id": 5, "path": "Shared/x.txt"},
    ]
    wired.webdav.find_files_by_ids.return_value = rows[rows_order:] + rows[:rows_order]
    wired.excluded({"Tagged"})
    fn = _tool()["nc_webdav_fulltext_search"].fn
    res = await fn(_ctx(), query="hello", path="", limit=20, page=1)
    assert res.results == []


async def test_path_filter_matches_any_mount(wired):
    wired.fulltext.search_files.return_value = {
        "hits": [{"file_id": 5, "title": "x", "score": 1.0, "excerpt": ""}],
        "has_more": False,
        "message": None,
    }
    wired.webdav.find_files_by_ids.return_value = [
        {"file_id": 5, "path": "A/x.txt"},
        {"file_id": 5, "path": "B/sub/x.txt"},
    ]
    fn = _tool()["nc_webdav_fulltext_search"].fn
    res = await fn(_ctx(), query="hello", path="B", limit=20, page=1)
    assert [h.path for h in res.results] == ["B/sub/x.txt"]


async def test_excluded_ancestor_hides_nested_file(wired):
    wired.fulltext.search_files.return_value = {
        "hits": [{"file_id": 9, "title": "deep", "score": 1.0, "excerpt": ""}],
        "has_more": False,
        "message": None,
    }
    wired.webdav.find_files_by_ids.return_value = [
        {"file_id": 9, "path": "/Private/a/b/deep.txt"}
    ]
    wired.excluded({"Private"})
    fn = _tool()["nc_webdav_fulltext_search"].fn
    res = await fn(_ctx(), query="hello", path="", limit=20, page=1)
    assert res.results == []


async def test_blank_query_is_refused_before_any_request(wired):
    fn = _tool()["nc_webdav_fulltext_search"].fn
    with pytest.raises(ToolError, match="non-blank"):
        await fn(_ctx(), query="   ", path="", limit=20, page=1)
    wired.fulltext.search_files.assert_not_called()


async def test_query_is_trimmed_and_paging_forwarded(wired):
    wired.fulltext.search_files.return_value = {
        "hits": [],
        "has_more": False,
        "message": None,
    }
    fn = _tool()["nc_webdav_fulltext_search"].fn
    await fn(_ctx(), query="  hello  ", path="", limit=7, page=3)
    wired.fulltext.search_files.assert_awaited_once_with("hello", page=3, size=7)


async def test_allowlist_hides_files_outside_allowed_tags(wired):
    """ALLOWED_TAGS: only files under an allowed path are returned."""
    wired.fulltext.search_files.return_value = {
        "hits": [
            {"file_id": 1, "title": "in", "score": 1.0, "excerpt": ""},
            {"file_id": 2, "title": "out", "score": 1.0, "excerpt": ""},
        ],
        "has_more": False,
        "message": None,
    }
    wired.webdav.find_files_by_ids.return_value = [
        {"file_id": 1, "path": "Allowed/in.txt"},
        {"file_id": 2, "path": "Elsewhere/out.txt"},
    ]
    wired.policy(allowed={"Allowed"})
    fn = _tool()["nc_webdav_fulltext_search"].fn
    res = await fn(_ctx(), query="hello", path="", limit=20, page=1)
    assert [h.path for h in res.results] == ["Allowed/in.txt"]


async def test_allowlist_reports_the_allowed_mount_of_a_shared_file(wired):
    """A file reachable inside and outside the allowlist is shown at the allowed path."""
    wired.fulltext.search_files.return_value = {
        "hits": [{"file_id": 5, "title": "x", "score": 1.0, "excerpt": ""}],
        "has_more": False,
        "message": None,
    }
    wired.webdav.find_files_by_ids.return_value = [
        {"file_id": 5, "path": "A-outside/x.txt"},
        {"file_id": 5, "path": "Allowed/x.txt"},
    ]
    wired.policy(allowed={"Allowed"})
    fn = _tool()["nc_webdav_fulltext_search"].fn
    res = await fn(_ctx(), query="hello", path="", limit=20, page=1)
    assert [h.path for h in res.results] == ["Allowed/x.txt"]


async def test_excluded_path_argument_is_refused_before_searching(wired):
    """Same guard as nc_webdav_search_files puts on its scope."""
    wired.excluded({"Private"})
    fn = _tool()["nc_webdav_fulltext_search"].fn
    with pytest.raises(ToolError, match="excluded tag"):
        await fn(_ctx(), query="hello", path="Private", limit=20, page=1)
    wired.fulltext.search_files.assert_not_called()
