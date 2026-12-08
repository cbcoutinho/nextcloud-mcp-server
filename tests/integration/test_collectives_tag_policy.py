"""EXCLUDED_TAGS on a Collectives page, against a real Nextcloud with Collectives.

Two pages are created and indexed through the MCP server; one page's ``.md``
file is then tagged with a fresh system tag. With that tag in
``EXCLUDED_TAGS``, ``collectives_get_page`` refuses the tagged page and still
reads the other, and search verification drops the tagged page from the
``collective_page`` results ``nc_semantic_search`` returned.

``EXCLUDED_TAGS`` is patched at the config layer, as in
``test_tag_exclusion.py``: the MCP container keeps its own environment, so the
tool and the verifier run in-process with the real client (see that module's
docstring). The verifier runs with ``evict_on_missing=False`` so the test does
not write to the shared index.
"""

import json
import logging
import uuid
from types import SimpleNamespace

import anyio
import pytest
from mcp.server.mcpserver import MCPServer
from mcp.server.mcpserver.exceptions import ToolError
from nextcloud_client import NextcloudClient

from nextcloud_mcp_server.capabilities import (
    _parse_enabled_doc_types,
    is_doc_type_allowed,
)
from nextcloud_mcp_server.models.collectives import PageInfo, page_file_path
from nextcloud_mcp_server.search.algorithms import SearchResult
from nextcloud_mcp_server.search.verification import verify_search_results
from nextcloud_mcp_server.server.collectives import configure_collectives_tools
from tests.integration._search_helpers import document_is_searchable

logger = logging.getLogger(__name__)
pytestmark = pytest.mark.integration

TE = "nextcloud_mcp_server.server.tag_exclusion"
# Below the 180s pytest-timeout, so a slow index skips instead of failing.
INDEX_TIMEOUT_SECONDS = 140
POLL_INTERVAL_SECONDS = 2


async def _call(client, tool: str, args: dict) -> dict:
    result = await client.call_tool(tool, args)
    assert result.is_error is False, result.content
    return json.loads(result.content[0].text)


async def _wait_until_searchable(nc_mcp_client, term: str) -> bool:
    with anyio.move_on_after(INDEX_TIMEOUT_SECONDS):
        while not await document_is_searchable(nc_mcp_client, term):
            await anyio.sleep(POLL_INTERVAL_SECONDS)
        return True
    return False


async def test_excluded_tag_hides_a_collectives_page(
    nc_mcp_client, nc_client: NextcloudClient, mocker
):
    status = await nc_mcp_client.call_tool("nc_get_vector_sync_status", {})
    if status.is_error:
        pytest.skip("Vector sync not enabled")
    allowed = _parse_enabled_doc_types(await nc_client.capabilities())
    if not is_doc_type_allowed("collective_page", allowed):
        pytest.skip("Astrolabe's enabled_doc_types does not include collective_page")
    collectives_probe = await nc_mcp_client.call_tool("collectives_get_collectives", {})
    if collectives_probe.is_error:
        pytest.skip("Collectives app not available")

    suffix = uuid.uuid4().hex[:12]
    hidden_term, open_term = f"vexlorn{suffix}", f"brindal{suffix}"
    tag_name = f"mcp-no-ai-{suffix}"
    collective = await _call(
        nc_mcp_client,
        "collectives_create_collective",
        {"name": f"Tag Policy {suffix[-8:]}"},
    )
    cid = collective["id"]
    tag = None
    tagged_file_id = None
    try:
        pages = await _call(
            nc_mcp_client, "collectives_get_pages", {"collective_id": cid}
        )
        landing_id = next(p["id"] for p in pages["pages"] if p["parentId"] == 0)
        created = {}
        for title, term in (("Hidden", hidden_term), ("Open", open_term)):
            created[title] = await _call(
                nc_mcp_client,
                "collectives_create_page",
                {
                    "collective_id": cid,
                    "parent_id": landing_id,
                    "title": f"{title} {suffix}",
                    "content": f"The ingest worker logs {term} on restart.",
                },
            )
        for term in (hidden_term, open_term):
            if not await _wait_until_searchable(nc_mcp_client, term):
                pytest.skip(f"pages not indexed within {INDEX_TIMEOUT_SECONDS}s")

        found = await _call(
            nc_mcp_client,
            "nc_semantic_search",
            {"query": hidden_term, "doc_types": ["collective_page"], "limit": 10},
        )
        hidden_id = created["Hidden"]["id"]
        open_id = created["Open"]["id"]
        assert any(r["id"] == hidden_id for r in found["results"])

        # Tag the hidden page's markdown file with a fresh system tag.
        raw = await nc_client.collectives.get_page(cid, hidden_id)
        path = page_file_path(PageInfo(**raw))
        assert path is not None
        info = await nc_client.webdav.get_file_info(path)
        assert info is not None
        tag = await nc_client.webdav.get_or_create_tag(
            name=tag_name, user_visible=True, user_assignable=True
        )
        tagged_file_id = info["id"]
        await nc_client.webdav.assign_tag_to_file(tagged_file_id, tag["id"])

        mocker.patch(f"{TE}.get_excluded_tag_names", return_value=[tag_name])
        mocker.patch(
            "nextcloud_mcp_server.auth.scope_authorization.get_settings",
            return_value=SimpleNamespace(enable_login_flow=False),
        )
        mocker.patch(
            "nextcloud_mcp_server.server.collectives.get_client",
            mocker.AsyncMock(return_value=nc_client),
        )
        mcp = MCPServer(name="test-collectives-tag-policy-integration")
        configure_collectives_tools(mcp)
        tools = {t.name: t.fn for t in mcp._tool_manager.list_tools()}
        ctx = SimpleNamespace(request_context=SimpleNamespace())

        with pytest.raises(ToolError, match="excluded tag"):
            await tools["collectives_get_page"](
                ctx=ctx, collective_id=cid, page_id=hidden_id
            )
        readable = await tools["collectives_get_page"](
            ctx=ctx, collective_id=cid, page_id=open_id
        )
        assert open_term in (readable.content or "")

        results = [
            SearchResult(
                id=str(r["id"]),
                doc_type="collective_page",
                title=r.get("title") or "",
                excerpt="",
                score=float(r.get("score") or 0.5),
                metadata={"collective_id": cid},
            )
            for r in found["results"]
            if r.get("doc_type") == "collective_page"
        ] + [
            SearchResult(
                id=str(open_id),
                doc_type="collective_page",
                title="Open",
                excerpt="",
                score=0.5,
                metadata={"collective_id": cid},
            )
        ]
        kept, _ = await verify_search_results(
            nc_client, results, evict_on_missing=False, max_concurrent=5
        )
        kept_ids = {r.id for r in kept}
        assert str(hidden_id) not in kept_ids
        assert str(open_id) in kept_ids
    finally:
        mocker.stopall()
        if tag is not None and tagged_file_id is not None:
            try:
                await nc_client.webdav.remove_tag_from_file(tagged_file_id, tag["id"])
            except Exception as e:
                logger.warning("failed to untag page file: %s", e)
        await nc_mcp_client.call_tool(
            "collectives_trash_collective", {"collective_id": cid}
        )
        await nc_mcp_client.call_tool(
            "collectives_delete_collective", {"collective_id": cid}
        )
