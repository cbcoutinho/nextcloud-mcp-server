"""Operator-level tool removal (``MCP_DISABLED_TOOLS``).

Scopes and ``--enable-app`` limit the tool surface per family; this removes
individual tools. A removed tool is gone from ``tools/list`` and its
``tools/call`` answers ``Unknown tool``, for every user and token, because it
is no longer registered at all. Both transports call
``remove_disabled_tools`` after their last tool registration.
"""

import logging
from collections.abc import Iterable

from mcp.server.mcpserver import MCPServer
from mcp.server.mcpserver.exceptions import ToolError

from nextcloud_mcp_server.utils.parsing import split_csv

logger = logging.getLogger(__name__)


def parse_tool_names(raw: str | Iterable[object] | None) -> list[str]:
    """Normalise the setting to unique tool names, in the order given.

    Dynaconf hands over a list for the TOML-shaped ``["a", "b"]`` and a string
    for ``a, b``; a bracketed string is accepted too. Blank entries and
    duplicates are dropped.
    """
    if raw is None:
        return []
    if isinstance(raw, str):
        text = raw.strip()
        if text.startswith("[") and text.endswith("]"):
            text = text[1:-1]
        items = split_csv(text)
    else:
        items = [str(item) for item in raw]
    names = (item.strip().strip("\"'").strip() for item in items)
    return list(dict.fromkeys(name for name in names if name))


def remove_disabled_tools(
    mcp: MCPServer, raw: str | Iterable[object] | None
) -> list[str]:
    """Remove each named tool from *mcp*; return the names actually removed.

    A name that matches no registered tool is logged as a warning (it may
    belong to an app not enabled here, or be a typo) and does not stop the
    others. Call after every tool, including MCP App tools, is registered.
    """
    removed: list[str] = []
    for name in parse_tool_names(raw):
        try:
            mcp.remove_tool(name)
        except ToolError:
            logger.warning(
                "MCP_DISABLED_TOOLS: no registered tool named %r; it was ignored",
                name,
            )
            continue
        removed.append(name)
    if removed:
        logger.info(
            "MCP_DISABLED_TOOLS: removed %d tool(s): %s",
            len(removed),
            ", ".join(removed),
        )
    return removed
