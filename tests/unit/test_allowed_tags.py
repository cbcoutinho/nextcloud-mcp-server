"""Unit tests for the ``ALLOWED_TAGS`` allowlist (GH #2051).

The resolver is exercised for real: ``get_settings`` is patched in
``server.tag_exclusion`` only, and the fake WebDAV client answers the
``get_tag_by_name`` / ``get_files_by_tag`` lookups both tag lists issue. Each
tool module therefore runs its own ``get_excluded_file_paths`` and
``file_access_policy`` exactly as in production.

All file and folder names are invented.
"""

import logging
from types import SimpleNamespace
from unittest.mock import AsyncMock

import anyio
import pytest
from hypothesis import given
from hypothesis import strategies as st
from mcp.server.mcpserver import MCPServer
from mcp.server.mcpserver.exceptions import ResourceNotFoundError, ToolError
from nextcloud_client.models.activity import ActivityPage

from nextcloud_mcp_server.search import verification
from nextcloud_mcp_server.search.algorithms import SearchResult
from nextcloud_mcp_server.server.activity import configure_activity_tools
from nextcloud_mcp_server.server.sharing import configure_sharing_tools
from nextcloud_mcp_server.server.tag_exclusion import (
    FileAccessPolicy,
    get_allowed_file_paths,
    get_file_access_policy,
    log_allowlist_mode,
    protected_tag_names,
)
from nextcloud_mcp_server.server.webdav import configure_webdav_tools
from nextcloud_mcp_server.server.webdav_download import (
    nc_files_get_file_resource,
    nc_webdav_download_file,
)
from nextcloud_mcp_server.server.whiteboard import configure_whiteboard_tools
from nextcloud_mcp_server.vector.scanner import (
    AllowlistUnavailable,
    _filter_by_file_access,
)
from tests.unit._collectives_policy_fakes import (
    HOLIDAY_PLAN,
    NO_AI_TAG,
    ONBOARDING,
    holiday_plan,
    install_collectives,
    onboarding,
)

pytestmark = pytest.mark.unit

TE = "nextcloud_mcp_server.server.tag_exclusion"

ALLOWED_DIR = "Projects/Team space"
ALLOWED_FILE = "Notes/brief.md"
INSIDE = f"{ALLOWED_DIR}/Plans/roadmap.md"
DENIED = "Quarterly report - long title.pdf"
EXCLUDED_DIR = f"{ALLOWED_DIR}/Archive/Old drafts"

# Tag name -> (id, tagged entries). ``no-ai`` is the excluded tag.
TAGS: dict[str, tuple[int, list[dict]]] = {
    "ai-ok": (
        11,
        [
            {"path": f"/{ALLOWED_DIR}", "is_directory": True},
            {"path": f"/{ALLOWED_FILE}", "is_directory": False},
        ],
    ),
    "no-ai": (12, [{"path": f"/{EXCLUDED_DIR}", "is_directory": True}]),
}


def _install_tags(webdav: AsyncMock, tags: dict = TAGS) -> None:
    by_id = {tag_id: files for tag_id, files in tags.values()}

    async def get_tag_by_name(name):
        await anyio.lowlevel.checkpoint()
        if name not in tags:
            return None
        return {"id": tags[name][0], "name": name}

    async def get_files_by_tag(tag_id):
        await anyio.lowlevel.checkpoint()
        return by_id[tag_id]

    webdav.get_tag_by_name = AsyncMock(side_effect=get_tag_by_name)
    webdav.get_files_by_tag = AsyncMock(side_effect=get_files_by_tag)


@pytest.fixture
def settings(mocker):
    """Set the two tag lists the resolver reads; defaults to allowlist mode."""

    def _set(allowed: str = "ai-ok", excluded: str = "no-ai") -> None:
        mocker.patch(
            f"{TE}.get_settings",
            return_value=SimpleNamespace(allowed_tags=allowed, excluded_tags=excluded),
        )

    _set()
    return _set


@pytest.fixture(autouse=True)
def no_collectives(mocker):
    """The user sees no collectives, so no Collectives tag adds a path.

    Without this, the policy's Collectives lookup would go to the fake WebDAV
    client's HTTP client and fail, which in allowlist mode denies everything.
    """
    collectives = AsyncMock()
    collectives.get_collectives.return_value = []
    mocker.patch(f"{TE}._collectives_client", return_value=collectives)
    return collectives


@pytest.fixture(autouse=True)
def basicauth_mode(mocker):
    mocker.patch(
        "nextcloud_mcp_server.auth.scope_authorization.get_settings",
        return_value=SimpleNamespace(enable_login_flow=False),
    )


@pytest.fixture
def client(mocker):
    fake = SimpleNamespace(
        webdav=AsyncMock(),
        sharing=AsyncMock(),
        activity=AsyncMock(),
        username="alice",
    )
    _install_tags(fake.webdav)
    for module in (
        "server.webdav",
        "server.webdav_download",
        "server.webdav_image",
        "server.whiteboard",
        "server.activity",
        "server.sharing",
        "apps.document_viewer.tools",
    ):
        mocker.patch(
            f"nextcloud_mcp_server.{module}.get_client",
            AsyncMock(return_value=fake),
        )
    return fake


CTX = SimpleNamespace(request_context=SimpleNamespace())


def _tools(configure) -> dict:
    mcp = MCPServer(name="test-allowed-tags")
    configure(mcp)
    return {t.name: t.fn for t in mcp._tool_manager.list_tools()}


@pytest.fixture
def webdav_tools() -> dict:
    return _tools(configure_webdav_tools)


def _entry(path: str, is_directory: bool = False) -> dict:
    return {
        "path": f"/{path}",
        "name": path.rsplit("/", 1)[-1],
        "is_directory": is_directory,
    }


# ── FileAccessPolicy ────────────────────────────────────────────────────


POLICY = FileAccessPolicy(excluded={EXCLUDED_DIR}, allowed={ALLOWED_DIR, ALLOWED_FILE})


class TestPolicy:
    def test_file_inside_allowed_folder_at_any_depth(self):
        assert POLICY.permits(INSIDE)
        assert POLICY.permits(f"/{ALLOWED_DIR}/a/b/c/d.txt")
        assert POLICY.permits(ALLOWED_DIR)

    def test_directly_tagged_file(self):
        assert POLICY.permits(f"/{ALLOWED_FILE}")

    def test_untagged_file_is_denied(self):
        assert not POLICY.permits(DENIED)
        assert not POLICY.permits("Notes/other.md")
        # A sibling sharing the allowed name as a prefix is not inside it.
        assert not POLICY.permits(f"{ALLOWED_DIR} copy/x.txt")

    def test_navigation_ancestors_are_navigable_but_not_permitted(self):
        for ancestor in ("", "/", "Projects", "Notes"):
            assert POLICY.is_navigable(ancestor)
            assert not POLICY.permits(ancestor)
        assert not POLICY.is_navigable("Archive")

    def test_excluded_wins_over_allowed(self):
        assert not POLICY.permits(f"{EXCLUDED_DIR}/note.txt")
        assert not POLICY.is_navigable(EXCLUDED_DIR)
        error = POLICY.denial(f"{EXCLUDED_DIR}/note.txt")
        assert error is not None and "excluded tag" in str(error)

    @pytest.mark.parametrize(
        "spelling",
        [
            "\\Quarterly report - long title.pdf",
            "//Quarterly report - long title.pdf",
            "./Quarterly report - long title.pdf",
            "Projects//other.txt",
            "Projects/./other.txt",
            "Projects\\other.txt",
        ],
    )
    def test_non_canonical_spellings_of_a_denied_path(self, spelling):
        assert not POLICY.permits(spelling)

    def test_denial_reads_as_not_found(self):
        error = POLICY.denial(DENIED)
        assert str(error) == f"File not found: {DENIED!r}"

    def test_deny_all_denies_even_the_root(self):
        policy = FileAccessPolicy(deny_all=True)
        assert not policy.permits(INSIDE)
        assert not policy.is_navigable("")
        assert not policy.permits_any([INSIDE])

    def test_empty_allowlist_permits_nothing_but_the_root_listing(self):
        policy = FileAccessPolicy(allowed=set())
        assert not policy.permits(INSIDE)
        assert policy.is_navigable("")
        assert not policy.is_navigable("Projects")

    def test_permits_any_needs_one_allowed_and_no_excluded_path(self):
        assert POLICY.permits_any([DENIED, INSIDE])
        assert not POLICY.permits_any([DENIED])
        assert not POLICY.permits_any([INSIDE, f"{EXCLUDED_DIR}/x"])
        assert not POLICY.permits_any([])

    @given(st.sets(st.text(min_size=1, max_size=5)), st.text(max_size=12))
    def test_off_allowlist_matches_exclusion(self, excluded, path):
        policy = FileAccessPolicy(excluded=excluded)
        assert policy.permits(path) == (not policy.is_excluded(path))
        assert policy.is_navigable(path) == policy.permits(path)


# ── Resolver ────────────────────────────────────────────────────────────


class TestResolver:
    async def test_resolves_allowed_paths(self, settings):
        webdav = AsyncMock()
        _install_tags(webdav)
        assert await get_allowed_file_paths(webdav) == {ALLOWED_DIR, ALLOWED_FILE}

    async def test_unset_makes_no_request(self, settings):
        settings(allowed="", excluded="")
        webdav = AsyncMock()
        policy = await get_file_access_policy(webdav)
        assert not policy.active
        webdav.get_tag_by_name.assert_not_called()
        webdav.get_files_by_tag.assert_not_called()

    async def test_lookup_exception_denies_all(self, settings, caplog):
        webdav = AsyncMock()
        webdav.get_tag_by_name.side_effect = RuntimeError("connection reset")
        with caplog.at_level(logging.WARNING, logger=TE):
            policy = await get_file_access_policy(webdav)
        assert policy.deny_all
        assert not policy.permits(INSIDE)
        assert "denying all file access" in caplog.text

    async def test_file_listing_failure_denies_all(self, settings):
        webdav = AsyncMock()
        _install_tags(webdav)
        webdav.get_files_by_tag.side_effect = ValueError("not XML")
        assert await get_allowed_file_paths(webdav) is None

    async def test_tag_without_id_denies_all(self, settings):
        webdav = AsyncMock()
        webdav.get_tag_by_name.return_value = {"id": None, "name": "ai-ok"}
        assert await get_allowed_file_paths(webdav) is None

    async def test_missing_tag_adds_nothing_and_warns(self, settings, caplog):
        settings(allowed="no-such-tag", excluded="")
        webdav = AsyncMock()
        _install_tags(webdav)
        with caplog.at_level(logging.WARNING, logger=TE):
            policy = await get_file_access_policy(webdav)
        assert policy.allowed == set()
        assert not policy.deny_all
        assert not policy.permits(INSIDE)
        assert not policy.permits(ALLOWED_FILE)
        assert "'no-such-tag' does not exist" in caplog.text

    def test_startup_log_names_the_tags(self, settings, caplog):
        with caplog.at_level(logging.INFO, logger=TE):
            log_allowlist_mode()
        assert "allowlist mode" in caplog.text
        assert "ai-ok" in caplog.text

    def test_protected_tags_only_while_allowlist_set(self, settings):
        assert protected_tag_names() == {"ai-ok", "no-ai"}
        settings(allowed="")
        assert protected_tag_names() == set()


# ── WebDAV tools ────────────────────────────────────────────────────────


async def test_list_root_shows_only_allowed_entries_and_ancestors(
    settings, client, webdav_tools
):
    client.webdav.list_directory.return_value = [
        _entry("Projects", True),
        _entry("Notes", True),
        _entry("Archive", True),
        _entry(DENIED),
    ]
    result = await webdav_tools["nc_webdav_list_directory"](ctx=CTX, path="")
    assert [f.path for f in result.files] == ["/Projects", "/Notes"]
    assert DENIED not in result.model_dump_json()


async def test_list_inside_ancestor_and_allowed_folder(settings, client, webdav_tools):
    client.webdav.list_directory.return_value = [
        _entry(ALLOWED_DIR, True),
        _entry("Projects/Other team", True),
        _entry("Projects/loose.txt"),
    ]
    result = await webdav_tools["nc_webdav_list_directory"](ctx=CTX, path="Projects")
    assert [f.path for f in result.files] == [f"/{ALLOWED_DIR}"]

    client.webdav.list_directory.return_value = [
        _entry(INSIDE),
        _entry(f"{ALLOWED_DIR}/Archive", True),
        _entry(EXCLUDED_DIR, True),
    ]
    result = await webdav_tools["nc_webdav_list_directory"](ctx=CTX, path=ALLOWED_DIR)
    assert [f.path for f in result.files] == [
        f"/{INSIDE}",
        f"/{ALLOWED_DIR}/Archive",
    ]


async def test_listing_a_denied_folder_reads_as_not_found(
    settings, client, webdav_tools
):
    with pytest.raises(ToolError, match=r"^File not found: 'Archive'$"):
        await webdav_tools["nc_webdav_list_directory"](ctx=CTX, path="Archive")
    client.webdav.list_directory.assert_not_called()


async def test_read_untagged_file_matches_missing_file_error(
    settings, client, webdav_tools
):
    # The "not found" a missing file gets from the shared resolver.
    client.webdav.get_fileid.return_value = None
    with pytest.raises(ToolError) as missing:
        await webdav_tools["nc_webdav_list_comments"](
            path=f"{ALLOWED_DIR}/gone.txt", ctx=CTX
        )
    with pytest.raises(ToolError) as denied:
        await webdav_tools["nc_webdav_read_file"](path=DENIED, ctx=CTX)
    assert str(denied.value) == f"File not found: {DENIED!r}"
    assert str(missing.value) == f"File not found: {f'{ALLOWED_DIR}/gone.txt'!r}"
    client.webdav.stream_to_file.assert_not_called()


async def test_read_allowed_file(settings, client, webdav_tools, mocker):
    async def stream(path, dest, *, max_bytes=None):
        await anyio.lowlevel.checkpoint()
        dest.write_bytes(b"plan")
        return 4, "text/plain", "e1"

    client.webdav.stream_to_file = AsyncMock(side_effect=stream)
    client.webdav.get_fileid.return_value = "5"
    mocker.patch(
        "nextcloud_mcp_server.utils.document_parser.is_parseable_document",
        return_value=False,
    )
    for path in (INSIDE, ALLOWED_FILE):
        result = await webdav_tools["nc_webdav_read_file"](path=path, ctx=CTX)
        assert result.content == "plan"


async def test_navigation_ancestor_cannot_be_read(settings, client, webdav_tools):
    with pytest.raises(ToolError, match="File not found"):
        await webdav_tools["nc_webdav_read_file"](path="Projects", ctx=CTX)


@pytest.mark.parametrize(
    "tool",
    [
        "nc_webdav_search_files",
        "nc_webdav_find_by_name",
        "nc_webdav_find_by_type",
        "nc_webdav_list_favorites",
    ],
)
async def test_search_tools_return_only_allowed_files(
    settings, client, webdav_tools, tool
):
    rows = [
        _entry(INSIDE),
        _entry("Projects", True),
        _entry(DENIED),
        _entry(f"{EXCLUDED_DIR}/x.md"),
    ]
    for method in ("search_files", "find_by_name", "find_by_type", "list_favorites"):
        getattr(client.webdav, method).return_value = rows
    kwargs = {
        "nc_webdav_search_files": {"name_pattern": "%.md"},
        "nc_webdav_find_by_name": {"pattern": "*.md"},
        "nc_webdav_find_by_type": {"mime_type": "text/markdown"},
        "nc_webdav_list_favorites": {},
    }[tool]
    result = await webdav_tools[tool](ctx=CTX, **kwargs)
    dumped = result.model_dump_json()
    assert f"/{INSIDE}" in dumped
    assert DENIED not in dumped
    assert '"/Projects"' not in dumped
    assert "Old drafts/x.md" not in dumped


async def test_search_scope_outside_allowlist_is_not_found(
    settings, client, webdav_tools
):
    with pytest.raises(ToolError, match="File not found: 'Archive'"):
        await webdav_tools["nc_webdav_find_by_name"](
            ctx=CTX, pattern="*", scope="Archive"
        )


async def test_find_by_tag_name_filters(settings, client, webdav_tools):
    _install_tags(
        client.webdav,
        {
            **TAGS,
            "invoices": (13, [_entry(DENIED), _entry(INSIDE)]),
        },
    )
    result = await webdav_tools["nc_webdav_find_by_tag_name"](tag="invoices", ctx=CTX)
    assert [f.path for f in result.files] == [f"/{INSIDE}"]
    assert result.total_count == 1


@pytest.mark.parametrize(
    ("tool", "kwargs", "method"),
    [
        ("nc_webdav_write_file", {"path": DENIED, "content": "x"}, "write_file"),
        (
            "nc_webdav_write_file",
            {"path": "Projects/new.txt", "content": "x"},
            "write_file",
        ),
        ("nc_webdav_edit_file", {"path": DENIED, "edits": []}, "stream_to_file"),
        ("nc_webdav_grep_file", {"path": DENIED, "query": "x"}, "stream_to_file"),
        ("nc_webdav_create_directory", {"path": "Projects/New"}, "create_directory"),
        ("nc_webdav_delete_resource", {"path": DENIED}, "delete_resource"),
        ("nc_webdav_delete_resource", {"path": "Projects"}, "delete_resource"),
        (
            "nc_webdav_move_resource",
            {"source_path": INSIDE, "destination_path": "Projects/moved.md"},
            "move_resource",
        ),
        (
            "nc_webdav_move_resource",
            {"source_path": DENIED, "destination_path": f"{ALLOWED_DIR}/x.pdf"},
            "move_resource",
        ),
        (
            "nc_webdav_copy_resource",
            {"source_path": DENIED, "destination_path": f"{ALLOWED_DIR}/x.pdf"},
            "copy_resource",
        ),
        (
            "nc_webdav_copy_resource",
            {"source_path": INSIDE, "destination_path": "Elsewhere/x.md"},
            "copy_resource",
        ),
        ("nc_webdav_list_versions", {"path": DENIED}, "list_versions"),
        (
            "nc_webdav_restore_version",
            {"path": DENIED, "version_id": "1"},
            "restore_version",
        ),
        ("nc_webdav_list_comments", {"path": DENIED}, "get_fileid"),
        ("nc_webdav_create_comment", {"path": DENIED, "message": "hi"}, "get_fileid"),
        ("nc_webdav_get_file_tags", {"path": DENIED}, "get_file_tags"),
        ("nc_webdav_tag_file", {"path": DENIED, "tag": "misc"}, "assign_tag_to_file"),
        (
            "nc_webdav_untag_file",
            {"path": DENIED, "tag": "misc"},
            "remove_tag_from_file",
        ),
        ("nc_webdav_view_image", {"path": "Holiday photo.jpg"}, "get_preview"),
    ],
)
async def test_tools_refuse_paths_outside_allowlist(
    settings, client, webdav_tools, tool, kwargs, method
):
    fn = webdav_tools[tool]
    with pytest.raises(ToolError, match="not found"):
        await fn(ctx=CTX, **kwargs)
    getattr(client.webdav, method).assert_not_called()


async def test_create_directory_inside_allowed_folder(settings, client, webdav_tools):
    client.webdav.create_directory.return_value = {"status_code": 201}
    await webdav_tools["nc_webdav_create_directory"](path=f"{ALLOWED_DIR}/New", ctx=CTX)
    client.webdav.create_directory.assert_awaited_once()


async def test_trash_lists_and_restores_only_allowed_entries(
    settings, client, webdav_tools
):
    client.webdav.list_trash.return_value = [
        {"id": "t1", "trashbin_filename": "roadmap.md", "original_location": INSIDE},
        {"id": "t2", "trashbin_filename": DENIED, "original_location": DENIED},
    ]
    listed = await webdav_tools["nc_webdav_list_trash"](ctx=CTX)
    assert [e.id for e in listed.items] == ["t1"]
    assert DENIED not in listed.model_dump_json()

    with pytest.raises(ToolError) as denied:
        await webdav_tools["nc_webdav_restore_from_trash"](entry_id="t2", ctx=CTX)
    with pytest.raises(ToolError) as unknown:
        await webdav_tools["nc_webdav_restore_from_trash"](entry_id="t9", ctx=CTX)
    assert str(denied.value) == "No trash entry with id 't2'"
    assert str(unknown.value) == "No trash entry with id 't9'"
    client.webdav.restore_from_trash.assert_not_called()


@pytest.mark.parametrize("tag", ["ai-ok", "AI-OK", "no-ai"])
async def test_tag_tools_refuse_access_control_tags(
    settings, client, webdav_tools, tag
):
    for tool in ("nc_webdav_tag_file", "nc_webdav_untag_file"):
        with pytest.raises(ToolError, match="controls file access"):
            await webdav_tools[tool](path=INSIDE, tag=tag, ctx=CTX)
    client.webdav.get_or_create_tag.assert_not_called()
    client.webdav.assign_tag_to_file.assert_not_called()
    client.webdav.remove_tag_from_file.assert_not_called()


async def test_tag_tools_allow_other_tags(settings, client, webdav_tools):
    client.webdav.get_fileid.return_value = "5"
    client.webdav.get_or_create_tag.return_value = {"id": 30, "name": "misc"}
    result = await webdav_tools["nc_webdav_tag_file"](path=INSIDE, tag="misc", ctx=CTX)
    assert result.assigned


async def test_tag_tools_unchanged_without_allowlist(settings, client, webdav_tools):
    settings(allowed="")
    client.webdav.get_fileid.return_value = "5"
    client.webdav.get_or_create_tag.return_value = {"id": 12, "name": "no-ai"}
    await webdav_tools["nc_webdav_tag_file"](path=DENIED, tag="no-ai", ctx=CTX)
    client.webdav.assign_tag_to_file.assert_awaited_once()


async def test_lookup_failure_denies_listing_and_reads(settings, client, webdav_tools):
    client.webdav.get_files_by_tag.side_effect = RuntimeError("HTTP 503")
    with pytest.raises(ToolError, match="File not found"):
        await webdav_tools["nc_webdav_list_directory"](ctx=CTX, path="")
    with pytest.raises(ToolError, match="File not found"):
        await webdav_tools["nc_webdav_read_file"](path=INSIDE, ctx=CTX)
    client.webdav.list_directory.assert_not_called()


async def test_unset_allowlist_lists_everything_without_tag_requests(
    settings, client, webdav_tools
):
    settings(allowed="", excluded="")
    client.webdav.list_directory.return_value = [
        _entry(DENIED),
        _entry("Archive", True),
    ]
    result = await webdav_tools["nc_webdav_list_directory"](ctx=CTX, path="")
    assert len(result.files) == 2
    client.webdav.get_tag_by_name.assert_not_called()
    client.webdav.get_files_by_tag.assert_not_called()


# ── Download, resource, document viewer ─────────────────────────────────


async def test_download_tool_refuses_untagged_file(settings, client):
    with pytest.raises(ToolError, match=f"^File not found: {DENIED!r}$"):
        await nc_webdav_download_file(path=DENIED, ctx=CTX)
    client.webdav.get_file_info.assert_not_called()


async def test_resource_denies_file_with_no_allowed_path(settings, client):
    client.webdav.find_files_by_ids.return_value = [{"file_id": 7, "path": DENIED}]
    with pytest.raises(
        ResourceNotFoundError, match="^File 7 not found or not accessible$"
    ):
        await nc_files_get_file_resource(file_id=7, etag="e", ctx=CTX)
    client.webdav.get_file_info.assert_not_called()


async def test_resource_reads_through_the_allowed_path(settings, client):
    """Any allowed path is enough, and the read uses that path."""
    client.webdav.find_files_by_ids.return_value = [
        {"file_id": 7, "path": DENIED},
        {"file_id": 7, "path": INSIDE},
    ]
    client.webdav.get_file_info.side_effect = RuntimeError("stop here")
    with pytest.raises(RuntimeError, match="stop here"):
        await nc_files_get_file_resource(file_id=7, etag="e", ctx=CTX)
    client.webdav.get_file_info.assert_awaited_once_with(INSIDE)


async def test_resource_denied_on_lookup_failure(settings, client):
    client.webdav.find_files_by_ids.return_value = [{"file_id": 7, "path": INSIDE}]
    client.webdav.get_tag_by_name.side_effect = RuntimeError("HTTP 500")
    with pytest.raises(ResourceNotFoundError):
        await nc_files_get_file_resource(file_id=7, etag="e", ctx=CTX)


async def test_document_viewer_denies_untagged_file(settings, client):
    from nextcloud_mcp_server.apps.document_viewer.tools import _resolve

    client.webdav.find_files_by_ids.return_value = [{"file_id": 7, "path": DENIED}]
    with pytest.raises(ValueError, match="^File 7 not found or not accessible$"):
        await _resolve(CTX, 7)

    client.webdav.find_files_by_ids.return_value = [
        {"file_id": 7, "path": DENIED},
        {"file_id": 7, "path": INSIDE},
    ]
    _, row = await _resolve(CTX, 7)
    assert row["path"] == INSIDE


# ── Whiteboard, activity, shares ────────────────────────────────────────


async def test_whiteboard_tools(settings, client, mocker):
    mocker.patch(
        "nextcloud_mcp_server.server.whiteboard.get_settings",
        return_value=SimpleNamespace(document_spool_dir=None),
    )
    tools = _tools(configure_whiteboard_tools)
    client.webdav.find_all_by_type.return_value = [
        _entry(f"{ALLOWED_DIR}/plan.whiteboard"),
        _entry("Brainstorm.whiteboard"),
    ]
    result = await tools["nc_whiteboard_list"](ctx=CTX, path="")
    assert [b.path for b in result.results] == [f"/{ALLOWED_DIR}/plan.whiteboard"]
    with pytest.raises(ToolError, match="File not found"):
        await tools["nc_whiteboard_get"](path="Brainstorm.whiteboard", ctx=CTX)
    client.webdav.stream_to_file.assert_not_called()


WHITEBOARD_WRITES = {
    "create": lambda t, path: t["nc_whiteboard_create"](path=path, ctx=CTX),
    "add": lambda t, path: t["nc_whiteboard_add_elements"](
        path=path, etag="e1", elements=[], ctx=CTX
    ),
    "update": lambda t, path: t["nc_whiteboard_update_elements"](
        path=path, etag="e1", changes=[], ctx=CTX
    ),
    "delete": lambda t, path: t["nc_whiteboard_delete_elements"](
        path=path, etag="e1", ids=["box"], ctx=CTX
    ),
}


@pytest.mark.parametrize("write", list(WHITEBOARD_WRITES))
@pytest.mark.parametrize(
    ("path", "message"),
    [
        ("Brainstorm.whiteboard", "File not found"),
        (f"{EXCLUDED_DIR}/old.whiteboard", "excluded tag"),
    ],
)
async def test_whiteboard_writes_refuse_denied_boards(
    settings, client, write, path, message
):
    tools = _tools(configure_whiteboard_tools)
    with pytest.raises(ToolError, match=message):
        await WHITEBOARD_WRITES[write](tools, path)
    client.webdav.stream_to_file.assert_not_called()
    client.webdav.write_file.assert_not_called()


async def test_whiteboard_create_inside_an_allowed_folder(settings, client):
    tools = _tools(configure_whiteboard_tools)
    client.webdav.write_file.return_value = {"status_code": 201, "etag": '"e1"'}
    result = await tools["nc_whiteboard_create"](
        path=f"{ALLOWED_DIR}/new.whiteboard", ctx=CTX
    )
    assert result.etag == '"e1"'
    client.webdav.write_file.assert_awaited_once()


async def test_whiteboard_create_denied_when_the_allowlist_lookup_fails(
    settings, client
):
    client.webdav.get_tag_by_name.side_effect = RuntimeError("lookup down")
    tools = _tools(configure_whiteboard_tools)
    with pytest.raises(ToolError, match="File not found"):
        await tools["nc_whiteboard_create"](
            path=f"{ALLOWED_DIR}/new.whiteboard", ctx=CTX
        )
    client.webdav.write_file.assert_not_called()


async def test_activity_naming_a_denied_file_is_dropped(settings, client):
    tools = _tools(configure_activity_tools)
    base = {
        "datetime": "2026-11-26T10:00:00+00:00",
        "app": "files",
        "type": "file_changed",
        "subject": "You changed a file",
        "object_type": "files",
    }
    client.activity.list_activities.return_value = ActivityPage(
        activities=[
            {
                **base,
                "activity_id": 1,
                "object_name": f"/{INSIDE}",
                "objects": {"1": f"/{INSIDE}"},
            },
            {
                **base,
                "activity_id": 2,
                "object_name": f"/{INSIDE}",
                "objects": {"1": f"/{INSIDE}", "2": f"/{DENIED}"},
            },
        ],
        last_given=2,
        first_known=None,
        has_more=False,
        etag=None,
        cursor_reset=False,
    )
    result = await tools["nc_activity_list"](CTX)
    assert [a.activity_id for a in result.activities] == [1]
    assert result.excluded_count == 1
    assert DENIED not in result.model_dump_json()


async def test_shares_follow_the_allowlist(settings, client):
    tools = _tools(configure_sharing_tools)
    with pytest.raises(ToolError, match="File not found"):
        await tools["nc_share_create"](path=DENIED, ctx=CTX, share_with="bob")
    with pytest.raises(ToolError, match="File not found"):
        await tools["nc_share_create_public_link"](path=DENIED, ctx=CTX)
    client.sharing.create_share.assert_not_called()
    client.sharing.create_public_link.assert_not_called()

    client.sharing.list_shares.return_value = [
        {"id": 1, "path": f"/{INSIDE}"},
        {"id": 2, "path": f"/{DENIED}"},
    ]
    listed = await tools["nc_share_list"](ctx=CTX)
    assert f"/{INSIDE}" in listed
    assert DENIED not in listed

    client.sharing.get_share.return_value = {"id": 2, "path": f"/{DENIED}"}
    for tool, extra in (
        ("nc_share_get", {}),
        ("nc_share_update", {"permissions": 31}),
        ("nc_share_delete", {}),
    ):
        with pytest.raises(ToolError, match="^Share 2 not found$"):
            await tools[tool](share_id=2, ctx=CTX, **extra)
    client.sharing.update_share.assert_not_called()
    client.sharing.delete_share.assert_not_called()


async def test_shares_unchanged_without_allowlist(settings, client):
    settings(allowed="", excluded="no-ai")
    tools = _tools(configure_sharing_tools)
    client.sharing.create_share.return_value = {"id": 3}
    await tools["nc_share_create"](path=DENIED, ctx=CTX, share_with="bob")
    client.webdav.get_tag_by_name.assert_not_called()


# ── Semantic search and scanner ─────────────────────────────────────────


def _file_result(doc_id: str) -> SearchResult:
    return SearchResult(
        id=doc_id, doc_type="file", title=doc_id, excerpt="...", score=0.9
    )


async def test_verification_withholds_without_eviction(settings, client, mocker):
    evict = mocker.patch.object(verification, "delete_document_points", AsyncMock())
    mocker.patch.dict(
        verification._VERIFIERS, {"file": AsyncMock(return_value={"1", "2"})}
    )
    client.webdav.find_files_by_ids.return_value = [
        {"file_id": 1, "path": INSIDE},
        {"file_id": 2, "path": DENIED},
    ]
    kept, dropped = await verification.verify_search_results(
        client, [_file_result("1"), _file_result("2")]
    )
    assert [r.id for r in kept] == ["1"]
    assert dropped == 0
    evict.assert_not_called()


async def test_verification_lookup_failure_drops_all_files_without_eviction(
    settings, client, mocker
):
    evict = mocker.patch.object(verification, "delete_document_points", AsyncMock())
    mocker.patch.dict(
        verification._VERIFIERS,
        {
            "file": AsyncMock(return_value={"1"}),
            "note": AsyncMock(return_value={"9"}),
        },
    )
    client.webdav.get_tag_by_name.side_effect = RuntimeError("HTTP 503")
    note = SearchResult(id="9", doc_type="note", title="n", excerpt="", score=0.5)
    kept, _ = await verification.verify_search_results(
        client, [_file_result("1"), note]
    )
    assert [r.id for r in kept] == ["9"]
    evict.assert_not_called()


async def test_verification_unset_makes_no_request(settings, client):
    settings(allowed="")
    assert (
        await verification._allowlist_withheld_files(client, [_file_result("1")])
        == set()
    )
    client.webdav.find_files_by_ids.assert_not_called()


async def test_scanner_indexes_only_allowed_files(settings, client):
    files = [{"id": 1, "path": f"/{INSIDE}"}, {"id": 2, "path": f"/{DENIED}"}]
    kept = await _filter_by_file_access(client, files, scan_id=1)
    assert [f["id"] for f in kept] == [1]


async def test_scanner_stops_on_lookup_failure(settings, client):
    client.webdav.get_files_by_tag.side_effect = RuntimeError("HTTP 503")
    with pytest.raises(AllowlistUnavailable):
        await _filter_by_file_access(client, [{"id": 1, "path": INSIDE}], scan_id=1)


async def test_scanner_unchanged_without_allowlist(settings, client):
    settings(allowed="", excluded="")
    files = [{"id": 2, "path": f"/{DENIED}"}]
    assert await _filter_by_file_access(client, files, scan_id=1) == files
    client.webdav.get_tag_by_name.assert_not_called()


async def test_scanner_skips_a_page_with_an_excluded_collectives_tag(
    settings, client, mocker
):
    """The policy carries Collectives tags: a page tagged ``no-ai`` in its
    collective is not indexed, its untagged sibling is."""
    settings(allowed="", excluded="no-ai")
    install_collectives(mocker, [onboarding([NO_AI_TAG]), holiday_plan([])])
    files = [{"id": 1, "path": f"/{ONBOARDING}"}, {"id": 2, "path": f"/{HOLIDAY_PLAN}"}]
    kept = await _filter_by_file_access(client, files, scan_id=1)
    assert [f["id"] for f in kept] == [2]


async def test_scanner_stops_when_the_collectives_lookup_fails(
    settings, client, mocker
):
    """With ALLOWED_TAGS set, a failed Collectives lookup denies all: the scan
    indexes and evicts nothing."""
    collectives = install_collectives(mocker, [onboarding([NO_AI_TAG])])
    collectives.get_collectives.side_effect = RuntimeError("HTTP 503")
    with pytest.raises(AllowlistUnavailable):
        await _filter_by_file_access(client, [{"id": 1, "path": INSIDE}], scan_id=1)
