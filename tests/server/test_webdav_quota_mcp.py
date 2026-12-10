"""End-to-end test for ``nc_webdav_get_quota`` (Deck card #2278).

Calls the tool through the MCP client against the docker-compose Nextcloud,
logged in as the admin user.
"""

import json

import pytest
from mcp import ClientSession

pytestmark = pytest.mark.integration


async def test_get_quota_for_files_root(nc_mcp_client: ClientSession):
    result = await nc_mcp_client.call_tool("nc_webdav_get_quota", {})

    assert result.is_error is False, result.content
    data = json.loads(result.content[0].text)
    assert isinstance(data["used_bytes"], int)
    assert data["used_bytes"] >= 0
    assert data["quota_state"] in {"limited", "unlimited", "unknown"}
    if data["quota_state"] == "limited":
        assert data["available_bytes"] >= 0
    else:
        assert data["available_bytes"] is None
        assert data["available_human"] is None
