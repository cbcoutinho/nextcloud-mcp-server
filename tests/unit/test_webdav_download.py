"""``nc_webdav_download_file`` and the ``nc://Files/{file_id}/{etag}`` resource.

The tool issues a ``ResourceLink``. The resource serves the original bytes, and
re-checks access on every read with nothing kept from issuing time (GH #2005,
ADR-043 §5). The last tests read the resource over a real streamable HTTP
transport, to pin where the SDK client's default event-size limit falls.
"""

import base64
import hashlib
import json
import os
import re
import socket
import threading
import time
from collections.abc import Iterator
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

import httpx2
import pytest
import uvicorn
from mcp import ClientSession
from mcp.client.streamable_http import streamable_http_client
from mcp.server.mcpserver import MCPServer
from mcp.server.mcpserver.exceptions import ResourceError, ToolError
from mcp.shared.exceptions import MCPError
from mcp.types import BlobResourceContents, ResourceLink, TextContent
from nextcloud_client.webdav import OversizeDownload

from nextcloud_mcp_server.models.webdav import DownloadFileResponse
from nextcloud_mcp_server.server.webdav_download import (
    BLOB_MIME_TYPE,
    configure_webdav_download_tools,
    file_uri,
)

pytestmark = pytest.mark.unit

_MODULE = "nextcloud_mcp_server.server.webdav_download"
_MIB = 1024 * 1024


def _http_error(status: int) -> httpx2.HTTPStatusError:
    request = httpx2.Request("PROPFIND", "http://test.local/remote.php/dav/files/u")
    response = httpx2.Response(status, request=request)
    return httpx2.HTTPStatusError(str(status), request=request, response=response)


class FakeWebDAV:
    """Files keyed by path, as one user sees them. Only what the code calls."""

    def __init__(self) -> None:
        self.files: dict[str, dict] = {}
        self.read_file_capped = AsyncMock(side_effect=self._read_file_capped)
        # Bytes the GET returns, when they differ from what PROPFIND listed.
        self.served: dict[str, tuple[bytes, str]] = {}

    def add(
        self,
        path: str,
        data: bytes = b"",
        *,
        file_id: int = 42,
        etag: str = "etag1",
        content_type: str = "application/zip",
        is_directory: bool = False,
        size: int | None = None,
    ) -> None:
        self.files[path] = {
            "id": file_id,
            "path": path,
            "data": data,
            "etag": etag,
            "content_type": content_type,
            "is_directory": is_directory,
            "size": len(data) if size is None else size,
        }

    async def find_files_by_ids(self, ids: list[int]) -> list[dict]:
        return [
            {"file_id": f["id"], "path": f["path"], "size": f["size"]}
            for f in self.files.values()
            if f["id"] in ids
        ]

    async def get_file_info(self, path: str) -> dict:
        f = self.files.get(path)
        if f is None:
            raise _http_error(404)
        return {k: v for k, v in f.items() if k != "data"} | {
            "name": path.rsplit("/", 1)[-1]
        }

    async def _read_file_capped(
        self, path: str, max_bytes: int
    ) -> tuple[bytes, str, str]:
        if path in self.served:
            data, etag = self.served[path]
            content_type = "application/octet-stream"
        else:
            f = self.files[path]
            data, content_type, etag = f["data"], f["content_type"], f["etag"]
        # Like the real client: the cap is enforced on what arrives.
        if len(data) > max_bytes:
            raise OversizeDownload(
                f"Download of {path!r} exceeded {max_bytes} bytes",
                size=max_bytes + 1,
            )
        return data, content_type, etag


@pytest.fixture(autouse=True)
def basicauth_mode():
    """``require_scopes`` on its BasicAuth pass-through path, as in
    ``test_webdav_view_image.py``. Scope refusal is in test_resource_scopes.py."""
    with patch(
        "nextcloud_mcp_server.auth.scope_authorization.get_settings",
        return_value=SimpleNamespace(enable_login_flow=False),
    ):
        yield


@pytest.fixture
def state(mocker):
    webdav = FakeWebDAV()
    st = SimpleNamespace(webdav=webdav, excluded=set(), max_mb=10.0)
    client = SimpleNamespace(webdav=webdav)

    async def excluded(*_, **__):
        return st.excluded

    mocker.patch(f"{_MODULE}.get_client", AsyncMock(return_value=client))
    mocker.patch(f"{_MODULE}.get_excluded_file_paths", side_effect=excluded)
    # The tool resolves its path through the shared helper in tag_exclusion.
    mocker.patch(
        "nextcloud_mcp_server.server.tag_exclusion.get_excluded_file_paths",
        side_effect=excluded,
    )
    mocker.patch(
        f"{_MODULE}.get_settings",
        side_effect=lambda: SimpleNamespace(webdav_download_max_mb=st.max_mb),
    )
    mocker.patch(f"{_MODULE}.astrolabe_browser_base", return_value="https://cloud.test")
    return st


@pytest.fixture
def mcp() -> MCPServer:
    server = MCPServer(name="test-download")
    configure_webdav_download_tools(server)
    return server


async def _issue(mcp: MCPServer, path: str):
    return await mcp.call_tool("nc_webdav_download_file", {"path": path})


async def _read(mcp: MCPServer, uri: str) -> bytes:
    (content,) = list(await mcp.read_resource(uri))
    assert content.mime_type == BLOB_MIME_TYPE
    assert isinstance(content.content, bytes)
    return content.content


# ── The tool ────────────────────────────────────────────────────────────


async def test_tool_returns_a_resource_link_text_and_structured_metadata(mcp, state):
    data = os.urandom(1198)
    state.webdav.add("Archive/bundle.zip", data, file_id=7, etag="abc123")

    result = await _issue(mcp, "Archive/bundle.zip")

    link, text = result.content
    assert isinstance(link, ResourceLink)
    assert link.uri == "nc://Files/7/abc123"
    assert (link.name, link.mime_type, link.size) == (
        "bundle.zip",
        "application/zip",
        1198,
    )
    assert isinstance(text, TextContent)
    assert "resources/read" in text.text and link.uri in text.text
    sc = DownloadFileResponse.model_validate(result.structured_content)
    assert sc.etag == "abc123"
    assert sc.url == "https://cloud.test/index.php/f/7"
    assert (sc.name, sc.size, sc.file_id) == ("bundle.zip", 1198, 7)
    # Never the bytes, in any form.
    dumped = json.dumps(result.model_dump(mode="json", by_alias=True))
    assert base64.b64encode(data).decode() not in dumped


async def test_issued_uri_names_the_file_by_id_and_etag_only(mcp, state):
    state.webdav.add("Private/salary review 2026.pdf", b"%PDF", file_id=9001)

    uri = (await _issue(mcp, "Private/salary review 2026.pdf")).content[0].uri

    assert re.fullmatch(r"nc://Files/9001/[A-Za-z0-9%._~-]+", str(uri))
    assert "salary" not in str(uri) and "Private" not in str(uri)


def test_etag_is_percent_encoded_in_the_uri():
    assert file_uri(5, "a/b c") == "nc://Files/5/a%2Fb%20c"


async def test_tool_is_read_only_and_open_world(mcp):
    (tool,) = [t for t in await mcp.list_tools() if t.name == "nc_webdav_download_file"]
    assert tool.annotations.read_only_hint is True
    assert tool.annotations.open_world_hint is True


@pytest.mark.parametrize(
    ("content_type", "name", "expected"),
    [
        ("application/zip", "a.zip", "application/zip"),
        ("Application/PDF; charset=binary", "a.pdf", "application/pdf"),
        ("application/octet-stream", "a.docx", None),  # guessed from the name
        ("", "a.png", "image/png"),
        ("", "data.unknownext", BLOB_MIME_TYPE),
        ("application/octet-stream", "noext", BLOB_MIME_TYPE),
    ],
)
async def test_mime_type_is_normalised_with_octet_stream_fallback(
    mcp, state, content_type, name, expected
):
    import mimetypes  # noqa: PLC0415

    state.webdav.add(name, b"x", content_type=content_type)

    link = (await _issue(mcp, name)).content[0]

    assert link.mime_type == (expected or mimetypes.guess_type(name)[0])


async def test_tool_refuses_an_excluded_path(mcp, state):
    state.webdav.add("Secret/a.zip", b"x")
    state.excluded = {"Secret"}

    with pytest.raises(ToolError, match="excluded tag"):
        await _issue(mcp, "Secret/a.zip")


async def test_tool_refuses_a_folder(mcp, state):
    state.webdav.add("Folder", is_directory=True, content_type="httpd/unix-directory")

    with pytest.raises(ToolError, match="is a folder"):
        await _issue(mcp, "Folder")


async def test_tool_refuses_a_file_over_the_cap(mcp, state):
    state.max_mb = 1.0
    state.webdav.add("big.zip", size=_MIB + 1)

    with pytest.raises(ToolError, match=rf"{_MIB + 1} bytes.*{_MIB}-byte"):
        await _issue(mcp, "big.zip")


async def test_tool_reports_a_missing_file(mcp, state):
    with pytest.raises(ToolError, match="File not found"):
        await _issue(mcp, "gone.zip")


# ── The resource ────────────────────────────────────────────────────────


async def test_binary_round_trip_is_byte_for_byte(mcp, state):
    data = bytes(range(256)) * 37 + b"\x00\xff\r\n"
    state.webdav.add("a.bin", data, file_id=3, etag="e3")

    uri = (await _issue(mcp, "a.bin")).content[0].uri

    assert await _read(mcp, str(uri)) == data
    # Repeated reads until the file changes.
    assert await _read(mcp, str(uri)) == data


async def test_resources_read_serves_a_single_blob(mcp, state):
    """Through the SDK's own request handler, as a client sees it."""
    from mcp.types import ReadResourceRequestParams  # noqa: PLC0415

    data = os.urandom(5000)
    state.webdav.add("a.bin", data, file_id=3, etag="e3")
    ctx = SimpleNamespace(session=None, request_id=1, meta=None)

    result = await mcp._handle_read_resource(
        ctx, ReadResourceRequestParams(uri="nc://Files/3/e3")
    )

    (blob,) = result.contents
    assert isinstance(blob, BlobResourceContents)
    assert blob.mime_type == BLOB_MIME_TYPE
    assert base64.b64decode(blob.blob) == data


async def test_unknown_or_inaccessible_id_is_not_found(mcp, state):
    with pytest.raises(ResourceError, match="not found or not accessible"):
        await _read(mcp, "nc://Files/404/e1")
    state.webdav.read_file_capped.assert_not_awaited()


async def test_folder_is_not_found(mcp, state):
    state.webdav.add("Folder", file_id=5, etag="e5", is_directory=True)

    with pytest.raises(ResourceError, match="not found or not accessible"):
        await _read(mcp, "nc://Files/5/e5")
    state.webdav.read_file_capped.assert_not_awaited()


async def test_excluded_file_is_refused(mcp, state):
    state.webdav.add("Secret/a.zip", b"x", file_id=6, etag="e6")
    state.excluded = {"Secret"}

    with pytest.raises(ResourceError, match="not found or not accessible"):
        await _read(mcp, "nc://Files/6/e6")
    state.webdav.read_file_capped.assert_not_awaited()


async def test_changed_file_is_a_conflict_without_bytes(mcp, state):
    state.webdav.add("a.zip", b"new", file_id=8, etag="e-new")

    with pytest.raises(ResourceError, match="Conflict"):
        await _read(mcp, "nc://Files/8/e-old")
    state.webdav.read_file_capped.assert_not_awaited()


async def test_change_between_propfind_and_get_is_a_conflict(mcp, state):
    state.webdav.add("a.zip", b"old", file_id=8, etag="e1")
    state.webdav.served["a.zip"] = (b"changed", "e2")

    with pytest.raises(ResourceError, match="Conflict"):
        await _read(mcp, "nc://Files/8/e1")


async def test_listed_size_over_the_cap_is_refused_before_download(mcp, state):
    state.max_mb = 1.0
    state.webdav.add("big.zip", file_id=10, etag="e", size=_MIB + 1)

    with pytest.raises(ResourceError, match=rf"{_MIB + 1} bytes.*{_MIB}-byte"):
        await _read(mcp, "nc://Files/10/e")
    state.webdav.read_file_capped.assert_not_awaited()


async def test_actual_length_over_the_cap_is_refused_after_download(mcp, state):
    """The listed size can be stale or wrong. No partial data comes back."""
    state.max_mb = 1.0
    state.webdav.add("big.zip", b"small", file_id=10, etag="e")
    state.webdav.served["big.zip"] = (b"x" * (_MIB + 1), "e")

    with pytest.raises(ResourceError, match=rf"{_MIB + 1} bytes.*{_MIB}-byte") as exc:
        await _read(mcp, "nc://Files/10/e")
    # The download is capped while it streams, at the same cap.
    state.webdav.read_file_capped.assert_awaited_once_with("big.zip", _MIB)
    # A refusal names the file id, never the path.
    assert "big.zip" not in str(exc.value)


# ── Over streamable HTTP, with the SDK client ───────────────────────────


@pytest.fixture
def http_url(mcp, state) -> Iterator[str]:
    """The test server, served over streamable HTTP (SSE) on a free port."""
    app = mcp.streamable_http_app()
    sock = socket.socket()
    sock.bind(("127.0.0.1", 0))
    port = sock.getsockname()[1]
    server = uvicorn.Server(uvicorn.Config(app, log_level="warning"))
    thread = threading.Thread(
        target=server.run, kwargs={"sockets": [sock]}, daemon=True
    )
    thread.start()
    deadline = time.monotonic() + 10
    while not server.started:
        if time.monotonic() > deadline or not thread.is_alive():
            pytest.fail("in-process MCP server did not start")
        time.sleep(0.02)
    try:
        yield f"http://127.0.0.1:{port}/mcp"
    finally:
        server.should_exit = True
        thread.join(timeout=10)
        sock.close()


async def _read_over_http(url: str, uri: str, **client_kwargs) -> bytes:
    async with streamable_http_client(url, **client_kwargs) as (read, write):
        async with ClientSession(read, write) as session:
            await session.initialize()
            result = await session.read_resource(uri)
    (blob,) = result.contents
    assert isinstance(blob, BlobResourceContents)
    return base64.b64decode(blob.blob)


async def test_sdk_client_limits_over_streamable_http(state, http_url):
    """A file under 780,000 bytes reads with the client's defaults. A larger
    one needs a raised ``max_sse_event_size``, and with the default it fails
    with an error rather than truncated data."""
    small, large = os.urandom(770_000), os.urandom(2 * _MIB)
    state.webdav.add("small.bin", small, file_id=1, etag="s")
    state.webdav.add("large.bin", large, file_id=2, etag="l")

    got = await _read_over_http(http_url, "nc://Files/1/s")
    assert hashlib.sha256(got).digest() == hashlib.sha256(small).digest()

    got = await _read_over_http(http_url, "nc://Files/2/l", max_sse_event_size=4 * _MIB)
    assert got == large

    with pytest.raises(BaseExceptionGroup) as exc_info:
        await _read_over_http(http_url, "nc://Files/2/l")
    assert exc_info.group_contains(MCPError, match="exceeded the 1048576 byte limit")
