"""The plugin API is the only way into the server for a plugin.

SAR is the in-tree plugin that has to stay extractable into its own
distribution (Deck #1386): it may import its own modules and
``nextcloud_mcp_server.plugin_api``, nothing else from the server.
"""

import ast
from importlib import import_module
from importlib.util import find_spec, resolve_name
from pathlib import Path

import pytest

from nextcloud_mcp_server import plugin_api

pytestmark = pytest.mark.unit


SAR_MODULES = {
    "nextcloud_mcp_sar",
    "nextcloud_mcp_sar.api",
    "nextcloud_mcp_sar.case",
    "nextcloud_mcp_sar.export",
    "nextcloud_mcp_sar.models",
    "nextcloud_mcp_sar.redaction_view",
    "nextcloud_mcp_sar.tools",
}
# Core's redaction, which the SAR plugin shares with the document viewer. It
# leaves core with the redaction viewer (ADR-044 §7), so it too reaches the
# server only through plugin_api.
REDACTION_MODULES = {
    "nextcloud_mcp_server.providers.ner",
    "nextcloud_mcp_server.redaction",
    "nextcloud_mcp_server.redaction.pdf",
    "nextcloud_mcp_server.redaction.settings",
}


def _imports(module: str) -> set[str]:
    spec = find_spec(module)
    assert spec and spec.origin, module
    # A package's relative imports resolve against itself.
    package = module if spec.submodule_search_locations else module.rpartition(".")[0]
    found: set[str] = set()
    for node in ast.walk(ast.parse(Path(spec.origin).read_text())):
        if isinstance(node, ast.Import):
            found |= {alias.name for alias in node.names}
        elif isinstance(node, ast.ImportFrom):
            found.add(resolve_name("." * node.level + (node.module or ""), package))
    return found


@pytest.mark.parametrize("module", sorted(SAR_MODULES | REDACTION_MODULES))
def test_sar_reaches_the_server_only_through_plugin_api(module):
    # shortcut: SAR still imports core's redaction; drop REDACTION_MODULES from
    # allowed when redaction moves into the plugin.
    allowed = REDACTION_MODULES | {"nextcloud_mcp_server.plugin_api"}
    if module == "nextcloud_mcp_sar.redaction_view":
        # shortcut: re-registers core's viewer until redaction moves here.
        allowed |= {
            "nextcloud_mcp_server.apps",
            "nextcloud_mcp_server.apps.document_viewer",
        }
    internal = {
        m
        for m in _imports(module)
        if m.split(".")[0] == "nextcloud_mcp_server" and m not in allowed
    }
    assert not internal, (
        f"{module} imports server internals {sorted(internal)}: add what it "
        "needs to nextcloud_mcp_server.plugin_api instead"
    )


def test_core_redaction_does_not_import_the_sar_plugin():
    for module in REDACTION_MODULES:
        assert not {m for m in _imports(module) if m.startswith("nextcloud_mcp_sar")}


@pytest.mark.parametrize("name", plugin_api.__all__)
def test_every_plugin_api_name_resolves(name):
    assert getattr(plugin_api, name) is not None


@pytest.mark.parametrize("name", sorted(plugin_api._LAZY))
def test_a_lazy_name_is_the_object_it_aliases(name):
    module, attr = plugin_api._LAZY[name]
    target = import_module(f"nextcloud_mcp_server.{module}")
    assert getattr(plugin_api, name) is getattr(target, attr)


def test_type_checking_imports_match_the_lazy_names():
    """Every lazy name is typed for plugin authors: the ``TYPE_CHECKING``
    block imports each one, as the same module attribute ``_LAZY`` maps it to."""
    tree = ast.parse(Path(plugin_api.__file__).read_text())
    block = next(
        node
        for node in tree.body
        if isinstance(node, ast.If) and ast.unparse(node.test) == "TYPE_CHECKING"
    )
    typed = {
        alias.asname or alias.name: (
            node.module.removeprefix("nextcloud_mcp_server."),
            alias.name,
        )
        for node in block.body
        if isinstance(node, ast.ImportFrom) and node.module
        for alias in node.names
    }
    assert typed == plugin_api._LAZY


def test_unknown_names_raise_attribute_error():
    with pytest.raises(AttributeError, match="no_such_name"):
        plugin_api.no_such_name  # noqa: B018


# The stable surface (ADR-044 §5). Removing or renaming a name is a
# BREAKING CHANGE: update this set only together with a `BREAKING CHANGE:`
# footer. Adding one is fine.
EXPORTED = {
    "BaseResponse",
    "Launch",
    "MAX_PATH_PREFIXES",
    "NextcloudClient",
    "NotProvisionedError",
    "Plugin",
    "SemanticSearchResponse",
    "Settings",
    "TokenProvider",
    "app_tool",
    "authenticate",
    "background_task_group",
    "build_gateway_token_provider",
    "gateway_v1_url",
    "get_client",
    "get_settings",
    "indexed_chunks",
    "inline_pdfjs",
    "inline_shared",
    "instrument_tool",
    "like_predicate",
    "list_accessible_owners",
    "normalize_path_prefixes",
    "page_image_coverage",
    "plugin_setting",
    "pymupdf_serialized",
    "register_view",
    "require_scopes",
    "resolve_background_client",
    "sanitize_error_for_client",
    "semantic_search",
    "unified_search",
}


def test_no_exported_name_disappears():
    """An accidental removal from plugin_api fails CI (ADR-044 §5)."""
    missing = EXPORTED - set(plugin_api.__all__)
    assert not missing, (
        f"plugin_api no longer exports {sorted(missing)}: a BREAKING CHANGE "
        "for plugins. Restore them, or update EXPORTED with a BREAKING CHANGE: "
        "footer."
    )
