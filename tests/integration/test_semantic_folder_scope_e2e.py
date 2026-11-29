"""GH #1982 end to end: a folder scope returns that folder's descendants only.

Sibling folders under a parent whose name shares a word with the requested one
(``AI-Projects`` vs ``Projects``) used to match, because the ``file_path`` text
match is token-based; and a nonexistent folder matched files whose *name*
contained its word. Runs both keyword algorithms the reporter used.
"""

import json
import logging
import time
import uuid

import anyio
import pytest
from nextcloud_client import NextcloudClient

logger = logging.getLogger(__name__)
pytestmark = pytest.mark.integration

_FILES = {
    "Requirements/LinkProbe-Requirement.md": "LinkProbe requirement",
    "Other/LinkProbe-Requirement.md": "LinkProbe requirement copy",
    "Projects/Consumer-A.md": "Uses LinkProbe-Requirement.md",
    "Projects/Nested/Consumer-B.md": "Uses LinkProbe-Requirement.md",
}


@pytest.fixture
async def link_test_tree(nc_client: NextcloudClient):
    root = f"mcp_scope_{uuid.uuid4().hex[:8]}/AI-Projects/Link-Test"
    for d in ("Requirements", "Other", "Projects/Nested"):
        await nc_client.webdav.create_directory(f"{root}/{d}", recursive=True)
    tag = await nc_client.webdav.get_or_create_tag(
        name="vector-index", user_visible=True, user_assignable=True
    )
    for rel, body in _FILES.items():
        path = f"{root}/{rel}"
        await nc_client.webdav.write_file(path, body.encode(), "text/markdown")
        info = await nc_client.webdav.get_file_info(path)
        await nc_client.webdav.assign_tag_to_file(info["id"], tag["id"])
    yield root
    top = root.split("/", 1)[0]
    try:
        await nc_client.webdav.delete_resource(top)
    except Exception as e:  # noqa: BLE001 - best-effort cleanup
        logger.warning("failed to delete %s: %s", top, e)


async def _search(client, root: str, folder: str, algorithm: str):
    return await client.call_tool(
        "nc_semantic_search",
        {
            "query": "LinkProbe",
            "algorithm": algorithm,
            "doc_types": ["file"],
            "granularity": "document",
            "path_prefixes": [f"/{root}/{folder}".rstrip("/")],
            "limit": 20,
        },
    )


def _titles(result) -> set[str]:
    assert not result.is_error, result
    return {r["title"] for r in json.loads(result.content[0].text)["results"]}


async def test_folder_scope_excludes_siblings(nc_mcp_client, link_test_tree):
    # Wait until everything is indexed (the unscoped parent sees all four).
    deadline = time.monotonic() + 180
    while time.monotonic() < deadline:
        got = await _search(nc_mcp_client, link_test_tree, "", "bm25")
        if len(json.loads(got.content[0].text)["results"]) >= len(_FILES):
            break
        await anyio.sleep(5)

    for algorithm in ("bm25", "exact"):
        projects = _titles(
            await _search(nc_mcp_client, link_test_tree, "Projects", algorithm)
        )
        assert projects == {"Consumer-A.md", "Consumer-B.md"}, algorithm

        missing = await _search(nc_mcp_client, link_test_tree, "Requirement", algorithm)
        assert missing.is_error, algorithm
        assert "not found" in missing.content[0].text
