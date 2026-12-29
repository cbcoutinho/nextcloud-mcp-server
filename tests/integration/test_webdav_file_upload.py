"""Uploading a file through the MCP Files extension, end to end (GH #1831).

A real client against the single-user MCP service (port 8000) and a real
Nextcloud: call, upload over HTTP, retry, and the file's bytes in Nextcloud.
"""

import json
import os
import uuid

import httpx2
import pytest
from mcp.client.client import Client
from mcp.extensions.files.client import FilesClientExtension
from nextcloud_client import NextcloudClient

pytestmark = pytest.mark.integration

MCP_URL = "http://localhost:8000/mcp"
TOOL = "nc_webdav_upload_file"
#: Over the 1 MiB that the extension sends inside the call.
LARGE = 3 * 1024 * 1024


class RecordingTransport(httpx2.AsyncHTTPTransport):
    """Records the file transfers. MCP messages use another transport."""

    def __init__(self) -> None:
        super().__init__()
        self.transfers: list[tuple[str, str]] = []

    async def handle_async_request(self, request: httpx2.Request) -> httpx2.Response:
        self.transfers.append((request.method, request.url.path))
        return await super().handle_async_request(request)


@pytest.fixture
async def folder(nc_client: NextcloudClient):
    name = f"mcp_test_upload_{uuid.uuid4().hex[:8]}"
    await nc_client.webdav.create_directory(name)
    yield name
    await nc_client.webdav.delete_resource(name)


async def _upload(content: bytes, **arguments):
    """Call the tool with an attached file. Returns the result and the transfers."""
    transport = RecordingTransport()
    extension = FilesClientExtension(transport=transport)
    async with Client(MCP_URL, extensions=[extension]) as client:
        file = await client.extension(FilesClientExtension).attach(
            content, name="attached.bin"
        )
        result = await client.call_tool(TOOL, {"file": file, **arguments})
    return result, transport.transfers


async def test_large_file_is_uploaded_and_arrives_intact(
    nc_client: NextcloudClient, folder: str
):
    content = os.urandom(LARGE)

    result, transfers = await _upload(content, path=f"{folder}/large.bin")

    assert not result.is_error, result.content
    data = json.loads(result.content[0].text)
    assert (data["created"], data["size"]) == (True, LARGE)
    assert len(transfers) == 1
    method, url_path = transfers[0]
    assert method == "PUT"
    assert url_path.startswith("/mcp/files/")
    stored, _, etag = await nc_client.webdav.read_file(f"{folder}/large.bin")
    assert stored == content
    assert data["etag"] == etag


async def test_small_file_travels_in_the_call(nc_client: NextcloudClient, folder: str):
    result, transfers = await _upload(b"small", path=f"{folder}/small.bin")

    assert not result.is_error, result.content
    assert transfers == []
    stored, _, _ = await nc_client.webdav.read_file(f"{folder}/small.bin")
    assert stored == b"small"


async def test_overwrite_needs_the_current_etag(
    nc_client: NextcloudClient, folder: str
):
    path = f"{folder}/versioned.bin"
    written = await nc_client.webdav.write_file(path, b"first")
    content = os.urandom(LARGE)

    for stale in ({}, {"if_match": "0123456789abcdef"}):
        result, transfers = await _upload(content, path=path, **stale)
        assert result.is_error
        assert transfers == [], "refused only after the upload"
    stored, _, _ = await nc_client.webdav.read_file(path)
    assert stored == b"first"

    result, _ = await _upload(content, path=path, if_match=written["etag"])
    assert not result.is_error, result.content
    stored, _, _ = await nc_client.webdav.read_file(path)
    assert stored == content


@pytest.mark.parametrize(
    ("arguments", "message"),
    [
        ({}, "path: Field required"),
        ({"path": "x.bin", "overwrite": True}, "unknown argument(s) 'overwrite'"),
        ({"path": "no-such-folder/x.bin"}, "'no-such-folder' does not exist"),
    ],
)
async def test_bad_call_is_refused_before_the_upload(arguments, message):
    result, transfers = await _upload(bytes(LARGE), **arguments)

    assert result.is_error
    assert message in result.content[0].text
    assert transfers == []


async def test_tool_is_listed_only_for_clients_with_the_extension():
    async def listed(**kwargs) -> set[str]:
        async with Client(MCP_URL, **kwargs) as client:
            return {tool.name for tool in (await client.list_tools()).tools}

    assert await listed(extensions=[FilesClientExtension()]) - await listed() == {TOOL}
