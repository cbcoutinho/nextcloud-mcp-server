"""End-to-end tests for the Unified Search tools against a real Nextcloud.

Uploads a file with a unique, invented name, finds it with ``nc_search``
through the core ``files`` provider, and opens the returned ``path`` with
``nc_webdav_read_file``. The ``files`` provider matches names, so the hit does
not depend on a fulltextsearch backend (content search is covered by
test_unified_search_fulltextsearch.py).

Upstream Nextcloud is not a Pact participant (ADR-029): this lane is the
contract for the OCS search routes.
"""

import json
import logging
import uuid

import pytest
from mcp import ClientSession
from nextcloud_client import NextcloudClient

pytestmark = pytest.mark.integration
logger = logging.getLogger(__name__)


def _json(result) -> dict:
    assert not result.is_error, result.content
    content = result.content[0]
    return json.loads(content.text if hasattr(content, "text") else str(content))


@pytest.fixture
async def searchable_file(nc_client: NextcloudClient):
    token = uuid.uuid4().hex[:10]
    folder = f"Unified search {token}"
    path = f"{folder}/zephyrquill {token} notes.txt"
    await nc_client.webdav.create_directory(folder)
    await nc_client.webdav.write_file(path, b"invented body text", "text/plain")
    yield token, f"/{path}"
    try:
        await nc_client.webdav.delete_resource(folder)
    except Exception:  # cleanup is best effort
        logger.debug("Could not delete %s", folder, exc_info=True)


async def test_files_provider_hit_opens_with_webdav(
    nc_mcp_client: ClientSession, searchable_file
):
    token, path = searchable_file
    data = _json(
        await nc_mcp_client.call_tool(
            "nc_search",
            arguments={"term": f"zephyrquill {token}", "providers": ["files"]},
        )
    )
    (group,) = data["results"]
    assert group["provider_id"] == "files"
    assert group["error"] is None
    paths = [e["path"] for e in group["entries"]]
    assert path in paths, paths

    read = _json(
        await nc_mcp_client.call_tool("nc_webdav_read_file", arguments={"path": path})
    )
    assert "invented body text" in read["content"]


async def test_list_providers_has_files_but_not_astrolabe_semantic(
    nc_mcp_client: ClientSession,
):
    data = _json(await nc_mcp_client.call_tool("nc_search_list_providers", {}))
    ids = [p["id"] for p in data["providers"]]
    assert "files" in ids
    assert "astrolabe_semantic" not in ids
