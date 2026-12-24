"""WebDAV MOVE/COPY and restores against Nextcloud served from a subfolder.

GH #2100: with the client pointed at ``http://host/nextcloud``, the request URL
kept the ``/nextcloud`` subpath (httpx2 merges it in), but the ``Destination``
and tagged ``If:`` headers did not. sabre/dav then answered 403 "Requested uri
(/remote.php/dav/files/...) is out of base uri (/nextcloud/remote.php/dav/)"
and nothing moved. Without the fix, every test below fails that way.

The stack serves the same Nextcloud at ``/nextcloud`` through an Apache
``Alias`` in the ``app`` container (``tests/fixtures/apache-subpath.conf``,
mounted by docker-compose). Nextcloud derives its webroot from each request,
so the root URL keeps working for every other test.

Marked ``subpath`` only (not ``integration``), so the existing lanes'
marker expressions leave it out; run it with ``-m subpath``.
"""

import logging
import os
import uuid
import xml.etree.ElementTree as ET
from collections.abc import AsyncGenerator

import anyio
import httpx2
import pytest
from nextcloud_client import NextcloudClient

from nextcloud_mcp_server.http import nextcloud_client_kwargs

logger = logging.getLogger(__name__)

pytestmark = pytest.mark.subpath

SUBPATH = "/nextcloud"
DAV_PREFIX = f"{SUBPATH}/remote.php/dav/"


def _credentials() -> tuple[str, str, str]:
    host = os.environ["NEXTCLOUD_HOST"].rstrip("/")
    return host, os.environ["NEXTCLOUD_USERNAME"], os.environ["NEXTCLOUD_PASSWORD"]


@pytest.fixture(scope="module")
async def subpath_client() -> AsyncGenerator[NextcloudClient, None]:
    """A NextcloudClient whose base URL is the ``/nextcloud`` subfolder."""
    host, username, password = _credentials()
    client = NextcloudClient(
        base_url=f"{host}{SUBPATH}",
        username=username,
        auth=httpx2.BasicAuth(username, password),
        password=password,
        **nextcloud_client_kwargs(),
    )
    try:
        yield client
    finally:
        await client.close()


@pytest.fixture
async def workspace(
    subpath_client: NextcloudClient,
) -> AsyncGenerator[tuple[str, str], None]:
    """A source folder and an ``Archive <id>`` folder (with a space), removed after."""
    suffix = uuid.uuid4().hex[:8]
    source_dir = f"mcp_subpath_{suffix}"
    archive_dir = f"Archive {suffix}"
    for folder in (source_dir, archive_dir):
        await subpath_client.webdav.create_directory(folder)
    yield source_dir, archive_dir
    for folder in (source_dir, archive_dir):
        try:
            await subpath_client.webdav.delete_resource(folder)
        except Exception as e:
            logger.debug("Cleanup of %s: %s", folder, e)


async def _read(client: NextcloudClient, path: str) -> bytes:
    content, _, _ = await client.webdav.read_file(path)
    return content


async def _exists(client: NextcloudClient, path: str) -> bool:
    try:
        await client.webdav.read_file(path)
    except httpx2.HTTPStatusError as e:
        if e.response.status_code == 404:
            return False
        raise
    return True


async def test_subfolder_is_in_effect():
    """A PROPFIND through /nextcloud answers with hrefs under /nextcloud.

    Guards the rest of this module: if the alias were missing or ignored, the
    other tests could pass against a root install and prove nothing.
    """
    host, username, password = _credentials()
    async with httpx2.AsyncClient(auth=(username, password), timeout=30) as http:
        response = await http.request(
            "PROPFIND",
            f"{host}{DAV_PREFIX}files/{username}/",
            headers={"Depth": "0"},
        )
    assert response.status_code == 207, response.text
    hrefs = [el.text or "" for el in ET.fromstring(response.content).iter("{DAV:}href")]
    assert hrefs, "PROPFIND returned no hrefs"
    assert all(href.startswith(DAV_PREFIX) for href in hrefs), hrefs


@pytest.mark.parametrize("method", ["move_resource", "copy_resource"])
async def test_move_and_copy_into_folder_with_space(
    subpath_client: NextcloudClient, workspace: tuple[str, str], method: str
):
    source_dir, archive_dir = workspace
    source = f"{source_dir}/note.txt"
    destination = f"{archive_dir}/Moved note.txt"
    await subpath_client.webdav.write_file(source, b"subpath body", "text/plain")

    result = await getattr(subpath_client.webdav, method)(source, destination)

    assert result["status_code"] in (201, 204), result
    assert await _read(subpath_client, destination) == b"subpath body"
    assert await _exists(subpath_client, source) is (method == "copy_resource")


async def test_move_with_destination_etag(
    subpath_client: NextcloudClient, workspace: tuple[str, str]
):
    """The tagged ``If:`` header names the destination under the subpath too."""
    source_dir, archive_dir = workspace
    source = f"{source_dir}/new.txt"
    destination = f"{archive_dir}/Moved note.txt"
    await subpath_client.webdav.write_file(source, b"new", "text/plain")
    await subpath_client.webdav.write_file(destination, b"old", "text/plain")
    _, _, etag = await subpath_client.webdav.read_file(destination)
    assert etag

    result = await subpath_client.webdav.move_resource(
        source, destination, overwrite=True, if_destination_match=etag
    )

    assert result["status_code"] in (201, 204), result
    assert await _read(subpath_client, destination) == b"new"
    assert await _exists(subpath_client, source) is False


async def test_restore_from_trash(
    subpath_client: NextcloudClient, workspace: tuple[str, str]
):
    source_dir, _ = workspace
    name = f"trashed_{uuid.uuid4().hex[:8]}.txt"
    path = f"{source_dir}/{name}"
    await subpath_client.webdav.write_file(path, b"trashed", "text/plain")
    await subpath_client.webdav.delete_resource(path)

    trash = await subpath_client.webdav.list_trash()
    entry = next((i for i in trash if i.get("original_location") == path), None)
    assert entry is not None, f"{name} not found in trash"

    await subpath_client.webdav.restore_from_trash(entry["id"])

    assert await _read(subpath_client, path) == b"trashed"


async def test_restore_version(
    subpath_client: NextcloudClient, workspace: tuple[str, str]
):
    source_dir, _ = workspace
    path = f"{source_dir}/versioned.txt"
    await subpath_client.webdav.write_file(path, b"first", "text/plain")
    # Versions are keyed by mtime in whole seconds: wait one out first.
    await anyio.sleep(1.1)
    _, _, etag = await subpath_client.webdav.read_file(path)
    await subpath_client.webdav.write_file(path, b"second", "text/plain", if_match=etag)

    info = await subpath_client.webdav.get_file_info(path)
    listing = await subpath_client.webdav.list_versions(
        path, current_modified=(info or {}).get("last_modified")
    )
    historical = [v for v in listing["versions"] if v["is_current"] is False]
    assert historical, f"no earlier version stored: {listing['versions']}"

    await subpath_client.webdav.restore_version(path, historical[0]["version_id"])

    assert await _read(subpath_client, path) == b"first"
