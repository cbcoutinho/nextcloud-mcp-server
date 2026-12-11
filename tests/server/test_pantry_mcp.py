"""End-to-end coverage of the Pantry MCP tools against a real stack.

The tools do not create houses or lists, so the fixture makes them through the
client's raw OCS helper and deletes the house (and everything in it) after.
"""

import json
import logging
import uuid

import pytest
from mcp import ClientSession
from nextcloud_client import NextcloudClient

logger = logging.getLogger(__name__)
pytestmark = pytest.mark.integration


def _payload(result):
    assert result.is_error is False, f"MCP tool call failed: {result.content}"
    return json.loads(result.content[0].text)


@pytest.fixture
async def pantry_list(nc_client: NextcloudClient):
    """A fresh house with one checklist: ``(house_id, list_name)``."""
    suffix = uuid.uuid4().hex[:8]
    house = await nc_client.pantry._ocs(
        "POST", "/houses", json={"name": f"MCP Test House {suffix}"}
    )
    list_name = f"MCP Test List {suffix}"
    await nc_client.pantry._ocs(
        "POST", f"/houses/{house['id']}/lists", json={"name": list_name}
    )
    yield house["id"], list_name
    try:
        await nc_client.pantry._ocs("DELETE", f"/houses/{house['id']}")
    except Exception as e:
        logger.warning("Failed to clean up Pantry house %s: %s", house["id"], e)


async def test_mcp_pantry_shopping_round_trip(
    nc_mcp_client: ClientSession, pantry_list
):
    """Add items by list name, add them again, check one off, then remove it."""
    house_id, list_name = pantry_list
    where = {"house": str(house_id), "checklist": list_name.lower()}

    added = _payload(
        await nc_mcp_client.call_tool(
            "nc_pantry_add_items",
            {**where, "items": [{"name": "milk", "quantity": "2 l"}, {"name": "eggs"}]},
        )
    )
    assert [i["name"] for i in added["added"]] == ["milk", "eggs"]
    milk_id = added["added"][0]["id"]

    again = _payload(
        await nc_mcp_client.call_tool(
            "nc_pantry_add_items", {**where, "items": [{"name": "Milk"}]}
        )
    )
    assert (again["added"], [i["id"] for i in again["skipped"]]) == ([], [milk_id])

    checked = _payload(
        await nc_mcp_client.call_tool(
            "nc_pantry_check_items", {**where, "item_ids": [milk_id]}
        )
    )
    assert checked["items"][0]["done"] is True

    pending = _payload(await nc_mcp_client.call_tool("nc_pantry_get_items", where))
    assert [i["name"] for i in pending["items"]] == ["eggs"]

    reopened = _payload(
        await nc_mcp_client.call_tool(
            "nc_pantry_add_items", {**where, "items": [{"name": "milk"}]}
        )
    )
    assert [i["id"] for i in reopened["reopened"]] == [milk_id]

    removed = _payload(
        await nc_mcp_client.call_tool(
            "nc_pantry_remove_items", {"house": str(house_id), "item_ids": [milk_id]}
        )
    )
    assert removed["removed_ids"] == [milk_id]


async def test_mcp_pantry_unknown_checklist_lists_the_candidates(
    nc_mcp_client: ClientSession, pantry_list
):
    house_id, list_name = pantry_list

    result = await nc_mcp_client.call_tool(
        "nc_pantry_get_items", {"house": str(house_id), "checklist": "no such list"}
    )

    assert result.is_error is True
    assert list_name in result.content[0].text
