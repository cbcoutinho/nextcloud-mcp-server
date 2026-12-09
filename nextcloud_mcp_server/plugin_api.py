"""The server's public surface for plugins (see :mod:`nextcloud_mcp_server.plugins`).

A plugin imports from ``nextcloud_mcp_server`` only through this module; every
other module is internal and may change in any release. A name here changes only
with a ``BREAKING CHANGE`` entry in the CHANGELOG.

Importing this module is cheap: the names in ``_LAZY`` import the module that
defines them (some need the ``semantic`` extra, or the app) on first use, so a
plugin's entry-point module can import ``plugin_api`` at module level. Import
the heavy names inside ``register_tools`` / ``routes`` code, as
``sar_plugin.py`` does.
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
    # signatures. Free at runtime.
    pass

_ACCESS_FILTER = "search.access_filter"
_GATEWAY = "providers.gateway"

# name -> (module, attribute). A public name may alias a private function
# (sanitize_error_for_client, page_image_coverage) on purpose: the public name
# is the stable one, so keep the alias when the internal is renamed.
_LAZY: dict[str, tuple[str, str]] = {
    # MCP tools
    "get_client": ("context", "get_client"),
    "require_scopes": ("auth", "require_scopes"),
    "instrument_tool": ("observability.metrics", "instrument_tool"),
    "SemanticSearchResponse": ("models.semantic", "SemanticSearchResponse"),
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
