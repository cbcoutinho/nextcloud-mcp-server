"""Per-user management routes are recorded by template, never by user id.

``/api/v1/users/{user_id}/…`` is the only route family with a path parameter;
the middleware's span, metric label and the user-agent log line record the
C0.3 template instead of the raw path (Deck card #2362).
"""

import logging

import pytest
from opentelemetry.sdk.trace import TracerProvider
from opentelemetry.sdk.trace.export import SimpleSpanProcessor
from opentelemetry.sdk.trace.export.in_memory_span_exporter import InMemorySpanExporter
from prometheus_client import REGISTRY
from starlette.applications import Starlette
from starlette.responses import JSONResponse
from starlette.routing import Route
from starlette.testclient import TestClient

from nextcloud_mcp_server.app import get_app
from nextcloud_mcp_server.config import _reload_config
from nextcloud_mcp_server.observability import tracing
from nextcloud_mcp_server.observability.middleware import (
    ObservabilityMiddleware,
    template_route_path,
)

pytestmark = pytest.mark.unit

USER_ID = "invented-id-42"
TEMPLATE = "/api/v1/users/{user_id}/session"


@pytest.fixture
def exporter(monkeypatch) -> InMemorySpanExporter:
    exporter = InMemorySpanExporter()
    provider = TracerProvider()
    provider.add_span_processor(SimpleSpanProcessor(exporter))
    monkeypatch.setattr(tracing, "_tracer", provider.get_tracer(__name__))
    return exporter


@pytest.fixture
def client(exporter) -> TestClient:
    def ok(request):
        return JSONResponse({"ok": True})

    app = Starlette(
        routes=[
            Route("/api/v1/status", ok, methods=["GET"]),
            Route("/api/v1/users/{user_id}/session", ok, methods=["GET"]),
        ]
    )
    app.add_middleware(ObservabilityMiddleware)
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
    "suffix", ["session", "revoke", "app-password", "access", "scopes"]
)
def test_template_covers_every_user_route(suffix):
    assert (
        template_route_path(f"/api/v1/users/{USER_ID}/{suffix}")
        == f"/api/v1/users/{{user_id}}/{suffix}"
    )


def test_user_route_span_and_metric_hold_the_template(client, exporter):
    before = _count(TEMPLATE)

    assert client.get(f"/api/v1/users/{USER_ID}/session").status_code == 200

    (span,) = exporter.get_finished_spans()
    assert span.name == f"HTTP GET {TEMPLATE}"
    assert span.attributes["http.path"] == TEMPLATE
    assert span.attributes["http.route"] == TEMPLATE
    assert USER_ID not in f"{span.name} {dict(span.attributes)!r}"
    assert _count(TEMPLATE) == before + 1
    assert (
        REGISTRY.get_sample_value(
            "mcp_http_requests_total",
            {
                "method": "GET",
                "endpoint": f"/api/v1/users/{USER_ID}/session",
                "status_code": "200",
            },
        )
        is None
    )


def test_fixed_route_is_recorded_unchanged(client, exporter):
    assert client.get("/api/v1/status").status_code == 200

    (span,) = exporter.get_finished_spans()
    assert span.attributes["http.path"] == "/api/v1/status"
    assert span.attributes["http.route"] == "/api/v1/status"
    assert span.name == "HTTP GET /api/v1/status"


def test_user_agent_line_holds_the_template(monkeypatch, caplog):
    monkeypatch.setenv("NEXTCLOUD_HOST", "http://nextcloud.invalid")
    monkeypatch.setenv("NEXTCLOUD_USERNAME", "user")
    monkeypatch.setenv("NEXTCLOUD_PASSWORD", "pass")
    _reload_config()
    # No `with`: skip the lifespan, which would dial Nextcloud.
    client = TestClient(get_app(), raise_server_exceptions=False)

    with caplog.at_level(logging.INFO, logger="nextcloud_mcp_server.app"):
        client.get(
            f"/api/v1/users/{USER_ID}/session",
            headers={"user-agent": "Nextcloud-Astrolabe/9.9"},
        )
        client.get("/api/v1/status", headers={"user-agent": "Nextcloud-Astrolabe/9.9"})

    lines = [r for r in caplog.records if getattr(r, "user_agent", None)]
    assert [r.http_path for r in lines] == [TEMPLATE, "/api/v1/status"]
    for record in lines:
        assert USER_ID not in record.getMessage()
    assert TEMPLATE in lines[0].getMessage()
