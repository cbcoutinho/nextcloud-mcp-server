"""Server-layer tests for ``nc_webdav_edit_file`` and line-range reads.

The edit logic itself is covered in ``test_text_edit.py``. These pin the
wiring: what is downloaded, what is written back and under which etag, and
that every refusal leaves the file untouched (no PUT at all).
"""

from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

import anyio
import httpx2
import pytest
from mcp.server.mcpserver import MCPServer
from mcp.server.mcpserver.exceptions import ToolError
from nextcloud_client.webdav import OversizeDownload

from nextcloud_mcp_server.models.webdav import EditFileResponse, FileEdit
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
def tools() -> dict:
    mcp = MCPServer(name="test-webdav-edit")
    configure_webdav_tools(mcp)
    return {t.name: t for t in mcp._tool_manager.list_tools()}


def _settings(**overrides) -> SimpleNamespace:
    values = {
        "document_read_timeout_seconds": None,
        "document_spool_dir": None,
        "document_max_pdf_size_mb": 50.0,
        "webdav_write_max_mb": 50.0,
    }
    values.update(overrides)
    return SimpleNamespace(**values)


@pytest.fixture
def webdav(mocker):
    """A fake WebDAV client: downloads ``state["body"]``, records writes."""
    state = {"body": b"", "content_type": "text/markdown", "etag": "e1"}
    client = SimpleNamespace(webdav=AsyncMock())

    async def stream_to_file(path, dest, *, max_bytes=None):
        await anyio.lowlevel.checkpoint()
        body = state["body"]
        if max_bytes is not None and len(body) > max_bytes:
            raise OversizeDownload(f"{path} exceeded {max_bytes} bytes")
        dest.write_bytes(body)
        return len(body), state["content_type"], state["etag"]

    client.webdav.stream_to_file = AsyncMock(side_effect=stream_to_file)
    client.webdav.write_file = AsyncMock(
        return_value={"status_code": 204, "etag": "e2"}
    )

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
        "nextcloud_mcp_server.server.webdav.get_settings", return_value=_settings()
    )
    mocker.patch(
        "nextcloud_mcp_server.server.webdav.astrolabe_browser_base", return_value=None
    )
    state["client"] = client
    return state


def _ctx() -> SimpleNamespace:
    ctx = SimpleNamespace()
    ctx.request_context = SimpleNamespace()
    return ctx


def _edit(old: str, new: str, replace_all: bool = False) -> FileEdit:
    return FileEdit(old_string=old, new_string=new, replace_all=replace_all)


# ── nc_webdav_edit_file ─────────────────────────────────────────────────


async def test_edit_writes_back_under_the_etag_it_read(tools, webdav):
    """The PUT is conditional on the etag of the download it is based on."""
    webdav["body"] = b"# Title\n\nold line\n"

    result = await tools["nc_webdav_edit_file"].fn(
        path="/Notes/page.md", edits=[_edit("old line", "new line")], ctx=_ctx()
    )

    assert isinstance(result, EditFileResponse)
    assert result.etag == "e2"
    assert result.edits_applied == 1
    assert result.replacements == 1
    assert result.size == len(b"# Title\n\nnew line\n")
    assert "-old line" in result.diff.splitlines()
    assert "+new line" in result.diff.splitlines()
    webdav["client"].webdav.write_file.assert_awaited_once_with(
        "/Notes/page.md", b"# Title\n\nnew line\n", "text/markdown", if_match="e1"
    )


async def test_several_edits_are_one_write(tools, webdav):
    """One PUT, so one new file version, however many edits the call carries."""
    webdav["body"] = b"a\nb\nc\n"

    result = await tools["nc_webdav_edit_file"].fn(
        path="/f.txt", edits=[_edit("a", "A"), _edit("c", "C")], ctx=_ctx()
    )

    assert result.edits_applied == 2
    webdav["client"].webdav.write_file.assert_awaited_once()
    assert webdav["client"].webdav.write_file.await_args.args[1] == b"A\nb\nC\n"


async def test_a_failing_edit_writes_nothing(tools, webdav):
    """All or nothing: the first edit would apply, the second does not."""
    webdav["body"] = b"a\nb\n"
    edit_file = tools["nc_webdav_edit_file"].fn
    ctx = _ctx()
    edits = [_edit("a", "A"), _edit("missing", "x")]

    with pytest.raises(ToolError, match="Edit 2 of 2.*Nothing was changed"):
        await edit_file(path="/f.txt", edits=edits, ctx=ctx)

    webdav["client"].webdav.write_file.assert_not_awaited()


async def test_ambiguous_match_writes_nothing(tools, webdav):
    webdav["body"] = b"x\nx\n"
    edit_file = tools["nc_webdav_edit_file"].fn
    ctx = _ctx()
    edits = [_edit("x", "y")]

    with pytest.raises(ToolError, match="occurs 2 times"):
        await edit_file(path="/f.txt", edits=edits, ctx=ctx)

    webdav["client"].webdav.write_file.assert_not_awaited()


async def test_excluded_path_is_neither_read_nor_written(tools, webdav, mocker):
    async def excluded(*_, **__):
        return {"Secret.txt"}

    mocker.patch(
        "nextcloud_mcp_server.server.webdav.get_excluded_file_paths",
        side_effect=excluded,
    )
    edit_file = tools["nc_webdav_edit_file"].fn
    ctx = _ctx()
    edits = [_edit("a", "b")]

    with pytest.raises(ToolError, match="excluded tag"):
        await edit_file(path="/Secret.txt", edits=edits, ctx=ctx)

    webdav["client"].webdav.stream_to_file.assert_not_awaited()
    webdav["client"].webdav.write_file.assert_not_awaited()


async def test_non_utf8_file_is_refused(tools, webdav):
    webdav["body"] = b"\x89PNG\r\n\x1a\n\xff\xfe"
    edit_file = tools["nc_webdav_edit_file"].fn
    ctx = _ctx()
    edits = [_edit("PNG", "JPG")]

    with pytest.raises(ToolError, match="not a UTF-8 text file"):
        await edit_file(path="/img.png", edits=edits, ctx=ctx)

    webdav["client"].webdav.write_file.assert_not_awaited()


# An all-ASCII body decodes as UTF-8, so the decode check alone would let it by.
_ASCII_PDF = b"%PDF-1.4\n1 0 obj\n<< /Type /Catalog >>\nendobj\nxref\n0 1\n"


@pytest.mark.parametrize(
    ("content_type", "path"),
    [
        ("application/pdf", "/Documents/report.pdf"),
        ("application/pdf; charset=binary", "/Documents/report.pdf"),
        ("application/msword", "/Documents/letter.doc"),
        (
            "application/vnd.openxmlformats-officedocument.wordprocessingml.document",
            "/Documents/letter.docx",
        ),
        ("application/vnd.oasis.opendocument.text", "/Documents/letter.odt"),
        ("image/png", "/Pictures/photo.png"),
        ("audio/mpeg", "/Music/song.mp3"),
        ("video/mp4", "/Videos/clip.mp4"),
        ("application/zip", "/Backups/site.zip"),
        # Nextcloud has no mapping for the type: the file name decides.
        ("application/octet-stream", "/Documents/report.pdf"),
        ("application/octet-stream", "/Documents/letter.docx"),
        ("application/octet-stream", "/Backups/site.tar.gz"),
    ],
)
async def test_non_text_files_are_refused_before_any_write(
    tools, webdav, content_type, path
):
    """The gate is an allow-list on the type, whatever the bytes decode to."""
    webdav["body"] = _ASCII_PDF
    webdav["content_type"] = content_type
    edit_file = tools["nc_webdav_edit_file"].fn
    ctx = _ctx()
    edits = [_edit("Catalog", "Pages")]

    with pytest.raises(ToolError, match="nc_webdav_write_file") as excinfo:
        await edit_file(path=path, edits=edits, ctx=ctx)

    assert repr(path) in str(excinfo.value)
    assert content_type.split(";")[0] in str(excinfo.value)
    webdav["client"].webdav.write_file.assert_not_awaited()


async def test_type_gate_comes_before_the_utf8_check(tools, webdav):
    """A binary PDF is refused for its type, not for failing to decode."""
    webdav["body"] = b"%PDF-1.7\n\xff\xfe\x80binary"
    webdav["content_type"] = "application/pdf"
    edit_file = tools["nc_webdav_edit_file"].fn
    ctx = _ctx()
    edits = [_edit("PDF", "XXX")]

    with pytest.raises(ToolError, match="application/pdf") as excinfo:
        await edit_file(path="/report.pdf", edits=edits, ctx=ctx)

    assert "not a UTF-8" not in str(excinfo.value)


async def test_type_gate_comes_before_the_etag_checks(tools, webdav):
    webdav["body"] = _ASCII_PDF
    webdav["content_type"] = "application/pdf"
    webdav["etag"] = None
    edit_file = tools["nc_webdav_edit_file"].fn
    ctx = _ctx()
    edits = [_edit("Catalog", "Pages")]

    with pytest.raises(ToolError, match="nc_webdav_write_file") as excinfo:
        await edit_file(path="/report.pdf", edits=edits, ctx=ctx)

    assert "no ETag" not in str(excinfo.value)


@pytest.mark.parametrize(
    ("content_type", "path"),
    [
        ("text/markdown", "/Notes/page.md"),
        ("text/plain", "/Config/app.yaml"),
        ("application/json", "/Config/app.json"),
        ("application/yaml", "/Config/app.yml"),
        ("image/svg+xml", "/Images/logo.svg"),
        ("application/octet-stream", "/Project/Makefile"),
        ("application/octet-stream", "/Project/Dockerfile"),
        ("application/octet-stream", "/Project/.env"),
        ("application/octet-stream", "/Project/src/app.ts"),
    ],
)
async def test_text_files_pass_the_gate(tools, webdav, content_type, path):
    webdav["body"] = b"name=old\n"
    webdav["content_type"] = content_type

    result = await tools["nc_webdav_edit_file"].fn(
        path=path, edits=[_edit("old", "new")], ctx=_ctx()
    )

    assert result.replacements == 1
    webdav["client"].webdav.write_file.assert_awaited_once_with(
        path, b"name=new\n", content_type, if_match="e1"
    )


@pytest.mark.parametrize("given", ["e1", '"e1"', 'W/"e1"'])
async def test_matching_if_match_is_accepted_in_any_quoting(tools, webdav, given):
    webdav["body"] = b"a\n"

    await tools["nc_webdav_edit_file"].fn(
        path="/f.txt", edits=[_edit("a", "b")], ctx=_ctx(), if_match=given
    )

    webdav["client"].webdav.write_file.assert_awaited_once()


async def test_stale_if_match_writes_nothing(tools, webdav):
    """The caller based the edit on a version that is no longer current."""
    webdav["body"] = b"a\n"
    edit_file = tools["nc_webdav_edit_file"].fn
    ctx = _ctx()
    edits = [_edit("a", "b")]

    with pytest.raises(ToolError, match="changed since you read it"):
        await edit_file(path="/f.txt", edits=edits, ctx=ctx, if_match="old-etag")

    webdav["client"].webdav.write_file.assert_not_awaited()


async def test_missing_etag_is_refused(tools, webdav):
    """Without an etag the write-back could clobber a concurrent change."""
    webdav["body"] = b"a\n"
    webdav["etag"] = None
    edit_file = tools["nc_webdav_edit_file"].fn
    ctx = _ctx()
    edits = [_edit("a", "b")]

    with pytest.raises(ToolError, match="no ETag"):
        await edit_file(path="/f.txt", edits=edits, ctx=ctx)

    webdav["client"].webdav.write_file.assert_not_awaited()


@pytest.mark.parametrize(
    ("write_result", "expected"),
    [
        (
            {"status_code": 412, "message": "File was modified"},
            "changed by someone else",
        ),
        ({"status_code": 423, "message": "File is locked"}, "File is locked"),
    ],
)
async def test_write_conflicts_surface_as_errors(tools, webdav, write_result, expected):
    webdav["body"] = b"a\n"
    webdav["client"].webdav.write_file.return_value = write_result
    edit_file = tools["nc_webdav_edit_file"].fn
    ctx = _ctx()
    edits = [_edit("a", "b")]

    with pytest.raises(ToolError, match=expected):
        await edit_file(path="/f.txt", edits=edits, ctx=ctx)


async def test_missing_file_is_reported_as_not_found(tools, webdav):
    request = httpx2.Request("GET", "http://test.local/remote.php/dav/files/u/x")
    response = httpx2.Response(404, request=request)
    webdav["client"].webdav.stream_to_file.side_effect = httpx2.HTTPStatusError(
        "404", request=request, response=response
    )
    edit_file = tools["nc_webdav_edit_file"].fn
    ctx = _ctx()
    edits = [_edit("a", "b")]

    with pytest.raises(ToolError, match="File not found"):
        await edit_file(path="/x.txt", edits=edits, ctx=ctx)


async def test_file_over_the_write_limit_is_refused(tools, webdav, mocker):
    """A file that could not be written back is not downloaded in full either."""
    mocker.patch(
        "nextcloud_mcp_server.server.webdav.get_settings",
        return_value=_settings(webdav_write_max_mb=0.000001),
    )
    webdav["body"] = b"a" * 100
    edit_file = tools["nc_webdav_edit_file"].fn
    ctx = _ctx()
    edits = [_edit("a", "b", replace_all=True)]

    with pytest.raises(ToolError, match="too large to edit"):
        await edit_file(path="/big.txt", edits=edits, ctx=ctx)

    webdav["client"].webdav.write_file.assert_not_awaited()


def test_edit_tool_registration(tools):
    """ADR-017 update semantics, and the write scope, like nc_webdav_write_file."""
    tool = tools["nc_webdav_edit_file"]

    assert tool.title == "Edit File"
    assert tool.annotations.idempotent_hint is False
    assert tool.annotations.open_world_hint is True
    assert tool.annotations.read_only_hint is not True
    assert list(tool.fn._required_scopes) == ["files.write"]


def test_write_tool_points_to_the_edit_tool(tools):
    """Agents pick tools by description, so the full-rewrite tool names the
    cheaper one for partial changes."""
    assert "nc_webdav_edit_file" in tools["nc_webdav_write_file"].description


# ── nc_webdav_read_file line ranges ─────────────────────────────────────


async def test_read_line_range(tools, webdav):
    webdav["body"] = b"one\ntwo\nthree\nfour\n"
    webdav["content_type"] = "text/plain"

    result = await tools["nc_webdav_read_file"].fn(
        path="/f.txt", ctx=_ctx(), line_start=2, line_end=3
    )

    assert result.content == "two\nthree\n"
    assert (result.line_start, result.line_end, result.total_lines) == (2, 3, 4)
    assert result.etag == "e1"


async def test_read_line_range_with_numbers(tools, webdav):
    webdav["body"] = b"one\ntwo\n"
    webdav["content_type"] = "text/plain"

    result = await tools["nc_webdav_read_file"].fn(
        path="/f.txt", ctx=_ctx(), line_start=2, line_numbers=True
    )

    assert result.content == "     2\ttwo"


async def test_read_line_range_works_for_non_text_mime_types(tools, webdav):
    """JSON is UTF-8 text even though its MIME type is not text/*."""
    webdav["body"] = b'{\n  "a": 1\n}\n'
    webdav["content_type"] = "application/json"

    result = await tools["nc_webdav_read_file"].fn(
        path="/f.json", ctx=_ctx(), line_start=2, line_end=2
    )

    assert result.content == '  "a": 1\n'


async def test_read_line_range_past_the_end(tools, webdav):
    webdav["body"] = b"one\n"
    webdav["content_type"] = "text/plain"
    read_file = tools["nc_webdav_read_file"].fn
    ctx = _ctx()

    with pytest.raises(ToolError, match="past the end"):
        await read_file(path="/f.txt", ctx=ctx, line_start=5)


@pytest.mark.parametrize(
    ("kwargs", "expected"),
    [
        ({"line_start": 0}, "numbered from 1"),
        ({"line_start": 3, "line_end": 2}, "precedes"),
        ({"line_start": 1, "page_start": 1}, "not both"),
    ],
)
async def test_invalid_line_ranges_are_rejected_before_any_download(
    tools, webdav, kwargs, expected
):
    read_file = tools["nc_webdav_read_file"].fn
    ctx = _ctx()

    with pytest.raises(ToolError, match=expected):
        await read_file(path="/f.txt", ctx=ctx, **kwargs)

    webdav["client"].webdav.stream_to_file.assert_not_awaited()


async def test_read_line_range_cuts_a_single_oversized_line(tools, webdav, mocker):
    """A minified one-liner is returned up to the response cap, not in full."""
    cap = 1024 * 1024
    mocker.patch("nextcloud_mcp_server.server.webdav.RAW_CONTENT_MAX_BYTES", cap)
    # The 2-byte "é" is shifted by one byte, so the cap falls inside a character.
    webdav["body"] = ("a" + "é" * 700_000 + "\nnext\n").encode()
    webdav["content_type"] = "application/json"

    result = await tools["nc_webdav_read_file"].fn(
        path="/min.json", ctx=_ctx(), line_start=1
    )

    assert 0 < len(result.content.encode("utf-8")) <= cap
    assert result.content.startswith("aé")
    assert not result.content.endswith("\n")
    assert (result.line_start, result.line_end, result.total_lines) == (1, 1, 2)
    (note,) = result.parse_notes
    assert "Line 1" in note
    assert "1 MB" in note
    assert "line_start=2" in note


async def test_read_line_range_cut_line_at_the_end_does_not_point_past_it(
    tools, webdav, mocker
):
    mocker.patch(
        "nextcloud_mcp_server.server.webdav.RAW_CONTENT_MAX_BYTES", 1024 * 1024
    )
    webdav["body"] = b"x" * (2 * 1024 * 1024)
    webdav["content_type"] = "text/plain"

    result = await tools["nc_webdav_read_file"].fn(
        path="/one-line.txt", ctx=_ctx(), line_start=1
    )

    assert len(result.content) == 1024 * 1024
    assert (result.line_end, result.total_lines) == (1, 1)
    (note,) = result.parse_notes
    assert "cut off" in note
    assert "line_start" not in note


async def test_read_line_range_stops_before_a_big_line_after_small_ones(
    tools, webdav, mocker
):
    """Several lines fit, the next is too big: the usual continue-from note."""
    mocker.patch(
        "nextcloud_mcp_server.server.webdav.RAW_CONTENT_MAX_BYTES", 1024 * 1024
    )
    webdav["body"] = b"small\n" + b"y" * (2 * 1024 * 1024) + b"\n"
    webdav["content_type"] = "text/plain"

    result = await tools["nc_webdav_read_file"].fn(
        path="/f.txt", ctx=_ctx(), line_start=1
    )

    assert result.content == "small\n"
    assert (result.line_end, result.total_lines) == (1, 2)
    (note,) = result.parse_notes
    assert "Continue with line_start=2" in note


# ── nc_webdav_grep_file ─────────────────────────────────────────────────
# The matcher is covered in test_text_edit.py; these pin the tool's wiring.


async def test_grep_returns_matches_with_the_searched_etag(tools, webdav):
    webdav["body"] = b"deck=[]\ndeck=[1]\ndeck=\\[\\]\ndeck\n"

    result = await tools["nc_webdav_grep_file"].fn(
        path="/Notes/page.md", query="deck=[]", ctx=_ctx()
    )

    assert [(m.line, m.columns) for m in result.matches] == [(1, [1])]
    assert result.etag == "e1"
    assert result.scan_complete
    assert not result.truncated
    assert result.notes == []
    assert result.lines_scanned == 4
    webdav["client"].webdav.write_file.assert_not_called()


async def test_grep_no_match_is_complete_and_empty(tools, webdav):
    webdav["body"] = b"a\nb\n"

    result = await tools["nc_webdav_grep_file"].fn(path="/f.md", query="z", ctx=_ctx())

    assert (result.matching_lines, result.scan_complete) == (0, True)
    assert result.content == ""


async def test_grep_reports_left_out_matches(tools, webdav):
    webdav["body"] = b"x\n" * 5

    result = await tools["nc_webdav_grep_file"].fn(
        path="/f.md", query="x", max_matches=2, ctx=_ctx()
    )

    assert len(result.matches) == 2
    assert result.matching_lines == 5
    assert result.truncated
    assert any("2 of 5" in n for n in result.notes)


@pytest.mark.parametrize("query", ["", "a\nb", "a\r"])
async def test_grep_rejects_bad_queries_before_any_download(tools, webdav, query):
    with pytest.raises(ToolError, match="single line"):
        await tools["nc_webdav_grep_file"].fn(path="/f.md", query=query, ctx=_ctx())
    webdav["client"].webdav.stream_to_file.assert_not_called()


@pytest.mark.parametrize(
    ("body", "content_type", "match"),
    [
        (b"ok\n\xff\n", "text/plain", "not UTF-8"),
        (b"%PDF-1.4\n", "application/pdf", "not a plain text"),
    ],
)
async def test_grep_refuses_what_it_cannot_search(
    tools, webdav, body, content_type, match
):
    """Never a successful-looking empty result for a file it did not search."""
    webdav["body"], webdav["content_type"] = body, content_type
    with pytest.raises(ToolError, match=match):
        await tools["nc_webdav_grep_file"].fn(path="/f", query="zz", ctx=_ctx())


async def test_grep_missing_file_is_not_found(tools, webdav):
    request = httpx2.Request("GET", "http://test.local/remote.php/dav/files/u/x")
    response = httpx2.Response(404, request=request)
    webdav["client"].webdav.stream_to_file.side_effect = httpx2.HTTPStatusError(
        "404", request=request, response=response
    )
    with pytest.raises(ToolError, match="File not found"):
        await tools["nc_webdav_grep_file"].fn(path="/x.md", query="a", ctx=_ctx())


async def test_grep_oversize_file_is_refused(tools, webdav, mocker):
    mocker.patch("nextcloud_mcp_server.vector.spool.download_ceiling", return_value=4)
    webdav["body"] = b"abcdefgh\n"
    with pytest.raises(ToolError, match="transfer ceiling"):
        await tools["nc_webdav_grep_file"].fn(path="/f.md", query="a", ctx=_ctx())


async def test_grep_caps_columns_and_flags_truncation(tools, webdav):
    webdav["body"] = b"," * 1000

    result = await tools["nc_webdav_grep_file"].fn(path="/f.md", query=",", ctx=_ctx())

    (match,) = result.matches
    assert len(match.columns) == 100
    assert result.occurrences == 1000
    assert result.truncated
    assert any("at most 100 columns" in n for n in result.notes)


def test_grep_tool_registration(tools):
    tool = tools["nc_webdav_grep_file"]
    assert tool.annotations.read_only_hint is True
    assert tool.annotations.open_world_hint is True
