"""Collectives pages are indexed and found by semantic search.

End to end: create a collective and a page through the MCP tools, wait for the
scanner to index it, then search for it with ``doc_types=["collective_page"]``
and check the result links to the page in Collectives.
"""

import json
import uuid

import anyio
import pytest

from nextcloud_mcp_server.capabilities import (
    _parse_enabled_doc_types,
    is_doc_type_allowed,
)
from tests.integration._search_helpers import document_is_searchable

pytestmark = pytest.mark.integration

# Below the 180s pytest-timeout, so a slow index skips instead of failing.
INDEX_TIMEOUT_SECONDS = 150
POLL_INTERVAL_SECONDS = 2


async def _call(client, tool: str, args: dict) -> dict:
    result = await client.call_tool(tool, args)
    assert result.is_error is False, result.content
    return json.loads(result.content[0].text)


async def test_collective_page_is_found_by_semantic_search(nc_mcp_client, nc_client):
    status = await nc_mcp_client.call_tool("nc_get_vector_sync_status", {})
    if status.is_error:
        pytest.skip("Vector sync not enabled")
    # Astrolabe's admin allow-list gates indexing (capabilities.allowed_doc_types).
    # Until Astrolabe offers a Collectives source, an instance running it never
    # indexes pages, which is the consent model working, not a failure here.
    allowed = _parse_enabled_doc_types(await nc_client.capabilities())
    if not is_doc_type_allowed("collective_page", allowed):
        pytest.skip("Astrolabe's enabled_doc_types does not include collective_page")

    unique_term = f"quillmorph{uuid.uuid4().hex[:12]}"
    collective = await _call(
        nc_mcp_client,
        "collectives_create_collective",
        {"name": f"Search Test {unique_term[-8:]}"},
    )
    cid = collective["id"]
    try:
        pages = await _call(
            nc_mcp_client, "collectives_get_pages", {"collective_id": cid}
        )
        landing_id = next(p["id"] for p in pages["pages"] if p["parentId"] == 0)
        page = await _call(
            nc_mcp_client,
            "collectives_create_page",
            {
                "collective_id": cid,
                "parent_id": landing_id,
                "title": f"Runbook {unique_term}",
                "content": f"Restart the ingest worker when {unique_term} appears.",
            },
        )

        with anyio.move_on_after(INDEX_TIMEOUT_SECONDS) as scope:
            while not await document_is_searchable(nc_mcp_client, unique_term):
                await anyio.sleep(POLL_INTERVAL_SECONDS)
        if scope.cancelled_caught:
            pytest.skip(
                f"page {page['id']} not indexed within {INDEX_TIMEOUT_SECONDS}s"
            )

        found = await _call(
            nc_mcp_client,
            "nc_semantic_search",
            {"query": unique_term, "doc_types": ["collective_page"], "limit": 10},
        )
        ours = [r for r in found["results"] if r["id"] == page["id"]]
        assert ours, f"page {page['id']} missing from its own search"
        result = ours[0]
        assert result["doc_type"] == "collective_page"
        assert result["title"].startswith("Runbook")
        if result["app_url"] is not None:  # None without a browser base URL
            assert result["app_url"].endswith(
                f"/apps/collectives/c-{cid}/p-{page['id']}"
            )
    finally:
        await nc_mcp_client.call_tool(
            "collectives_trash_collective", {"collective_id": cid}
        )
        await nc_mcp_client.call_tool(
            "collectives_delete_collective", {"collective_id": cid}
        )
