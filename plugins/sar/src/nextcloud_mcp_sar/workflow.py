"""The SAR workflow on core baskets (POC): a SAR case as a basket whose
states follow a subject access request, with the ADR-040 redacted export as
its ``sar_redact`` processor."""

from datetime import datetime, timezone
from typing import Any

from nextcloud_mcp_sar.export import _write_status, archive_paths, run_export
from nextcloud_mcp_sar.models import SarExportStatus, SarItem
from nextcloud_mcp_sar.redaction import get_ner_client
from nextcloud_mcp_server.plugin_api import (
    Basket,
    DataField,
    NextcloudClient,
    Processor,
    RunReport,
    State,
    Transition,
    Workflow,
    get_settings,
    register_processor,
    register_workflow,
)


async def _redact(
    nc: NextcloudClient, basket: Basket, options: dict[str, Any], report: RunReport
) -> dict[str, Any]:
    # shortcut: assumes the basket lives in /Baskets/<name>; pass the basket's
    # path to processors once baskets can live in shared folders.
    folder = f"/Baskets/{basket.name}/exports"
    await nc.webdav.create_directory(folder)
    name = f"{basket.name}-v{len(basket.runs)}"
    archive_path, status_path = archive_paths(folder, name)
    now = datetime.now(timezone.utc).isoformat()
    status = SarExportStatus(
        state="running",
        archive_path=archive_path,
        status_path=status_path,
        total=len(basket.items),
        processed=0,
        failed=0,
        started_at=now,
        updated_at=now,
    )
    await _write_status(nc, status, create=True)
    items = [SarItem(doc_type=i.doc_type, doc_id=i.doc_id) for i in basket.items]
    ner = await get_ner_client(get_settings())
    keep = list(basket.data.get("subject") or [])
    await run_export(nc, ner, status, name, keep, items, list(basket.queries))
    failed = {(f.doc_type, f.doc_id): f.error for f in status.failed_items}
    for i in basket.items:
        error = failed.get((i.doc_type, i.doc_id))
        report.item(i.doc_type, i.doc_id, "failed" if error else "ok", error or "")
    return {
        "archive_path": archive_path,
        "documents": len(items) - len(failed),
        "failed": len(failed),
    }


SAR_REDACT = Processor(id="sar_redact", title="Redacted export", run=_redact)

SAR = Workflow(
    id="sar",
    title="Subject access request",
    description=(
        "Find everything held about a person, review it, then export one "
        "archive with every third party redacted."
    ),
    states=(
        State("collecting", "Collecting", editable=True),
        State("review", "In review", editable=True),
        State("redacting", "Redacting"),
        State("audit", "Ready for audit"),
        State("disclosed", "Disclosed", final=True),
        State("withdrawn", "Withdrawn", final=True),
    ),
    initial="collecting",
    transitions=(
        Transition("submit", "Send for review", ("collecting",), "review"),
        Transition("back", "Back to collecting", ("review",), "collecting"),
        Transition(
            "redact",
            "Redact and export",
            ("review",),
            "audit",
            processor="sar_redact",
            running="redacting",
            confirm="Builds a redacted archive of every item. "
            "The basket is locked while it runs.",
        ),
        Transition("rework", "Reopen for changes", ("audit",), "review"),
        Transition(
            "disclose",
            "Mark as disclosed",
            ("audit",),
            "disclosed",
            confirm="The archive was sent to the subject. This is final.",
        ),
        Transition(
            "withdraw",
            "Withdraw",
            ("collecting", "review"),
            "withdrawn",
            confirm="The request is withdrawn. This is final.",
        ),
    ),
    fields=(
        DataField(
            "subject",
            "Subject",
            kind="list",
            required=True,
            help="The person's names, emails and other identifiers, one per "
            "line: kept, while every other person is redacted.",
        ),
    ),
)


def register() -> None:
    register_processor(SAR_REDACT)
    register_workflow(SAR)
