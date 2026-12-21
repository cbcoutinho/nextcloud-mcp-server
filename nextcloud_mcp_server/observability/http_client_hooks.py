"""Hooks that keep URLs in the HTTP client spans free of tenant data.

``opentelemetry-instrumentation-httpx`` gives every outbound request a client
span whose ``http.url`` / ``url.full`` attribute is the full request URL, so a
WebDAV request recorded the user id and the file path, and any request its
query string (Deck card #2362).

In the installed 0.66b2 (``opentelemetry/instrumentation/httpx/__init__.py``)
the URL is written once, by ``_apply_request_client_attributes_to_span``
(``_set_http_url(span_attributes, redact_url(str(url)), semconv)``, line 669),
into the attributes the span is *started* with. The request hook runs right
after the span starts (sync: lines 1353-1357, async: lines 1477-1481), so
overwriting the attribute from the request hook is enough. No other attribute
holds the path or the query: ``server.address`` and ``network.peer.address``
hold the host, and the span name is the bare method
(``_get_default_span_name``, line 537).

Both instrumentors (``httpx2`` for our clients, mcp and the LLM SDKs, legacy
``httpx`` for qdrant-client and huggingface-hub) get the same hooks. The URL
goes through the one sanitiser, :func:`nextcloud_client.log_safety.sanitize_url`.
"""

from __future__ import annotations

from typing import Any

from nextcloud_client.log_safety import sanitize_url
from opentelemetry.instrumentation.httpx import (
    HTTPX2ClientInstrumentor,
    HTTPXClientInstrumentor,
)
from opentelemetry.trace import Span

__all__ = [
    "URL_ATTRIBUTES",
    "async_request_hook",
    "instrument_http_clients",
    "request_hook",
]

#: The URL attributes the instrumentation sets (old and new HTTP semconv).
URL_ATTRIBUTES = ("http.url", "url.full")


def _url_string(url: Any) -> str:
    """The request URL as a string, also for the raw tuple of httpx < 0.20."""
    if isinstance(url, tuple):
        scheme, host, port, path = (
            part.decode() if isinstance(part, bytes) else part for part in url
        )
        return f"{scheme}://{host}:{port}{path}" if port else f"{scheme}://{host}{path}"
    return str(url)


def _rewrite_url_attributes(span: Span, request: Any) -> None:
    if not span.is_recording():
        return
    safe = sanitize_url(_url_string(request.url))
    present = getattr(span, "attributes", None)
    keys = (
        [key for key in URL_ATTRIBUTES if key in present]
        if present is not None
        else list(URL_ATTRIBUTES)
    )
    for key in keys:
        span.set_attribute(key, safe)


def request_hook(span: Span, request: Any) -> None:
    """Sync request hook: replace the URL attributes by the sanitised URL."""
    _rewrite_url_attributes(span, request)


async def async_request_hook(span: Span, request: Any) -> None:
    """Async request hook; the instrumentor only accepts a coroutine here."""
    _rewrite_url_attributes(span, request)


_HOOKS = {"request_hook": request_hook, "async_request_hook": async_request_hook}


def instrument_http_clients(**kwargs: Any) -> None:
    """Instrument ``httpx2`` and ``httpx`` with the URL-sanitising hooks.

    ``kwargs`` (for example ``tracer_provider``) go to both instrumentors.
    """
    HTTPX2ClientInstrumentor().instrument(**_HOOKS, **kwargs)
    HTTPXClientInstrumentor().instrument(**_HOOKS, **kwargs)
