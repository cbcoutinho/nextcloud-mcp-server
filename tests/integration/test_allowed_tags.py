"""End-to-end tests for the ``ALLOWED_TAGS`` allowlist (GH #2051).

Against a real Nextcloud: create an allowed tag, tag a folder, and check that
the file tools list and read a file inside it while an untagged file is
denied. A second test shares a tagged folder and checks that the owner's tag
shows up in the recipient's tag lookup, at the recipient's mount path, which
is what ``docs/configuration.md`` states about shared files.

As in ``test_tag_exclusion.py``, the tool functions are called with the real
client rather than through an MCP container started with a custom env var:
the tag names are unique per run, so the setting is patched instead.
"""

import logging
import os
import uuid
from types import SimpleNamespace

import pytest
from httpx2 import BasicAuth
from mcp.server.mcpserver import MCPServer
from mcp.server.mcpserver.exceptions import ToolError
from nextcloud_client import NextcloudClient

from nextcloud_mcp_server.server.tag_exclusion import (
    get_allowed_file_paths,
    get_file_access_policy,
)
from nextcloud_mcp_server.server.webdav import configure_webdav_tools

logger = logging.getLogger(__name__)
pytestmark = pytest.mark.integration

TE = "nextcloud_mcp_server.server.tag_exclusion"


def _allow(mocker, tag_name: str) -> None:
    mocker.patch(
        f"{TE}.get_settings",
        return_value=SimpleNamespace(allowed_tags=tag_name, excluded_tags=""),
    )


@pytest.fixture
async def allowed_environment(nc_client: NextcloudClient):
    """A per-run folder holding a tagged folder (with a file) and an untagged file."""
    suffix = uuid.uuid4().hex[:8]
    tag_name = f"mcp-ai-ok-{suffix}"
    root = f"mcp_allow_{suffix}"
    allowed_dir = f"{root}/Team space"
    inside = f"{allowed_dir}/Plans/roadmap.txt"
    untagged = f"{root}/Quarterly report - long title.txt"

    await nc_client.webdav.create_directory(root)
    await nc_client.webdav.create_directory(allowed_dir)
    await nc_client.webdav.create_directory(f"{allowed_dir}/Plans")
    await nc_client.webdav.write_file(inside, b"allowed content", "text/plain")
    await nc_client.webdav.write_file(untagged, b"denied content", "text/plain")

    tag = await nc_client.webdav.get_or_create_tag(
        name=tag_name, user_visible=True, user_assignable=True
    )
    folder = await nc_client.webdav.get_file_info(allowed_dir)
    assert folder is not None
    await nc_client.webdav.assign_tag_to_file(folder["id"], tag["id"])

    yield SimpleNamespace(
        tag_name=tag_name,
        root=root,
        allowed_dir=allowed_dir,
        inside=inside,
        untagged=untagged,
    )

    try:
        await nc_client.webdav.remove_tag_from_file(folder["id"], tag["id"])
    except Exception as e:
        logger.warning("failed to untag %s: %s", allowed_dir, e)
    try:
        await nc_client.webdav.delete_resource(root)
    except Exception as e:
        logger.warning("failed to delete %s: %s", root, e)


async def test_allowed_folder_is_listed_and_read_untagged_file_denied(
    allowed_environment, nc_client: NextcloudClient, mocker
):
    env = allowed_environment
    _allow(mocker, env.tag_name)
    mocker.patch(
        "nextcloud_mcp_server.auth.scope_authorization.get_settings",
        return_value=SimpleNamespace(enable_login_flow=False),
    )
    mocker.patch(
        "nextcloud_mcp_server.server.webdav.get_client",
        mocker.AsyncMock(return_value=nc_client),
    )
    mcp = MCPServer(name="test-allowed-tags-integration")
    configure_webdav_tools(mcp)
    tools = {t.name: t.fn for t in mcp._tool_manager.list_tools()}
    ctx = SimpleNamespace(request_context=SimpleNamespace())

    policy = await get_file_access_policy(nc_client.webdav)
    assert policy.permits(env.inside)
    assert not policy.permits(env.untagged)

    # The per-run root is a navigation ancestor: listed, showing only the
    # allowed folder.
    listing = await tools["nc_webdav_list_directory"](ctx=ctx, path=env.root)
    names = [f.path.rstrip("/").rsplit("/", 1)[-1] for f in listing.files]
    assert names == ["Team space"]

    read = await tools["nc_webdav_read_file"](path=env.inside, ctx=ctx)
    assert read.content == "allowed content"

    with pytest.raises(ToolError, match="File not found"):
        await tools["nc_webdav_read_file"](path=env.untagged, ctx=ctx)


@pytest.fixture
async def bob_client(test_users_setup):
    password = test_users_setup["bob"]["password"]
    client = NextcloudClient(
        base_url=os.environ["NEXTCLOUD_HOST"],
        username="bob",
        auth=BasicAuth("bob", password),
        password=password,
    )
    try:
        yield client
    finally:
        await client._client.aclose()


async def test_owner_tag_on_shared_folder_shows_in_recipient_lookup(
    allowed_environment, nc_client: NextcloudClient, bob_client, mocker
):
    """System tags belong to the file id, so the recipient sees the owner's tag.

    The folder shows at the recipient's mount path (the folder name at the
    root of their files), not at the owner's path.
    """
    env = allowed_environment
    share = await nc_client.sharing.create_share(
        path=f"/{env.allowed_dir}", share_with="bob", share_type=0, permissions=1
    )
    try:
        _allow(mocker, env.tag_name)
        allowed = await get_allowed_file_paths(bob_client.webdav)
        assert allowed is not None
        assert allowed, "the owner's tag did not show in the recipient's lookup"
        assert all(not p.startswith(env.root) for p in allowed)
        assert any(p.rsplit("/", 1)[-1].startswith("Team space") for p in allowed)
    finally:
        await nc_client.sharing.delete_share(int(share["id"]))
