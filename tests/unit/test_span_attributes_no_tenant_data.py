"""Span attributes carry no file names, paths or user ids (Deck card #2362).

``mcp.tool.args`` follows the shared C6 renderer on both span sources, and the
``nextcloud.api.*`` span records only the templated path of its request URL.
"""

import httpx2
import pytest
from nextcloud_client.webdav import WebDAVClient
from opentelemetry.sdk.trace import TracerProvider
from opentelemetry.sdk.trace.export import SimpleSpanProcessor
from opentelemetry.sdk.trace.export.in_memory_span_exporter import InMemorySpanExporter

from nextcloud_mcp_server.observability import tracing
from nextcloud_mcp_server.observability.metrics import instrument_tool
from tests.unit._leak_patterns import assert_no_leak

pytestmark = pytest.mark.unit

USER = "invented-user-7"
NAME_ARGS = {
    "path": "Invented Folder/Quarterly report - long title.pdf",
    "title": "Invented title.docx",
    "query": "invented search words",
    "folder_name": "Invented Folder",
    "dest": "Invented Archive/copy.pdf",
    "source_url": "https://cloud.example.test/s/invented.pdf?x=1",
    "email": "someone@example.test",
}
PASS_THROUGH = {"limit": 3, "recursive": False, "cursor": None}


@pytest.fixture
def exporter(monkeypatch) -> InMemorySpanExporter:
    exporter = InMemorySpanExporter()
    provider = TracerProvider()
    provider.add_span_processor(SimpleSpanProcessor(exporter))
    monkeypatch.setattr(tracing, "_tracer", provider.get_tracer(__name__))
    return exporter


def _assert_c6(rendered: str) -> None:
    for key, value in NAME_ARGS.items():
        assert f"'{key}': '<{len(value)} chars>'" in rendered, key
    assert "'limit': 3" in rendered
    assert "'recursive': False" in rendered
    assert "'cursor': None" in rendered
    assert_no_leak(rendered, "Invented", "Quarterly", "invented", "someone@")


async def test_instrument_tool_span_args_follow_c6(exporter):
    @instrument_tool
    async def nc_invented_tool(**kwargs):
        return None

    await nc_invented_tool(**NAME_ARGS, **PASS_THROUGH)

    (span,) = exporter.get_finished_spans()
    _assert_c6(span.attributes["mcp.tool.args"])


def test_trace_mcp_tool_span_args_follow_c6(exporter):
    with tracing.trace_mcp_tool("nc_invented_tool", {**NAME_ARGS, **PASS_THROUGH}):
        pass

    (span,) = exporter.get_finished_spans()
    _assert_c6(span.attributes["mcp.tool.args"])


def test_trace_mcp_tool_still_redacts_secrets(exporter):
    with tracing.trace_mcp_tool("nc_x", {"app_password": "hunter2", "etag": "e"}):
        pass

    (span,) = exporter.get_finished_spans()
    assert "hunter2" not in span.attributes["mcp.tool.args"]
    assert "[redacted]" in span.attributes["mcp.tool.args"]


async def _api_span(exporter, url: str) -> dict:
    transport = httpx2.MockTransport(lambda request: httpx2.Response(200))
    async with httpx2.AsyncClient(
        transport=transport, base_url="https://cloud.example.test:8443"
    ) as http:
        await WebDAVClient(http, USER)._make_request("GET", url)
    (span,) = [
        s for s in exporter.get_finished_spans() if s.name.startswith("nextcloud.api.")
    ]
    return dict(span.attributes)


async def test_webdav_span_records_the_c4_template(exporter):
    attributes = await _api_span(
        exporter,
        f"/remote.php/dav/files/{USER}/Invented Folder/Sub/"
        "Quarterly%20report%20-%20long%20title.pdf?sig=invented-query",
    )

    assert attributes["http.path"] == "/remote.php/dav/files/{user}/{path}"
    assert_no_leak(repr(attributes), USER, "Invented", "Quarterly", "invented-query")


async def test_non_webdav_route_keeps_path_and_drops_query(exporter):
    attributes = await _api_span(
        exporter, "/ocs/v2.php/apps/files_sharing/api/v1/shares/12?path=Invented.pdf"
    )

    assert attributes["http.path"] == "/ocs/v2.php/apps/files_sharing/api/v1/shares/12"
    assert_no_leak(repr(attributes), "Invented")


async def test_sub_path_prefix_is_kept(exporter):
    attributes = await _api_span(
        exporter, f"/nextcloud/remote.php/dav/files/{USER}/Invented.pdf?x=1"
    )

    assert attributes["http.path"] == "/nextcloud/remote.php/dav/files/{user}/{path}"
