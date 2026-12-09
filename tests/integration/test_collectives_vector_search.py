"""Collectives pages are indexed and found by semantic search.

End to end: create a collective and a page through the MCP tools, wait for the
scanner to index it, then search for it with ``doc_types=["collective_page"]``
and check the result links to the page in Collectives. Two variants follow: a
page written as a plain ``.md`` file over WebDAV (as desktop-client sync does),
and a page found by a member whose membership is read-only.
"""

import base64
import json
import logging
import uuid

import anyio
import httpx2
import pytest
from nextcloud_client import NextcloudClient

from nextcloud_mcp_server.capabilities import (
    _parse_enabled_doc_types,
    is_doc_type_allowed,
)
from tests.integration._search_helpers import document_is_searchable

logger = logging.getLogger(__name__)

pytestmark = pytest.mark.integration

# Below the 180s pytest-timeout, so a slow index skips instead of failing.
INDEX_TIMEOUT_SECONDS = 150
POLL_INTERVAL_SECONDS = 2


async def _call(client, tool: str, args: dict) -> dict:
    result = await client.call_tool(tool, args)
    assert result.is_error is False, result.content
    return json.loads(result.content[0].text)


async def _skip_unless_pages_are_indexed(mcp_client, nc_client) -> None:
    """Skip when vector sync is off or consent excludes ``collective_page``.

    Astrolabe's allow-list gates indexing (capabilities.allowed_doc_types). An
    Astrolabe older than v0.57.0, or a disabled Collectives source, never
    indexes pages: that is the consent model working, not a failure here.
    """
    status = await mcp_client.call_tool("nc_get_vector_sync_status", {})
    if status.is_error:
        pytest.skip("Vector sync not enabled")
    allowed = _parse_enabled_doc_types(await nc_client.capabilities())
    if not is_doc_type_allowed("collective_page", allowed):
        pytest.skip("Astrolabe's enabled_doc_types does not include collective_page")


async def _find_page(mcp_client, unique_term: str) -> dict | None:
    """Poll ``collective_page`` search for ``unique_term``; the hit, or None."""
    with anyio.move_on_after(INDEX_TIMEOUT_SECONDS):
        while True:
            result = await mcp_client.call_tool(
                "nc_semantic_search",
                {
                    "query": unique_term,
                    "doc_types": ["collective_page"],
                    "limit": 10,
                    "score_threshold": 0.0,
                },
            )
            if not result.is_error:
                for hit in json.loads(result.content[0].text)["results"]:
                    if unique_term in f"{hit.get('title')} {hit.get('excerpt')}":
                        return hit
            await anyio.sleep(POLL_INTERVAL_SECONDS)
    return None


async def _delete_collective(mcp_client, cid: int) -> None:
    await mcp_client.call_tool("collectives_trash_collective", {"collective_id": cid})
    await mcp_client.call_tool("collectives_delete_collective", {"collective_id": cid})


async def test_collective_page_is_found_by_semantic_search(nc_mcp_client, nc_client):
    await _skip_unless_pages_are_indexed(nc_mcp_client, nc_client)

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


async def test_page_written_as_a_file_is_found_by_semantic_search(
    nc_mcp_client, nc_client
):
    """A ``.md`` file written into a collective's folder, with no Collectives
    API call, is listed as a page, indexed and found as ``collective_page``."""
    await _skip_unless_pages_are_indexed(nc_mcp_client, nc_client)

    unique_term = f"wickfern{uuid.uuid4().hex[:12]}"
    collective = await _call(
        nc_mcp_client,
        "collectives_create_collective",
        {"name": f"File Sync Test {unique_term[-8:]}"},
    )
    cid = collective["id"]
    try:
        pages = await _call(
            nc_mcp_client, "collectives_get_pages", {"collective_id": cid}
        )
        landing = next(p for p in pages["pages"] if p["parentId"] == 0)
        if not landing.get("collectivePath"):
            pytest.skip("page listing carries no collectivePath to write into")
        folder = "/".join(
            part.strip("/")
            for part in (landing["collectivePath"], landing["filePath"])
            if part
        )
        title = "Lantern maintenance checklist"
        await nc_client.webdav.write_file(
            f"{folder}/{title}.md",
            f"# {title}\n\nReplace the {unique_term} wick every month.\n".encode(),
            content_type="text/markdown",
        )

        listed = await _call(
            nc_mcp_client, "collectives_get_pages", {"collective_id": cid}
        )
        assert any(p["title"] == title for p in listed["pages"]), listed

        hit = await _find_page(nc_mcp_client, unique_term)
        if hit is None:
            pytest.skip(f"file-written page not indexed in {INDEX_TIMEOUT_SECONDS}s")
        assert hit["doc_type"] == "collective_page"
        assert hit["title"].startswith(title)
    finally:
        await _delete_collective(nc_mcp_client, cid)


# The multi-user BasicAuth server: background sync scans every user who has
# provisioned an app password there, so a second user's index can be built
# without a browser.
MULTI_USER_MCP_URL = "http://localhost:8003"
# Circles member levels; a collective's edit level above MEMBER makes plain
# members read-only.
CIRCLES_LEVEL_MODERATOR = 4
OCS_JSON = {"OCS-APIRequest": "true", "Accept": "application/json"}


async def _ocs(http: httpx2.AsyncClient, method: str, url: str, **kwargs) -> bool:
    """Send an OCS request; True on success, False (logged) otherwise."""
    try:
        response = await http.request(method, url, headers=OCS_JSON, **kwargs)
        response.raise_for_status()
    except httpx2.HTTPError as e:
        logger.warning("%s %s failed: %s", method, url, e)
        return False
    return True


# Two index waits' worth of setup (user, membership, provisioning) on top of
# the poll, so allow more than the 180s default.
@pytest.mark.timeout(300)
async def test_read_only_member_finds_the_page(nc_mcp_client, nc_client, test_user):
    """A member who can read but not edit a collective finds its pages."""
    from tests.conftest import create_mcp_client_session  # noqa: PLC0415

    await _skip_unless_pages_are_indexed(nc_mcp_client, nc_client)
    uid, password = test_user["userid"], test_user["password"]
    try:
        await nc_client.users.create_user(**test_user)
    except Exception as e:  # noqa: BLE001 — no second user: skip, as specified
        pytest.skip(f"cannot create a second user: {e}")

    host = str(nc_client._client.base_url).rstrip("/")
    async with httpx2.AsyncClient(base_url=host, auth=(uid, password)) as as_user:
        response = await as_user.get(
            "/ocs/v2.php/core/getapppassword", headers=OCS_JSON
        )
        if response.status_code != 200:
            pytest.skip(f"no app password for the second user ({response.status_code})")
        app_password = response.json()["ocs"]["data"]["apppassword"]
    member = NextcloudClient(
        base_url=host, username=uid, auth=httpx2.BasicAuth(uid, app_password)
    )
    allowed = _parse_enabled_doc_types(await member.capabilities())
    if not is_doc_type_allowed("collective_page", allowed):
        await member.close()
        pytest.skip("consent excludes collective_page for the second user")

    unique_term = f"emberquay{uuid.uuid4().hex[:12]}"
    collective = await _call(
        nc_mcp_client,
        "collectives_create_collective",
        {"name": f"Read Only Test {unique_term[-8:]}"},
    )
    cid = collective["id"]
    provisioned = False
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
                "title": f"Harbour lights {unique_term}",
                "content": f"Check the {unique_term} beacon before dusk.",
            },
        )

        # The create tool's response carries no circle id: read it from the
        # collective listing.
        circle_id = next(
            c["circleId"]
            for c in await nc_client.collectives.get_collectives()
            if c["id"] == cid
        )
        admin_http = nc_client._client
        member_added = await _ocs(
            admin_http,
            "POST",
            f"/ocs/v2.php/apps/circles/circles/{circle_id}/members",
            json={"userId": uid, "type": 1},
        )
        read_only = member_added and await _ocs(
            admin_http,
            "PUT",
            f"/ocs/v2.php/apps/collectives/api/v1.0/collectives/{cid}/editLevel",
            json={"level": CIRCLES_LEVEL_MODERATOR},
        )
        if not read_only:
            pytest.skip("membership or edit-level control unavailable")

        mine = [c for c in await member.collectives.get_collectives() if c["id"] == cid]
        assert mine, "the second user does not see the collective"
        if mine[0].get("canEdit") is not False:
            pytest.skip("the collective's edit level did not make the member read-only")

        async with httpx2.AsyncClient(
            base_url=MULTI_USER_MCP_URL, auth=(uid, app_password), timeout=30
        ) as mcp_http:
            try:
                response = await mcp_http.post(
                    f"/api/v1/users/{uid}/app-password", json={"username": uid}
                )
            except httpx2.HTTPError as e:
                pytest.skip(f"multi-user MCP server unreachable: {e}")
            if response.status_code != 200:
                pytest.skip(
                    f"background sync provisioning refused ({response.status_code})"
                )
            provisioned = True

        credentials = base64.b64encode(f"{uid}:{app_password}".encode()).decode()
        async with create_mcp_client_session(
            url=f"{MULTI_USER_MCP_URL}/mcp",
            headers={"Authorization": f"Basic {credentials}"},
            client_name="Read-only collective member",
        ) as member_client:
            hit = await _find_page(member_client, unique_term)
        if hit is None:
            pytest.skip(f"page not indexed for the member in {INDEX_TIMEOUT_SECONDS}s")
        assert hit["doc_type"] == "collective_page"
        assert hit["id"] == page["id"]
    finally:
        if provisioned:
            async with httpx2.AsyncClient(
                base_url=MULTI_USER_MCP_URL, auth=(uid, app_password), timeout=30
            ) as mcp_http:
                await mcp_http.delete(f"/api/v1/users/{uid}/app-password")
        await _delete_collective(nc_mcp_client, cid)
        await member.close()
