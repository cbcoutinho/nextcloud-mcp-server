"""Server-layer tests for ``nc_webdav_grep_file``.

The matcher itself is covered in ``test_text_grep.py``. These pin the wiring:
what is downloaded, which files are refused, and that an incomplete answer is
never reported like a complete one.
"""

from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

import anyio
import httpx2
import pytest
from mcp.server.mcpserver import MCPServer
from mcp.server.mcpserver.exceptions import ToolError
from nextcloud_client.webdav import OversizeDownload

from nextcloud_mcp_server.models.webdav import GrepFileResponse
from nextcloud_mcp_server.server import webdav as webdav_module
from nextcloud_mcp_server.server.webdav import configure_webdav_tools

pytestmark = pytest.mark.unit


@pytest.fixture(autouse=True)
def basicauth_mode():
    """Pin ``require_scopes`` to the BasicAuth pass-through path.

    Same reason as in ``test_webdav_tools_exclusion.py``: the tools are called
    directly, without a transport or verified token.
    """
    with patch(
        "nextcloud_mcp_server.auth.scope_authorization.get_settings",
        return_value=SimpleNamespace(enable_login_flow=False),
    ):
        yield


@pytest.fixture
def grep():
    mcp = MCPServer(name="test-webdav-grep")
    configure_webdav_tools(mcp)
    tools = {t.name: t for t in mcp._tool_manager.list_tools()}
    return tools["nc_webdav_grep_file"].fn


@pytest.fixture
def webdav(mocker):
    """A fake WebDAV client that downloads ``state["body"]``."""
    state: dict = {"body": b"", "content_type": "text/plain", "etag": "e1"}
    client = SimpleNamespace(webdav=AsyncMock())

    async def stream_to_file(path, dest, *, max_bytes=None):
        await anyio.lowlevel.checkpoint()
        if "error" in state:
            raise state["error"]
        body = state["body"]
        if max_bytes is not None and len(body) > max_bytes:
            raise OversizeDownload(f"{path} exceeded {max_bytes} bytes")
        dest.write_bytes(body)
        return len(body), state["content_type"], state["etag"]

    client.webdav.stream_to_file = AsyncMock(side_effect=stream_to_file)

    async def fake_get_client(ctx):
        return client

    async def no_exclusions(*_, **__):
        return set()

    mocker.patch(
        "nextcloud_mcp_server.server.webdav.get_client", side_effect=fake_get_client
    )
    mocker.patch(
        "nextcloud_mcp_server.server.webdav.get_excluded_file_paths",
        side_effect=no_exclusions,
    )
    mocker.patch(
        "nextcloud_mcp_server.server.webdav.get_settings",
        return_value=SimpleNamespace(
            document_spool_dir=None, document_max_pdf_size_mb=50.0
        ),
    )
    state["client"] = client
    return state


def _ctx() -> SimpleNamespace:
    ctx = SimpleNamespace()
    ctx.request_context = SimpleNamespace()
    return ctx


async def test_literal_match_with_etag_and_positions(grep, webdav):
    webdav["body"] = b"deck=[]\ndeck=[1]\ndeck=\\[\\]\ndeck\n"

    result = await grep(path="/cfg.txt", query="deck=[]", ctx=_ctx())

    assert isinstance(result, GrepFileResponse)
    assert result.etag == "e1"
    assert [(m.line, m.column) for m in result.matches] == [(1, 1)]
    assert result.match_count == 1
    assert result.scan_complete
    assert not result.truncated
    assert result.notes == []
    assert [c.text for c in result.matches[0].after] == ["deck=[1]", "deck=\\[\\]"]


async def test_no_match_on_a_complete_scan(grep, webdav):
    webdav["body"] = b"a\nb\n"

    result = await grep(path="/f.txt", query="z", ctx=_ctx())

    assert result.matches == []
    assert result.scan_complete
    assert result.stop_reason is None
    assert result.lines_scanned == 2


async def test_match_limit_is_reported_as_truncated(grep, webdav):
    webdav["body"] = b"x\n" * 5

    result = await grep(path="/f.txt", query="x", max_matches=2, ctx=_ctx())

    assert result.match_count == 2
    assert result.truncated
    assert not result.scan_complete
    assert result.stop_reason == "match_limit"
    assert "max_matches=2" in result.notes[0]


async def test_truncated_note_points_at_the_line_with_the_next_occurrence(grep, webdav):
    # The occurrence left out is on the same line as the last returned one,
    # so the note must not tell the caller to skip past that line.
    webdav["body"] = b"none\nnone\na a a\nlast\n"

    result = await grep(path="/f.txt", query="a", max_matches=1, ctx=_ctx())

    assert [(m.line, m.column) for m in result.matches] == [(3, 1)]
    assert result.truncated
    assert result.lines_scanned == 3
    assert "read on from line 3 " in result.notes[0]
    assert "line 4" not in result.notes[0]


async def test_time_limit_is_reported_as_incomplete(grep, webdav, mocker):
    webdav["body"] = b"a\n" * 10
    mocker.patch.object(webdav_module, "GREP_TIME_LIMIT_SECONDS", -1.0)

    result = await grep(path="/f.txt", query="z", ctx=_ctx())

    assert result.matches == []
    assert not result.scan_complete
    assert result.stop_reason == "time_limit"
    assert "not searched" in result.notes[0]


async def test_non_utf8_file_is_an_error(grep, webdav):
    webdav["body"] = b"ok\n\xff\xfe\n"

    with pytest.raises(ToolError, match="not UTF-8"):
        await grep(path="/f.txt", query="ok", ctx=_ctx())


async def test_non_text_file_is_refused(grep, webdav):
    webdav["body"] = b"%PDF-1.4\n1 0 obj\n"
    webdav["content_type"] = "application/pdf"

    with pytest.raises(ToolError, match="not a plain text file"):
        await grep(path="/doc.pdf", query="obj", ctx=_ctx())


async def test_missing_file_is_an_error(grep, webdav):
    request = httpx2.Request("GET", "http://nc/remote.php/dav/files/u/x.txt")
    webdav["error"] = httpx2.HTTPStatusError(
        "not found", request=request, response=httpx2.Response(404, request=request)
    )

    with pytest.raises(ToolError, match="File not found"):
        await grep(path="/x.txt", query="a", ctx=_ctx())


async def test_oversized_file_is_an_error(grep, webdav, mocker):
    webdav["body"] = b"a\n" * 100
    mocker.patch.object(webdav_module, "GREP_MAX_FILE_BYTES", 10)

    with pytest.raises(ToolError, match="too large to search"):
        await grep(path="/big.log", query="a", ctx=_ctx())


async def test_multiline_query_is_refused_before_download(grep, webdav):
    with pytest.raises(ToolError, match="line break"):
        await grep(path="/f.txt", query="a\nb", ctx=_ctx())

    webdav["client"].webdav.stream_to_file.assert_not_awaited()


async def test_crlf_and_bom_do_not_leak(grep, webdav):
    webdav["body"] = b"\xef\xbb\xbfkey=1\r\nkey=2\r\n"

    result = await grep(path="/f.ini", query="key=", ctx=_ctx())

    assert [(m.line, m.column, m.text) for m in result.matches] == [
        (1, 1, "key=1"),
        (2, 1, "key=2"),
    ]
