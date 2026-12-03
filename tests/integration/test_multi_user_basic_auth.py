"""Integration tests for multi-user BasicAuth pass-through mode.

Tests that BasicAuth credentials are extracted from request headers
and passed through to Nextcloud APIs without storage (stateless).
"""

import json

import httpx2
import pytest


@pytest.mark.integration
@pytest.mark.multi_user_basic
async def test_basic_auth_wrong_password_rejected():
    """A wrong password is rejected at the edge, before any MCP handler runs."""
    async with httpx2.AsyncClient() as client:
        response = await client.post(
            "http://localhost:8003/mcp",
            auth=("admin", "definitely-not-admins-password"),
            headers={"Accept": "application/json, text/event-stream"},
            json={"jsonrpc": "2.0", "id": 1, "method": "tools/list"},
        )
    assert response.status_code == 401
    assert response.headers["www-authenticate"].startswith("Basic")


@pytest.mark.integration
@pytest.mark.multi_user_basic
async def test_basic_auth_pass_through_notes_search(nc_mcp_basic_auth_client):
    """Test BasicAuth pass-through with notes search tool."""
    # Call tool - BasicAuth header is set at connection level by fixture
    response = await nc_mcp_basic_auth_client.call_tool(
        "nc_notes_search_notes", {"query": "test"}
    )

    # Verify tool executed successfully with pass-through auth
    assert response is not None
    assert not response.is_error, f"Tool returned error: {response.content}"
    # Response should have content with results
    assert len(response.content) > 0
    data = json.loads(response.content[0].text)
    assert "results" in data


@pytest.mark.integration
@pytest.mark.multi_user_basic
async def test_basic_auth_pass_through_notes_create(nc_mcp_basic_auth_client):
    """Test BasicAuth pass-through with notes create tool."""
    # Create a note using BasicAuth
    response = await nc_mcp_basic_auth_client.call_tool(
        "nc_notes_create_note",
        {
            "title": "BasicAuth Test Note",
            "content": "This note was created via BasicAuth pass-through",
            "category": "Test",
        },
    )

    assert response is not None
    assert not response.is_error, f"Tool returned error: {response.content}"
    # Parse response and verify note was created
    data = json.loads(response.content[0].text)
    assert data.get("success") is True or "note_id" in data


@pytest.mark.integration
@pytest.mark.multi_user_basic
async def test_basic_auth_pass_through_get_note(nc_mcp_basic_auth_client):
    """Test BasicAuth pass-through with get note tool."""
    # First create a note to get
    create_response = await nc_mcp_basic_auth_client.call_tool(
        "nc_notes_create_note",
        {
            "title": "BasicAuth Get Test",
            "content": "Note to retrieve",
            "category": "Test",
        },
    )
    assert not create_response.is_error
    create_data = json.loads(create_response.content[0].text)
    note_id = create_data.get("id")

    # Now get the note using BasicAuth
    response = await nc_mcp_basic_auth_client.call_tool(
        "nc_notes_get_note", {"note_id": note_id}
    )

    assert response is not None
    assert not response.is_error, f"Tool returned error: {response.content}"
    data = json.loads(response.content[0].text)
    # Nextcloud may append a number to duplicate titles
    assert data.get("title", "").startswith("BasicAuth Get Test")


@pytest.mark.integration
@pytest.mark.multi_user_basic
async def test_download_link_is_not_readable_by_another_user(
    nc_client, nc_mcp_basic_auth_client, test_user
):
    """A nc://Files URI issued to admin grants nothing to a second user: the
    read resolves the file id with the reader's own credentials (GH #2005)."""
    import base64  # noqa: PLC0415
    import uuid  # noqa: PLC0415

    from mcp.shared.exceptions import MCPError  # noqa: PLC0415

    from tests.conftest import create_mcp_client_session  # noqa: PLC0415

    path = f"mcp_download_private_{uuid.uuid4().hex[:8]}.txt"
    written = await nc_mcp_basic_auth_client.call_tool(
        "nc_webdav_write_file", {"path": path, "content": "admin only"}
    )
    assert not written.is_error, written.content
    try:
        issued = await nc_mcp_basic_auth_client.call_tool(
            "nc_webdav_download_file", {"path": path}
        )
        assert not issued.is_error, issued.content
        uri = str(issued.content[0].uri)
        # The owner can read it.
        own = await nc_mcp_basic_auth_client.read_resource(uri)
        assert base64.b64decode(own.contents[0].blob) == b"admin only"

        await nc_client.users.create_user(
            userid=test_user["userid"], password=test_user["password"]
        )
        credentials = base64.b64encode(
            f"{test_user['userid']}:{test_user['password']}".encode()
        ).decode()
        async with create_mcp_client_session(
            url="http://localhost:8003/mcp",
            headers={"Authorization": f"Basic {credentials}"},
            client_name="BasicAuth MCP (second user)",
        ) as other:
            with pytest.raises(MCPError, match="not found or not accessible"):
                await other.read_resource(uri)
    finally:
        await nc_mcp_basic_auth_client.call_tool(
            "nc_webdav_delete_resource", {"path": path}
        )
