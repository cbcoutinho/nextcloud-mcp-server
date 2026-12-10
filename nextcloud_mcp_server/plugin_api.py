"""The server's public surface for plugins (see :mod:`nextcloud_mcp_server.plugins`).

A plugin imports from ``nextcloud_mcp_server`` only through this module; every
other module is internal and may change in any release. A name here changes only
with a ``BREAKING CHANGE`` entry in the CHANGELOG.

Importing this module is cheap: the names in ``_LAZY`` import the module that
defines them (some need the ``semantic`` extra, or the app) on first use, so a
plugin's entry-point module can import ``plugin_api`` at module level. Import
the heavy names inside ``register_tools`` / ``routes`` code, as
``plugins/sar`` does.
"""

from importlib import import_module
from typing import TYPE_CHECKING, Any

from nextcloud_client import NextcloudClient
from nextcloud_client.webdav import like_predicate

from nextcloud_mcp_server.config import Settings, get_settings, plugin_setting
from nextcloud_mcp_server.features import gateway_v1_url
from nextcloud_mcp_server.models.base import BaseResponse
from nextcloud_mcp_server.plugins import Plugin

if TYPE_CHECKING:
    # The lazy names below, for type checkers: plugin call sites keep their
    # signatures. Free at runtime. ``import x as x`` marks each as a re-export,
    # so ruff keeps it; test_plugin_api checks this block matches ``_LAZY``.
    # Renaming aliases are not re-exports to ruff, hence the noqa.
    from nextcloud_mcp_server.api.management import (
        _sanitize_error_for_client as sanitize_error_for_client,  # noqa: F401
    )
    from nextcloud_mcp_server.api.management import authenticate as authenticate
    from nextcloud_mcp_server.api.visualization import unified_search as unified_search
    from nextcloud_mcp_server.app import background_task_group as background_task_group
    from nextcloud_mcp_server.apps import Launch as Launch
    from nextcloud_mcp_server.apps import app_tool as app_tool
    from nextcloud_mcp_server.apps import inline_shared as inline_shared
    from nextcloud_mcp_server.apps import register_view as register_view
    from nextcloud_mcp_server.apps.document_viewer.tools import (
        _resolve as resolve_file,  # noqa: F401
    )
    from nextcloud_mcp_server.apps.document_viewer.tools import (
        inline_pdfjs as inline_pdfjs,
    )
    from nextcloud_mcp_server.apps.document_viewer.tools import (
        open_document as open_document,
    )
    from nextcloud_mcp_server.apps.document_viewer.tools import (
        read_document_bytes as read_document_bytes,
    )
    from nextcloud_mcp_server.apps.document_viewer.tools import (
        read_document_chunks as read_document_chunks,
    )
    from nextcloud_mcp_server.apps.document_viewer.tools import (
        read_document_text as read_document_text,
    )
    from nextcloud_mcp_server.auth import check_scopes as check_scopes
    from nextcloud_mcp_server.auth import require_scopes as require_scopes
    from nextcloud_mcp_server.baskets.models import Basket as Basket
    from nextcloud_mcp_server.baskets.workflow import DataField as DataField
    from nextcloud_mcp_server.baskets.workflow import Processor as Processor
    from nextcloud_mcp_server.baskets.workflow import RunReport as RunReport
    from nextcloud_mcp_server.baskets.workflow import State as State
    from nextcloud_mcp_server.baskets.workflow import Transition as Transition
    from nextcloud_mcp_server.baskets.workflow import Workflow as Workflow
    from nextcloud_mcp_server.baskets.workflow import (
        register_processor as register_processor,
    )
    from nextcloud_mcp_server.baskets.workflow import (
        register_workflow as register_workflow,
    )
    from nextcloud_mcp_server.context import get_client as get_client
    from nextcloud_mcp_server.document_processors._native_locks import (
        pymupdf_serialized as pymupdf_serialized,
    )
    from nextcloud_mcp_server.document_processors.classifier import (
        _page_image_coverage as page_image_coverage,  # noqa: F401
    )
    from nextcloud_mcp_server.models.semantic import (
        SemanticSearchResponse as SemanticSearchResponse,
    )
    from nextcloud_mcp_server.observability.metrics import (
        instrument_tool as instrument_tool,
    )
    from nextcloud_mcp_server.providers.gateway import TokenProvider as TokenProvider
    from nextcloud_mcp_server.providers.gateway import (
        build_gateway_token_provider as build_gateway_token_provider,
    )
    from nextcloud_mcp_server.search.access_filter import (
        MAX_PATH_PREFIXES as MAX_PATH_PREFIXES,
    )
    from nextcloud_mcp_server.search.access_filter import (
        list_accessible_owners as list_accessible_owners,
    )
    from nextcloud_mcp_server.search.access_filter import (
        normalize_path_prefixes as normalize_path_prefixes,
    )
    from nextcloud_mcp_server.search.context import indexed_chunks as indexed_chunks
    from nextcloud_mcp_server.server.semantic import (
        nc_semantic_search as semantic_search,  # noqa: F401
    )
    from nextcloud_mcp_server.vector.oauth_sync import (
        NotProvisionedError as NotProvisionedError,
    )
    from nextcloud_mcp_server.vector.oauth_sync import (
        resolve_background_client as resolve_background_client,
    )

_ACCESS_FILTER = "search.access_filter"
_GATEWAY = "providers.gateway"
_VIEWER = "apps.document_viewer.tools"

# name -> (module, attribute). A public name may alias a private function
# (sanitize_error_for_client, page_image_coverage) on purpose: the public name
# is the stable one, so keep the alias when the internal is renamed.
_LAZY: dict[str, tuple[str, str]] = {
    # MCP tools
    "get_client": ("context", "get_client"),
    "require_scopes": ("auth", "require_scopes"),
    "instrument_tool": ("observability.metrics", "instrument_tool"),
    "SemanticSearchResponse": ("models.semantic", "SemanticSearchResponse"),
    # MCP App views (ADR-043, ADR-044 §1): a plugin's UI. inline_shared inlines
    # core's _shared/ scripts (bridge.js, markdown.js); inline_pdfjs the vendored
    # pdf.js (needs the semantic extra, like the document viewer).
    "register_view": ("apps", "register_view"),
    "app_tool": ("apps", "app_tool"),
    "Launch": ("apps", "Launch"),
    "inline_shared": ("apps", "inline_shared"),
    "inline_pdfjs": (_VIEWER, "inline_pdfjs"),
    # The document viewer's reading tools, for a plugin view that reads documents
    # (bind them to the view with app_tool), and its access-checked file lookup.
    "open_document": (_VIEWER, "open_document"),
    "read_document_chunks": (_VIEWER, "read_document_chunks"),
    "read_document_bytes": (_VIEWER, "read_document_bytes"),
    "read_document_text": (_VIEWER, "read_document_text"),
    "resolve_file": (_VIEWER, "_resolve"),
    "check_scopes": ("auth", "check_scopes"),
    # Basket workflows (POC): a plugin adds its own workflow and processors
    "DataField": ("baskets.workflow", "DataField"),
    "Processor": ("baskets.workflow", "Processor"),
    "RunReport": ("baskets.workflow", "RunReport"),
    "State": ("baskets.workflow", "State"),
    "Transition": ("baskets.workflow", "Transition"),
    "Workflow": ("baskets.workflow", "Workflow"),
    "register_processor": ("baskets.workflow", "register_processor"),
    "register_workflow": ("baskets.workflow", "register_workflow"),
    "Basket": ("baskets.models", "Basket"),
    # HTTP routes
    "authenticate": ("api.management", "authenticate"),
    "sanitize_error_for_client": ("api.management", "_sanitize_error_for_client"),
    # Background work, outliving the request
    "background_task_group": ("app", "background_task_group"),
    "resolve_background_client": ("vector.oauth_sync", "resolve_background_client"),
    "NotProvisionedError": ("vector.oauth_sync", "NotProvisionedError"),
    # Embedding gateway
    "TokenProvider": (_GATEWAY, "TokenProvider"),
    "build_gateway_token_provider": (_GATEWAY, "build_gateway_token_provider"),
    # PDFs: pymupdf is not thread-safe, so every caller shares the core's lock
    "pymupdf_serialized": (
        "document_processors._native_locks",
        "pymupdf_serialized",
    ),
    "page_image_coverage": ("document_processors.classifier", "_page_image_coverage"),
    # Semantic search and the index (need the semantic extra)
    "semantic_search": ("server.semantic", "nc_semantic_search"),
    "unified_search": ("api.visualization", "unified_search"),
    "indexed_chunks": ("search.context", "indexed_chunks"),
    "list_accessible_owners": (_ACCESS_FILTER, "list_accessible_owners"),
    "normalize_path_prefixes": (_ACCESS_FILTER, "normalize_path_prefixes"),
    "MAX_PATH_PREFIXES": (_ACCESS_FILTER, "MAX_PATH_PREFIXES"),
}

__all__ = [
    "BaseResponse",
    "NextcloudClient",
    "Plugin",
    "Settings",
    "gateway_v1_url",
    "get_settings",
    "like_predicate",
    "plugin_setting",
    *_LAZY,
]


def __getattr__(name: str) -> Any:
    try:
        module, attr = _LAZY[name]
    except KeyError:
        raise AttributeError(f"module {__name__!r} has no attribute {name!r}") from None
    return getattr(import_module(f"nextcloud_mcp_server.{module}"), attr)
