"""
OpenTelemetry distributed tracing for the Nextcloud MCP Server.

This module provides:
- OpenTelemetry SDK initialization with OTLP exporter
- Auto-instrumentation for ASGI (Starlette/FastAPI) and httpx2
- Helper functions for creating custom spans
- Context propagation utilities
- Span attribute standardization
"""

import logging
from collections.abc import Mapping
from contextlib import contextmanager
from importlib.metadata import version
from typing import Any

from nextcloud_client.log_safety import sanitize_url_path
from opentelemetry import trace
from opentelemetry.exporter.otlp.proto.grpc.trace_exporter import OTLPSpanExporter
from opentelemetry.instrumentation.logging import LoggingInstrumentor
from opentelemetry.propagate import extract
from opentelemetry.sdk.resources import Resource
from opentelemetry.sdk.trace import TracerProvider
from opentelemetry.sdk.trace.export import BatchSpanProcessor
from opentelemetry.trace import SpanKind, Status, StatusCode, Tracer

logger = logging.getLogger(__name__)

# Global tracer instance (initialized in setup_tracing)
_tracer: Tracer | None = None

# Auto-instrument httpx2 for Nextcloud API calls


def setup_tracing(
    service_name: str = "nextcloud-mcp-server",
    otlp_endpoint: str | None = None,
    otlp_verify_ssl: bool | None = None,
) -> Tracer:
    """
    Initialize OpenTelemetry tracing with OTLP exporter.

    Args:
        service_name: Service name for traces (default: "nextcloud-mcp-server")
        otlp_endpoint: OTLP gRPC endpoint (e.g., "https://collector:4317").
                      If None, tracing is initialized but no exporter is configured
        otlp_verify_ssl: Force the transport instead of deriving it from the
                      endpoint. None (default) defers to the exporter, which
                      follows the OTel spec: ``https://`` is secure, ``http://``
                      is insecure. True forces TLS, False forces plaintext —
                      needed only for a scheme-less endpoint, or plaintext
                      behind a TLS-terminating sidecar.

    Returns:
        Tracer instance for creating custom spans
    """
    global _tracer

    # Create resource with service name
    pkg_name = __package__.split(".")[0] if __package__ else "nextcloud_mcp_server"
    resource = Resource.create(
        {
            "service.name": service_name,
            "service.version": version(pkg_name),
        }
    )

    # Create tracer provider. Sampling is left to the SDK, which reads
    # OTEL_TRACES_SAMPLER / OTEL_TRACES_SAMPLER_ARG from the environment
    # itself when no sampler is passed.
    provider = TracerProvider(resource=resource)

    # Configure OTLP exporter if endpoint is provided
    if otlp_endpoint:
        try:
            # Passing insecure=None hands the decision to the exporter, which
            # implements the spec (`insecure = parsed_url.scheme == "http"`)
            # and also honours OTEL_EXPORTER_OTLP_INSECURE. Passing a bool
            # unconditionally — as this did — overrides that, so an https://
            # endpoint was still dialled in plaintext and every export failed
            # with StatusCode.UNAVAILABLE against a TLS collector.
            insecure = None if otlp_verify_ssl is None else not otlp_verify_ssl
            otlp_exporter = OTLPSpanExporter(endpoint=otlp_endpoint, insecure=insecure)
            span_processor = BatchSpanProcessor(otlp_exporter)
            provider.add_span_processor(span_processor)
            logger.info(
                "OpenTelemetry tracing enabled with OTLP endpoint: %s", otlp_endpoint
            )
        except Exception as e:
            logger.warning(
                "Failed to initialize OTLP exporter: %s. Continuing without trace export.",
                e,
            )
    else:
        logger.info(
            "OpenTelemetry tracing initialized without OTLP exporter (traces will be generated but not exported)"
        )

    # Set global tracer provider
    trace.set_tracer_provider(provider)

    # Auto-instrument logging to inject trace context
    LoggingInstrumentor().instrument(set_logging_format=True)

    # Get and store tracer
    _tracer = trace.get_tracer(__name__)

    logger.info("OpenTelemetry tracing initialized for service: %s", service_name)
    return _tracer


def get_tracer() -> Tracer | None:
    """
    Get the global tracer instance.

    Returns:
        Tracer instance for creating custom spans, or None if tracing is not enabled

    Note:
        Returns None if setup_tracing() was never called (tracing disabled).
        Calling code should handle None gracefully.
    """
    return _tracer


@contextmanager
def trace_server_request(
    operation_name: str,
    carrier: Mapping[str, str],
    attributes: dict[str, Any] | None = None,
):
    """Start a SERVER span parented to the caller's inbound trace context.

    Without this every request started a brand-new trace: nothing linked an
    Astrolabe request to the work this server did for it, and traces showed up
    with ``<root span not yet received>``. Astrolabe runs on a separate host and
    only reaches us over HTTP, so W3C ``traceparent`` on the request is the only
    way the two halves can be stitched together.

    Uses the globally configured propagator rather than instantiating
    ``TraceContextTextMapPropagator`` directly, so a deployment that configures
    additional propagators (e.g. baggage) keeps working. An absent or malformed
    header yields an empty context, which starts a fresh root span — the
    previous behaviour, so an uninstrumented caller degrades rather than breaks.

    Args:
        operation_name: Span name.
        carrier: Inbound request headers to extract trace context from.
        attributes: Optional attributes to set on the span.

    Yields:
        The span, or None when tracing is disabled.
    """
    tracer = get_tracer()

    if tracer is None:
        yield None
        return

    parent_context = extract(carrier)

    with tracer.start_as_current_span(
        operation_name, context=parent_context, kind=SpanKind.SERVER
    ) as span:
        if attributes:
            for key, value in attributes.items():
                span.set_attribute(key, value)

        try:
            yield span
            # Only claim success if the body did not already record a failure.
            # The middleware marks 5xx responses as errors from inside this
            # block — a handler that catches its own exception and returns a
            # 500 never raises here — and an unconditional OK would overwrite
            # that, leaving the failure invisible to `status=error` queries.
            # `is_recording()` first: an unsampled request yields a
            # `NonRecordingSpan`, which has no `.status` at all — reading it
            # raised AttributeError out of the middleware and turned every
            # unsampled request into a 500 (seen on /oauth/token, breaking
            # client connect). Non-recording spans discard status anyway.
            if span.is_recording() and span.status.status_code is StatusCode.UNSET:  # ty: ignore[missing-attribute]  # OTel API Span type omits .status; the runtime SDK span provides it
                span.set_status(Status(StatusCode.OK))
        except Exception as e:
            span.record_exception(e)
            span.set_status(Status(StatusCode.ERROR, str(e)))
            raise


@contextmanager
def trace_operation(
    operation_name: str,
    attributes: dict[str, Any] | None = None,
    record_exception: bool = True,
):
    """
    Context manager for tracing an operation with automatic error handling.

    Usage:
        with trace_operation("mcp.tool.nc_notes_create_note", {"note.title": "My Note"}):
            # Your code here
            pass

    Args:
        operation_name: Name of the operation (span name)
        attributes: Optional attributes to add to the span
        record_exception: Whether to record exceptions in the span (default: True)

    Yields:
        Span instance for adding additional attributes (or None if tracing disabled)
    """
    tracer = get_tracer()

    # If tracing is not enabled, just yield without creating a span
    if tracer is None:
        yield None
        return

    with tracer.start_as_current_span(operation_name) as span:
        # Set initial attributes
        if attributes:
            for key, value in attributes.items():
                span.set_attribute(key, value)

        try:
            yield span
            span.set_status(Status(StatusCode.OK))
        except Exception as e:
            if record_exception:
                span.record_exception(e)
            span.set_status(Status(StatusCode.ERROR, str(e)))
            raise


# =============================================================================
# Tool-argument rendering (C6, Deck card #2362)
# =============================================================================
#
# One renderer for the ``mcp_tool_args`` log field and the ``mcp.tool.args``
# span attribute: ``_log_tool_call`` and ``instrument_tool`` (metrics.py) and
# ``trace_mcp_tool`` below all call :func:`sanitize_tool_args`.
#
# Redaction is by key *substring*, case-insensitively: the arguments reaching
# the CallToolRequest handler are unvalidated client input (MCPServer registers it
# with validate_input=False), so a caller can send "password" to a tool that
# declares no such parameter, and a tool that does take one may call it
# "access_token" or "clientSecret".
_SENSITIVE_ARG_SUBSTRINGS = (
    "password",
    "token",
    "secret",
    "api_key",
    "apikey",
    "credential",
    "authorization",
    "cookie",
)

# Arguments that say nothing about how the tool is being used: the injected
# MCPServer Context and the concurrency etag every update tool carries.
_UNINTERESTING_ARGS = ("ctx", "etag")

# Names, paths, titles, queries and addresses are tenant data: a file name is
# often the most sensitive thing in a call. They are logged by length only,
# quoted (``'<N chars>'``) so they read as the string they stand for.
_NAME_ARG_SUBSTRINGS = (
    "path",
    "name",
    "title",
    "query",
    "folder",
    "dest",
    "source",
    "url",
    "email",
)

# Free-text bodies (note/file content, mail and Talk messages) are logged by
# size only (#1644): logs often have other readers and retention than the
# Nextcloud data they came from. Substring match, for the same reason as above.
_BODY_ARG_SUBSTRINGS = (
    "content",
    "body",
    "message",
    "text",
    "description",
    "comment",
    "instructions",
    "ingredients",
    "notes",
    "value",
)

# Per value first, so one huge argument (a file body, a note) cannot fill the
# whole budget and hide every other argument.
_MAX_ARG_VALUE_CHARS = 200
_MAX_ARGS_CHARS = 1000


def _render_arg(key: str, value: Any) -> str:
    """One argument value: redacted, length-only for a name or body, else a repr."""
    lowered = key.lower()
    if any(s in lowered for s in _SENSITIVE_ARG_SUBSTRINGS):
        return repr("[redacted]")
    # None, bools and numbers pass through, so "message_id": 42 stays useful.
    if value is None or isinstance(value, int | float):
        return repr(value)
    if any(s in lowered for s in _NAME_ARG_SUBSTRINGS):
        return f"'<{len(str(value))} chars>'"
    if any(s in lowered for s in _BODY_ARG_SUBSTRINGS):
        size = len(value) if isinstance(value, str) else len(repr(value))
        return f"<{size} chars>"
    if isinstance(value, Mapping):
        # A nested object gets the same rules, so {"meta": {"path": ...}} does
        # not slip a path through under a harmless outer key.
        inner = ", ".join(f"{k!r}: {_render_arg(str(k), v)}" for k, v in value.items())
        rendered = "{" + inner + "}"
    else:
        rendered = repr(value)
    if len(rendered) > _MAX_ARG_VALUE_CHARS:
        rendered = rendered[:_MAX_ARG_VALUE_CHARS] + "…"
    return rendered


def sanitize_tool_args(arguments: Mapping[str, Any] | None) -> str | None:
    """Render tool arguments for a log line or a span attribute (C6).

    Returns ``None`` when there is nothing worth recording, so callers omit the
    field entirely — OTel rejects None-valued attributes, logging a warning and
    dropping them.
    """
    if not arguments:
        return None

    parts = [
        f"{key!r}: {_render_arg(key, value)}"
        for key, value in arguments.items()
        if key not in _UNINTERESTING_ARGS
    ]
    if not parts:
        return None
    return ("{" + ", ".join(parts) + "}")[:_MAX_ARGS_CHARS]


def trace_mcp_tool(tool_name: str, tool_args: dict[str, Any] | None = None):
    """
    Create a span for an MCP tool invocation.

    Usage:
        with trace_mcp_tool("nc_notes_create_note", {"title": "My Note"}):
            # Tool implementation
            pass

    Args:
        tool_name: Name of the MCP tool
        tool_args: Optional tool arguments, rendered by :func:`sanitize_tool_args`

    Returns:
        Context manager for the span
    """
    attributes = {
        "mcp.tool.name": tool_name,
    }

    # The one shared renderer (C6): names and paths by length, secrets redacted.
    rendered = sanitize_tool_args(tool_args)
    if rendered:
        attributes["mcp.tool.args"] = rendered

    return trace_operation(f"mcp.tool.{tool_name}", attributes)


def trace_nextcloud_api_call(
    app: str,
    method: str,
    path: str | None = None,
):
    """
    Create a span for a Nextcloud API call.

    Usage:
        with trace_nextcloud_api_call("notes", "POST", "/apps/notes/api/v1/notes"):
            # API call implementation
            pass

    Args:
        app: Nextcloud app name (notes, calendar, contacts, etc.)
        method: HTTP method (GET, POST, PUT, DELETE, etc.)
        path: Optional request URL or path; only its templated path is recorded

    Returns:
        Context manager for the span
    """
    attributes = {
        "nextcloud.app": app,
        "http.method": method,  # old semconv, kept for existing queries
        "http.request.method": method,
    }

    if path:
        # The templated path only (C4/C0.4): a WebDAV URL holds the user id
        # and the file path, and any URL may carry a query (Deck card #2362).
        attributes["http.path"] = sanitize_url_path(path)

    return trace_operation(f"nextcloud.api.{app}.{method}", attributes)


def trace_oauth_operation(operation: str, details: dict[str, Any] | None = None):
    """
    Create a span for an OAuth operation.

    Usage:
        with trace_oauth_operation("token.validate", {"method": "jwt"}):
            # OAuth validation logic
            pass

    Args:
        operation: OAuth operation name (e.g., "token.validate", "token.refresh")
        details: Optional operation details (sensitive data will be sanitized)

    Returns:
        Context manager for the span
    """
    attributes = {"oauth.operation": operation}

    if details:
        # Only include non-sensitive details
        safe_details = {
            k: v
            for k, v in details.items()
            if k not in ("token", "refresh_token", "access_token", "client_secret")
        }
        if safe_details:
            attributes.update(safe_details)

    return trace_operation(f"oauth.{operation}", attributes)


def trace_vector_sync_operation(
    operation: str,
    document_count: int | None = None,
):
    """
    Create a span for a vector sync operation.

    Usage:
        with trace_vector_sync_operation("scan", document_count=10):
            # Vector sync logic
            pass

    Args:
        operation: Operation name (scan, process, embed, upsert)
        document_count: Optional number of documents being processed

    Returns:
        Context manager for the span
    """
    attributes = {"vector_sync.operation": operation}

    if document_count is not None:
        attributes["vector_sync.document_count"] = document_count

    return trace_operation(f"vector_sync.{operation}", attributes)


def trace_db_operation(
    db: str,
    operation: str,
    table: str | None = None,
):
    """
    Create a span for a database operation.

    Usage:
        with trace_db_operation("sqlite", "insert", "refresh_tokens"):
            # Database operation
            pass

    Args:
        db: Database type (sqlite, postgresql, qdrant)
        operation: Operation type (insert, select, update, delete, upsert, search)
        table: Optional table/collection name

    Returns:
        Context manager for the span
    """
    attributes = {
        "db.system": db,
        "db.operation": operation,
    }

    if table:
        attributes["db.table"] = table

    return trace_operation(f"db.{db}.{operation}", attributes)


def trace_db_connect(db: str):
    """
    Create a span for acquiring a database connection.

    Nests inside :func:`trace_db_operation`, splitting "how long did the query
    take" from "how long did it take to get a connection at all". Deck #678: a
    single span covering both hid a ~600ms connect inside an apparently slow
    insert, because under NullPool (ADR-026) every operation opens a fresh
    connection and pays the full TCP + TLS + auth handshake.

    Usage:
        with trace_db_connect("postgresql"):
            conn = await engine.connect()

    Args:
        db: Database type (sqlite, postgresql)

    Returns:
        Context manager for the span
    """
    return trace_operation(f"db.{db}.connect", {"db.system": db})


def add_span_attribute(key: str, value: Any) -> None:
    """
    Add an attribute to the current span (if any).

    Args:
        key: Attribute key
        value: Attribute value

    Note:
        This is a no-op if tracing is not enabled or there's no active span.
    """
    if _tracer is None:
        return  # Tracing not enabled
    span = trace.get_current_span()
    if span.is_recording():
        span.set_attribute(key, value)


def add_span_event(name: str, attributes: dict[str, Any] | None = None) -> None:
    """
    Add an event to the current span (if any).

    Args:
        name: Event name
        attributes: Optional event attributes

    Note:
        This is a no-op if tracing is not enabled or there's no active span.
    """
    if _tracer is None:
        return  # Tracing not enabled
    span = trace.get_current_span()
    if span.is_recording():
        span.add_event(name, attributes=attributes or {})


def get_trace_context() -> dict[str, str]:
    """
    Get current trace context as a dictionary.

    Returns:
        Dictionary with trace_id and span_id (or empty dict if tracing disabled or no active span)
    """
    if _tracer is None:
        return {}  # Tracing not enabled

    span = trace.get_current_span()
    if span.is_recording():
        span_context = span.get_span_context()
        return {
            "trace_id": format(span_context.trace_id, "032x"),
            "span_id": format(span_context.span_id, "016x"),
        }
    return {}
