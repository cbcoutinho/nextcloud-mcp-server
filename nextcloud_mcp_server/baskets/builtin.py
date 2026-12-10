"""The core workflow every deployment has: collect, tag, close."""

import logging
from typing import Any

from httpx2 import HTTPStatusError
from nextcloud_client import NextcloudClient

from nextcloud_mcp_server.baskets.models import Basket
from nextcloud_mcp_server.baskets.workflow import (
    DataField,
    Processor,
    RunReport,
    State,
    Transition,
    Workflow,
    register_processor,
    register_workflow,
)

logger = logging.getLogger(__name__)


async def _tag(
    nc: NextcloudClient, basket: Basket, options: dict[str, Any], report: RunReport
) -> dict[str, Any]:
    tag = await nc.webdav.get_or_create_tag(options["tag"])
    for item in basket.items:
        if item.doc_type != "file":
            report.item(item.doc_type, item.doc_id, "skipped", "not a file")
            continue
        try:
            await nc.webdav.assign_tag_to_file(int(item.doc_id), int(tag["id"]))
            report.item(item.doc_type, item.doc_id, "ok")
        except (HTTPStatusError, ValueError) as e:
            logger.warning("Could not tag file %s: %s", item.doc_id, e)
            report.item(item.doc_type, item.doc_id, "failed", "could not be tagged")
    return {"tag": options["tag"], "tag_id": tag["id"]}


TAG = Processor(
    id="tag",
    title="Tag files",
    run=_tag,
    item_types=frozenset({"file"}),
    options=(DataField("tag", "Tag", required=True, help="Created if it is missing"),),
)

BASKET = Workflow(
    id="basket",
    title="Basket",
    description="Collect documents from searches, then tag them all at once.",
    states=(
        State("open", "Collecting", editable=True),
        State("tagging", "Tagging"),
        State("done", "Done"),
        State("closed", "Closed", final=True),
    ),
    initial="open",
    transitions=(
        Transition(
            "tag",
            "Tag all files",
            ("open",),
            "done",
            processor="tag",
            running="tagging",
        ),
        Transition("reopen", "Reopen", ("done",), "open"),
        Transition(
            "close",
            "Close",
            ("open", "done"),
            "closed",
            confirm="A closed basket cannot be reopened.",
        ),
    ),
)


def register_builtin() -> None:
    register_processor(TAG)
    register_workflow(BASKET)
