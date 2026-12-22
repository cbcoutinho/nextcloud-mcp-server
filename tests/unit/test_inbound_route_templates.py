"""Inbound user-id routes are recorded as their template (C0.3).

The management API's ``/api/v1/users/{user_id}/…`` routes put a raw user id in
the request path. The middleware's span (``http.path``, ``http.route``, the span
name), the ``endpoint`` metric label and the user-agent log line record the
route template instead. Fixed routes are recorded unchanged.
"""

import logging

import pytest
from opentelemetry.sdk.trace import TracerProvider
from opentelemetry.sdk.trace.export import SimpleSpanProcessor
from opentelemetry.sdk.trace.export.in_memory_span_exporter import InMemorySpanExporter
from prometheus_client import REGISTRY
from starlette.applications import Starlette
from starlette.middleware import Middleware
from starlette.middleware.base import BaseHTTPMiddleware
from starlette.responses import JSONResponse
from starlette.routing import Route
from starlette.testclient import TestClient

from nextcloud_mcp_server.observability import tracing
from nextcloud_mcp_server.observability.middleware import (
    ObservabilityMiddleware,
    inbound_path,
    log_client_user_agent,
)

pytestmark = pytest.mark.unit

INVENTED_ID = "invented-user-7"


async def _ok(_request):
    return JSONResponse({})


@pytest.fixture
def exporter(monkeypatch):
    exporter = InMemorySpanExporter()
    provider = TracerProvider()
    provider.add_span_processor(SimpleSpanProcessor(exporter))
    monkeypatch.setattr(tracing, "_tracer", provider.get_tracer(__name__))
    return exporter


@pytest.fixture
def client():
    app = Starlette(
        routes=[
            Route("/api/v1/users/{user_id}/session", _ok),
            Route("/api/v1/status", _ok),
        ],
        middleware=[
            Middleware(ObservabilityMiddleware),
            Middleware(BaseHTTPMiddleware, dispatch=log_client_user_agent),
        ],
    )
    return TestClient(app)


def _count(endpoint: str) -> float:
    return (
        REGISTRY.get_sample_value(
            "mcp_http_requests_total",
            {"method": "GET", "endpoint": endpoint, "status_code": "200"},
        )
        or 0.0
    )


@pytest.mark.parametrize(
    ("path", "recorded"),
    [
        (f"/api/v1/users/{INVENTED_ID}/session", "/api/v1/users/{user_id}/session"),
        ("/api/v1/status", "/api/v1/status"),
    ],
)
def test_span_metric_and_log_record_the_template(
    exporter, client, caplog, path, recorded
):
    before = _count(recorded)
    with caplog.at_level(logging.INFO, logger="nextcloud_mcp_server.app"):
        assert client.get(path).status_code == 200

    (span,) = exporter.get_finished_spans()
    assert span.attributes["http.path"] == recorded
    assert span.attributes["http.route"] == recorded
    assert span.name == f"HTTP GET {recorded}"
    assert _count(recorded) == before + 1

    (line,) = [r for r in caplog.records if hasattr(r, "http_path")]
    assert line.http_path == recorded
    assert recorded in line.getMessage()

    emitted = [span.name, *map(str, span.attributes.values()), line.getMessage()]
    assert not any(INVENTED_ID in value for value in emitted)


@pytest.mark.parametrize(
    "suffix", ["session", "revoke", "app-password", "access", "scopes"]
)
def test_every_user_route_suffix_is_templated(suffix):
    assert (
        inbound_path(f"/api/v1/users/{INVENTED_ID}/{suffix}")
        == f"/api/v1/users/{{user_id}}/{suffix}"
    )


@pytest.mark.parametrize(
    "path", ["/api/v1/status", "/api/v1/users/x/unknown", "/webhooks/nextcloud"]
)
def test_other_paths_are_kept(path):
    assert inbound_path(path) == path
