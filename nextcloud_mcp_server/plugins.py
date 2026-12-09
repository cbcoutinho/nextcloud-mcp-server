"""Plugins: optional features that register into the server via entry points.

A plugin is a :class:`Plugin` instance published under the
``nextcloud_mcp_server.plugins`` entry-point group by any installed
distribution, such as ``plugins/sar`` in this repository::

    [project.entry-points."nextcloud_mcp_server.plugins"]
    sar = "nextcloud_mcp_sar:plugin"

The server loads every plugin at startup and, for each one whose
``available(settings)`` is true, registers its MCP tools, mounts its HTTP
routes and advertises its OAuth scopes. ``/api/v1/status`` reports
``<name>_available`` per installed plugin.

**The module an entry point names must be cheap to import.** It is loaded on
every start, including deployments where the plugin is unavailable or its
optional dependencies are not installed. Keep heavy imports inside
``views`` / ``register_tools`` / ``routes``, which only run when ``available``
is true — see ``plugins/sar``.

**Everything a plugin adds is namespaced by its name** (ADR-044 §2): view URIs
``ui://<name>/…``, tool names ``<name>_…`` and scopes ``<name>.…``. A name that
prefix-overlaps another plugin's or a core tool's is refused, so two sources
can never register the same tool (the SDK would silently keep the first).
Every violation fails startup, naming the plugin.

A plugin owns its OAuth scopes (``<name>.<action>``, e.g. ``sar.read``):
they join :func:`supported_scopes`, the vocabulary every grant and validation
path checks, whether or not the plugin is available. A plugin also owns its
settings, read with ``plugin_setting``; when they are invalid, ``available``
raises, which fails startup.

A plugin imports from the server only through
:mod:`nextcloud_mcp_server.plugin_api` -- the stable surface; everything else
is internal.
"""

import logging
import re
from collections.abc import Callable, Generator
from contextlib import contextmanager
from dataclasses import dataclass, field
from functools import cache
from importlib.metadata import entry_points

from mcp.server.mcpserver import MCPServer
from starlette.routing import BaseRoute

from nextcloud_mcp_server.config import Settings
from nextcloud_mcp_server.models.auth import CORE_SCOPES

logger = logging.getLogger(__name__)

ENTRY_POINT_GROUP = "nextcloud_mcp_server.plugins"

# A plugin's name becomes the ``<name>_available`` key of /api/v1/status, so it
# must be identifier-like and must not shadow a key the server already reports.
_NAME = re.compile(r"[a-z][a-z0-9_]*")
_RESERVED_NAMES = frozenset({"rerank"})
_SCOPE = re.compile(r"[a-z][a-z0-9_]*\.[a-z][a-z0-9_]*")


def _no_routes() -> list[BaseRoute]:
    return []


def _no_views() -> None:
    return None


@dataclass(frozen=True)
class Plugin:
    """An optional feature. ``name`` is lowercase ``[a-z][a-z0-9_]*`` and unique
    across installed plugins."""

    name: str
    available: Callable[[Settings], bool]
    """Whether the feature is configured and usable, from settings alone. Raises
    ``ValueError`` when the plugin is enabled but misconfigured: it is first
    called at startup, so that fails the server rather than hiding the feature."""
    register_tools: Callable[[MCPServer], None]
    views: Callable[[], None] = _no_views
    """Registers the plugin's MCP App views and their tools, with
    ``plugin_api.register_view`` / ``app_tool``, typically by importing the
    module that declares them. Runs before the server builds its views, once
    per process, for an available plugin."""
    routes: Callable[[], list[BaseRoute]] = _no_routes
    """HTTP routes, mounted alongside the authenticated management API (so only
    in OAuth and multi-user BasicAuth-with-offline-access modes). Handlers
    authenticate requests themselves."""
    scopes: frozenset[str] = field(default_factory=frozenset)
    """The plugin's own OAuth scopes, ``<name>.<action>``. Always grantable,
    advertised via DCR only while the plugin is available."""


@cache
def load_plugins() -> tuple[Plugin, ...]:
    """Every installed plugin, loaded once per process."""
    plugins: dict[str, Plugin] = {}
    for ep in entry_points(group=ENTRY_POINT_GROUP):
        try:
            plugin = ep.load()
        except Exception as exc:
            raise RuntimeError(
                f"failed to load plugin entry point {ep.name!r} ({ep.value})"
            ) from exc
        if not isinstance(plugin, Plugin):
            raise TypeError(
                f"entry point {ep.name!r} ({ep.value}) in {ENTRY_POINT_GROUP} "
                f"is a {type(plugin).__name__}, not a Plugin"
            )
        if not _NAME.fullmatch(plugin.name) or plugin.name in _RESERVED_NAMES:
            raise ValueError(
                f"entry point {ep.name!r} ({ep.value}): invalid plugin name "
                f"{plugin.name!r}"
            )
        if plugin.name in plugins:
            raise ValueError(f"two installed plugins are named {plugin.name!r}")
        # "a" and "a_b" would both own the tool "a_b_x".
        if overlap := [n for n in plugins if _overlaps(n, plugin.name)]:
            raise ValueError(
                f"plugin {plugin.name!r}: name overlaps plugin {overlap[0]!r} "
                "(one is the other's '<name>_' prefix)"
            )
        # A plugin's scopes are its own: withholding one from DCR while the
        # plugin is unavailable must not withhold a core or another plugin's.
        taken = CORE_SCOPES.union(*(p.scopes for p in plugins.values()))
        if bad := sorted(
            s
            for s in plugin.scopes
            if s in taken
            or not _SCOPE.fullmatch(s)
            or not s.startswith(f"{plugin.name}.")
        ):
            raise ValueError(
                f"plugin {plugin.name!r}: scopes {bad} are malformed, not "
                f"'{plugin.name}.<action>', or already taken"
            )
        plugins[plugin.name] = plugin
    return tuple(plugins.values())


def _overlaps(a: str, b: str) -> bool:
    return a.startswith(f"{b}_") or b.startswith(f"{a}_")


def supported_scopes() -> frozenset[str]:
    """Every grantable scope: the server's own plus each installed plugin's."""
    return CORE_SCOPES.union(*(p.scopes for p in load_plugins()))


def available_plugins(settings: Settings) -> list[Plugin]:
    """The installed plugins that are available under ``settings``."""
    return [p for p in load_plugins() if p.available(settings)]


@contextmanager
def _blame(plugin: Plugin, step: str) -> Generator[None]:
    """Re-raise a plugin's own failure naming the plugin, as load_plugins does."""
    try:
        yield
    except Exception as exc:
        raise RuntimeError(f"plugin {plugin.name!r} failed to {step}") from exc


def check_plugins(settings: Settings) -> None:
    """Load every plugin and check its settings, logging each. Run at startup,
    so a broken or misconfigured plugin fails it."""
    for plugin in load_plugins():
        with _blame(plugin, "check its settings"):
            available = plugin.available(settings)
        logger.info("Plugin installed: %s (available: %s)", plugin.name, available)


# Plugin name -> the app tools its views registered. Views register into a
# process-wide registry, so a plugin's ``views`` runs once per process.
_VIEW_TOOLS: dict[str, frozenset[str]] = {}


def register_plugin_views(settings: Settings) -> None:
    """Run ``views`` of every available plugin, before the server builds its
    views, and check that it registered only views ``ui://<name>/…`` whose
    tools are ``<name>_…``, adding no tool to a view it doesn't own."""
    from nextcloud_mcp_server import apps  # noqa: PLC0415

    for plugin in available_plugins(settings):
        if plugin.name in _VIEW_TOOLS:
            continue
        before = {uri: len(v.tools) for uri, v in apps._VIEWS.items()}
        with _blame(plugin, "register its views"):
            plugin.views()
        new = [v for uri, v in apps._VIEWS.items() if uri not in before]
        problems = [
            f"view {v.uri!r} is not under 'ui://{plugin.name}/'"
            for v in new
            if not v.uri.startswith(f"ui://{plugin.name}/")
        ]
        problems += [
            f"added tools to view {uri!r}, which it doesn't own"
            for uri, count in before.items()
            if len(apps._VIEWS[uri].tools) != count
        ]
        tools = frozenset(t.name for v in new for t in v.tools)
        problems += [
            f"tool {name!r} does not start with '{plugin.name}_'"
            for name in sorted(tools)
            if not name.startswith(f"{plugin.name}_")
        ]
        if problems:
            raise ValueError(f"plugin {plugin.name!r}: {'; '.join(problems)}")
        for v in new:
            # A later server built with other settings must not serve the
            # views of a plugin that is unavailable there.
            v.enabled = lambda s, own=v.enabled, p=plugin: p.available(s) and own(s)
        _VIEW_TOOLS[plugin.name] = tools
        logger.info("Plugin %s: %d view(s) registered", plugin.name, len(new))


def register_plugin_tools(mcp: MCPServer, settings: Settings) -> None:
    """Register the MCP tools of every available plugin, logging the skipped
    ones. Run after core's own tools: a plugin whose ``<name>_`` prefixes a
    core tool is refused, and so is a plugin tool outside its namespace. HTTP
    transport only: the stdio server supports no plugins yet."""

    def names() -> set[str]:
        return {t.name for t in mcp._tool_manager.list_tools()}

    core = names().difference(*_VIEW_TOOLS.values())
    for plugin in load_plugins():
        prefix = f"{plugin.name}_"
        if clash := sorted(n for n in core if n.startswith(prefix)):
            raise ValueError(
                f"plugin {plugin.name!r}: '{prefix}' prefixes core tools {clash}"
            )
        if not plugin.available(settings):
            logger.info("Plugin %s: not available, skipping", plugin.name)
            continue
        logger.info("Plugin %s: registering tools", plugin.name)
        before = names()
        with _blame(plugin, "register its tools"):
            plugin.register_tools(mcp)
        if bad := sorted(n for n in names() - before if not n.startswith(prefix)):
            raise ValueError(
                f"plugin {plugin.name!r}: tools {bad} do not start with '{prefix}'"
            )


def plugin_routes(settings: Settings) -> list[BaseRoute]:
    """The HTTP routes of every available plugin."""
    routes: list[BaseRoute] = []
    for plugin in available_plugins(settings):
        with _blame(plugin, "build its routes"):
            routes += plugin.routes()
        logger.info("Plugin %s: HTTP routes enabled", plugin.name)
    return routes
