"""The SAR workflow: a request as a core basket whose
states follow a subject access request, with the ADR-040 redacted export as
its ``sar_redact`` processor."""

from typing import Any

from nextcloud_mcp_sar.export import (
    ExportError,
    archive_path,
    run_export,
)
from nextcloud_mcp_sar.models import SarExport, SarItem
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
    WorkflowError,
    get_settings,
    register_processor,
    register_workflow,
)

WORKFLOW = "sar"
ROOT = "/Subject access requests"  # one folder per request, for its archives


async def _redact(
    nc: NextcloudClient, basket: Basket, options: dict[str, Any], report: RunReport
) -> dict[str, Any]:
    name = f"{basket.name}-v{len(basket.runs)}"
    export = SarExport(archive_path=archive_path(basket.folder, name))
    report.progress = lambda: export.processed
    items = [
        SarItem(doc_type=i.doc_type, doc_id=i.doc_id, **i.data) for i in basket.items
    ]
    try:
        await run_export(
            nc,
            await get_ner_client(get_settings()),
            export,
            name,
            list(basket.data.get("subject") or []),
            items,
            list(basket.queries),
            cancelled=lambda: report.cancelled,
        )
    except ExportError as e:
        raise WorkflowError(str(e)) from e
    failed = {(f.doc_type, f.doc_id): f.error for f in export.failed_items}
    for i in basket.items:
        error = failed.get((i.doc_type, i.doc_id))
        report.item(i.doc_type, i.doc_id, "failed" if error else "ok", error or "")
    return {
        "archive_path": export.archive_path,
        "documents": len(items) - len(failed),
        "failed": len(failed),
        "rendering": export.rendering and export.rendering.model_dump(),
    }


SAR_REDACT = Processor(id="sar_redact", title="Redacted export", run=_redact)

SAR = Workflow(
    id=WORKFLOW,
    folder=ROOT,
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
            "The request is locked while it runs.",
        ),
        Transition("rework", "Reopen for changes", ("audit",), "review"),
        Transition(
            "disclose",
            "Mark as disclosed",
            ("audit",),
            "disclosed",
            confirm="The archive was sent to the subject. This is final.",
            needs_clean_run=True,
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
