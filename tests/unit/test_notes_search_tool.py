"""Unit tests for ``nc_notes_search_notes`` (Deck card #2305).

The tool runs the Notes app's Unified Search provider in one request and maps
each entry's ``resourceUrl`` back to a note id.
"""

import logging
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

import httpx2
import pytest
from hypothesis import example, given
from hypothesis import strategies as st
from mcp.server.mcpserver import MCPServer
from mcp.shared.exceptions import MCPError
from nextcloud_client.unified_search import UnifiedSearchError

from nextcloud_mcp_server.models.notes import SearchNotesResponse
from nextcloud_mcp_server.server.notes import configure_notes_tools
from nextcloud_mcp_server.server.unified_search import note_id_from_url

pytestmark = pytest.mark.unit

CTX = SimpleNamespace(request_context=SimpleNamespace())


def _entry(note_id: int | None, title: str, url: object = None) -> dict:
    if url is None:
        url = f"https://cloud.example.test/index.php/apps/notes/note/{note_id}"
    return {
        "thumbnailUrl": "",
        "title": title,
        "subline": "an excerpt of the note",
        "resourceUrl": url,
        "icon": "icon-notes",
        "rounded": False,
        "attributes": [],
    }


def _payload(*entries: dict) -> dict:
    return {
        "name": "Notes",
        "isPaginated": False,
        "entries": list(entries),
        "cursor": None,
    }


@pytest.fixture(autouse=True)
def basicauth_mode():
    """Pin ``require_scopes`` to the BasicAuth pass-through path."""
    with patch(
        "nextcloud_mcp_server.auth.scope_authorization.get_settings",
        return_value=SimpleNamespace(enable_login_flow=False),
    ):
        yield


@pytest.fixture
def client(mocker):
    async def get_all_notes():  # pragma: no cover - must never run
        raise AssertionError("get_all_notes must not be called")
        yield

    fake = SimpleNamespace(
        unified_search=SimpleNamespace(search=AsyncMock()),
        notes=SimpleNamespace(get_all_notes=mocker.Mock(side_effect=get_all_notes)),
    )

    async def fake_get_client(ctx):
        return fake

    mocker.patch(
        "nextcloud_mcp_server.server.notes.get_client", side_effect=fake_get_client
    )
    return fake


@pytest.fixture
def search_notes():
    mcp = MCPServer(name="test-notes-search")
    configure_notes_tools(mcp)
    tools = {t.name: t for t in mcp._tool_manager.list_tools()}
    return tools["nc_notes_search_notes"].fn


THREE = _payload(_entry(7, "Newest"), _entry(3, "Middle"), _entry(12, "Oldest"))


async def test_one_provider_call_keeps_order_without_score_or_category(
    client, search_notes
):
    client.unified_search.search.return_value = THREE

    result = await search_notes(query="  alpha beta ", ctx=CTX)

    assert isinstance(result, SearchNotesResponse)
    client.unified_search.search.assert_awaited_once_with("notes", "alpha beta")
    client.notes.get_all_notes.assert_not_called()
    assert [(n.id, n.title) for n in result.results] == [
        (7, "Newest"),
        (3, "Middle"),
        (12, "Oldest"),
    ]
    assert all(n.score is None and n.category == "" for n in result.results)
    assert result.total_found == 3
    assert result.query == "  alpha beta "


async def test_limit_cuts_results_but_not_total_found(client, search_notes):
    client.unified_search.search.return_value = THREE

    limited = await search_notes(query="alpha", ctx=CTX, limit=2)
    unlimited = await search_notes(query="alpha", ctx=CTX, limit=None)

    assert [n.id for n in limited.results] == [7, 3]
    assert limited.total_found == 3
    assert [n.id for n in unlimited.results] == [7, 3, 12]
    assert unlimited.total_found == 3
    for call in client.unified_search.search.await_args_list:
        assert call.args == ("notes", "alpha")
        assert call.kwargs == {}


async def test_entry_without_note_id_is_dropped_and_logged(
    client, search_notes, caplog
):
    client.unified_search.search.return_value = _payload(
        _entry(None, "Private title", url="https://host.example.test/apps/deck/x?q=1"),
        _entry(5, "Kept"),
    )

    with caplog.at_level(logging.WARNING, logger="nextcloud_mcp_server.server.notes"):
        result = await search_notes(query="alpha", ctx=CTX)

    assert [n.id for n in result.results] == [5]
    assert result.total_found == 1
    warnings = [r for r in caplog.records if r.levelno == logging.WARNING]
    assert len(warnings) == 1
    message = warnings[0].getMessage()
    assert "/apps/deck/x" in message
    assert "host.example.test" not in message
    assert "q=1" not in message
    assert "Private title" not in message


@pytest.mark.parametrize("query", ["", "   ", "\t\n"])
async def test_empty_query_is_rejected_without_a_request(client, search_notes, query):
    with pytest.raises(MCPError, match="nc_notes_list_notes"):
        await search_notes(query=query, ctx=CTX)

    client.unified_search.search.assert_not_awaited()


def _status_error(status: int) -> httpx2.HTTPStatusError:
    request = httpx2.Request("GET", "http://nc/ocs/v2.php/search/providers/notes")
    return httpx2.HTTPStatusError(
        "error", request=request, response=httpx2.Response(status, request=request)
    )


async def test_404_says_the_notes_provider_is_unavailable(client, search_notes):
    client.unified_search.search.side_effect = _status_error(404)

    with pytest.raises(MCPError, match="Notes search provider is not available"):
        await search_notes(query="alpha", ctx=CTX)


async def test_unified_search_error_passes_the_reason_through(client, search_notes):
    client.unified_search.search.side_effect = UnifiedSearchError(
        400, "Invalid term reported by the server"
    )

    with pytest.raises(MCPError, match="Invalid term reported by the server"):
        await search_notes(query="alpha", ctx=CTX)


@pytest.mark.parametrize(
    ("status", "message"),
    [(403, "Access denied"), (500, r"server error \(500\)")],
)
async def test_other_http_errors_keep_their_messages(
    client, search_notes, status, message
):
    client.unified_search.search.side_effect = _status_error(status)

    with pytest.raises(MCPError, match=message):
        await search_notes(query="alpha", ctx=CTX)


async def test_network_error(client, search_notes):
    client.unified_search.search.side_effect = httpx2.ConnectError("down")

    with pytest.raises(MCPError, match="Network error searching notes"):
        await search_notes(query="alpha", ctx=CTX)


@pytest.mark.parametrize(
    ("url", "expected"),
    [
        ("https://cloud.example.test/apps/notes/note/42", 42),
        ("/apps/notes/note/42", 42),
        ("https://cloud.example.test/index.php/apps/notes/note/42", 42),
        ("https://example.test/nextcloud/index.php/apps/notes/note/42", 42),
        ("/nextcloud/apps/notes/note/42", 42),
        ("/index.php/apps/notes/note/42/", 42),
        ("/index.php/apps/notes/note/42?x=1", 42),
        ("/index.php/apps/notes/note/42#frag", 42),
        ("https://cloud.example.test/index.php/apps/deck/card/42", None),
        ("/apps/notesx/note/42", None),
        ("/apps/notes/note/abc", None),
        ("/apps/notes/note/42abc", None),
        ("/apps/notes/note/", None),
        ("/apps/notes/note/0", None),
        ("/apps/notes/note/9223372036854775807", 2**63 - 1),
        ("/apps/notes/note/9223372036854775808", None),
        ("/apps/notes/note/12345678901234567890", None),
        ("/apps/notes/note/42/extra", None),
        ("", None),
        ("http://[bad", None),
        (None, None),
        (42, None),
        (["/apps/notes/note/42"], None),
    ],
)
def test_note_id_from_url(url, expected):
    assert note_id_from_url(url) == expected


@given(st.text(alphabet=st.characters(codec="utf-8")))
@example("/apps/notes/note/" + "9" * 30)
@example("http://[::1")
def test_note_id_from_url_never_raises(text):
    result = note_id_from_url(text)
    assert result is None or (isinstance(result, int) and result > 0)


async def test_rows_carry_doc_type_and_url_with_a_browser_base(client, search_notes):
    # Deck card #895: a client links each row by url and labels it by doc_type.
    client.unified_search.search.return_value = THREE
    base = "https://cloud.example.test"

    with patch(
        "nextcloud_mcp_server.astrolabe_links.get_settings",
        return_value=SimpleNamespace(nextcloud_browser_url=base),
    ):
        result = await search_notes(query="alpha", ctx=CTX)

    rows = result.model_dump()["results"]
    assert [r["doc_type"] for r in rows] == ["note"] * 3
    assert all(
        r["url"] and r["url"].startswith(base) and r["url"].endswith(f"/{r['id']}")
        for r in rows
    )
