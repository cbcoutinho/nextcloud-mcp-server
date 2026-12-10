"""SAR case export (ADR-040), an in-repo plugin (ADR-044 §6).

Everything the server knows about SAR comes through this object, including
its scopes and settings.
Imports nothing heavy at module level — the SAR modules need the ``semantic``
extra and are imported only once the plugin is available.
"""

from functools import cache
from typing import Any

from mcp.server.mcpserver import MCPServer
from pydantic import BaseModel
from starlette.routing import BaseRoute, Route

from nextcloud_mcp_server.plugin_api import Plugin, gateway_v1_url, plugin_setting


class SarSettings(BaseModel):
    """SAR's own settings, from ``SAR_ENABLED`` (env or settings file). Name
    detection's (``NER_MODEL``, ...) belong to redaction, which core's
    document viewer shares."""

    # Off by default: a deployment opts in, since only some need it. Also
    # requires vector sync and EMBEDDING_GATEWAY_URL (names are detected by the
    # gateway's ``POST /v1/ner``).
    sar_enabled: bool = False


@cache
def sar_settings() -> SarSettings:
    """SAR's settings, read and validated once per process."""
    values = {name: plugin_setting(name.upper()) for name in SarSettings.model_fields}
    return SarSettings.model_validate(
        {k: v for k, v in values.items() if v is not None}
    )


def sar_available(settings: Any) -> bool:
    """Whether SAR cases are served (ADR-040): the deployment opted in with
    ``SAR_ENABLED``, and has what they need (the index to search and read, and
    the embedding gateway to detect names).

    Raises:
        ValueError: SAR is enabled without them, or its settings are invalid.
            Opting in without either would advertise nothing and look like the
            feature is broken, so startup fails instead.
    """
    if not sar_settings().sar_enabled:
        return False
    if not (settings.vector_sync_enabled and gateway_v1_url(settings)):
        raise ValueError(
            "SAR_ENABLED requires semantic search (ENABLE_SEMANTIC_SEARCH) and "
            "EMBEDDING_GATEWAY_URL (names are detected through its /v1/ner)"
        )
    return True


def _register_tools(mcp: MCPServer) -> None:
    from nextcloud_mcp_sar.tools import configure_sar_tools  # noqa: PLC0415

    configure_sar_tools(mcp)
    from nextcloud_mcp_sar.workflow import register  # noqa: PLC0415

    register()  # the sar basket workflow (POC)


def _views() -> None:
    from nextcloud_mcp_sar.redaction_view import register  # noqa: PLC0415

    register()


def _routes() -> list[BaseRoute]:
    from nextcloud_mcp_sar.api import (  # noqa: PLC0415
        change_sar_case_items,
        create_sar_case,
        export_sar_case,
        get_sar_case,
        list_sar_cases,
        search_sar_case,
        update_sar_case,
    )

    cases = "/api/v1/sar/cases"
    case = cases + "/{case_id:int}"
    return [
        Route(cases, create_sar_case, methods=["POST"]),
        Route(cases, list_sar_cases, methods=["GET"]),
        Route(case, get_sar_case, methods=["GET"]),
        Route(case, update_sar_case, methods=["PATCH"]),
        Route(case + "/items", change_sar_case_items, methods=["POST"]),
        Route(case + "/exports", export_sar_case, methods=["POST"]),
        Route(case + "/search", search_sar_case, methods=["POST"]),
    ]


plugin = Plugin(
    name="sar",
    available=sar_available,
    register_tools=_register_tools,
    views=_views,
    routes=_routes,
    # Reading cases, and changing them, searching for them and exporting
    # redacted archives. Their own scopes because exporting personal data about
    # someone is a distinct grant from reading files.
    scopes=frozenset({"sar.read", "sar.write"}),
)
