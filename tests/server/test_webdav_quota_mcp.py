"""End-to-end test for the storage-quota MCP tool.

Reads the admin user's quota from the docker-compose Nextcloud through the
MCP server. The admin has no quota set, so the state is most likely
"unlimited"; the test accepts any valid state and checks the mapping holds.
"""

import json

import pytest
from mcp import ClientSession

pytestmark = pytest.mark.integration


async def test_get_quota_for_the_root(nc_mcp_client: ClientSession):
    result = await nc_mcp_client.call_tool("nc_webdav_get_quota", arguments={})
    assert not result.isError, result.content
    data = json.loads(result.content[0].text)

    assert data["success"] is True
    assert data["path"] == ""
    assert isinstance(data["used_bytes"], int)
    assert data["used_bytes"] >= 0
    assert data["used_human"]
    assert data["quota_state"] in {"limited", "unlimited", "unknown"}
    if data["quota_state"] == "limited":
        assert data["available_bytes"] >= 0
        assert data["available_human"]
    else:
        assert data["available_bytes"] is None
        assert data["available_human"] is None
