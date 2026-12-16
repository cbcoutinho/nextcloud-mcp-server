"""The server identifies itself as ``Nextcloud MCP Server/<version>`` (Deck card #2097).

The ``nextcloud_client`` package defaults to ``nextcloud-client/<version>``
(Deck card #2327), and the server overrides it, so neither shows up in Nextcloud
and ingress access logs as httpx2's generic UA. These tests check the header on the wire (through
``httpx2.MockTransport``) for each kind of client the server builds, and that
the string is spelled in one module only.
"""

import ast
import re
from collections.abc import Callable
from importlib.metadata import version
from pathlib import Path
from typing import Any

import httpx2
import nextcloud_client
import pytest
from nextcloud_client import NextcloudClient
from nextcloud_client.calendar import CalendarClient
from nextcloud_client.http import USER_AGENT as CLIENT_USER_AGENT
from nextcloud_client.http import nextcloud_httpx_client

import nextcloud_mcp_server
from nextcloud_mcp_server import api, user_agent
from nextcloud_mcp_server.auth.login_flow import LoginFlowV2Client
from nextcloud_mcp_server.document_processors.custom_http import CustomHTTPProcessor
from nextcloud_mcp_server.http import nextcloud_client_kwargs
from nextcloud_mcp_server.http import (
    nextcloud_httpx_client as server_nextcloud_httpx_client,
)
from nextcloud_mcp_server.user_agent import USER_AGENT, service_httpx_client

pytestmark = pytest.mark.unit

EXAMPLE_UA = "Example Agent/9.9.9"

#: Modules that build clients for services other than Nextcloud.
SERVICE_CLIENT_MODULES = {
    "app.py",
    "auth/cimd.py",
    "document_processors/collabora.py",
    "document_processors/custom_http.py",
    "document_processors/docling_serve.py",
    "document_processors/ocr.py",
    "document_processors/unstructured.py",
    "providers/gateway.py",
    "providers/gateway_batch.py",
    "providers/ollama.py",
    "providers/rerank.py",
    "vector/collection_metadata.py",
}


class _Recorder:
    """A MockTransport handler that keeps every request it sees."""

    def __init__(self, json: Any = None) -> None:
        self.requests: list[httpx2.Request] = []
        self._json = {} if json is None else json

    def __call__(self, request: httpx2.Request) -> httpx2.Response:
        self.requests.append(request)
        return httpx2.Response(200, json=self._json)

    @property
    def user_agents(self) -> list[str | None]:
        return [r.headers.get("User-Agent") for r in self.requests]


def _server_sources() -> dict[str, ast.Module]:
    sources = {}
    for pkg in (nextcloud_mcp_server, nextcloud_client):
        root = Path(pkg.__file__).parent
        for p in sorted(root.rglob("*.py")):
            sources[f"{pkg.__name__}/{p.relative_to(root).as_posix()}"] = ast.parse(
                p.read_text()
            )
    return sources


# --- the string -------------------------------------------------------------


def test_user_agent_is_the_product_and_package_version():
    assert re.fullmatch(r"Nextcloud MCP Server/\d+\.\d+\.\d+", USER_AGENT)
    assert USER_AGENT == f"Nextcloud MCP Server/{version('nextcloud-mcp-server')}"


def test_api_reexports_the_same_version():
    assert api.__version__ == user_agent.__version__


#: ``Nextcloud MCP Server/<something>``, but not the iCalendar PRODID
#: ``-//Nextcloud MCP Server//EN``.
_UA_SPELLING = re.compile(r"Nextcloud MCP Server/(?!/)")


def test_only_the_user_agent_module_spells_the_string():
    offenders = [
        f"{rel}:{node.lineno}"
        for rel, tree in _server_sources().items()
        if rel != "nextcloud_mcp_server/user_agent.py"
        for node in ast.walk(tree)
        if isinstance(node, ast.Constant)
        and isinstance(node.value, str)
        and _UA_SPELLING.search(node.value)
    ]
    assert not offenders, f"use user_agent.USER_AGENT instead: {offenders}"


def test_service_modules_use_the_shared_factory():
    """Every non-Nextcloud client goes through ``service_httpx_client``."""
    sources = _server_sources()
    missing = []
    for rel in sorted(SERVICE_CLIENT_MODULES):
        tree = sources[f"nextcloud_mcp_server/{rel}"]
        calls = [
            node
            for node in ast.walk(tree)
            if isinstance(node, ast.Call)
            and isinstance(node.func, ast.Name)
            and node.func.id == "service_httpx_client"
        ]
        if not calls:
            missing.append(rel)
    assert not missing, missing


# --- nextcloud_client.http.nextcloud_httpx_client ---------------------------


async def _ua_through(factory: Callable[..., httpx2.AsyncClient], **kwargs) -> str:
    recorder = _Recorder()
    async with factory(
        base_url="https://nc.example.com",
        transport=httpx2.MockTransport(recorder),
        **kwargs,
    ) as client:
        await client.get("/status.php")
    (request,) = recorder.requests
    return request.headers["User-Agent"]


async def test_client_factory_sends_the_given_user_agent_and_ocs_header():
    recorder = _Recorder()
    async with nextcloud_httpx_client(
        base_url="https://nc.example.com",
        transport=httpx2.MockTransport(recorder),
        user_agent=EXAMPLE_UA,
    ) as client:
        await client.get("/status.php")
    (request,) = recorder.requests
    assert request.headers["User-Agent"] == EXAMPLE_UA
    assert request.headers["OCS-APIRequest"] == "true"


def test_client_user_agent_is_the_package_and_its_version():
    """The package's own default, for users of ``nextcloud-client`` without the server."""
    assert re.fullmatch(r"nextcloud-client/\d+\.\d+\.\d+", CLIENT_USER_AGENT)
    assert CLIENT_USER_AGENT == f"nextcloud-client/{version('nextcloud-client')}"


async def test_client_factory_defaults_to_the_package_user_agent():
    assert await _ua_through(nextcloud_httpx_client) == CLIENT_USER_AGENT


async def test_client_factory_caller_header_overrides_user_agent():
    ua = await _ua_through(
        nextcloud_httpx_client,
        user_agent=EXAMPLE_UA,
        headers={"user-agent": "Caller/1.0"},
    )
    assert ua == "Caller/1.0"


# --- NextcloudClient --------------------------------------------------------


@pytest.fixture
def mock_nextcloud(monkeypatch) -> _Recorder:
    """Route every ``NextcloudClient`` built in the test to a MockTransport."""
    recorder = _Recorder(json={"id": 1, "title": "t", "content": "", "etag": "e"})
    monkeypatch.setattr(
        nextcloud_client,
        "nextcloud_httpx_transport",
        lambda **_: httpx2.MockTransport(recorder),
    )
    return recorder


async def test_server_built_client_sends_user_agent_on_api_calls(mock_nextcloud):
    client = NextcloudClient(
        base_url="https://nc.example.com",
        username="alice",
        auth=httpx2.BasicAuth("alice", "pw"),
        password="pw",
        **nextcloud_client_kwargs(),
    )
    await client.notes.get_note(note_id=1)
    assert mock_nextcloud.user_agents == [USER_AGENT]
    assert client.calendar._dav_client.headers["User-Agent"] == USER_AGENT


async def test_from_token_forwards_user_agent(mock_nextcloud):
    client = NextcloudClient.from_token(
        base_url="https://nc.example.com",
        token="tok",
        username="alice",
        user_agent=EXAMPLE_UA,
    )
    await client.notes.get_note(note_id=1)
    assert mock_nextcloud.user_agents == [EXAMPLE_UA]


async def test_standalone_client_sends_the_package_user_agent(mock_nextcloud):
    client = NextcloudClient(base_url="https://nc.example.com", username="alice")
    await client.notes.get_note(note_id=1)
    assert mock_nextcloud.user_agents == [CLIENT_USER_AGENT]
    assert client.calendar._dav_client.headers["User-Agent"] == CLIENT_USER_AGENT


# --- CalendarClient ---------------------------------------------------------


def test_calendar_client_sends_user_agent_beside_webcal_header():
    cal = CalendarClient(
        "https://nc.example.com", "alice", password="pw", user_agent=EXAMPLE_UA
    )
    headers = cal._dav_client.headers
    assert headers["User-Agent"] == EXAMPLE_UA
    assert headers["X-NC-CalDAV-Webcal-Caching"] == "On"


def test_calendar_client_defaults_to_the_package_user_agent():
    cal = CalendarClient("https://nc.example.com", "alice", password="pw")
    assert cal._dav_client.headers["User-Agent"] == CLIENT_USER_AGENT


# --- the server's wrappers --------------------------------------------------


async def test_server_nextcloud_wrapper_defaults_to_user_agent():
    assert await _ua_through(server_nextcloud_httpx_client) == USER_AGENT
    assert (
        await _ua_through(server_nextcloud_httpx_client, user_agent=EXAMPLE_UA)
        == EXAMPLE_UA
    )


async def test_service_factory_sends_user_agent_and_lets_callers_override():
    assert await _ua_through(service_httpx_client) == USER_AGENT
    assert (
        await _ua_through(service_httpx_client, headers={"User-Agent": "Caller/1.0"})
        == "Caller/1.0"
    )


async def test_service_factory_keeps_caller_headers():
    recorder = _Recorder()
    async with service_httpx_client(
        transport=httpx2.MockTransport(recorder), headers={"X-Custom": "1"}
    ) as client:
        await client.get("https://svc.example.com/health")
    assert recorder.requests[0].headers["X-Custom"] == "1"
    assert recorder.user_agents == [USER_AGENT]


# --- Login Flow v2 ----------------------------------------------------------


@pytest.mark.parametrize(
    ("kwargs", "expected"),
    [
        ({}, "nextcloud-mcp-server"),
        ({"user_agent": "Example Client"}, "Example Client"),
    ],
)
async def test_login_flow_init_sends_its_own_user_agent(monkeypatch, kwargs, expected):
    """Nextcloud names the app password after this UA, so it keeps its own default."""
    from nextcloud_mcp_server.auth import login_flow

    recorder = _Recorder(
        json={
            "login": "https://nc.example.com/login/v2/grant?token=abc",
            "poll": {"endpoint": "https://nc.example.com/login/v2/poll", "token": "t"},
        }
    )
    monkeypatch.setattr(
        login_flow,
        "nextcloud_httpx_client",
        lambda **kw: server_nextcloud_httpx_client(
            transport=httpx2.MockTransport(recorder), **kw
        ),
    )

    await LoginFlowV2Client("https://nc.example.com").initiate(**kwargs)

    assert recorder.user_agents == [expected]


# --- document processors ----------------------------------------------------


async def test_custom_http_health_check_sends_user_agent(monkeypatch):
    recorder = _Recorder()
    real_client = httpx2.AsyncClient
    monkeypatch.setattr(
        httpx2,
        "AsyncClient",
        lambda **kw: real_client(transport=httpx2.MockTransport(recorder), **kw),
    )

    assert await CustomHTTPProcessor(api_url="https://ocr.example.com/x").health_check()

    assert recorder.user_agents == [USER_AGENT]
