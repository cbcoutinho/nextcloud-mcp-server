"""Tool-layer tests for the file-version tools (GH #1931).

Registers the WebDAV tools on a fresh ``MCPServer`` and calls each tool's
function with a mocked client. Covers what the client tests cannot: which
endpoint serves the current revision vs a historical one, that a missing
historical revision is refused instead of being answered with the current
content, and that a historical read never hands back a write precondition.

Fixture shape mirrors ``tests/unit/test_webdav_comment_tools.py``.
"""

from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

import httpx2
import pytest
from mcp.server.mcpserver import MCPServer
from mcp.server.mcpserver.exceptions import ToolError
from nextcloud_client.webdav import VersionLabelRejected

from nextcloud_mcp_server.server.webdav import configure_webdav_tools

pytestmark = pytest.mark.unit

_LIVE_MTIME = "Tue, 14 Nov 2023 22:15:00 GMT"

_VERSIONS = [
    {
        "version_id": "1700000100",
        "modified": _LIVE_MTIME,
        "size": "6",
        "content_type": "text/markdown",
        "revision_etag": "1700000100",
        "label": "",
        "author": "alice",
        "is_current": True,
    },
    {
        "version_id": "1700000000",
        "modified": "Tue, 14 Nov 2023 22:13:20 GMT",
        "size": "5",
        "content_type": "text/markdown",
        "revision_etag": "1700000000",
        "label": "checkpoint",
        "author": None,
        "is_current": False,
    },
]


@pytest.fixture(autouse=True)
def basicauth_mode():
    """Pin ``require_scopes`` to the BasicAuth pass-through path."""
    with patch(
        "nextcloud_mcp_server.auth.scope_authorization.get_settings",
        return_value=SimpleNamespace(enable_login_flow=False),
    ):
        yield


@pytest.fixture(autouse=True)
def no_excluded_tags(mocker):
    async def fake(*_, **__):
        return set()

    mock = mocker.AsyncMock(side_effect=fake)
    mocker.patch("nextcloud_mcp_server.server.webdav.get_excluded_file_paths", mock)
    # The version tools resolve their path through the shared helper there.
    mocker.patch(
        "nextcloud_mcp_server.server.tag_exclusion.get_excluded_file_paths", mock
    )
    return mock


def _writer(content: bytes, content_type: str, etag: str | None):
    """A stream_* stand-in that writes ``content`` to the spool target."""

    async def fake(*args, **_kwargs):
        dest = next(a for a in args if hasattr(a, "write_bytes"))
        dest.write_bytes(content)
        return len(content), content_type, etag

    return fake


@pytest.fixture
def fake_client(mocker):
    client = SimpleNamespace(webdav=AsyncMock())
    client.webdav.get_file_info.return_value = {
        "id": 42,
        "last_modified": _LIVE_MTIME,
        "etag": "live-etag",
        "is_directory": False,
    }
    client.webdav.list_versions.return_value = {
        "path": "doc.md",
        "file_id": 42,
        "versions": [dict(v) for v in _VERSIONS],
    }
    client.webdav.stream_to_file.side_effect = _writer(
        b"second", "text/markdown", "live-etag"
    )
    client.webdav.stream_version_to_file.side_effect = _writer(
        b"first", "text/markdown", "1700000000"
    )

    async def fake_get_client(_ctx):
        return client

    mocker.patch(
        "nextcloud_mcp_server.server.webdav.get_client", side_effect=fake_get_client
    )
    return client


@pytest.fixture
def tools() -> dict:
    mcp = MCPServer(name="test-webdav-version-tools")
    configure_webdav_tools(mcp)
    return {t.name: t for t in mcp._tool_manager.list_tools()}


@pytest.fixture
def read_version(tools):
    return tools["nc_webdav_read_version"].fn


@pytest.fixture
def list_versions(tools):
    return tools["nc_webdav_list_versions"].fn


def _ctx() -> SimpleNamespace:
    return SimpleNamespace(request_context=SimpleNamespace())


async def test_list_versions_flags_current_and_reports_live_etag(
    list_versions, fake_client
):
    result = await list_versions(path="doc.md", ctx=_ctx())

    fake_client.webdav.list_versions.assert_awaited_once_with(
        "doc.md", file_id=42, current_modified=_LIVE_MTIME
    )
    assert result.current_etag == "live-etag"
    assert [v.is_current for v in result.versions] == [True, False]
    assert result.versions[0].author == "alice"
    # An empty label element means "no label", not a label named "".
    assert result.versions[0].label is None
    assert result.versions[1].label == "checkpoint"
    assert result.versions[1].revision_etag == "1700000000"


async def test_reads_a_historical_version_from_the_versions_endpoint(
    read_version, fake_client
):
    result = await read_version(path="doc.md", version_id="1700000000", ctx=_ctx())

    fake_client.webdav.stream_version_to_file.assert_awaited_once()
    assert fake_client.webdav.stream_version_to_file.await_args.args[:2] == (
        42,
        "1700000000",
    )
    fake_client.webdav.stream_to_file.assert_not_called()
    assert result.content == "first"
    assert result.is_current is False
    assert result.label == "checkpoint"
    # A historical revision must never look like a write precondition.
    assert result.etag is None
    assert result.revision_etag == "1700000000"


async def test_reads_the_current_revision_from_the_file(read_version, fake_client):
    result = await read_version(path="doc.md", version_id="1700000100", ctx=_ctx())

    fake_client.webdav.stream_to_file.assert_awaited_once()
    fake_client.webdav.stream_version_to_file.assert_not_called()
    assert result.content == "second"
    assert result.is_current is True
    assert result.etag == "live-etag"


async def test_current_revision_that_changed_mid_read_is_refused(
    read_version, fake_client
):
    fake_client.webdav.stream_to_file.side_effect = _writer(
        b"third", "text/markdown", "newer-etag"
    )
    with pytest.raises(ToolError, match="changed while"):
        await read_version(path="doc.md", version_id="1700000100", ctx=_ctx())


async def test_quoting_difference_is_not_a_change(read_version, fake_client):
    """The PROPFIND and the GET header may quote the same ETag differently."""
    fake_client.webdav.stream_to_file.side_effect = _writer(
        b"second", "text/markdown", '"live-etag"'
    )
    result = await read_version(path="doc.md", version_id="1700000100", ctx=_ctx())
    assert result.content == "second"


async def test_unknown_current_state_is_refused(read_version, fake_client):
    """With no file mtime, is_current is None: refuse rather than guess."""
    for v in fake_client.webdav.list_versions.return_value["versions"]:
        v["is_current"] = None
    with pytest.raises(ToolError, match="Could not tell"):
        await read_version(path="doc.md", version_id="1700000100", ctx=_ctx())
    fake_client.webdav.stream_version_to_file.assert_not_called()
    fake_client.webdav.stream_to_file.assert_not_called()


async def test_unknown_version_is_refused_before_any_download(
    read_version, fake_client
):
    with pytest.raises(ToolError, match="no version"):
        await read_version(path="doc.md", version_id="999", ctx=_ctx())
    fake_client.webdav.stream_version_to_file.assert_not_called()
    fake_client.webdav.stream_to_file.assert_not_called()


async def test_missing_historical_content_never_falls_back_to_current(
    read_version, fake_client
):
    request = httpx2.Request("GET", "https://nc/x")
    fake_client.webdav.stream_version_to_file.side_effect = httpx2.HTTPStatusError(
        "404", request=request, response=httpx2.Response(404, request=request)
    )
    with pytest.raises(ToolError, match="no stored content"):
        await read_version(path="doc.md", version_id="1700000000", ctx=_ctx())
    fake_client.webdav.stream_to_file.assert_not_called()


async def test_line_range_of_a_version(read_version, fake_client):
    fake_client.webdav.stream_version_to_file.side_effect = _writer(
        b"a\nb\nc\n", "text/markdown", "1700000000"
    )
    result = await read_version(
        path="doc.md", version_id="1700000000", ctx=_ctx(), line_start=2, line_end=2
    )
    assert result.content == "b\n"
    assert result.total_lines == 3


async def test_excluded_path_is_refused(read_version, fake_client, no_excluded_tags):
    async def excluded(*_, **__):
        return {"doc.md"}

    no_excluded_tags.side_effect = excluded
    with pytest.raises(ToolError, match="excluded tag"):
        await read_version(path="doc.md", version_id="1700000000", ctx=_ctx())
    fake_client.webdav.get_file_info.assert_not_called()


async def test_missing_file_is_refused(read_version, fake_client):
    request = httpx2.Request("PROPFIND", "https://nc/x")
    fake_client.webdav.get_file_info.side_effect = httpx2.HTTPStatusError(
        "404", request=request, response=httpx2.Response(404, request=request)
    )
    with pytest.raises(ToolError, match="File not found"):
        await read_version(path="doc.md", version_id="1700000000", ctx=_ctx())


async def test_bad_line_range_is_refused_before_any_request(read_version, fake_client):
    with pytest.raises(ToolError, match="Invalid line range"):
        await read_version(
            path="doc.md", version_id="1700000000", ctx=_ctx(), line_start=0
        )
    fake_client.webdav.get_file_info.assert_not_called()


# --- nc_webdav_diff_versions -----------------------------------------------

_OLD, _CUR = "1700000000", "1700000100"


@pytest.fixture
def diff_versions(tools):
    return tools["nc_webdav_diff_versions"].fn


def _no_writes(client) -> None:
    """The diff tool may only list, propfind and download."""
    allowed = {
        "get_file_info",
        "list_versions",
        "stream_to_file",
        "stream_version_to_file",
    }
    called = {name.split(".")[0] for name, *_ in client.webdav.method_calls}
    assert called <= allowed, called - allowed


def test_diff_tool_is_annotated_read_only(tools):
    annotations = tools["nc_webdav_diff_versions"].annotations
    assert annotations.read_only_hint is True
    assert annotations.open_world_hint is True


async def test_diff_historical_against_current(diff_versions, fake_client):
    result = await diff_versions(
        path="doc.md", from_version_id=_OLD, to_version_id=_CUR, ctx=_ctx()
    )
    assert result.success is True
    assert result.result == "different"
    assert result.file_id == "42"
    assert "-first\n" in result.diff and "+second\n" in result.diff
    assert result.from_version.is_current is False
    # A historical revision never carries the live ETag.
    assert result.from_version.etag is None
    assert result.from_version.revision_etag == _OLD
    assert result.from_version.label == "checkpoint"
    assert result.to_version.is_current is True
    assert result.to_version.etag == "live-etag"
    assert result.from_version.size == 5
    assert result.to_version.size == 6
    _no_writes(fake_client)


async def test_diff_reversed_direction(diff_versions, fake_client):
    result = await diff_versions(
        path="doc.md", from_version_id=_CUR, to_version_id=_OLD, ctx=_ctx()
    )
    assert result.result == "different"
    assert "-second\n" in result.diff and "+first\n" in result.diff
    assert result.from_version.is_current is True


async def test_diff_same_id_is_equal_and_read_once(diff_versions, fake_client):
    result = await diff_versions(
        path="doc.md", from_version_id=_OLD, to_version_id=_OLD, ctx=_ctx()
    )
    assert result.result == "equal"
    assert result.diff == ""
    fake_client.webdav.stream_version_to_file.assert_awaited_once()
    fake_client.webdav.stream_to_file.assert_not_called()


async def test_diff_unknown_version_is_refused_before_any_download(
    diff_versions, fake_client
):
    with pytest.raises(ToolError, match="no version '999'"):
        await diff_versions(
            path="doc.md", from_version_id=_OLD, to_version_id="999", ctx=_ctx()
        )
    fake_client.webdav.stream_version_to_file.assert_not_called()
    fake_client.webdav.stream_to_file.assert_not_called()


async def test_diff_expired_version_is_not_compared(diff_versions, fake_client):
    request = httpx2.Request("GET", "https://nc/x")
    fake_client.webdav.stream_version_to_file.side_effect = httpx2.HTTPStatusError(
        "404", request=request, response=httpx2.Response(404, request=request)
    )
    result = await diff_versions(
        path="doc.md", from_version_id=_OLD, to_version_id=_CUR, ctx=_ctx()
    )
    assert result.success is False
    assert result.result == "not_compared"
    assert result.not_compared_reason == "content_missing"
    assert result.diff is None
    assert result.from_version.size is None
    # Never substitute the current content for the missing revision.
    fake_client.webdav.stream_to_file.assert_not_called()


async def test_diff_current_changed_during_read_is_not_compared(
    diff_versions, fake_client
):
    fake_client.webdav.stream_to_file.side_effect = _writer(
        b"third", "text/markdown", "newer-etag"
    )
    result = await diff_versions(
        path="doc.md", from_version_id=_OLD, to_version_id=_CUR, ctx=_ctx()
    )
    assert result.result == "not_compared"
    assert result.not_compared_reason == "changed_during_read"
    assert result.to_version.etag is None


async def test_diff_current_deleted_during_read_is_not_compared(
    diff_versions, fake_client
):
    request = httpx2.Request("GET", "https://nc/x")
    fake_client.webdav.stream_to_file.side_effect = httpx2.HTTPStatusError(
        "404", request=request, response=httpx2.Response(404, request=request)
    )
    result = await diff_versions(
        path="doc.md", from_version_id=_OLD, to_version_id=_CUR, ctx=_ctx()
    )
    assert result.success is False
    assert result.result == "not_compared"
    assert result.not_compared_reason == "changed_during_read"
    assert result.diff is None
    assert result.to_version.etag is None


async def test_diff_current_without_live_etag_is_noted(diff_versions, fake_client):
    fake_client.webdav.get_file_info.return_value["etag"] = None
    result = await diff_versions(
        path="doc.md", from_version_id=_OLD, to_version_id=_CUR, ctx=_ctx()
    )
    assert result.result == "different"
    assert result.to_version.etag is None
    assert any("could not be verified" in n for n in result.notes)


async def test_diff_historical_only_without_live_etag_has_no_note(
    diff_versions, fake_client
):
    fake_client.webdav.get_file_info.return_value["etag"] = None
    result = await diff_versions(
        path="doc.md", from_version_id=_OLD, to_version_id=_OLD, ctx=_ctx()
    )
    assert result.result == "equal"
    assert not any("could not be verified" in n for n in result.notes)


async def test_diff_listed_size_over_limit_skips_the_download(
    diff_versions, fake_client
):
    from nextcloud_mcp_server.utils.version_diff import DIFF_MAX_INPUT_BYTES

    versions = fake_client.webdav.list_versions.return_value["versions"]
    versions[1]["size"] = str(DIFF_MAX_INPUT_BYTES + 1)
    result = await diff_versions(
        path="doc.md", from_version_id=_OLD, to_version_id=_CUR, ctx=_ctx()
    )
    assert result.result == "not_compared"
    assert result.not_compared_reason == "too_large"
    fake_client.webdav.stream_version_to_file.assert_not_called()


async def test_diff_oversize_download_is_not_compared(diff_versions, fake_client):
    from nextcloud_client.webdav import OversizeDownload

    fake_client.webdav.stream_to_file.side_effect = OversizeDownload("too big")
    result = await diff_versions(
        path="doc.md", from_version_id=_OLD, to_version_id=_CUR, ctx=_ctx()
    )
    assert result.result == "not_compared"
    assert result.not_compared_reason == "too_large"


@pytest.mark.parametrize(
    ("old", "reason"), [(b"\x00\x01", "binary"), (b"caf\xe9", "not_utf8")]
)
async def test_diff_undiffable_content(diff_versions, fake_client, old, reason):
    fake_client.webdav.stream_version_to_file.side_effect = _writer(
        old, "application/octet-stream", _OLD
    )
    result = await diff_versions(
        path="doc.md", from_version_id=_OLD, to_version_id=_CUR, ctx=_ctx()
    )
    assert result.result == "different"
    assert result.diff is None
    assert result.diff_omitted_reason == reason


async def test_diff_crlf_change_is_reported(diff_versions, fake_client):
    fake_client.webdav.stream_version_to_file.side_effect = _writer(
        b"a\r\nb\r\n", "text/markdown", _OLD
    )
    fake_client.webdav.stream_to_file.side_effect = _writer(
        b"a\nb\n", "text/markdown", "live-etag"
    )
    result = await diff_versions(
        path="doc.md", from_version_id=_OLD, to_version_id=_CUR, ctx=_ctx()
    )
    assert result.result == "different"
    assert "line_endings" in result.change_kinds


async def test_diff_output_truncation_keeps_the_result(diff_versions, fake_client):
    fake_client.webdav.stream_version_to_file.side_effect = _writer(
        b"x" * 200_000, "text/plain", _OLD
    )
    result = await diff_versions(
        path="doc.md", from_version_id=_OLD, to_version_id=_CUR, ctx=_ctx()
    )
    assert result.result == "different"
    assert result.truncated is True
    assert len(result.diff.encode()) < 200_000


async def test_diff_bad_context_is_refused_before_any_request(
    diff_versions, fake_client
):
    with pytest.raises(ToolError, match="context_lines"):
        await diff_versions(
            path="doc.md",
            from_version_id=_OLD,
            to_version_id=_CUR,
            ctx=_ctx(),
            context_lines=-1,
        )
    fake_client.webdav.get_file_info.assert_not_called()


async def test_diff_excluded_path_is_refused(
    diff_versions, fake_client, no_excluded_tags
):
    async def excluded(*_, **__):
        return {"doc.md"}

    no_excluded_tags.side_effect = excluded
    with pytest.raises(ToolError, match="excluded tag"):
        await diff_versions(
            path="doc.md", from_version_id=_OLD, to_version_id=_CUR, ctx=_ctx()
        )
    fake_client.webdav.get_file_info.assert_not_called()


async def test_diff_unknown_current_state_is_refused(diff_versions, fake_client):
    for v in fake_client.webdav.list_versions.return_value["versions"]:
        v["is_current"] = None
    with pytest.raises(ToolError, match="Could not tell"):
        await diff_versions(
            path="doc.md", from_version_id=_OLD, to_version_id=_CUR, ctx=_ctx()
        )
    fake_client.webdav.stream_version_to_file.assert_not_called()


# --- nc_webdav_set_version_label -------------------------------------------


@pytest.fixture
def set_label(tools):
    return tools["nc_webdav_set_version_label"].fn


async def test_set_label_reports_new_and_previous_label(set_label, fake_client):
    result = await set_label(
        path="doc.md", version_id="1700000000", label="  release  ", ctx=_ctx()
    )
    fake_client.webdav.set_version_label.assert_awaited_once_with(
        "doc.md", "1700000000", "release", file_id=42
    )
    assert result.label == "release"
    assert result.previous_label == "checkpoint"


async def test_empty_label_clears(set_label, fake_client):
    result = await set_label(
        path="doc.md", version_id="1700000000", label="", ctx=_ctx()
    )
    fake_client.webdav.set_version_label.assert_awaited_once_with(
        "doc.md", "1700000000", "", file_id=42
    )
    assert result.label is None


async def test_unrepresentable_label_is_refused_before_any_request(
    set_label, fake_client
):
    with pytest.raises(ToolError, match="Invalid version label"):
        await set_label(
            path="doc.md", version_id="1700000000", label="a\x0bb", ctx=_ctx()
        )
    fake_client.webdav.get_file_info.assert_not_called()


async def test_set_label_on_unknown_version_is_refused(set_label, fake_client):
    with pytest.raises(ToolError, match="no version"):
        await set_label(path="doc.md", version_id="999", label="x", ctx=_ctx())
    fake_client.webdav.set_version_label.assert_not_called()


async def test_set_label_rejected_by_server_is_a_tool_error(set_label, fake_client):
    fake_client.webdav.set_version_label.side_effect = VersionLabelRejected("403")
    with pytest.raises(ToolError, match="403"):
        await set_label(path="doc.md", version_id="1700000000", label="x", ctx=_ctx())


async def test_set_label_on_excluded_path_is_refused(
    set_label, fake_client, no_excluded_tags
):
    async def excluded(*_, **__):
        return {"doc.md"}

    no_excluded_tags.side_effect = excluded
    with pytest.raises(ToolError, match="excluded tag"):
        await set_label(path="doc.md", version_id="1700000000", label="x", ctx=_ctx())
    fake_client.webdav.set_version_label.assert_not_called()


# --- nc_webdav_diff_versions, detail="ranges" (Deck card #2982) -------------


def _sides(fake_client, old: bytes, new: bytes) -> None:
    fake_client.webdav.stream_version_to_file.side_effect = _writer(
        old, "text/plain", _OLD
    )
    fake_client.webdav.stream_to_file.side_effect = _writer(
        new, "text/plain", "live-etag"
    )


async def _ranges_call(diff_versions, **kwargs):
    kwargs.setdefault("from_version_id", _OLD)
    kwargs.setdefault("to_version_id", _CUR)
    return await diff_versions(path="doc.md", ctx=_ctx(), detail="ranges", **kwargs)


async def test_ranges_mode_returns_ranges_without_text(diff_versions, fake_client):
    _sides(fake_client, b"a\nb\nc\n", b"a\nB\nc\nd")
    result = await _ranges_call(diff_versions)
    assert result.result == "different"
    assert result.diff is None
    assert result.truncated is False
    assert result.coarse is False
    assert [r.model_dump() for r in result.ranges] == [
        {
            "operation": "replace",
            "from_start": 2,
            "from_count": 1,
            "to_start": 2,
            "to_count": 1,
        },
        {
            "operation": "insert",
            "from_start": 4,
            "from_count": 0,
            "to_start": 4,
            "to_count": 1,
        },
    ]
    assert result.range_total == 2
    assert result.offset == 0
    assert result.has_more is False
    assert "final_newline" in result.change_kinds
    assert result.context_lines == 3
    _no_writes(fake_client)


async def test_ranges_mode_pages(diff_versions, fake_client):
    old = b"".join(b"same\nold%d\n" % i for i in range(5))
    new = b"".join(b"same\nnew%d\n" % i for i in range(5))
    _sides(fake_client, old, new)
    full = await _ranges_call(diff_versions)
    assert full.range_total == 5
    first = await _ranges_call(diff_versions, limit=2)
    second = await _ranges_call(diff_versions, offset=2, limit=2)
    third = await _ranges_call(diff_versions, offset=4, limit=2)
    assert (first.has_more, second.has_more, third.has_more) == (True, True, False)
    assert [len(p.ranges) for p in (first, second, third)] == [2, 2, 1]
    assert first.ranges + second.ranges + third.ranges == full.ranges
    assert second.offset == 2
    for past in (5, 9):
        page = await _ranges_call(diff_versions, offset=past)
        assert page.ranges == []
        assert page.has_more is False
        assert page.range_total == 5
        assert page.offset == past


@pytest.mark.parametrize(
    ("kwargs", "match"),
    [
        ({"offset": -1}, "offset"),
        ({"limit": 0}, "limit"),
        ({"limit": 501}, "limit"),
        ({"context_lines": 21}, "context_lines"),
    ],
)
async def test_ranges_bad_paging_is_refused_before_any_request(
    diff_versions, fake_client, kwargs, match
):
    with pytest.raises(ToolError, match=match):
        await _ranges_call(diff_versions, **kwargs)
    fake_client.webdav.get_file_info.assert_not_called()


@pytest.mark.parametrize("kwargs", [{"offset": 0}, {"limit": 10}])
async def test_paging_arguments_are_refused_in_unified_mode(
    diff_versions, fake_client, kwargs
):
    with pytest.raises(ToolError, match='detail="ranges"'):
        await diff_versions(
            path="doc.md",
            from_version_id=_OLD,
            to_version_id=_CUR,
            ctx=_ctx(),
            **kwargs,
        )
    fake_client.webdav.get_file_info.assert_not_called()


async def test_unified_mode_leaves_the_ranges_fields_out(diff_versions, fake_client):
    result = await diff_versions(
        path="doc.md", from_version_id=_OLD, to_version_id=_CUR, ctx=_ctx()
    )
    dumped = result.model_dump(mode="json")
    assert dumped["coarse"] is False
    assert not {"ranges", "range_total", "offset", "has_more"} & dumped.keys()


@pytest.mark.parametrize("detail", ["unified", "ranges"])
async def test_coarse_flag_in_both_modes(diff_versions, fake_client, detail):
    old = b"".join(b"a%d\n" % i for i in range(3000))
    new = b"".join(b"b%d\n" % i for i in range(3000))
    _sides(fake_client, old, new)
    result = await diff_versions(
        path="doc.md",
        from_version_id=_OLD,
        to_version_id=_CUR,
        ctx=_ctx(),
        detail=detail,
    )
    assert result.coarse is True
    assert any("without line alignment" in n for n in result.notes)
    if detail == "ranges":
        assert [(r.from_count, r.to_count) for r in result.ranges] == [(3000, 3000)]
    _sides(fake_client, b"a\n", b"b\n")
    small = await diff_versions(
        path="doc.md",
        from_version_id=_OLD,
        to_version_id=_CUR,
        ctx=_ctx(),
        detail=detail,
    )
    assert small.coarse is False


async def test_ranges_same_id_is_equal_and_read_once(diff_versions, fake_client):
    result = await _ranges_call(diff_versions, to_version_id=_OLD)
    assert result.result == "equal"
    assert result.ranges == []
    assert result.range_total == 0
    assert result.has_more is False
    assert result.diff is None
    fake_client.webdav.stream_version_to_file.assert_awaited_once()
    fake_client.webdav.stream_to_file.assert_not_called()


async def test_ranges_crlf_change_keeps_change_kinds(diff_versions, fake_client):
    _sides(fake_client, b"a\r\nb\r\n", b"a\nb\n")
    result = await _ranges_call(diff_versions)
    assert "line_endings" in result.change_kinds
    assert [(r.operation, r.from_count, r.to_count) for r in result.ranges] == [
        ("replace", 2, 2)
    ]


@pytest.mark.parametrize(
    ("old", "reason"), [(b"\x00\x01", "binary"), (b"caf\xe9", "not_utf8")]
)
async def test_ranges_undiffable_content(diff_versions, fake_client, old, reason):
    fake_client.webdav.stream_version_to_file.side_effect = _writer(
        old, "application/octet-stream", _OLD
    )
    result = await _ranges_call(diff_versions)
    assert result.result == "different"
    assert result.diff_omitted_reason == reason
    assert result.ranges is None
    assert result.range_total is None


async def test_ranges_expired_version_is_not_compared(diff_versions, fake_client):
    request = httpx2.Request("GET", "https://nc/x")
    fake_client.webdav.stream_version_to_file.side_effect = httpx2.HTTPStatusError(
        "404", request=request, response=httpx2.Response(404, request=request)
    )
    result = await _ranges_call(diff_versions)
    assert result.result == "not_compared"
    assert result.not_compared_reason == "content_missing"
    assert result.ranges is None
    assert result.range_total is None
    fake_client.webdav.stream_to_file.assert_not_called()


async def test_ranges_changed_during_read_is_not_compared(diff_versions, fake_client):
    fake_client.webdav.stream_to_file.side_effect = _writer(
        b"third", "text/markdown", "newer-etag"
    )
    result = await _ranges_call(diff_versions)
    assert result.not_compared_reason == "changed_during_read"
    assert result.ranges is None


async def test_ranges_too_large_is_not_compared(diff_versions, fake_client):
    from nextcloud_mcp_server.utils.version_diff import DIFF_MAX_INPUT_BYTES

    versions = fake_client.webdav.list_versions.return_value["versions"]
    versions[1]["size"] = str(DIFF_MAX_INPUT_BYTES + 1)
    result = await _ranges_call(diff_versions)
    assert result.not_compared_reason == "too_large"
    assert result.ranges is None


async def test_ranges_without_live_etag_is_noted(diff_versions, fake_client):
    fake_client.webdav.get_file_info.return_value["etag"] = None
    result = await _ranges_call(diff_versions)
    assert result.result == "different"
    assert any("could not be verified" in n for n in result.notes)


async def test_ranges_excluded_path_is_refused(
    diff_versions, fake_client, no_excluded_tags
):
    async def excluded(*_, **__):
        return {"doc.md"}

    no_excluded_tags.side_effect = excluded
    with pytest.raises(ToolError, match="excluded tag"):
        await _ranges_call(diff_versions)
    fake_client.webdav.get_file_info.assert_not_called()


async def test_ranges_unknown_current_state_is_refused(diff_versions, fake_client):
    for v in fake_client.webdav.list_versions.return_value["versions"]:
        v["is_current"] = None
    with pytest.raises(ToolError, match="Could not tell"):
        await _ranges_call(diff_versions)
    fake_client.webdav.stream_version_to_file.assert_not_called()
