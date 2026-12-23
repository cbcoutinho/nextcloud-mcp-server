"""``nextcloud-mcp/launch`` on core's launch tools, as a real client lists them
(ADR-044 §3). Astrolabe finds a view's launch tool from this key."""

import pytest
from mcp import ClientSession

pytestmark = pytest.mark.integration

LAUNCH = "nextcloud-mcp/launch"


async def test_core_launch_tools_publish_their_placement(nc_mcp_client: ClientSession):
    tools = {t.name: t for t in (await nc_mcp_client.list_tools()).tools}

    document = (tools["open_document"].meta or {})[LAUNCH]
    assert document["placement"] == "file_action"
    assert document["label"] and document["icon"]

    record = (tools["open_record"].meta or {})[LAUNCH]
    assert record["placement"] == "record_action"
    assert {"note", "deck_card"} <= set(record["applies_to"]["doc_types"])

    # Only launch tools are entry points: no other listed tool carries the key.
    # The compose stack also enables the example plugin, whose page has its own
    # launch tool; its view-callable ``example_ping`` must not carry the key.
    launch = {n for n, t in tools.items() if LAUNCH in (t.meta or {})}
    assert launch - {"example_home"} == {"open_document", "open_record"}
    if "example_home" in tools:
        assert (tools["example_home"].meta or {})[LAUNCH]["placement"] == "navigation"
