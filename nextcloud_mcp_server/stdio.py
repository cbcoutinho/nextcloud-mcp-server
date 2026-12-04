"""Lightweight stdio transport for the Nextcloud MCP server.

Provides a minimal MCPServer instance suitable for ``mcp.run(transport="stdio")``.
Only single-user BasicAuth mode is supported.  Background sync, semantic search,
OAuth, and the observability *plumbing* — the Prometheus HTTP endpoint and the
OTel tracing setup — are deliberately excluded; the per-tool-call logging and
metrics are wired in, mirroring ``app.py``, since they cost nothing here.
"""

from __future__ import annotations

import logging
from collections.abc import AsyncGenerator
from contextlib import asynccontextmanager
from dataclasses import dataclass

from mcp.server.mcpserver import MCPServer
from nextcloud_client import NextcloudClient

from nextcloud_mcp_server.config import get_settings
from nextcloud_mcp_server.config_validators import AuthMode, validate_configuration
from nextcloud_mcp_server.context import BasicAuthLifespanContext
from nextcloud_mcp_server.errors import NextcloudMCPServer
from nextcloud_mcp_server.http import nextcloud_client_from_env
from nextcloud_mcp_server.observability.metrics import instrument_call_tool_outcomes
from nextcloud_mcp_server.server import (
    AVAILABLE_APPS,
    configure_app_tools,
    configure_capabilities_resource,
)
from nextcloud_mcp_server.server.disabled_tools import remove_disabled_tools
from nextcloud_mcp_server.server.tag_exclusion import log_allowlist_mode

logger = logging.getLogger(__name__)


@dataclass
class StdioContext(BasicAuthLifespanContext):
    """Minimal lifespan context for stdio transport.

    Implements :class:`~nextcloud_mcp_server.context.BasicAuthLifespanContext`
    so that :func:`~nextcloud_mcp_server.context.get_client` recognises it
    as a single-user BasicAuth context.
    """

    client: NextcloudClient


@asynccontextmanager
async def stdio_lifespan(server: MCPServer) -> AsyncGenerator[StdioContext]:
    """Create and tear down a single :class:`NextcloudClient`."""
    logger.info("Starting MCP server in stdio mode (single-user BasicAuth)")
    client = nextcloud_client_from_env()
    try:
        yield StdioContext(client=client)
    finally:
        await client.close()
        logger.info("stdio session shut down")


def get_stdio_mcp(enabled_apps: list[str] | None = None) -> MCPServer:
    """Return a :class:`MCPServer` instance configured for stdio transport.

    Parameters
    ----------
    enabled_apps:
        Whitelist of Nextcloud app names to register.  ``None`` means all.

    Raises
    ------
    ValueError
        If the current configuration is not single-user BasicAuth.
    """
    settings = get_settings()
    mode, config_errors = validate_configuration(settings)

    if config_errors:
        raise ValueError(
            f"Configuration validation failed for {mode.value} mode:\n"
            + "\n".join(f"  - {err}" for err in config_errors)
        )

    if mode != AuthMode.SINGLE_USER_BASIC:
        raise ValueError(
            f"stdio transport only supports single-user BasicAuth mode, "
            f"but detected {mode.value}. Set NEXTCLOUD_HOST, NEXTCLOUD_USERNAME, "
            f"and NEXTCLOUD_PASSWORD."
        )

    mcp = NextcloudMCPServer("Nextcloud MCP", lifespan=stdio_lifespan)

    configure_capabilities_resource(mcp)

    # --- tool registration ---
    if enabled_apps is None:
        enabled_apps = list(AVAILABLE_APPS.keys())

    for app_name in enabled_apps:
        if app_name in AVAILABLE_APPS:
            logger.info("Configuring %s tools", app_name)
            configure_app_tools(mcp, app_name)
        else:
            logger.warning(
                "Unknown app: %s. Available apps: %s",
                app_name,
                list(AVAILABLE_APPS.keys()),
            )

    # After the last registration, as in app.py.
    remove_disabled_tools(mcp, settings.mcp_disabled_tools)
    log_allowlist_mode()

    # Mirrors app.py: the per-tool-call log line, the client-fleet metrics and
    # the delivery-outcome counter all hang off this wrapper, so the stdio
    # server is otherwise invisible.
    instrument_call_tool_outcomes(mcp)

    return mcp
