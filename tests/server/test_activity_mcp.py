"""End-to-end coverage of the Activity tools against a real stack (NC33+).

Exercises the incremental-discovery flow of GH #1932: bootstrap a cursor, make a
change, find it reading oldest-first from the cursor, then confirm how the
server's answer to an unknown cursor is reported.
"""

import json
import uuid

import pytest
from mcp import ClientSession
from nextcloud_client import NextcloudClient

pytestmark = pytest.mark.integration


def _payload(result):
    assert result.is_error is False, f"MCP tool call failed: {result.content}"
    return json.loads(result.content[0].text)


async def _list(session: ClientSession, **args) -> dict:
    return _payload(await session.call_tool("nc_activity_list", args))


@pytest.fixture
async def folder(nc_client: NextcloudClient):
    name = f"mcp_activity_{uuid.uuid4().hex[:8]}"
    await nc_client.webdav.create_directory(name)
    try:
        yield name
    finally:
        await nc_client.webdav.delete_resource(name)


async def test_mcp_activity_list_filters(nc_mcp_client: ClientSession):
    data = _payload(await nc_mcp_client.call_tool("nc_activity_list_filters", {}))
    assert {"all", "files"} <= {f["id"] for f in data["filters"]}


async def test_mcp_activity_incremental_discovery(
    nc_mcp_client: ClientSession, nc_client: NextcloudClient, folder: str
):
    # Not limit=1: Nextcloud drops an activity it cannot render, and another
    # test may just have caused one, which leaves a page of one empty.
    newest = await _list(nc_mcp_client, sort="desc")
    cursor = newest["activities"][0]["activity_id"]

    path = f"{folder}/note.md"
    await nc_client.webdav.write_file(path, b"hello", "text/markdown")

    seen: list[str] = []
    since = cursor
    while True:
        page = await _list(nc_mcp_client, sort="asc", since=since, filter="files")
        assert page["cursor_reset"] is False
        for activity in page["activities"]:
            seen += activity["objects"].values()
        since = page["next_since"]
        if not page["has_more"]:
            break
    assert any(p.endswith(path) for p in seen), seen
    assert since > cursor

    # Reading on from the kept cursor never moves it backwards (other tests may
    # add activity meanwhile, so the page need not be empty).
    again = await _list(nc_mcp_client, sort="asc", since=since, filter="files")
    assert again["cursor_reset"] is False
    assert again["next_since"] >= since


async def test_mcp_activity_unknown_cursor(
    nc_mcp_client: ClientSession, nc_client: NextcloudClient
):
    """Before NC 35.0.4 an unknown cursor restarts the stream (a reset).

    From 35.0.4 the bundled activity app treats ``since`` as a plain id bound
    (nextcloud/activity ca4ab55d), so a cursor past the newest id is an empty
    page and nothing restarts.
    """
    version = (await nc_client.capabilities())["ocs"]["data"]["version"]
    page = await _list(nc_mcp_client, sort="asc", since=2_000_000_000, limit=1)
    if (version["major"], version["minor"], version["micro"]) >= (35, 0, 4):
        assert page["cursor_reset"] is False
        assert page["activities"] == []
        assert page["has_more"] is False
    else:
        assert page["cursor_reset"] is True


async def test_mcp_activity_for_one_file(
    nc_mcp_client: ClientSession, nc_client: NextcloudClient, folder: str
):
    path = f"{folder}/single.md"
    await nc_client.webdav.write_file(path, b"one", "text/markdown")
    info = await nc_client.webdav.get_file_info(path)
    page = await _list(nc_mcp_client, object_id=int(info["id"]))
    assert page["activities"]
    assert all(a["object_type"] == "files" for a in page["activities"])
