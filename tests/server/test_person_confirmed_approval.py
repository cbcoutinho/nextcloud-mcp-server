"""A ``person=True`` tool refuses an MCP client, even one that declares MCP Apps
support and holds a valid, freshly minted token (ADR-047).

The example plugin's page prepares a greeting (minting the token) and applies it
with ``example_apply_greeting``. Called here over MCP alone, no person accepted
Astrolabe's host dialog, so no confirmation is recorded and the call is refused.
The compose ``mcp`` service enables the example plugin.
"""

import httpx2
import pytest
from mcp import ClientSession

from tests.conftest import create_mcp_client_session

pytestmark = pytest.mark.integration

# MCP Apps support, as a host declares it (mcp.server.apps.client_supports_apps).
_APPS = {"io.modelcontextprotocol/ui": {"mimeTypes": ["text/html;profile=mcp-app"]}}


_SERVER = "http://localhost:8000"


@pytest.fixture
async def apps_client(anyio_backend):
    try:
        async with httpx2.AsyncClient(timeout=5) as probe:
            await probe.get(f"{_SERVER}/api/v1/status")
    except httpx2.TransportError:
        pytest.skip("needs the docker-compose stack (the mcp service on :8000)")
    async with create_mcp_client_session(
        url=f"{_SERVER}/mcp",
        client_name="MCP Apps client",
        extensions=_APPS,
    ) as session:
        yield session


async def test_a_valid_token_without_a_person_confirmation_is_refused(
    apps_client: ClientSession,
):
    tools = {t.name: t for t in (await apps_client.list_tools()).tools}
    if "example_apply_greeting" not in tools:
        pytest.skip("the example plugin is not enabled on this server")
    assert (tools["example_apply_greeting"].meta or {})["nextcloud-mcp/person"] is True

    prepared = await apps_client.call_tool("example_prepare_greeting", {})
    assert not prepared.is_error, prepared.content
    data = prepared.structured_content or {}
    assert data["approval"] and data["summary"]

    applied = await apps_client.call_tool(
        "example_apply_greeting",
        {"greeting": data["greeting"], "approval": data["approval"]},
    )

    assert applied.is_error
    text = " ".join(getattr(c, "text", "") for c in applied.content)
    assert "a person must confirm" in text

    # The token was spent by the refused call: a retry is refused as expired.
    retry = await apps_client.call_tool(
        "example_apply_greeting",
        {"greeting": data["greeting"], "approval": data["approval"]},
    )
    assert retry.is_error
