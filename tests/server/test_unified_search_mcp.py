"""End-to-end coverage of the Unified Search tools against a real stack.

Uploads a file with a unique name and finds it through the core ``files``
provider, which every Nextcloud has, then checks the error for an unknown
provider id (which Nextcloud answers with a server error, not a 404).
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


@pytest.fixture
async def folder(nc_client: NextcloudClient):
    name = f"mcp_usearch_{uuid.uuid4().hex[:8]}"
    await nc_client.webdav.create_directory(name)
    try:
        yield name
    finally:
        await nc_client.webdav.delete_resource(name)


async def test_mcp_unified_search_list_providers(nc_mcp_client: ClientSession):
    data = _payload(
        await nc_mcp_client.call_tool("nc_unified_search_list_providers", {})
    )
    assert "files" in {p["id"] for p in data["providers"]}


async def test_mcp_unified_search_finds_a_file(
    nc_mcp_client: ClientSession, nc_client: NextcloudClient, folder: str
):
    token = uuid.uuid4().hex[:12]
    path = f"{folder}/usearch-{token}.md"
    await nc_client.webdav.write_file(path, b"hello", "text/markdown")

    data = _payload(
        await nc_mcp_client.call_tool(
            "nc_unified_search", {"term": token, "provider": "files", "limit": 5}
        )
    )
    paths = [hit["attributes"].get("path", "") for hit in data["results"]]
    assert any(p.endswith(f"usearch-{token}.md") for p in paths), data


async def test_mcp_unified_search_unknown_provider(nc_mcp_client: ClientSession):
    result = await nc_mcp_client.call_tool(
        "nc_unified_search", {"term": "x", "provider": "no_such_provider"}
    )
    assert result.is_error is True
    assert "Unknown search provider" in result.content[0].text
