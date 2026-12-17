"""Unit tests for the Unified Search tools (``server/unified_search.py``).

Every payload here is invented. Provider ids are the upstream ones the module
maps; ``example_app`` stands for a provider the server knows nothing about.
"""

from contextlib import contextmanager
from types import SimpleNamespace
from unittest.mock import AsyncMock
from urllib.parse import quote

import httpx2
import pytest
from hypothesis import example, given
from hypothesis import strategies as st
from mcp.server.auth.middleware.auth_context import auth_context_var
from mcp.server.auth.middleware.bearer_auth import AuthenticatedUser
from mcp.server.auth.provider import AccessToken
from mcp.server.mcpserver import MCPServer
from mcp.server.mcpserver.exceptions import ToolError
from nextcloud_client.unified_search import UnifiedSearchError

from nextcloud_mcp_server.capabilities import get_required_capability
from nextcloud_mcp_server.models.auth import CORE_SCOPES
from nextcloud_mcp_server.models.unified_search import UnifiedSearchEntry
from nextcloud_mcp_server.server import APP_CAPABILITY_KEY, AVAILABLE_APPS
from nextcloud_mcp_server.server.tag_exclusion import FileAccessPolicy
from nextcloud_mcp_server.server.unified_search import (
    EXCLUDED_PROVIDERS,
    configure_unified_search_tools,
    map_file_location,
    parse_entry,
)
from tests.strategies import json_values
from tests.unit._collectives_policy_fakes import (
    HOLIDAY_PLAN,
    NO_AI_TAG,
    ONBOARDING,
    holiday_plan,
    install_collectives,
    onboarding,
    set_tag_settings,
)

pytestmark = pytest.mark.unit

MODULE = "nextcloud_mcp_server.server.unified_search"


def _provider(provider_id: str, *filters: str, app: str | None = None) -> dict:
    """A discovery entry shaped like ``UnifiedSearchController::getProviders``."""
    return {
        "id": provider_id,
        "appId": app or provider_id,
        "name": provider_id.title(),
        "icon": "icon-search",
        "order": 10,
        "triggers": [provider_id],
        "filters": {f: "string" for f in ("term", *filters)},
        "inAppSearch": False,
    }


def _result(name: str, entries: list, *, paginated=False, cursor=None) -> dict:
    return {
        "name": name,
        "isPaginated": paginated,
        "entries": entries,
        "cursor": cursor,
    }


def _entry(title: str, **fields) -> dict:
    return {
        "thumbnailUrl": "/core/preview?x=1",
        "title": title,
        "subline": "",
        "resourceUrl": "/index.php/apps/example",
        "icon": "icon-file",
        "rounded": False,
        "attributes": {},
        **fields,
    }


def _files_entry(path: str, file_id: int = 11) -> dict:
    return _entry(
        path.rsplit("/", 1)[-1],
        subline="in folder",
        attributes={"fileId": str(file_id), "path": path, "lastModified": "1924990000"},
    )


@pytest.fixture
def client(mocker):
    fake = SimpleNamespace(unified_search=AsyncMock(), webdav=AsyncMock())
    mocker.patch(
        "nextcloud_mcp_server.auth.scope_authorization.get_settings",
        return_value=SimpleNamespace(
            enable_login_flow=False, enable_offline_access=False
        ),
    )
    mocker.patch(f"{MODULE}.get_client", AsyncMock(return_value=fake))
    # No tag policy unless a test sets one.
    mocker.patch(
        "nextcloud_mcp_server.server.tag_exclusion.get_settings",
        return_value=SimpleNamespace(excluded_tags="", allowed_tags=""),
    )
    return fake


def _serve(client, providers: list[dict], results: dict) -> None:
    """Discovery answers *providers*; search answers ``results[provider_id]``."""
    client.unified_search.list_providers.return_value = providers

    async def search(provider_id, term, **kwargs):
        outcome = results[provider_id]
        if isinstance(outcome, BaseException):
            raise outcome
        return outcome

    client.unified_search.search.side_effect = search


def _searched(client) -> list[str]:
    return [c.args[0] for c in client.unified_search.search.await_args_list]


@pytest.fixture
def tools() -> SimpleNamespace:
    mcp = MCPServer(name="test-unified-search")
    configure_unified_search_tools(mcp)
    return SimpleNamespace(**{t.name: t.fn for t in mcp._tool_manager.list_tools()})


@contextmanager
def _token(*scopes: str):
    """Authenticate the call with an OAuth token carrying *scopes*."""
    token = AccessToken(
        token="opaque",
        client_id="c",
        scopes=list(scopes),
        expires_at=None,
        resource="alice",
    )
    reset = auth_context_var.set(AuthenticatedUser(token))
    try:
        yield
    finally:
        auth_context_var.reset(reset)


CTX = SimpleNamespace()


# --- nc_search_list_providers -------------------------------------------------


async def test_list_providers_keeps_nextclouds_order_and_fields(client, tools):
    providers = [
        _provider("files", app="files"),
        _provider("example_app", "since", "person", app="example"),
    ]
    _serve(client, providers, {})
    result = await tools.nc_search_list_providers(CTX)
    assert [p.model_dump() for p in result.providers] == [
        {
            "id": "files",
            "app_id": "files",
            "name": "Files",
            "order": 10,
            "filters": ["term"],
        },
        {
            "id": "example_app",
            "app_id": "example",
            "name": "Example_App",
            "order": 10,
            "filters": ["term", "since", "person"],
        },
    ]
    assert result.success is True


async def test_list_providers_tolerates_php_empty_filters(client, tools):
    raw = {**_provider("example_app"), "filters": []}
    _serve(client, [raw, {"name": "no id"}], {})
    result = await tools.nc_search_list_providers(CTX)
    assert [(p.id, p.filters) for p in result.providers] == [("example_app", [])]


def test_tools_are_read_only_open_world_and_need_search_read():
    mcp = MCPServer(name="annotations")
    configure_unified_search_tools(mcp)
    for tool in mcp._tool_manager.list_tools():
        assert tool.annotations.read_only_hint is True, tool.name
        assert tool.annotations.open_world_hint is True, tool.name
        assert tool.fn._required_scopes == ["search.read"], tool.name


# --- astrolabe_semantic exclusion (AC-17) --------------------------------------


async def test_astrolabe_semantic_is_never_listed_nor_called(client, tools):
    _serve(
        client,
        [_provider("files"), _provider("astrolabe_semantic", app="astrolabe")],
        {"files": _result("Files", [])},
    )
    listed = await tools.nc_search_list_providers(CTX)
    assert [p.id for p in listed.providers] == ["files"]

    result = await tools.nc_search(
        CTX, term="plan", providers=["astrolabe_semantic", "files"]
    )
    assert _searched(client) == ["files"]
    excluded = result.results[0]
    assert excluded.provider_id == "astrolabe_semantic"
    assert excluded.error is not None and "excluded" in excluded.error
    assert "nc_semantic_search" in excluded.error
    assert "astrolabe_semantic" in EXCLUDED_PROVIDERS


# --- default fan-out (AC-18) ---------------------------------------------------


async def test_default_prefers_fulltextsearch(client, tools):
    _serve(
        client,
        [_provider("files"), _provider("fulltextsearch", "since", "until")],
        {"fulltextsearch": _result("Full text", [])},
    )
    result = await tools.nc_search(CTX, term="forecast")
    assert _searched(client) == ["fulltextsearch"]
    assert [g.provider_id for g in result.results] == ["fulltextsearch"]


async def test_default_falls_back_to_files(client, tools):
    _serve(
        client,
        [_provider("files"), _provider("mail")],
        {"files": _result("Files", [_files_entry("/Docs/a.md")])},
    )
    result = await tools.nc_search(CTX, term="a")
    assert _searched(client) == ["files"]
    assert result.results[0].entries[0].path == "/Docs/a.md"


async def test_default_without_files_or_fulltextsearch_is_an_error(client, tools):
    _serve(client, [_provider("mail")], {})
    with pytest.raises(ToolError, match="nc_search_list_providers"):
        await tools.nc_search(CTX, term="a")
    client.unified_search.search.assert_not_awaited()


async def test_default_respects_scopes(client, tools):
    """fulltextsearch hidden by scope: the default moves on, not to a hidden one."""
    _serve(client, [_provider("fulltextsearch"), _provider("files")], {})
    with _token("search.read"), pytest.raises(ToolError):
        await tools.nc_search(CTX, term="a")
    client.unified_search.search.assert_not_awaited()


# --- grouping, entries and paging (AC-3) ---------------------------------------


async def test_groups_paginated_and_not(client, tools):
    _serve(
        client,
        [_provider("files"), _provider("mail")],
        {
            "files": _result(
                "Files", [_files_entry("/Docs/a.md", 7)], paginated=True, cursor=25
            ),
            "mail": _result(
                "Mail",
                [_entry("Re: plan", subline="from someone", attributes={"x": 1})],
            ),
        },
    )
    result = await tools.nc_search(CTX, term="plan", providers=["files", "mail"])
    files, mail = result.results
    assert (files.provider_id, files.is_paginated, files.cursor) == (
        "files",
        True,
        "25",
    )
    assert (mail.provider_id, mail.is_paginated, mail.cursor) == ("mail", False, None)
    entry = files.entries[0]
    assert (entry.file_id, entry.path, entry.last_modified) == (
        7,
        "/Docs/a.md",
        "1924990000",
    )
    assert entry.attributes == {}
    dumped = mail.entries[0].model_dump()
    for ui_only in ("thumbnailUrl", "icon", "rounded"):
        assert ui_only not in dumped
    assert dumped["attributes"] == {"x": 1}
    assert dumped["url"] == "/index.php/apps/example"


async def test_cursor_and_limit_reach_the_single_provider(client, tools):
    _serve(client, [_provider("files")], {"files": _result("Files", [])})
    await tools.nc_search(CTX, term="a", providers=["files"], cursor="25", limit=5)
    kwargs = client.unified_search.search.await_args.kwargs
    assert (kwargs["cursor"], kwargs["limit"]) == ("25", 5)


async def test_unknown_provider_is_a_group_error(client, tools):
    _serve(client, [_provider("files")], {"files": _result("Files", [])})
    result = await tools.nc_search(CTX, term="a", providers=["nope", "files"])
    assert result.results[0].error is not None
    assert result.results[1].error is None
    assert _searched(client) == ["files"]


# --- argument checks (AC-6) ----------------------------------------------------


@pytest.mark.parametrize("providers", [["files", "mail"], []])
async def test_cursor_needs_exactly_one_provider(client, tools, providers):
    _serve(client, [_provider("files"), _provider("mail")], {})
    with pytest.raises(ToolError):
        await tools.nc_search(CTX, term="a", providers=providers, cursor="25")
    client.unified_search.search.assert_not_awaited()


@pytest.mark.parametrize("term", ["", "   ", "\t\n"])
async def test_blank_term_is_rejected_before_any_request(client, tools, term):
    with pytest.raises(ToolError, match="blank"):
        await tools.nc_search(CTX, term=term)
    client.unified_search.list_providers.assert_not_awaited()
    client.unified_search.search.assert_not_awaited()


# --- filters (AC-4) ------------------------------------------------------------


async def test_provider_without_a_requested_filter_is_skipped(client, tools):
    _serve(
        client,
        [_provider("fulltextsearch", "since", "until"), _provider("files")],
        {"fulltextsearch": _result("Full text", [])},
    )
    result = await tools.nc_search(
        CTX,
        term="a",
        providers=["fulltextsearch", "files"],
        since="2031-01-01T00:00:00Z",
    )
    assert _searched(client) == ["fulltextsearch"]
    assert client.unified_search.search.await_args.kwargs["since"] == (
        "2031-01-01T00:00:00Z"
    )
    skipped = result.results[1]
    assert skipped.provider_id == "files"
    assert skipped.error is not None and "since" in skipped.error


# --- per-provider failures (AC-5) ----------------------------------------------


@pytest.mark.parametrize(
    "failure",
    [
        httpx2.HTTPStatusError(
            "boom",
            request=httpx2.Request("GET", "https://nc.example.com"),
            response=httpx2.Response(500),
        ),
        httpx2.ReadTimeout("timed out"),
        UnifiedSearchError(400, "Unsupported filter"),
        KeyError("data"),  # unexpected error, e.g. from a malformed envelope
        ["not", "a", "result", "object"],  # payload that is not an object
    ],
)
async def test_one_failing_provider_leaves_the_others(client, tools, failure):
    _serve(
        client,
        [_provider("files"), _provider("mail")],
        {"files": failure, "mail": _result("Mail", [_entry("Hello")])},
    )
    result = await tools.nc_search(CTX, term="a", providers=["files", "mail"])
    files, mail = result.results
    assert files.error is not None and files.entries == []
    assert mail.error is None and [e.title for e in mail.entries] == ["Hello"]


# --- per-provider scopes (AC-10) -----------------------------------------------


DISCOVERY = [
    _provider("files"),
    _provider("mail"),
    _provider("search-deck-card-board"),
    _provider("search-deck-comment"),
    _provider("example_app"),
]


async def test_token_without_mail_read_hides_mail(client, tools):
    _serve(client, DISCOVERY, {})
    with _token("search.read", "files.read", "deck.read"):
        listed = await tools.nc_search_list_providers(CTX)
        result = await tools.nc_search(CTX, term="a", providers=["mail"])
    assert "mail" not in [p.id for p in listed.providers]
    assert result.results[0].error is not None
    client.unified_search.search.assert_not_awaited()


async def test_token_without_deck_read_hides_both_deck_providers(client, tools):
    _serve(client, DISCOVERY, {})
    with _token("search.read", "files.read", "mail.read"):
        listed = await tools.nc_search_list_providers(CTX)
        result = await tools.nc_search(
            CTX,
            term="a",
            providers=["search-deck-card-board", "search-deck-comment"],
        )
    assert [p.id for p in listed.providers] == ["files", "mail", "example_app"]
    assert all(g.error for g in result.results)
    client.unified_search.search.assert_not_awaited()


async def test_stored_scopes_hide_a_provider_the_token_covers(client, tools, mocker):
    """Login Flow v2: the scopes stored with the app password narrow the token."""
    scope_auth = "nextcloud_mcp_server.auth.scope_authorization"
    mocker.patch(
        f"{scope_auth}.get_settings",
        return_value=SimpleNamespace(
            enable_login_flow=True, enable_offline_access=False
        ),
    )
    mocker.patch(
        f"{scope_auth}._get_stored_scopes",
        AsyncMock(return_value=["search.read", "files.read"]),
    )
    _serve(client, DISCOVERY, {})
    with _token("search.read", "files.read", "mail.read", "deck.read"):
        listed = await tools.nc_search_list_providers(CTX)
        result = await tools.nc_search(CTX, term="a", providers=["mail"])
    assert [p.id for p in listed.providers] == ["files", "example_app"]
    assert result.results[0].error is not None
    client.unified_search.search.assert_not_awaited()


async def test_unmapped_provider_needs_search_read_alone(client, tools):
    _serve(client, DISCOVERY, {"example_app": _result("Example", [_entry("x")])})
    with _token("search.read"):
        listed = await tools.nc_search_list_providers(CTX)
        result = await tools.nc_search(CTX, term="a", providers=["example_app"])
    assert [p.id for p in listed.providers] == ["example_app"]
    assert result.results[0].entries[0].title == "x"


async def test_basic_auth_hides_nothing(client, tools):
    _serve(client, DISCOVERY, {})
    listed = await tools.nc_search_list_providers(CTX)
    assert len(listed.providers) == len(DISCOVERY)


# --- tag policy (AC-8) ---------------------------------------------------------


def _fulltext(title: str, url: str) -> dict:
    return _entry(title, subline="", resourceUrl=url, attributes=[])


async def test_tag_policy_by_provider_group(client, tools, mocker):
    policy = FileAccessPolicy(excluded={"Private"})
    lookup = mocker.patch(
        f"{MODULE}.configured_file_access_policy", AsyncMock(return_value=policy)
    )
    _serve(
        client,
        [_provider("fulltextsearch"), _provider("mail"), _provider("example_app")],
        {
            "fulltextsearch": _result(
                "Full text",
                [
                    _fulltext(
                        "(files) Open/a.md", "/apps/files/?dir=/Open/&scrollto=a.md"
                    ),
                    _fulltext(
                        "(files) Private/b.md",
                        "/apps/files/?dir=/Private&scrollto=b.md",
                    ),
                    _fulltext("(files) unknown", "/index.php/f/4711"),
                ],
            ),
            "mail": _result("Mail", [_entry("m1"), _entry("m2")]),
            "example_app": _result("Example", [_entry("e1")]),
        },
    )
    result = await tools.nc_search(
        CTX, term="a", providers=["fulltextsearch", "mail", "example_app"]
    )
    fulltext, mail, other = result.results
    assert [e.path for e in fulltext.entries] == ["/Open/a.md"]
    assert fulltext.withheld_count == 2
    assert [e.title for e in mail.entries] == ["m1", "m2"]
    assert mail.withheld_count == 0
    assert other.entries == [] and other.withheld_count == 1
    lookup.assert_awaited_once()


async def test_no_policy_withholds_nothing_and_looks_nothing_up(client, tools):
    _serve(
        client,
        [_provider("fulltextsearch"), _provider("example_app")],
        {
            "fulltextsearch": _result("Full text", [_fulltext("(files) x", "/x")]),
            "example_app": _result("Example", [_entry("e1")]),
        },
    )
    result = await tools.nc_search(
        CTX, term="a", providers=["fulltextsearch", "example_app"]
    )
    assert [len(g.entries) for g in result.results] == [1, 1]
    assert [g.withheld_count for g in result.results] == [0, 0]
    assert client.webdav.mock_calls == []


# --- fulltextsearch title prefix (AC-19) ---------------------------------------


def test_fulltext_entry_with_excerpt():
    entry = parse_entry(
        "fulltextsearch",
        {
            "title": "(files) …the quarterly <em>forecast</em> assumes…",
            "subline": "Projects 2031/Forecast notes - draft.md",
            "resourceUrl": "/index.php/apps/files/?dir=/Projects%202031/"
            "&scrollto=Forecast%20notes%20-%20draft.md",
            "attributes": [],
        },
    )
    assert entry is not None
    assert entry.source == "files"
    assert entry.excerpt == "…the quarterly <em>forecast</em> assumes…"
    assert entry.document_title == "Projects 2031/Forecast notes - draft.md"
    assert entry.path == "/Projects 2031/Forecast notes - draft.md"


def test_fulltext_entry_without_excerpt():
    entry = parse_entry(
        "fulltextsearch",
        {
            "title": "(files) Archive/Ünïcode plan.odt",
            "subline": "",
            "resourceUrl": "/index.php/f/4711",
        },
    )
    assert entry is not None
    assert (entry.source, entry.excerpt, entry.document_title) == (
        "files",
        None,
        "Archive/Ünïcode plan.odt",
    )
    assert entry.file_id == 4711


def test_fulltext_title_without_prefix_is_kept_raw():
    entry = parse_entry(
        "fulltextsearch", {"title": "A custom title", "subline": "custom subline"}
    )
    assert entry is not None
    assert (entry.source, entry.excerpt, entry.document_title) == (None, None, None)
    assert entry.title == "A custom title"


def test_other_providers_do_not_parse_the_prefix():
    entry = parse_entry(
        "mail", {"title": "(files) looks like a prefix", "subline": "x"}
    )
    assert entry is not None
    assert (entry.source, entry.excerpt, entry.document_title) == (None, None, None)


# --- entry parser never raises (AC-3) ------------------------------------------

_ENTRY_KEYS = st.sampled_from(
    ["title", "subline", "resourceUrl", "attributes", "thumbnailUrl", "icon"]
)
_ATTRIBUTE_KEYS = st.sampled_from(["fileId", "path", "lastModified", "other"])
_entries = (
    json_values
    | st.dictionaries(_ENTRY_KEYS, json_values)
    | st.fixed_dictionaries(
        {
            "title": st.text(),
            "subline": st.text(),
            "resourceUrl": st.text(),
            "attributes": st.dictionaries(_ATTRIBUTE_KEYS, json_values),
        }
    )
)


@given(
    provider_id=st.sampled_from(["files", "fulltextsearch", "mail", "example_app"]),
    raw=_entries,
)
def test_parse_entry_never_raises(provider_id, raw):
    entry = parse_entry(provider_id, raw)
    assert entry is None or isinstance(entry, UnifiedSearchEntry)
    if entry is not None:
        assert entry.path is None or (
            entry.path.startswith("/") and "//" not in entry.path
        )


# --- file mapping (AC-7) -------------------------------------------------------

_segment = st.text(
    alphabet=st.sampled_from(" %&?#=+;Üï€-_.") | st.characters(codec="utf-8"),
    min_size=1,
    max_size=10,
).filter(lambda s: "/" not in s)


@st.composite
def files_app_urls(draw) -> tuple[str, str]:
    """``(resource_url, expected_path)`` for a Files app URL with dir + scrollto."""
    segments = draw(st.lists(_segment, max_size=4))
    filename = draw(_segment)
    trailing_slash = draw(st.booleans())
    directory = "/" + "/".join(segments)
    if trailing_slash and segments:
        directory += "/"
    url = (
        f"/index.php/apps/files/?dir={quote(directory, safe='/')}"
        f"&scrollto={quote(filename, safe='')}"
    )
    return url, "/" + "/".join([*segments, filename])


@given(case=files_app_urls().map(lambda c: ({}, c[0], None, c[1])))
@example(
    case=(
        {"fileId": "12", "path": "/Docs/a.md"},
        "/apps/files/files/12",
        12,
        "/Docs/a.md",
    )
)
@example(case=({}, "/index.php/f/4711", 4711, None))
@example(
    case=(
        {},
        "/index.php/apps/files/?dir=/Reports%202031"
        "&scrollto=Quarterly%20forecast%20-%20long%20title.odt",
        None,
        "/Reports 2031/Quarterly forecast - long title.odt",
    )
)
def test_file_hits_map_to_webdav_paths(case):
    attributes, resource_url, expected_id, expected_path = case
    file_id, path = map_file_location(attributes, resource_url)
    assert (file_id, path) == (expected_id, expected_path)
    assert path is None or "//" not in path


def test_non_file_url_maps_to_nothing():
    assert map_file_location({}, "/index.php/apps/mail/box/1/thread/2") == (None, None)


# --- registration (AC-9, AC-11) ------------------------------------------------


def test_registered_as_a_core_app_without_capability_gate():
    assert AVAILABLE_APPS["unified_search"] is configure_unified_search_tools
    assert "unified_search" not in APP_CAPABILITY_KEY
    assert "search.read" in CORE_SCOPES
    mcp = MCPServer(name="gate")
    from nextcloud_mcp_server.server import configure_app_tools  # noqa: PLC0415

    configure_app_tools(mcp, "unified_search")
    tools = mcp._tool_manager.list_tools()
    assert {t.name for t in tools} == {"nc_search", "nc_search_list_providers"}
    assert all(get_required_capability(t.fn) is None for t in tools)


def test_tools_register_with_vector_sync_disabled(monkeypatch):
    """The stdio server built with VECTOR_SYNC_ENABLED=false still has both tools."""
    from nextcloud_mcp_server.config import _reload_config  # noqa: PLC0415
    from nextcloud_mcp_server.stdio import get_stdio_mcp  # noqa: PLC0415

    monkeypatch.delenv("MCP_DEPLOYMENT_MODE", raising=False)
    for key, value in {
        "NEXTCLOUD_HOST": "https://cloud.example.com",
        "NEXTCLOUD_USERNAME": "someone",
        "NEXTCLOUD_PASSWORD": "not-a-real-password",
        "VECTOR_SYNC_ENABLED": "false",
    }.items():
        monkeypatch.setenv(key, value)
    _reload_config()
    try:
        names = {t.name for t in get_stdio_mcp()._tool_manager.list_tools()}
    finally:
        monkeypatch.undo()
        _reload_config()
    assert {"nc_search", "nc_search_list_providers"} <= names
    assert "nc_semantic_search" not in names


async def test_files_hit_on_a_collectives_tagged_page_is_withheld(
    client, tools, mocker
):
    """GHSA-595j-6r48-4344: the page's ``.md`` file is withheld and counted."""
    set_tag_settings(mocker, excluded="no-ai")
    install_collectives(mocker, [onboarding([NO_AI_TAG]), holiday_plan([])])
    client.webdav.get_tag_by_name = AsyncMock(return_value=None)
    _serve(
        client,
        [_provider("files")],
        {
            "files": _result(
                "Files",
                [_files_entry(f"/{ONBOARDING}", 21), _files_entry(f"/{HOLIDAY_PLAN}")],
            )
        },
    )

    result = await tools.nc_search(CTX, term="plan", providers=["files"])

    (files,) = result.results
    assert [e.path for e in files.entries] == [f"/{HOLIDAY_PLAN}"]
    assert files.withheld_count == 1
