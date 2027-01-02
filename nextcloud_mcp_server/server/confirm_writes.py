"""Confirmation for built-in write tools, for clients that opt in (ADR-043 §4).

A client opts in by declaring the client extension ``nextcloud-mcp/confirm-writes``
(:data:`CONFIRM_WRITES_EXTENSION`). The server reads only whether the key is
present, per request, from ``ctx.client_capabilities``.

For a request that carries the opt-in:

* ``tools/list`` publishes ``_meta["nextcloud-mcp/confirmation"] = "elicitation"``
  on the tools in :data:`CONFIRMED_TOOLS` (:func:`mark_confirmed_tools`);
* a call asks one form-mode question (a single required boolean ``confirm``)
  before the write and writes only after an accept with ``confirm: true``;
* a call that cannot be asked (no form elicitation, or a question that cannot
  be built) is refused with a ``Not changed:`` error and writes nothing.

A request without the opt-in gets the tool's normal behaviour, also when it
declares elicitation. The opt-in therefore only ever makes the server stricter.

The question is built from the call's arguments and the target's current state
only, so a repeated call gives byte-identical text: Astrolabe's confirmation gate
binds the user's Confirm to a digest of the question.
"""

from __future__ import annotations

import inspect
import logging
from collections.abc import Awaitable, Callable
from functools import wraps
from typing import Any

from mcp.server.elicitation import AcceptedElicitation
from mcp.server.mcpserver.resolve import Elicit
from mcp.types import CallToolResult, TextContent
from pydantic import BaseModel

from nextcloud_mcp_server.auth.scope_authorization import get_access_token_scopes
from nextcloud_mcp_server.request_context import current_context

logger = logging.getLogger(__name__)

CONFIRM_WRITES_EXTENSION = "nextcloud-mcp/confirm-writes"
"""Client extension id a client declares to opt in (C6)."""

CONFIRMATION_META_KEY = "nextcloud-mcp/confirmation"
"""``_meta`` key published on confirmed tools for an opted-in request (C1)."""

CONFIRMATION_META_VALUE = "elicitation"

CONTENT_LIMIT = 2000
"""Characters of new content shown in a question (C0.1)."""

CONFIRMED_TOOLS = frozenset(
    {
        "nc_notes_create_note",
        "nc_notes_update_note",
        "nc_notes_append_content",
        "deck_create_card",
        "deck_update_card",
        "deck_create_card_comment",
    }
)
"""The built-in write tools that ask an opted-in client (C3)."""


class WriteConfirmation(BaseModel):
    """The question's form: exactly one required boolean (C2)."""

    confirm: bool


class QuestionUnavailable(Exception):
    """The question cannot be built (the target cannot be read)."""


def _capabilities(ctx: Any) -> Any:
    return getattr(ctx, "client_capabilities", None)


def opted_in(ctx: Any) -> bool:
    """Whether this request's client declared :data:`CONFIRM_WRITES_EXTENSION`."""
    extensions = getattr(_capabilities(ctx), "extensions", None)
    return isinstance(extensions, dict) and CONFIRM_WRITES_EXTENSION in extensions


def can_form_elicit(ctx: Any) -> bool:
    """Whether this request's client declares form-mode elicitation.

    An empty ``elicitation`` object means form mode (MCP 2025-11-25); one that
    declares only ``url`` cannot answer a form.
    """
    elicitation = getattr(_capabilities(ctx), "elicitation", None)
    if elicitation is None:
        return False
    form = getattr(elicitation, "form", None)
    url = getattr(elicitation, "url", None)
    return form is not None or url is None


def request_opted_in() -> bool:
    """:func:`opted_in` for the current request; ``False`` outside one (closed)."""
    try:
        ctx = current_context()
    except LookupError:
        return False
    return opted_in(ctx)


def mark_confirmed_tools(tools: list[Any], opted: bool) -> list[Any]:
    """Return ``tools`` with C1 on the confirmed tools when ``opted``.

    The marked entries are copies: the registered ``Tool`` objects are shared
    across requests and must never carry one client's listing.
    """
    if not opted:
        return tools
    out = []
    for tool in tools:
        if getattr(tool, "name", None) in CONFIRMED_TOOLS:
            meta = dict(getattr(tool, "meta", None) or {})
            meta[CONFIRMATION_META_KEY] = CONFIRMATION_META_VALUE
            tool = tool.model_copy(update={"meta": meta})
        out.append(tool)
    return out


def install_list_tools_marker(mcp: Any) -> None:
    """Wrap the tool manager's ``list_tools`` so opted-in requests see C1."""
    manager = mcp._tool_manager
    original = manager.list_tools

    # Keep the wrapped function's name: callers and tests identify the
    # installed scope filter by it.
    @wraps(original)
    def list_tools_marked():
        return mark_confirmed_tools(original(), request_opted_in())

    manager.list_tools = list_tools_marked


def cut_content(text: str) -> str:
    """Cut ``text`` at :data:`CONTENT_LIMIT`, saying how much was left out."""
    if len(text) <= CONTENT_LIMIT:
        return text
    left_out = len(text) - CONTENT_LIMIT
    return f"{text[:CONTENT_LIMIT]}\n[{left_out} more characters left out]"


def _accepted() -> WriteConfirmation:
    return WriteConfirmation(confirm=True)


def _not_asked() -> WriteConfirmation:
    # A plain value is passed on as accepted; confirm=False makes the tool's
    # guard refuse it for an opted-in request.
    return WriteConfirmation(confirm=False)


def write_resolver(
    scope: str,
    tool_name: str,
    build: Callable[..., Awaitable[str]],
) -> Callable[..., Awaitable[WriteConfirmation | Elicit[WriteConfirmation]]]:
    """Build a ``Resolve`` resolver that asks opted-in clients before a write.

    ``build`` receives the resolver's own arguments (``ctx`` and the tool
    arguments it names) and returns the question's message, or raises when the
    target cannot be read. The returned resolver has ``build``'s signature, so
    the SDK passes it the same tool arguments.
    """

    @wraps(build)
    async def resolver(*args: Any, **kwargs: Any):
        bound = inspect.signature(build).bind_partial(*args, **kwargs).arguments
        ctx = bound.get("ctx")
        if not opted_in(ctx):
            return _accepted()
        if not can_form_elicit(ctx):
            return _not_asked()
        scopes = get_access_token_scopes(ctx)
        if scopes and scope not in scopes:
            # require_scopes refuses the call with the usual scope error;
            # a caller without the scope is never asked.
            return _not_asked()
        try:
            message = await build(*args, **kwargs)
        except Exception:
            logger.info(
                "Not asking for %s: its target cannot be read",
                tool_name,
                exc_info=True,
            )
            return _not_asked()
        return Elicit(message, WriteConfirmation)

    return resolver


def _refusal(text: str) -> CallToolResult:
    return CallToolResult(content=[TextContent(type="text", text=text)], is_error=True)


def confirmed_write(param: str = "confirmation"):
    """Guard a write tool: for an opted-in request, write only after a confirm.

    Sits inside ``require_scopes`` (so the scope check comes first) and checks
    the ``Resolve``-d ``param``. A request without the opt-in runs unchanged.
    """

    def decorator(fn: Callable[..., Awaitable[Any]]) -> Callable[..., Awaitable[Any]]:
        signature = inspect.signature(fn)

        @wraps(fn)
        async def wrapper(*args: Any, **kwargs: Any) -> Any:
            bound = signature.bind_partial(*args, **kwargs).arguments
            ctx = bound.get("ctx")
            if opted_in(ctx):
                name = getattr(fn, "__name__", repr(fn))
                if not can_form_elicit(ctx):
                    logger.info("Refused %s: the client cannot answer a form", name)
                    return _refusal(
                        "Not changed: this client asked to confirm writes, "
                        "but it cannot answer a confirmation form."
                    )
                answer = bound.get(param)
                if not isinstance(answer, AcceptedElicitation):
                    action = getattr(answer, "action", "no answer")
                    return _refusal(f"Not changed: {action}.")
                data = getattr(answer, "data", None)
                if not isinstance(data, WriteConfirmation) or data.confirm is not True:
                    return _refusal("Not changed: the write was not confirmed.")
            return await fn(*args, **kwargs)

        return wrapper

    return decorator
