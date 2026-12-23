"""End-to-end integration tests for tag-based file exclusion (issue #710).

These exercise the full resolution pipeline against a real Nextcloud
instance:

1. Create a system tag via the WebDAV ``/systemtags`` API.
2. Create real files / a real directory and tag them.
3. Resolve the configured ``EXCLUDED_TAGS`` to paths via
   ``get_excluded_file_paths`` — this issues a real PROPFIND against
   ``/systemtags/`` and a real REPORT against the user's WebDAV root.
4. Verify ``is_path_excluded`` correctly classifies tagged files,
   descendants of tagged directories, and unrelated paths.

Unlike the unit tests in ``tests/unit/test_tag_exclusion.py``, which
mock the WebDAV layer, this test catches integration-level issues:
malformed XML responses, namespace mismatches, missing fields, and
PROPFIND/REPORT semantics that diverge from what the unit-test mocks
assume.

The MCP server layer is exercised by the unit tests (where
``EXCLUDED_TAGS`` is patched at the config layer); spinning up a fresh
MCP container with a custom env var per integration test would not
add coverage proportional to the cost. Where a test needs a tool call, it
patches the setting and calls the tool function in-process with the real
client instead.
"""

import logging
import uuid
from dataclasses import replace
from types import SimpleNamespace

import httpx2
import pytest
from mcp.server.mcpserver import MCPServer
from mcp.server.mcpserver.exceptions import ToolError
from nextcloud_client import NextcloudClient

from nextcloud_mcp_server.api.visualization import _tag_policy_withholds
from nextcloud_mcp_server.config import get_settings
from nextcloud_mcp_server.server.tag_exclusion import (
    get_excluded_file_paths,
    is_path_excluded,
)
from nextcloud_mcp_server.server.webdav import configure_webdav_tools

logger = logging.getLogger(__name__)
pytestmark = pytest.mark.integration

TE = "nextcloud_mcp_server.server.tag_exclusion"


@pytest.fixture
async def excluded_tag_environment(nc_client: NextcloudClient):
    """Provision a tag, a tagged file, a tagged directory, and an
    untagged sibling — all in a unique per-run namespace.

    Yields a dict with the layout. Cleanup runs in reverse order:
    untag, delete files, leave the tag (no public delete API on the
    client today; tags are cheap and unique-per-run).
    """
    suffix = uuid.uuid4().hex[:8]
    tag_name = f"mcp-no-ai-{suffix}"
    test_dir = f"mcp_tag_excl_{suffix}"
    tagged_file = f"{test_dir}/SECRET.txt"
    tagged_dir = f"{test_dir}/private"
    tagged_dir_child = f"{tagged_dir}/inside.txt"
    untagged_file = f"{test_dir}/visible.txt"

    # Layout
    await nc_client.webdav.create_directory(test_dir)
    await nc_client.webdav.create_directory(tagged_dir)
    await nc_client.webdav.write_file(tagged_file, b"top secret", "text/plain")
    await nc_client.webdav.write_file(tagged_dir_child, b"inside private", "text/plain")
    await nc_client.webdav.write_file(untagged_file, b"public", "text/plain")

    # Tag definition
    tag = await nc_client.webdav.get_or_create_tag(
        name=tag_name,
        user_visible=True,
        # In production we recommend user_assignable=False; for tests we
        # keep it True so cleanup via remove_tag_from_file works under
        # the same credentials.
        user_assignable=True,
    )
    assert tag["id"] is not None, "tag creation did not return an id"

    # Tag assignments — needs file IDs
    secret_info = await nc_client.webdav.get_file_info(tagged_file)
    assert secret_info is not None
    private_info = await nc_client.webdav.get_file_info(tagged_dir)
    assert private_info is not None

    await nc_client.webdav.assign_tag_to_file(secret_info["id"], tag["id"])
    await nc_client.webdav.assign_tag_to_file(private_info["id"], tag["id"])

    yield {
        "tag_name": tag_name,
        "tag_id": tag["id"],
        "test_dir": test_dir,
        "tagged_file": tagged_file,
        "tagged_dir": tagged_dir,
        "tagged_dir_child": tagged_dir_child,
        "untagged_file": untagged_file,
        "tagged_file_id": secret_info["id"],
        "tagged_dir_id": private_info["id"],
    }

    # Cleanup
    for file_id, tag_id in (
        (secret_info["id"], tag["id"]),
        (private_info["id"], tag["id"]),
    ):
        try:
            await nc_client.webdav.remove_tag_from_file(file_id, tag_id)
        except Exception as e:
            logger.warning("failed to untag file %s: %s", file_id, e)
    try:
        await nc_client.webdav.delete_resource(test_dir)
    except Exception as e:
        logger.warning("failed to delete %s: %s", test_dir, e)


async def test_get_excluded_file_paths_resolves_real_systemtags(
    excluded_tag_environment, nc_client: NextcloudClient, mocker
):
    """``get_excluded_file_paths`` resolves a real Nextcloud system tag
    to real WebDAV paths via PROPFIND + REPORT.

    Patches ``get_excluded_tag_names`` at the module level so we can
    target our per-run tag without restarting the MCP server with a
    custom ``EXCLUDED_TAGS`` env var.
    """
    env = excluded_tag_environment
    mocker.patch(
        "nextcloud_mcp_server.server.tag_exclusion.get_excluded_tag_names",
        return_value=[env["tag_name"]],
    )

    excluded = await get_excluded_file_paths(nc_client.webdav)

    # Both directly-tagged entries appear (paths are normalised — no
    # leading slashes).
    assert env["tagged_file"].lstrip("/") in excluded
    assert env["tagged_dir"].lstrip("/") in excluded

    # Descendants of the tagged directory are NOT in the resolved set
    # by themselves — they are blocked at check time via prefix match.
    assert env["tagged_dir_child"].lstrip("/") not in excluded

    # Untagged sibling is not in the set.
    assert env["untagged_file"].lstrip("/") not in excluded


async def test_is_path_excluded_against_real_resolved_set(
    excluded_tag_environment, nc_client: NextcloudClient, mocker
):
    """End-to-end: real tag → real PROPFIND/REPORT → ``is_path_excluded``
    classifies real paths correctly. Covers exact match, descendant of
    tagged directory, and unrelated path against an untagged sibling.
    """
    env = excluded_tag_environment
    mocker.patch(
        "nextcloud_mcp_server.server.tag_exclusion.get_excluded_tag_names",
        return_value=[env["tag_name"]],
    )

    excluded = await get_excluded_file_paths(nc_client.webdav)

    # Exact match on the tagged file.
    assert is_path_excluded(env["tagged_file"], excluded) is True

    # Exact match on the tagged directory.
    assert is_path_excluded(env["tagged_dir"], excluded) is True

    # A child of the tagged directory is excluded by prefix match (this
    # is the descendant-of-tagged-dir case that ``get_excluded_file_paths``
    # alone would NOT cover; the prefix matching in ``is_path_excluded``
    # is what makes recursive exclusion work).
    assert is_path_excluded(env["tagged_dir_child"], excluded) is True

    # The untagged sibling file is NOT excluded.
    assert is_path_excluded(env["untagged_file"], excluded) is False

    # A path outside the test directory is NOT excluded.
    assert is_path_excluded("/this-path-was-never-created", excluded) is False


async def test_feature_disabled_returns_empty_set_against_real_server(
    excluded_tag_environment, nc_client: NextcloudClient, mocker
):
    """With ``EXCLUDED_TAGS`` empty, ``get_excluded_file_paths`` is a
    no-op even when tags exist on the server. Verifies the early-exit
    short-circuit still holds against a real instance.
    """
    mocker.patch(
        "nextcloud_mcp_server.server.tag_exclusion.get_excluded_tag_names",
        return_value=[],
    )

    excluded = await get_excluded_file_paths(nc_client.webdav)

    assert excluded == set()


async def test_document_viewer_denies_excluded_files_by_id(
    excluded_tag_environment, nc_client: NextcloudClient, mocker
):
    """The document viewer looks a file up by id (SEARCH on ``oc:fileid``),
    not by path. Checks that the paths that lookup returns match the paths
    the tag REPORT returns, so a tagged file and a file in a tagged folder
    are denied by id while an untagged sibling still opens.

    Calls the tool function with the real client rather than going through
    an MCP container, for the reason in the module docstring.
    """
    from nextcloud_mcp_server.apps.document_viewer import (  # noqa: PLC0415
        tools as dv,
    )

    env = excluded_tag_environment
    mocker.patch(
        "nextcloud_mcp_server.server.tag_exclusion.get_excluded_tag_names",
        return_value=[env["tag_name"]],
    )
    mocker.patch.object(dv, "get_client", mocker.AsyncMock(return_value=nc_client))
    ctx = mocker.MagicMock()

    async def file_id(path: str) -> int:
        info = await nc_client.webdav.get_file_info(path)
        assert info is not None
        return int(info["id"])

    for path in (env["tagged_file"], env["tagged_dir_child"]):
        fid = await file_id(path)
        with pytest.raises(ValueError, match="Access denied"):
            await dv.read_document_text(ctx=ctx, file_id=fid)

    res = await dv.read_document_text(
        ctx=ctx, file_id=await file_id(env["untagged_file"])
    )
    assert res.structured_content["text"] == "public"


@pytest.fixture
async def missing_tag_folder(nc_client: NextcloudClient):
    """A per-run folder holding one file, plus a tag name that is never created."""
    suffix = uuid.uuid4().hex[:8]
    root = f"mcp_missing_tag_{suffix}"
    file_path = f"{root}/notes.txt"

    await nc_client.webdav.create_directory(root)
    await nc_client.webdav.write_file(file_path, b"still visible", "text/plain")

    yield SimpleNamespace(
        tag_name=f"mcp-missing-tag-{suffix}",
        root=root,
        file_path=file_path,
    )

    try:
        await nc_client.webdav.delete_resource(root)
    except Exception as e:
        logger.warning("failed to delete %s: %s", root, e)


async def test_missing_excluded_tag_warns_and_fails_open(
    missing_tag_folder, nc_client: NextcloudClient, mocker, caplog
):
    """An ``EXCLUDED_TAGS`` name the server does not know logs a warning and
    leaves files visible.

    The tag lookup runs a real PROPFIND against ``/systemtags/``, so this
    checks that an absent tag comes back as ``None`` (the "not found"
    warning) rather than as an error or a stray match. ``EXCLUDED_TAGS`` is
    set by patching ``get_settings`` in the ``tag_exclusion`` module, as in
    ``test_allowed_tags.py``, for the reason in the module docstring. The tag
    is never created.
    """
    env = missing_tag_folder
    mocker.patch(
        f"{TE}.get_settings",
        return_value=SimpleNamespace(excluded_tags=env.tag_name, allowed_tags=""),
    )
    mocker.patch(
        "nextcloud_mcp_server.auth.scope_authorization.get_settings",
        return_value=SimpleNamespace(enable_login_flow=False),
    )
    mocker.patch(
        "nextcloud_mcp_server.server.webdav.get_client",
        mocker.AsyncMock(return_value=nc_client),
    )
    mcp = MCPServer(name="test-missing-excluded-tag-integration")
    configure_webdav_tools(mcp)
    tools = {t.name: t.fn for t in mcp._tool_manager.list_tools()}
    ctx = SimpleNamespace(request_context=SimpleNamespace())

    with caplog.at_level(logging.WARNING, logger=TE):
        listing = await tools["nc_webdav_list_directory"](ctx=ctx, path=env.root)
        read = await tools["nc_webdav_read_file"](path=env.file_path, ctx=ctx)

    # Fails open: the file is listed and read.
    names = [f.path.rstrip("/").rsplit("/", 1)[-1] for f in listing.files]
    assert names == ["notes.txt"]
    assert read.content == "still visible"

    # At least one "not found" warning names the tag, quoted as %r renders
    # it. A tool call may resolve the tags more than once, so more than one
    # record is fine. Matching "was not found" pins the ``tag is None``
    # branch: the "lookup failed" warning does not say "not hidden", and the
    # "has no id" warning does not say "was not found".
    warnings = [
        r.getMessage()
        for r in caplog.records
        if r.name == TE and r.levelno == logging.WARNING
    ]
    assert any(
        repr(env.tag_name) in m and "was not found" in m and "not hidden" in m
        for m in warnings
    ), warnings


async def test_subtree_ops_refuse_folder_holding_excluded_entries(
    excluded_tag_environment, nc_client: NextcloudClient, mocker
):
    """Copying, moving or deleting an untagged folder that holds a tagged one
    is refused, because a copy drops the tags.

    First checks that premise on the real server: a raw WebDAV COPY of the
    parent gives the tagged folder's copy no tag, so it falls outside the
    excluded set. Then the tools refuse the parent, while an untagged sibling
    file still copies.
    """
    env = excluded_tag_environment
    parent = env["test_dir"]
    raw_copy = f"{parent}-rawcopy"
    mocker.patch(
        f"{TE}.get_settings",
        return_value=SimpleNamespace(excluded_tags=env["tag_name"], allowed_tags=""),
    )
    mocker.patch(
        "nextcloud_mcp_server.auth.scope_authorization.get_settings",
        return_value=SimpleNamespace(enable_login_flow=False),
    )
    mocker.patch(
        "nextcloud_mcp_server.server.webdav.get_client",
        mocker.AsyncMock(return_value=nc_client),
    )
    mcp = MCPServer(name="test-subtree-exclusion-integration")
    configure_webdav_tools(mcp)
    tools = {t.name: t.fn for t in mcp._tool_manager.list_tools()}
    ctx = SimpleNamespace(request_context=SimpleNamespace())

    try:
        await nc_client.webdav.copy_resource(parent, raw_copy)
        excluded = await get_excluded_file_paths(nc_client.webdav)
        assert not is_path_excluded(f"{raw_copy}/private/inside.txt", excluded)
    finally:
        await nc_client.webdav.delete_resource(raw_copy)

    with pytest.raises(ToolError, match="contains a path tagged"):
        await tools["nc_webdav_copy_resource"](
            source_path=parent, destination_path=f"{parent}-copy", ctx=ctx
        )
    with pytest.raises(ToolError, match="contains a path tagged"):
        await tools["nc_webdav_move_resource"](
            source_path=parent, destination_path=f"{parent}-moved", ctx=ctx
        )
    with pytest.raises(ToolError, match="contains a path tagged"):
        await tools["nc_webdav_delete_resource"](path=parent, ctx=ctx)
    # Overwriting the parent would delete the tagged folder inside it.
    with pytest.raises(ToolError, match="contains a path tagged"):
        await tools["nc_webdav_copy_resource"](
            source_path=env["untagged_file"],
            destination_path=parent,
            overwrite=True,
            ctx=ctx,
        )
    assert await nc_client.webdav.get_file_info(env["tagged_dir_child"]) is not None
    with pytest.raises(httpx2.HTTPStatusError) as missing:
        await nc_client.webdav.get_file_info(f"{parent}-copy")
    assert missing.value.response.status_code == 404

    sibling_copy = f"{parent}/visible-copy.txt"
    result = await tools["nc_webdav_copy_resource"](
        source_path=env["untagged_file"], destination_path=sibling_copy, ctx=ctx
    )
    assert result.success


async def test_chunk_text_of_a_twice_mounted_excluded_file_is_withheld(
    excluded_tag_environment, nc_client: NextcloudClient, bob_client, mocker
):
    """The check behind ``GET /api/v1/chunk-context``, for a recipient who got
    one file twice: inside a shared folder and as a share of its own. Nextcloud
    lists both paths, and an excluded folder at one of them withholds the text."""
    env = excluded_tag_environment
    # text/plain is indexable; the index tag sits on the file itself.
    index_tag = await nc_client.webdav.get_or_create_tag(
        name=f"mcp-index-{uuid.uuid4().hex[:8]}", user_visible=True
    )
    child = await nc_client.webdav.get_file_info(env["tagged_dir_child"])
    assert child is not None
    await nc_client.webdav.assign_tag_to_file(child["id"], index_tag["id"])
    shares = [
        await nc_client.sharing.create_share(
            path=f"/{path}", share_with="bob", share_type=0, permissions=1
        )
        for path in (env["tagged_dir"], env["tagged_dir_child"])
    ]
    try:
        rows = await bob_client.webdav.find_files_by_ids([int(child["id"])])
        assert len(rows) == 2, rows

        mocker.patch(
            "nextcloud_mcp_server.search.verification.get_settings",
            return_value=replace(
                get_settings(),
                vector_sync_tag=index_tag["name"],
                vector_sync_keyword_tag="",
            ),
        )

        async def withheld(excluded_tags: str) -> bool:
            mocker.patch(
                f"{TE}.get_settings",
                return_value=SimpleNamespace(
                    allowed_tags="", excluded_tags=excluded_tags
                ),
            )
            return await _tag_policy_withholds(
                bob_client, "bob", "file", str(child["id"])
            )

        assert await withheld(env["tag_name"]) is True
        assert await withheld(f"unused-{uuid.uuid4().hex[:8]}") is False
    finally:
        for share in shares:
            await nc_client.sharing.delete_share(int(share["id"]))
