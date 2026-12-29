"""LLM-friendly rendering of tool failures (GH #1208).

The MCP SDK funnels every unanticipated tool exception into a ``ToolError`` and
returns its message as the error content. On mcp 1.x that message was
``f"Error executing tool {name}: {e}"``, so an unhandled ``httpx2`` error reached
the model as an internal URL plus an MDN link and no hint about what to do next.
mcp 2.x withholds the original entirely -- ``UnexpectedToolError`` says only
``Error executing tool {name}`` -- which is less misleading and even less
actionable.

Either way the original is on ``__cause__``, so rewriting that one message at
the tool boundary fixes every tool at once -- see :class:`NextcloudMCPServer`.
"""

import json
import re
from importlib.metadata import version
from typing import Any
from urllib.parse import unquote

from httpx2 import URL, HTTPStatusError, RequestError, Response, ResponseNotRead
from mcp.server.context import CallNext, ServerRequestContext
from mcp.server.mcpserver import Context, MCPServer
from mcp.server.mcpserver.exceptions import ToolError, UnexpectedToolError
from mcp.shared.exceptions import MCPError
from mcp.types import (
    INTERNAL_ERROR,
    INVALID_PARAMS,
    CallToolResult,
    InputRequiredResult,
)
from mcp.types import Tool as MCPTool

from nextcloud_mcp_server.capabilities import (
    enforce_capability,
    filter_by_capability,
)
from nextcloud_mcp_server.request_context import (
    reset_request_context,
    set_request_context,
)

#: Upstream statuses the caller can fix by changing the arguments.
_CALLER_FIXABLE_STATUSES = frozenset({400, 404, 409, 412, 413, 415, 422})


def error_code_for_status(status: int) -> int:
    """The JSON-RPC code for an ``MCPError`` raised over an upstream HTTP failure."""
    return INVALID_PARAMS if status in _CALLER_FIXABLE_STATUSES else INTERNAL_ERROR


#: ``summary``/``hint`` per status. 429 is rare -- ``retry_on_429`` in
#: ``client/base.py`` absorbs it -- but ``_stream_request`` re-raises it once
#: its own retries are exhausted, so it still needs a hint that says "back off"
#: rather than the generic "re-check the arguments".
_STATUS: dict[int, tuple[str, str]] = {
    400: (
        "Invalid request",
        "Check the argument values -- one of them was rejected as malformed.",
    ),
    401: (
        "Authentication failed",
        "The Nextcloud credentials or session are invalid or expired; "
        "re-authenticate before retrying.",
    ),
    403: (
        "Permission denied",
        "The account cannot access this resource, or the required scope was "
        "not granted. Do not retry without different credentials or scopes.",
    ),
    404: (
        "Not found",
        "Check the path or id for typos and verify the resource exists; "
        "list the parent first if unsure.",
    ),
    405: (
        "Operation not allowed here",
        "The resource may already exist, or this operation is unsupported at "
        "that location.",
    ),
    409: (
        "Conflict",
        "A parent folder may be missing, or a resource with that name already "
        "exists. Create the parent or pick another name.",
    ),
    412: (
        "Resource changed since it was read",
        "Re-read the resource to get its current etag, then retry the update "
        "with that etag.",
    ),
    413: (
        "Payload too large",
        "The upload exceeds the server limit; split it or use a smaller file.",
    ),
    423: (
        "Resource locked",
        "Another process holds a lock on it. Retry shortly, or report the lock "
        "to the user.",
    ),
    429: (
        "Rate limited",
        "Nextcloud is throttling requests and the client already retried and "
        "gave up. Wait before retrying -- do not rewrite the arguments.",
    ),
    507: (
        "Insufficient storage",
        "The account's quota is exhausted; free space before retrying.",
    ),
}

_GENERIC_CLIENT = (
    "Request rejected",
    "The server refused the request as sent; re-check the arguments.",
)
_GENERIC_SERVER = (
    "Nextcloud server error",
    "This is usually transient -- retry once, and report it to the user if it "
    "persists.",
)

#: DAV (``<s:message>``) and OCS (``<message>``) both put the reason here.
_XML_MESSAGE = re.compile(r"<(?:\w+:)?message[^>]*>(.*?)</(?:\w+:)?message>", re.S)

_MAX_DETAIL = 200


def _resource(url: URL) -> str:
    """The user-meaningful part of a request path, without internal routing.

    Strips the entry points ``_resolve_url`` and the DAV clients prepend, so
    ``/remote.php/dav/files/admin/FileUpload/test.txt`` renders as
    ``FileUpload/test.txt`` and ``/index.php/apps/notes/api/v1/notes/5`` as
    ``apps/notes/api/v1/notes/5``.
    """
    path = unquote(url.path)
    if path.startswith("/remote.php/dav/files/"):
        # /remote.php/dav/files/<principal>/<rest>; the home root itself has no
        # <rest>, so fall through to the full path rather than quoting "".
        parts = path.split("/", 5)
        if len(parts) > 5 and parts[5]:
            return parts[5]
    for prefix in ("/index.php", "/ocs/v1.php", "/ocs/v2.php", "/remote.php"):
        if path.startswith(prefix):
            path = path[len(prefix) :]
            break
    return path.lstrip("/")


def _server_detail(response: Response) -> str:
    """The reason Nextcloud itself gave, when it published a usable one."""
    try:
        body = response.text
    except ResponseNotRead:
        # Streaming downloads raise with the body still unread; there is
        # nothing to parse and reading it here would defeat the streaming.
        return ""

    body = body.strip()
    if not body or body[:20].lower().startswith(("<!doctype", "<html")):
        return ""

    candidate = None
    try:
        payload = json.loads(body)
    except ValueError:
        match = _XML_MESSAGE.search(body)
        candidate = match.group(1) if match else None
    else:
        if isinstance(payload, dict):
            meta = payload.get("ocs")
            meta = meta.get("meta") if isinstance(meta, dict) else None
            candidate = (
                (meta.get("message") if isinstance(meta, dict) else None)
                or payload.get("message")
                or payload.get("error")
            )

    message = " ".join(candidate.split()) if isinstance(candidate, str) else ""
    if not message:
        return ""
    if len(message) > _MAX_DETAIL:
        message = message[: _MAX_DETAIL - 1].rstrip() + "…"
    return f" Server said: {message}"


def friendly_tool_error(exc: BaseException | None, tool_name: str) -> str | None:
    """Render ``exc`` for an LLM, or ``None`` if it is better left alone.

    ``None`` means "no improvement to offer" -- the caller re-raises unchanged,
    so tools that already build a tailored ``MCPError`` keep their own wording.
    """
    if isinstance(exc, HTTPStatusError):
        status = exc.response.status_code
        summary, hint = _STATUS.get(
            status, _GENERIC_SERVER if status >= 500 else _GENERIC_CLIENT
        )
        # exc.request, not exc.response.url: a few call sites raise with a
        # synthetic Response that has no request bound, where .url explodes.
        return (
            f'{tool_name} failed: {summary} — "{_resource(exc.request.url)}" '
            f"(HTTP {status}). {hint}{_server_detail(exc.response)}"
        )

    if isinstance(exc, RequestError):
        return (
            f"{tool_name} failed: could not reach Nextcloud ({exc.__class__.__name__}). "
            "The server may be down or unreachable from here; retry once, then "
            "report it to the user."
        )

    return None


def _cause_message(exc: BaseException, tool_name: str) -> str:
    """The message mcp 2.x withheld, or its own text if there is no cause.

    Deliberately unfiltered: this restores the mcp 1.x contract that whatever a
    tool raised reaches the model. The alternative -- the SDK's bare "Error
    executing tool <name>" -- tells it nothing it can act on.
    """
    cause = exc.__cause__
    if cause is None:
        return str(exc)
    text = str(cause).strip() or cause.__class__.__name__
    return f"{tool_name} failed: {text}"


class NextcloudMCPServer(MCPServer):
    """MCPServer that rewrites raw HTTP failures into LLM-friendly messages and
    hides tools this Nextcloud instance cannot serve.

    Subclass rather than patch: ``MCPServer._setup_handlers`` binds
    ``self.call_tool``/``self.list_tools`` during ``__init__``, so a later
    reassignment is ignored.
    """

    def __init__(self, *args: Any, **kwargs: Any) -> None:
        # serverInfo.version is required by the MCP spec, but the SDK defaults
        # it to "" -- which strict clients (Astrolabe's PHP SDK) reject at
        # initialize. Default it here so every construction site advertises it.
        kwargs.setdefault("version", version("nextcloud-mcp-server"))
        super().__init__(*args, **kwargs)
        self.middleware.append(self._publish_request_context)

    async def _publish_request_context(
        self, ctx: ServerRequestContext, call_next: CallNext
    ) -> Any:
        """Republish ``ctx`` for the handlers mcp 2.x cannot inject it into.

        ``list_tools()`` (capability gating) and static ``@mcp.resource()``
        functions get no ``Context`` from the SDK and have no contextvar to read
        since 2.x dropped ``request_ctx``; a middleware is where 2.x puts
        per-message interception. See ``nextcloud_mcp_server.request_context``.
        """
        token = set_request_context(ctx)
        try:
            return await call_next(ctx)
        finally:
            reset_request_context(token)

    async def list_tools(self) -> list[MCPTool]:
        tools = await filter_by_capability(self, await super().list_tools())
        # Advertise what call_tool enforces, so schema-aware clients catch a
        # stray key before calling. Copy: input_schema is the shared
        # Tool.parameters dict.
        for tool in tools:
            tool.input_schema = {**tool.input_schema, "additionalProperties": False}
        return tools

    def _reject_unknown_arguments(self, name: str, arguments: dict[str, Any]) -> None:
        """Refuse keys the tool does not declare (card #1460).

        The SDK's argument model uses pydantic's default ``extra="ignore"``, so a
        misspelled or guessed key was dropped silently and the call reported
        success having done less than asked. An unknown tool name is left to
        ``super().call_tool``, which already refuses it.
        """
        tool = self._tool_manager.get_tool(name)
        if tool is None:
            return
        valid = tool.parameters.get("properties", {})
        if unknown := sorted(arguments.keys() - valid.keys()):
            raise ToolError(
                f"{name}: unknown argument(s) {', '.join(map(repr, unknown))}; "
                f"valid: {', '.join(valid) or '(none)'}"
            )

    async def call_tool(
        self,
        name: str,
        arguments: dict[str, Any],
        context: Context[Any, Any] | None = None,
    ) -> CallToolResult | InputRequiredResult:
        # Before the capability gate, so a rejected call never reaches Nextcloud.
        self._reject_unknown_arguments(name, arguments)
        await enforce_capability(self, name)
        # The three clauses below are ordered by the SDK's hierarchy, and the
        # order is load-bearing: ``UnexpectedToolError`` subclasses ``ToolError``
        # (both under ``MCPServerError``), so the specific one must come first or
        # every crash would take the "message is already good" path and ship the
        # SDK's contentless text. ``MCPError`` is a separate tree entirely
        # (``Exception`` directly), so it neither shadows nor is shadowed by the
        # other two and its position is free.
        try:
            return await super().call_tool(name, arguments, context)
        except UnexpectedToolError as e:
            # mcp 2.x replaces an unanticipated exception's message with a bare
            # "Error executing tool <name>", withholding the original. 1.x
            # shipped ``str(e)``, and a great deal of this server's behaviour
            # rides on that: scope denials ("Missing required scopes:
            # notes.write"), provisioning prompts, and every ``raise`` in a tool
            # body that is not a ToolError. Withheld, the model is told the call
            # failed and nothing about what to do next.
            #
            # So restore the message here rather than converting exception types
            # one by one -- ``ScopeAuthorizationError`` and friends are raised
            # from the auth layer and are also caught on HTTP routes, where
            # ToolError would be the wrong type. This is the single place that
            # sees every escaping exception.
            raise ToolError(
                friendly_tool_error(e.__cause__, name) or _cause_message(e, name)
            ) from e.__cause__
        except ToolError:
            # Anticipated: the message is the tool author's and already good.
            raise
        except MCPError as e:
            # mcp 2.x passes MCPError out of a tool as a top-level JSON-RPC
            # error; 1.x turned it into ``is_error=True`` content the model
            # reads and reacts to. Every one of our raise sites is that second
            # kind ("Note 5 not found", "Nextcloud access not provisioned"),
            # which in 2.x is what ToolError means -- so map it back rather
            # than silently change the wire contract for ~140 messages.
            raise ToolError(e.message) from e
