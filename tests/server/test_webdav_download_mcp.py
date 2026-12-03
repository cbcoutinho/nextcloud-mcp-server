"""End-to-end tests for ``nc_webdav_download_file`` and ``nc://Files/{id}/{etag}``.

Each test uploads its own binary file over WebDAV, issues a link through the
MCP client, reads it with ``resources/read`` and compares checksums, so the
assertions are about the bytes a client really receives (GH #2005).
"""

import base64
import hashlib
import io
import os
import uuid
import zipfile

import pytest
from mcp.shared.exceptions import MCPError

from tests.conftest import create_mcp_client_session

pytestmark = [pytest.mark.integration]


def _zip(payload_bytes: int) -> bytes:
    """A real ZIP archive of about ``payload_bytes``, incompressible content."""
    out = io.BytesIO()
    with zipfile.ZipFile(out, "w", zipfile.ZIP_STORED) as zf:
        zf.writestr("payload.bin", os.urandom(payload_bytes))
    return out.getvalue()


@pytest.fixture
async def uploaded(nc_client):
    """Upload bytes as ``mcp_download_<uuid><suffix>``. Deleted afterwards."""
    created: list[str] = []

    async def _upload(body: bytes, suffix: str, content_type: str) -> str:
        path = f"mcp_download_{uuid.uuid4().hex[:8]}{suffix}"
        await nc_client.webdav.write_file(path, body, content_type)
        created.append(path)
        return path

    yield _upload

    for path in created:
        try:
            await nc_client.webdav.delete_resource(path)
        except Exception:  # noqa: BLE001 - best-effort cleanup
            pass


async def _blob(session, uri: str) -> bytes:
    result = await session.read_resource(uri)
    (content,) = result.contents
    return base64.b64decode(content.blob)


def _sha(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


async def test_zip_round_trip_twice_with_matching_checksums(nc_mcp_client, uploaded):
    body = _zip(300_000)
    path = await uploaded(body, ".zip", "application/zip")

    result = await nc_mcp_client.call_tool("nc_webdav_download_file", {"path": path})

    assert result.is_error is False, result.content
    link = result.content[0]
    assert link.type == "resource_link"
    assert link.name == path
    assert link.size == len(body)
    assert link.mime_type == "application/zip"
    assert path not in str(link.uri)
    assert result.structured_content["etag"]
    # Repeated reads of the same link.
    assert _sha(await _blob(nc_mcp_client, str(link.uri))) == _sha(body)
    assert _sha(await _blob(nc_mcp_client, str(link.uri))) == _sha(body)


async def test_link_is_refused_once_the_file_changes(
    nc_client, nc_mcp_client, uploaded
):
    path = await uploaded(_zip(1000), ".zip", "application/zip")
    result = await nc_mcp_client.call_tool("nc_webdav_download_file", {"path": path})
    uri = str(result.content[0].uri)

    await nc_client.webdav.write_file(path, _zip(1000), "application/zip")

    with pytest.raises(MCPError, match="Conflict"):
        await nc_mcp_client.read_resource(uri)


async def test_larger_file_reads_with_a_raised_sse_event_limit(uploaded):
    """Over 1 MiB of base64, past the SDK client's default event limit."""
    body = _zip(3 * 1024 * 1024)
    path = await uploaded(body, ".zip", "application/zip")

    async with create_mcp_client_session(
        url="http://localhost:8000/mcp",
        client_name="Download MCP (raised SSE limit)",
        max_sse_event_size=16 * 1024 * 1024,
    ) as session:
        result = await session.call_tool("nc_webdav_download_file", {"path": path})
        assert result.is_error is False, result.content
        got = await _blob(session, str(result.content[0].uri))

    assert _sha(got) == _sha(body)


async def test_folder_is_refused(nc_client, nc_mcp_client):
    folder = f"mcp_download_dir_{uuid.uuid4().hex[:8]}"
    await nc_client.webdav.create_directory(folder)
    try:
        result = await nc_mcp_client.call_tool(
            "nc_webdav_download_file", {"path": folder}
        )
        assert result.is_error is True
        assert "folder" in result.content[0].text
    finally:
        await nc_client.webdav.delete_resource(folder)
