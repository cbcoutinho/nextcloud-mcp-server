"""Resource read errors carry the MCP 2026-07-28 codes, against a real Nextcloud.

A resource whose target does not exist answers Invalid Params (-32602), not
the old implementation-specific ``-1``.
"""

import pytest
from mcp import ClientSession
from mcp.shared.exceptions import MCPError
from mcp.types import INVALID_PARAMS

pytestmark = pytest.mark.integration


async def test_missing_note_resource_is_invalid_params(nc_mcp_client: ClientSession):
    note_id = 999999999
    with pytest.raises(MCPError) as exc_info:
        await nc_mcp_client.read_resource(f"nc://Notes/{note_id}")
    assert exc_info.value.code == INVALID_PARAMS, exc_info.value
    assert exc_info.value.message == f"Note {note_id} not found"
