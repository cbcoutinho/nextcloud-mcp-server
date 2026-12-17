"""Unit tests for the MCP Apps record viewer (ADR-043 §10) and the shared bridge (§8)."""

from __future__ import annotations

from types import SimpleNamespace
from unittest.mock import patch

import pytest

from nextcloud_mcp_server import apps as apps_registry
from nextcloud_mcp_server import capabilities
from nextcloud_mcp_server.apps import (
    EFFECT_META_KEY,
    SCOPES_META_KEY,
    build_apps,
    inline_shared,
)
from nextcloud_mcp_server.apps.record_viewer import tools as rv
from nextcloud_mcp_server.auth import get_required_scopes
from nextcloud_mcp_server.auth.scope_authorization import InsufficientScopeError

pytestmark = pytest.mark.unit

NOTE = "Shopping\n\nEggs 🥚 and milk"


@pytest.fixture
def stub(mocker):
    client = mocker.MagicMock(username="alice")
    mocker.patch.object(rv, "get_client", mocker.AsyncMock(return_value=client))
    fetch = mocker.patch.object(
        rv, "fetch_document_text", mocker.AsyncMock(return_value=NOTE)
    )
    mocker.patch.object(
        rv, "check_scopes", mocker.AsyncMock(return_value=(True, set()))
    )
    mocker.patch.object(
        apps_registry, "check_scopes", mocker.AsyncMock(return_value=(True, set()))
    )
    mocker.patch.object(rv, "browser_base", return_value="https://nc.example")
    return SimpleNamespace(client=client, fetch=fetch)


async def _open(mocker, **kw):
    return await rv.open_record(ctx=mocker.MagicMock(), **kw)


async def test_open_record_marks_the_passage_by_code_point_offsets(stub, mocker):
    start = NOTE.index("milk")  # past the emoji: a UTF-16 index would be off by one
    res = await _open(
        mocker, doc_type="note", doc_id=5, chunk_start=start, chunk_end=start + 4
    )
    sc = res.structured_content
    assert sc["focus"] == {"start": start, "end": start + 4}
    assert sc["text"][start : start + 4] == "milk"
    assert (sc["title"], sc["size"], sc["truncated"]) == ("Shopping", len(NOTE), False)
    assert sc["deep_link"] == "https://nc.example/index.php/apps/notes/note/5"
    assert "Marked passage:\nmilk" in res.content[0].text
    stub.fetch.assert_awaited_once_with(stub.client, "5", "note", "alice")


@pytest.mark.parametrize(("start", "end"), [(3, 3), (5, 2), (0, len(NOTE) + 1)])
async def test_offsets_that_do_not_fit_the_text_mark_nothing(stub, mocker, start, end):
    """The item changed since indexing: say so rather than mark the wrong passage."""
    res = await _open(
        mocker, doc_type="note", doc_id=5, chunk_start=start, chunk_end=end
    )
    assert res.structured_content["focus"] is None
    assert "changed since it was indexed" in res.content[0].text


async def test_a_caller_with_none_of_the_published_scopes_is_refused_first(
    stub, mocker
):
    """The any_scope floor: the tool body never runs without one read scope."""
    apps_registry.check_scopes.return_value = (False, {"notes.read"})
    with pytest.raises(InsufficientScopeError, match="one of"):
        await _open(mocker, doc_type="note", doc_id=5)
    rv.check_scopes.assert_not_called()
    stub.fetch.assert_not_awaited()


async def test_offsets_come_in_pairs(stub, mocker):
    with pytest.raises(ValueError, match="together"):
        await _open(mocker, doc_type="note", doc_id=5, chunk_start=1)


async def test_an_unreachable_item_is_an_error(stub, mocker):
    stub.fetch.return_value = None
    with pytest.raises(ValueError, match="not found or not accessible"):
        await _open(mocker, doc_type="mail_message", doc_id=9)


@pytest.mark.parametrize(
    ("doc_type", "scope"),
    [
        ("note", "notes.read"),
        ("deck_card", "deck.read"),
        ("news_item", "news.read"),
        ("mail_message", "mail.read"),
        ("collective_page", "collectives.read"),
    ],
)
async def test_each_type_needs_its_apps_read_scope(stub, mocker, doc_type, scope):
    rv.check_scopes.return_value = (False, {scope})
    with pytest.raises(InsufficientScopeError):
        await _open(mocker, doc_type=doc_type, doc_id=1)
    assert rv.check_scopes.call_args.args[1:] == (scope,)
    stub.fetch.assert_not_awaited()


async def test_a_long_text_is_cut_and_says_so(stub, mocker, monkeypatch):
    monkeypatch.setattr(rv, "MAX_TEXT_CHARS", 8)
    sc = (await _open(mocker, doc_type="deck_card", doc_id=3)).structured_content
    assert (sc["text"], sc["size"], sc["truncated"]) == (NOTE[:8], len(NOTE), True)
    assert sc["deep_link"] == "https://nc.example/index.php/apps/deck/card/3"


async def test_a_passage_past_the_cut_says_so(stub, mocker, monkeypatch):
    """Not 'changed since indexed': the text is only cut short."""
    monkeypatch.setattr(rv, "MAX_TEXT_CHARS", 8)
    end = len(NOTE)
    res = await _open(
        mocker, doc_type="note", doc_id=5, chunk_start=end - 4, chunk_end=end
    )
    assert res.structured_content["focus"] is None
    assert "past the part shown" in res.content[0].text
    assert "changed since" not in res.content[0].text


async def test_news_and_mail_have_no_deep_link(stub, mocker):
    sc = (await _open(mocker, doc_type="news_item", doc_id=3)).structured_content
    assert sc["deep_link"] is None


def test_the_record_view_is_read_only_and_self_contained():
    only = {rv.RECORD_URI: apps_registry._VIEWS[rv.RECORD_URI]}
    with patch.dict(apps_registry._VIEWS, only, clear=True):
        apps = build_apps(SimpleNamespace(vector_sync_enabled=False))  # ty: ignore[invalid-argument-type]
    (tool,) = apps.tools()
    assert tool.fn.__name__ == "open_record"
    assert tool.meta[EFFECT_META_KEY] == "read"
    # Hosts mint the call's token from these (Astrolabe drops a tool publishing
    # none); the tool checks the one each doc_type needs.
    scopes = ["collectives.read", "deck.read", "mail.read", "news.read", "notes.read"]
    assert tool.meta[SCOPES_META_KEY] == scopes
    assert res_meta(apps)[SCOPES_META_KEY] == scopes
    assert get_required_scopes(tool.fn) == []  # not all of them at once
    html = apps.resources()[0].resource.text
    assert (
        "const mcpBridge" in html
        and "const mdRender" in html
        and 'src="../_shared/' not in html
    )
    assert "<script src=" not in html


def res_meta(apps):
    (res,) = apps.resources()
    return res.resource.meta


@pytest.mark.parametrize(
    ("user_scopes", "visible"),
    [
        ({"openid", "profile"}, False),  # no read scope: hidden, like require_scopes
        ({"openid", "mail.read"}, True),  # one of them is enough
        ({"openid", "collectives.read"}, True),
        ({"notes.read", "deck.read", "news.read", "mail.read"}, True),
    ],
)
def test_tools_list_shows_open_record_to_holders_of_any_read_scope(
    user_scopes, visible
):
    from nextcloud_mcp_server.auth.scope_authorization import has_required_scopes

    assert has_required_scopes(rv.open_record, user_scopes) is visible


def test_any_scope_needs_scopes():
    with pytest.raises(ValueError, match="any_scope"):
        apps_registry.app_tool(rv.RECORD_URI, effect="read", any_scope=True)


def test_both_views_inline_the_shared_bridge():
    from nextcloud_mcp_server.apps.document_viewer import tools as dv

    assert "const mcpBridge" in dv._viewer_html()
    assert 'src="../_shared/' not in dv._viewer_html()


def test_inline_shared_refuses_a_file_that_would_end_the_script(tmp_path, monkeypatch):
    (tmp_path / "bad.js").write_text("x = '</SCRIPT>';")
    monkeypatch.setattr(apps_registry, "_SHARED_DIR", tmp_path)
    with pytest.raises(ValueError, match="must not contain"):
        inline_shared('<script src="../_shared/bad.js"></script>')


def test_inline_shared_leaves_other_tags_alone():
    tag = '<script src="https://cdn.example/x.js"></script>'
    assert inline_shared(tag) == tag


def _capabilities(mod_rewrite_working):
    core = (
        {}
        if mod_rewrite_working is None
        else {"mod-rewrite-working": mod_rewrite_working}
    )
    return {"ocs": {"data": {"capabilities": {"core": core}}}}


@pytest.mark.parametrize(
    ("capability", "expected"),
    [
        (True, "https://nc.example/apps/notes/note/5"),
        (False, "https://nc.example/index.php/apps/notes/note/5"),
        (None, "https://nc.example/index.php/apps/notes/note/5"),
    ],
)
async def test_note_deep_link_follows_mod_rewrite_working(
    stub, mocker, capability, expected
):
    """Same rule as the with_links walker: /index.php only without pretty URLs."""

    capabilities.clear_cache()
    stub.client.capabilities = mocker.AsyncMock(return_value=_capabilities(capability))
    try:
        sc = (await _open(mocker, doc_type="note", doc_id=5)).structured_content
    finally:
        capabilities.clear_cache()
    assert sc["deep_link"] == expected


async def test_note_deep_link_survives_a_failed_capability_lookup(stub, mocker):

    capabilities.clear_cache()
    stub.client.capabilities = mocker.AsyncMock(side_effect=RuntimeError("down"))
    sc = (await _open(mocker, doc_type="note", doc_id=5)).structured_content
    assert sc["deep_link"] == "https://nc.example/index.php/apps/notes/note/5"


async def test_card_deep_link_needs_no_capability_lookup(stub, mocker):
    """The card redirect route works either way, so nothing is fetched."""
    stub.client.capabilities = mocker.AsyncMock()
    sc = (await _open(mocker, doc_type="deck_card", doc_id=3)).structured_content
    assert sc["deep_link"] == "https://nc.example/index.php/apps/deck/card/3"
    stub.client.capabilities.assert_not_awaited()


PAGE = "Tide tables\n\nHigh water at noon"


async def test_collective_page_opens_with_its_collectives_link(stub, mocker):
    capabilities.clear_cache()
    stub.fetch.return_value = PAGE
    stub.client.capabilities = mocker.AsyncMock(return_value=_capabilities(True))
    resolve = mocker.patch.object(
        rv, "resolve_collective_id", mocker.AsyncMock(return_value=7)
    )
    try:
        res = await _open(mocker, doc_type="collective_page", doc_id=901)
    finally:
        capabilities.clear_cache()
    sc = res.structured_content
    assert (sc["doc_type"], sc["title"], sc["text"]) == (
        "collective_page",
        "Tide tables",
        PAGE,
    )
    assert sc["deep_link"] == "https://nc.example/apps/collectives/c-7/p-901"
    stub.fetch.assert_awaited_once_with(stub.client, "901", "collective_page", "alice")
    resolve.assert_awaited_once_with(stub.client, "alice", "901", None)


async def test_collective_page_without_a_known_collective_has_no_link(stub, mocker):
    stub.fetch.return_value = PAGE
    mocker.patch.object(
        rv, "resolve_collective_id", mocker.AsyncMock(return_value=None)
    )
    sc = (
        await _open(mocker, doc_type="collective_page", doc_id=901)
    ).structured_content
    assert sc["deep_link"] is None


async def test_collective_page_needs_collectives_read(stub, mocker):
    rv.check_scopes.return_value = (False, {"collectives.read"})
    with pytest.raises(InsufficientScopeError, match="collectives.read"):
        await _open(mocker, doc_type="collective_page", doc_id=901)
    stub.fetch.assert_not_awaited()


def test_open_record_lists_collective_page_in_its_doc_type_enum():
    """Astrolabe opens a page in the record viewer only when this enum has it."""
    from mcp.server.mcpserver.tools import Tool

    schema = Tool.from_function(rv.open_record).parameters["properties"]["doc_type"]
    assert "collective_page" in schema["enum"]
