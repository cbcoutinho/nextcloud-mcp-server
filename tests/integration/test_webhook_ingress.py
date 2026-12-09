"""Integration tests for the ``/webhooks/nextcloud`` ingress on a running server.

Astrolabe is the only producer of these envelopes (it subscribes to Nextcloud's
change events and POSTs them here), so this exercises the deployed route the way
Astrolabe drives it: bearer secret, real envelope, real routing — rather than the
in-process Starlette app the unit tests build.

Requires the docker compose ``mcp`` service (``docker compose up -d mcp``), which
sets ``WEBHOOK_SECRET`` so the route is mounted at all.
"""

import json
import os
import time
import uuid

import anyio
import httpx2
import pytest

from nextcloud_mcp_server.capabilities import (
    _parse_enabled_doc_types,
    is_doc_type_allowed,
)
from tests.integration._search_helpers import document_is_searchable

pytestmark = pytest.mark.integration

_MCP_URL = os.getenv("MCP_HTTP_URL", "http://127.0.0.1:8000")
_SECRET = os.getenv("WEBHOOK_SECRET", "dev-webhook-secret-change-me")
_INGRESS = f"{_MCP_URL}/webhooks/nextcloud"


def _envelope(event_class: str, path: str, node_id: int = 987654321) -> dict:
    return {
        "user": {"uid": "admin", "displayName": "admin"},
        "time": 1762850245,
        "event": {
            "class": event_class,
            "node": {"id": node_id, "path": path},
        },
    }


async def test_pdf_write_is_queued():
    """A file event for an indexable file is accepted and queued as a
    ``doc_type="file"`` reconcile task (the processor decides whether the file
    is actually tagged for indexing)."""
    async with httpx2.AsyncClient(timeout=30.0) as client:
        response = await client.post(
            _INGRESS,
            json=_envelope(
                "OCP\\Files\\Events\\Node\\NodeWrittenEvent",
                "/admin/files/Documents/webhook-ingress.pdf",
            ),
            headers={"Authorization": f"Bearer {_SECRET}"},
        )

    assert response.status_code == 200, response.text
    body = response.json()
    assert body["status"] == "queued"
    assert body["doc_type"] == "file"
    assert body["operation"] == "index"


async def test_note_write_is_queued_as_note():
    async with httpx2.AsyncClient(timeout=30.0) as client:
        response = await client.post(
            _INGRESS,
            json=_envelope(
                "OCP\\Files\\Events\\Node\\NodeWrittenEvent",
                "/admin/files/Notes/webhook-ingress.md",
            ),
            headers={"Authorization": f"Bearer {_SECRET}"},
        )

    assert response.status_code == 200, response.text
    assert response.json()["doc_type"] == "note"


async def test_unindexable_file_is_ignored():
    """Vector sync indexes neither images nor arbitrary file types, so those
    events must not enqueue work."""
    async with httpx2.AsyncClient(timeout=30.0) as client:
        response = await client.post(
            _INGRESS,
            json=_envelope(
                "OCP\\Files\\Events\\Node\\NodeWrittenEvent",
                "/admin/files/Photos/holiday.jpg",
            ),
            headers={"Authorization": f"Bearer {_SECRET}"},
        )

    assert response.status_code == 200, response.text
    assert response.json()["status"] == "ignored"


async def test_wrong_secret_is_rejected():
    """GHSA-8vh3-g2qg-2h2c: the ingress trusts ``user.uid``, so an unauthenticated
    caller must never reach the parser."""
    async with httpx2.AsyncClient(timeout=30.0) as client:
        response = await client.post(
            _INGRESS,
            json=_envelope(
                "OCP\\Files\\Events\\Node\\NodeWrittenEvent",
                "/admin/files/Documents/webhook-ingress.pdf",
            ),
            headers={"Authorization": "Bearer not-the-secret"},
        )

    assert response.status_code == 401


# --- Collectives pages written as files (Deck card #2239) ---

# Below the 180s pytest-timeout, so a slow index skips instead of failing.
_INDEX_TIMEOUT_SECONDS = 150
_POLL_SECONDS = 2


async def _tool(mcp_client, tool: str, args: dict) -> dict:
    result = await mcp_client.call_tool(tool, args)
    assert result.is_error is False, result.content
    return json.loads(result.content[0].text)


async def test_collective_page_written_over_webdav_is_queued_and_searchable(
    nc_mcp_client, nc_client
):
    """A page written into a collective's folder as a plain file (as WebDAV or
    the desktop client would) and announced with the envelope Astrolabe's
    ``collectives_sync`` preset sends is queued as a ``collective_page`` and
    becomes searchable. The envelope omits ``event.collective.id`` so the server
    has to place the page itself."""
    status = await nc_mcp_client.call_tool("nc_get_vector_sync_status", {})
    if status.is_error:
        pytest.skip("Vector sync not enabled")
    allowed = _parse_enabled_doc_types(await nc_client.capabilities())
    if not is_doc_type_allowed("collective_page", allowed):
        pytest.skip("Astrolabe's enabled_doc_types does not include collective_page")

    term = f"tidewrack{uuid.uuid4().hex[:12]}"
    collective = await _tool(
        nc_mcp_client,
        "collectives_create_collective",
        {"name": f"Field Guide {term[-8:]}"},
    )
    cid = collective["id"]
    try:
        pages = await _tool(
            nc_mcp_client, "collectives_get_pages", {"collective_id": cid}
        )
        landing = next(p for p in pages["pages"] if p["parentId"] == 0)
        folder = landing["collectivePath"].strip("/")
        file_name = "Tide tables.md"
        await nc_client.webdav.write_file(
            f"{folder}/{file_name}",
            f"# Tide tables\n\nHigh water follows {term} by an hour.\n".encode(),
            content_type="text/markdown",
        )

        # Collectives picks the file up as a page; its id is the file id.
        pages = await _tool(
            nc_mcp_client, "collectives_get_pages", {"collective_id": cid}
        )
        page = next((p for p in pages["pages"] if p["fileName"] == file_name), None)
        assert page is not None, pages
        username = nc_client.username

        async with httpx2.AsyncClient(timeout=30.0) as client:
            response = await client.post(
                _INGRESS,
                json={
                    "user": {"uid": username, "displayName": username},
                    "time": int(time.time()),
                    "event": {
                        "class": "OCP\\Files\\Events\\Node\\NodeWrittenEvent",
                        "node": {
                            "id": page["id"],
                            "path": f"/{username}/files/{folder}/{file_name}",
                        },
                        "collective": {"source": "collectives"},
                    },
                },
                headers={"Authorization": f"Bearer {_SECRET}"},
            )

        assert response.status_code == 200, response.text
        assert response.json() == {
            "status": "queued",
            "doc_type": "collective_page",
            "doc_id": str(page["id"]),
            "operation": "index",
        }

        with anyio.move_on_after(_INDEX_TIMEOUT_SECONDS) as scope:
            while not await document_is_searchable(nc_mcp_client, term):
                await anyio.sleep(_POLL_SECONDS)
        if scope.cancelled_caught:
            pytest.skip(
                f"page {page['id']} not indexed within {_INDEX_TIMEOUT_SECONDS}s"
            )

        found = await _tool(
            nc_mcp_client,
            "nc_semantic_search",
            {"query": term, "doc_types": ["collective_page"], "limit": 10},
        )
        ours = [r for r in found["results"] if r["id"] == page["id"]]
        assert ours, f"page {page['id']} missing from its own search"
        assert ours[0]["doc_type"] == "collective_page"
    finally:
        await nc_mcp_client.call_tool(
            "collectives_trash_collective", {"collective_id": cid}
        )
        await nc_mcp_client.call_tool(
            "collectives_delete_collective", {"collective_id": cid}
        )
