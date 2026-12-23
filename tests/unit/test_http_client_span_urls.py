"""HTTP client spans carry the templated URL, never the user or file name.

``opentelemetry-instrumentation-httpx`` records the full request URL in
``http.url`` / ``url.full``; the app's hooks replace it with scheme, host and
port plus the C4 template (Deck card #2362). Each request goes to a mock
transport, so no server is needed.
"""

from __future__ import annotations

import httpx  # noqa: TID251 -- the legacy client is instrumented too (qdrant, huggingface)
import httpx2
import pytest
from opentelemetry.instrumentation.httpx import (
    HTTPX2ClientInstrumentor,
    HTTPXClientInstrumentor,
)
from opentelemetry.sdk.trace import TracerProvider
from opentelemetry.sdk.trace.export import SimpleSpanProcessor
from opentelemetry.sdk.trace.export.in_memory_span_exporter import InMemorySpanExporter

from nextcloud_mcp_server.observability import http_client_hooks
from nextcloud_mcp_server.observability.http_client_hooks import (
    URL_ATTRIBUTES,
    async_request_hook,
    request_hook,
)
from tests.unit._leak_patterns import assert_no_leak

pytestmark = pytest.mark.unit

USER = "invented-user-7"
FOLDER = "Invented Folder"
FILE = "Quarterly report - long title.pdf"
URL = (
    f"https://cloud.example.test/remote.php/dav/files/{USER}/{FOLDER}/{FILE}"
    "?sig=invented-query"
)
EXPECTED = "https://cloud.example.test/remote.php/dav/files/{user}/{path}"

LIBRARIES = {
    "httpx2": (httpx2, HTTPX2ClientInstrumentor),
    "httpx": (httpx, HTTPXClientInstrumentor),
}


@pytest.fixture
def provider() -> tuple[TracerProvider, InMemorySpanExporter]:
    exporter = InMemorySpanExporter()
    provider = TracerProvider()
    provider.add_span_processor(SimpleSpanProcessor(exporter))
    return provider, exporter


def _assert_clean(exporter: InMemorySpanExporter) -> None:
    spans = exporter.get_finished_spans()
    assert spans, "the instrumented client recorded no span"
    for span in spans:
        assert_no_leak(
            f"{span.name} {dict(span.attributes)!r}",
            USER,
            FOLDER,
            FILE,
            "Invented",
            "invented-query",
        )
    (client_span,) = spans
    urls = [
        client_span.attributes[k] for k in URL_ATTRIBUTES if k in client_span.attributes
    ]
    assert urls, f"no URL attribute in {dict(client_span.attributes)}"
    assert all(url == EXPECTED for url in urls), urls


@pytest.mark.parametrize("library", sorted(LIBRARIES))
async def test_async_client_span_url_is_templated(provider, library):
    tracer_provider, exporter = provider
    module, instrumentor = LIBRARIES[library]
    client = module.AsyncClient(
        transport=module.MockTransport(lambda request: module.Response(207))
    )
    instrumentor.instrument_client(
        client, tracer_provider=tracer_provider, request_hook=async_request_hook
    )
    async with client:
        response = await client.request("PROPFIND", URL)
    assert response.status_code == 207
    _assert_clean(exporter)


@pytest.mark.parametrize("library", sorted(LIBRARIES))
def test_sync_client_span_url_is_templated(provider, library):
    tracer_provider, exporter = provider
    module, instrumentor = LIBRARIES[library]
    client = module.Client(
        transport=module.MockTransport(lambda request: module.Response(200))
    )
    instrumentor.instrument_client(
        client, tracer_provider=tracer_provider, request_hook=request_hook
    )
    with client:
        response = client.get(URL)
    assert response.status_code == 200
    _assert_clean(exporter)


def test_other_targets_lose_their_query(provider):
    tracer_provider, exporter = provider
    client = httpx.Client(transport=httpx.MockTransport(lambda r: httpx.Response(200)))
    HTTPXClientInstrumentor.instrument_client(
        client, tracer_provider=tracer_provider, request_hook=request_hook
    )
    with client:
        client.get("http://qdrant.example.test:6333/collections/c1/points?wait=true")
    (span,) = exporter.get_finished_spans()
    for key in URL_ATTRIBUTES:
        if key in span.attributes:
            assert (
                span.attributes[key]
                == "http://qdrant.example.test:6333/collections/c1/points"
            )


def test_both_instrumentors_get_the_hooks(monkeypatch):
    calls: dict[str, dict] = {}

    def fake(name):
        def instrument(self, **kwargs):
            calls[name] = kwargs

        return instrument

    monkeypatch.setattr(HTTPX2ClientInstrumentor, "instrument", fake("httpx2"))
    monkeypatch.setattr(HTTPXClientInstrumentor, "instrument", fake("httpx"))

    http_client_hooks.instrument_http_clients()

    for name in ("httpx2", "httpx"):
        assert calls[name]["request_hook"] is request_hook
        assert calls[name]["async_request_hook"] is async_request_hook
