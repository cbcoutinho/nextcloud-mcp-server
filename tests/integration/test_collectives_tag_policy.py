"""EXCLUDED_TAGS / ALLOWED_TAGS on Collectives pages, against a real Nextcloud.

A page's tags come from two sources: system tags on its ``.md`` file, and its
Collectives tags. In one collective, pages are created and indexed through the
MCP server, then tagged with fresh names:

- one page's file gets an excluded system tag, another page gets a
  Collectives tag with the excluded name. With that name in
  ``EXCLUDED_TAGS``, ``collectives_get_page`` refuses both (and
  ``collectives_remove_tag`` / ``collectives_trash_page`` refuse the
  Collectives-tagged one), search verification drops both from the
  ``collective_page`` results ``nc_semantic_search`` returned, and an
  untagged page still reads;
- one page's file gets an allowed system tag, another page a Collectives tag
  with the allowed name. With that name in ``ALLOWED_TAGS`` both read, and the
  untagged page is not found;
- a page that carries only a Collectives tag with the excluded name is
  refused by ``nc_webdav_read_file`` and ``nc_webdav_delete_resource`` and
  left out of its collective folder's ``nc_webdav_list_directory``.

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
from nextcloud_mcp_server.server.webdav import configure_webdav_tools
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


async def _tag_page_file(nc_client: NextcloudClient, cid: int, page_id: int, tag):
    """Assign system tag *tag* to the page's ``.md`` file; return the file id."""
    raw = await nc_client.collectives.get_page(cid, page_id)
    path = page_file_path(PageInfo(**raw))
    assert path is not None
    info = await nc_client.webdav.get_file_info(path)
    assert info is not None
    await nc_client.webdav.assign_tag_to_file(info["id"], tag["id"])
    return info["id"]


async def test_tags_from_either_source_hide_or_admit_a_collectives_page(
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
    terms = {
        "SysHidden": f"vexlorn{suffix}",
        "ColHidden": f"quandrel{suffix}",
        "Open": f"brindal{suffix}",
        "SysAllowed": f"tormish{suffix}",
        "ColAllowed": f"pellwick{suffix}",
    }
    excluded_name, allowed_name = f"mcp-no-ai-{suffix}", f"mcp-ai-ok-{suffix}"
    collective = await _call(
        nc_mcp_client,
        "collectives_create_collective",
        {"name": f"Tag Policy {suffix[-8:]}"},
    )
    cid = collective["id"]
    tagged_files: list[tuple[int, int]] = []  # (file id, system tag id)
    try:
        pages = await _call(
            nc_mcp_client, "collectives_get_pages", {"collective_id": cid}
        )
        landing_id = next(p["id"] for p in pages["pages"] if p["parentId"] == 0)
        ids: dict[str, int] = {}
        for title, term in terms.items():
            created = await _call(
                nc_mcp_client,
                "collectives_create_page",
                {
                    "collective_id": cid,
                    "parent_id": landing_id,
                    "title": f"{title} {suffix}",
                    "content": f"The ingest worker logs {term} on restart.",
                },
            )
            ids[title] = created["id"]

        # Collectives tags (Collectives 3.1.0+), set through the MCP server
        # while it runs with no tag policy.
        col_tags = {}
        for name in (excluded_name, allowed_name):
            made = await nc_mcp_client.call_tool(
                "collectives_create_tag",
                {"collective_id": cid, "name": name, "color": ""},
            )
            if made.is_error:
                pytest.skip("Collectives tags not available")
            col_tags[name] = json.loads(made.content[0].text)["id"]
        for title, name in (("ColHidden", excluded_name), ("ColAllowed", allowed_name)):
            await _call(
                nc_mcp_client,
                "collectives_assign_tag",
                {"collective_id": cid, "page_id": ids[title], "tag_id": col_tags[name]},
            )

        for title in ("SysHidden", "ColHidden"):
            if not await _wait_until_searchable(nc_mcp_client, terms[title]):
                pytest.skip(f"pages not indexed within {INDEX_TIMEOUT_SECONDS}s")
        found_results = []
        for title in ("SysHidden", "ColHidden"):
            found = await _call(
                nc_mcp_client,
                "nc_semantic_search",
                {
                    "query": terms[title],
                    "doc_types": ["collective_page"],
                    "limit": 10,
                },
            )
            assert any(r["id"] == ids[title] for r in found["results"])
            found_results.extend(found["results"])

        # System tags on the page files.
        for title, name in (("SysHidden", excluded_name), ("SysAllowed", allowed_name)):
            tag = await nc_client.webdav.get_or_create_tag(
                name=name, user_visible=True, user_assignable=True
            )
            file_id = await _tag_page_file(nc_client, cid, ids[title], tag)
            tagged_files.append((file_id, tag["id"]))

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

        async def read(title: str):
            return await tools["collectives_get_page"](
                ctx=ctx, collective_id=cid, page_id=ids[title]
            )

        # --- EXCLUDED_TAGS: either source hides the page ---
        mocker.patch(f"{TE}.get_excluded_tag_names", return_value=[excluded_name])
        for title in ("SysHidden", "ColHidden"):
            with pytest.raises(ToolError, match="excluded tag"):
                await read(title)
        assert terms["Open"] in ((await read("Open")).content or "")

        # Removing the Collectives tag that hides the page must not un-hide it.
        with pytest.raises(ToolError, match="excluded tag"):
            await tools["collectives_remove_tag"](
                ctx=ctx,
                collective_id=cid,
                page_id=ids["ColHidden"],
                tag_id=col_tags[excluded_name],
            )
        with pytest.raises(ToolError, match="excluded tag"):
            await tools["collectives_trash_page"](
                ctx=ctx, collective_id=cid, page_id=ids["ColHidden"]
            )
        raw = await nc_client.collectives.get_page(cid, ids["ColHidden"])
        assert col_tags[excluded_name] in (raw.get("tags") or [])
        assert not raw.get("trashTimestamp")

        results = [
            SearchResult(
                id=str(r["id"]),
                doc_type="collective_page",
                title=r.get("title") or "",
                excerpt="",
                score=float(r.get("score") or 0.5),
                metadata={"collective_id": cid},
            )
            for r in found_results
            if r.get("doc_type") == "collective_page"
        ] + [
            SearchResult(
                id=str(ids["Open"]),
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
        assert str(ids["SysHidden"]) not in kept_ids
        assert str(ids["ColHidden"]) not in kept_ids
        assert str(ids["Open"]) in kept_ids

        # --- ALLOWED_TAGS: an allowed name from either source admits the page ---
        mocker.patch(f"{TE}.get_excluded_tag_names", return_value=[])
        mocker.patch(f"{TE}.get_allowed_tag_names", return_value=[allowed_name])
        for title in ("SysAllowed", "ColAllowed"):
            assert terms[title] in ((await read(title)).content or "")
        with pytest.raises(ToolError, match="File not found"):
            await read("Open")
    finally:
        mocker.stopall()
        for file_id, tag_id in tagged_files:
            try:
                await nc_client.webdav.remove_tag_from_file(file_id, tag_id)
            except Exception as e:
                logger.warning("failed to untag page file: %s", e)
        await nc_mcp_client.call_tool(
            "collectives_trash_collective", {"collective_id": cid}
        )
        await nc_mcp_client.call_tool(
            "collectives_delete_collective", {"collective_id": cid}
        )


async def test_collectives_tag_hides_the_page_file_from_the_webdav_tools(
    nc_mcp_client, nc_client: NextcloudClient, mocker
):
    """GHSA-595j-6r48-4344: a page with only a Collectives tag whose name is in
    ``EXCLUDED_TAGS`` is refused by the WebDAV tools too, not only by the
    Collectives tools, and its file is left out of its folder's listing."""
    probe = await nc_mcp_client.call_tool("collectives_get_collectives", {})
    if probe.is_error:
        pytest.skip("Collectives app not available")

    suffix = uuid.uuid4().hex[:12]
    excluded_name = f"mcp-no-ai-{suffix}"
    collective = await _call(
        nc_mcp_client,
        "collectives_create_collective",
        {"name": f"Handbook {suffix[-8:]}"},
    )
    cid = collective["id"]
    try:
        pages = await _call(
            nc_mcp_client, "collectives_get_pages", {"collective_id": cid}
        )
        landing_id = next(p["id"] for p in pages["pages"] if p["parentId"] == 0)
        ids: dict[str, int] = {}
        for title in ("Onboarding", "Holiday Plan"):
            created = await _call(
                nc_mcp_client,
                "collectives_create_page",
                {
                    "collective_id": cid,
                    "parent_id": landing_id,
                    "title": f"{title} {suffix}",
                    "content": f"{title} notes.",
                },
            )
            ids[title] = created["id"]
        made = await nc_mcp_client.call_tool(
            "collectives_create_tag",
            {"collective_id": cid, "name": excluded_name, "color": ""},
        )
        if made.is_error:
            pytest.skip("Collectives tags not available")
        await _call(
            nc_mcp_client,
            "collectives_assign_tag",
            {
                "collective_id": cid,
                "page_id": ids["Onboarding"],
                "tag_id": json.loads(made.content[0].text)["id"],
            },
        )
        paths = {}
        for title, page_id in ids.items():
            raw = await nc_client.collectives.get_page(cid, page_id)
            paths[title] = page_file_path(PageInfo(**raw))
            assert paths[title] is not None
        folder = paths["Onboarding"].rsplit("/", 1)[0]

        mocker.patch(
            "nextcloud_mcp_server.auth.scope_authorization.get_settings",
            return_value=SimpleNamespace(enable_login_flow=False),
        )
        mocker.patch(
            "nextcloud_mcp_server.server.webdav.get_client",
            mocker.AsyncMock(return_value=nc_client),
        )
        mcp = MCPServer(name="test-collectives-webdav-tag-policy-integration")
        configure_webdav_tools(mcp)
        tools = {t.name: t.fn for t in mcp._tool_manager.list_tools()}
        ctx = SimpleNamespace(request_context=SimpleNamespace())
        mocker.patch(f"{TE}.get_excluded_tag_names", return_value=[excluded_name])

        with pytest.raises(ToolError, match="excluded tag"):
            await tools["nc_webdav_read_file"](path=paths["Onboarding"], ctx=ctx)
        with pytest.raises(ToolError, match="excluded tag"):
            await tools["nc_webdav_delete_resource"](path=paths["Onboarding"], ctx=ctx)
        listing = await tools["nc_webdav_list_directory"](path=folder, ctx=ctx)
        listed = {f.path.strip("/") for f in listing.files}
        assert paths["Onboarding"] not in listed
        assert paths["Holiday Plan"] in listed
        # Refused, so the page file is still there.
        assert await nc_client.webdav.get_file_info(paths["Onboarding"])
    finally:
        mocker.stopall()
        await nc_mcp_client.call_tool(
            "collectives_trash_collective", {"collective_id": cid}
        )
        await nc_mcp_client.call_tool(
            "collectives_delete_collective", {"collective_id": cid}
        )
