"""SAR's redaction viewer, ``ui://sar/redaction-viewer.html`` (ADR-044 §7).

A host offers it on PDFs (``file_action``) beside core's read-only "Open":
the same viewer, with name detection, staged redactions, preview and saving a
redacted copy, under this plugin's names and scopes.

shortcut: re-registers core's document viewer and its tools under this view
until redaction moves into the plugin (Deck #2261 part 2b); then this module
owns the viewer's HTML and the tools' code, and the imports below go.
"""

from dataclasses import replace

from nextcloud_mcp_server.apps import _VIEWS
from nextcloud_mcp_server.apps.document_viewer import tools as viewer
from nextcloud_mcp_server.plugin_api import Launch, register_view

VIEW_URI = "ui://sar/redaction-viewer.html"

# Core's viewer tool → this view's name and title. Every tool the viewer page
# calls must be bound to this view: hosts relay a view's calls only to its own
# tools.
TOOLS = {
    "open_document": ("sar_open_redaction", "Open for Redaction"),
    "read_document_chunks": ("sar_read_document_chunks", None),
    "read_document_bytes": ("sar_read_document_bytes", None),
    "read_document_text": ("sar_read_document_text", None),
    "detect_personal_data": ("sar_detect_personal_data", None),
    "preview_changes": ("sar_preview_changes", None),
    "apply_changes": ("sar_apply_changes", None),
}

LAUNCH = Launch(
    placement="file_action",
    label="Redact",
    icon="shield-lock-outline",
    applies_to={"mime_types": ["application/pdf"]},
)


def _html() -> str:
    """Core's viewer page, calling this view's tools."""
    html = viewer._viewer_html()
    for core, (name, _title) in TOOLS.items():
        call = f'callTool("{core}"'
        if call not in html:
            raise RuntimeError(f"the document viewer no longer calls {core}")
        html = html.replace(call, f'callTool("{name}"')
    return html


def register() -> None:
    """Register the view and its tools; called from the plugin's views hook."""
    core = {t.name: t for t in _VIEWS[viewer.VIEWER_URI].tools}
    missing = TOOLS.keys() - core.keys()
    if missing:
        raise RuntimeError(f"the document viewer no longer has {sorted(missing)}")
    view = register_view(
        VIEW_URI,
        _html,
        title="Redaction viewer",
        csp=_VIEWS[viewer.VIEWER_URI].csp,
    )
    for source, (name, title) in TOOLS.items():
        tool = core[source]
        kwargs = {**tool.kwargs, "name": name}
        if title:
            kwargs["title"] = title
        launch = LAUNCH if source == "open_document" else None
        _VIEWS[view].tools.append(replace(tool, kwargs=kwargs, launch=launch))
