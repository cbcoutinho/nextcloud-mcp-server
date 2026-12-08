"""Unit tests for the Photos albums client.

The XML shapes are those a Nextcloud served from ``/nextcloud`` returns.
"""

from unittest.mock import AsyncMock

import pytest
from httpx2 import AsyncClient, MockTransport, Response
from nextcloud_client.photos import PhotosClient, validate_album_name

pytestmark = pytest.mark.unit

HOME = "/nextcloud/remote.php/dav/photos/brad/albums"


def _multistatus(*responses: str) -> bytes:
    return (
        '<?xml version="1.0"?><d:multistatus xmlns:d="DAV:" '
        'xmlns:oc="http://owncloud.org/ns" xmlns:nc="http://nextcloud.org/ns">'
        + "".join(responses)
        + "</d:multistatus>"
    ).encode()


def _response(href: str, found: str, missing: str = "") -> str:
    body = (
        f"<d:response><d:href>{href}</d:href><d:propstat><d:prop>{found}</d:prop>"
        "<d:status>HTTP/1.1 200 OK</d:status></d:propstat>"
    )
    if missing:
        body += (
            f"<d:propstat><d:prop>{missing}</d:prop>"
            "<d:status>HTTP/1.1 404 Not Found</d:status></d:propstat>"
        )
    return body + "</d:response>"


ALBUM = _multistatus(
    _response(f"{HOME}/mcp-test-1/", "<nc:nbItems>1</nc:nbItems>", "<oc:fileid/>"),
    _response(
        f"{HOME}/mcp-test-1/1835495-Screen%20shot.jpg",
        "<oc:fileid>1835495</oc:fileid><nc:file-name>Screen shot.jpg</nc:file-name>"
        "<nc:photos-collection-file-original-filename>/Pictures/Camera Uploads/"
        "Screen shot.jpg</nc:photos-collection-file-original-filename>"
        "<nc:photos-album-file-origin>user</nc:photos-album-file-origin>",
        "<nc:nbItems/>",
    ),
)


@pytest.fixture
def requests() -> list:
    return []


def _client(requests: list, content: bytes = b"") -> PhotosClient:
    def handler(request):
        requests.append(request)
        status = 207 if request.method == "PROPFIND" else 201
        return Response(status, content=content)

    http = AsyncClient(
        base_url="https://cloud.example/nextcloud", transport=MockTransport(handler)
    )
    client = PhotosClient(http, "brad")
    client._ensure_principal_id = AsyncMock()
    return client


async def test_list_albums(requests):
    client = _client(
        requests,
        _multistatus(
            _response(f"{HOME}/", "", "<nc:nbItems/>"),
            _response(
                f"{HOME}/Summer%202026/",
                "<nc:nbItems>3</nc:nbItems>",
                "<nc:location/>",
            ),
        ),
    )

    [album] = await client.list_albums()

    assert (album.name, album.item_count, album.location) == ("Summer 2026", 3, None)
    assert album.shared_with_you is False
    assert requests[0].url.path == HOME


async def test_list_shared_albums_uses_the_shared_tree(requests):
    client = _client(requests, _multistatus(_response(f"{HOME}/", "")))

    assert await client.list_albums(shared=True) == []
    assert requests[0].url.path.endswith("/photos/brad/sharedalbums")


async def test_list_album_files(requests):
    [entry] = await _client(requests, ALBUM).list_album_files("mcp-test-1")

    assert entry.model_dump() == {
        "file_id": 1835495,
        "name": "Screen shot.jpg",
        "path": "/Pictures/Camera Uploads/Screen shot.jpg",
        "origin": "user",
    }


async def test_create_album_encodes_the_name(requests):
    await _client(requests).create_album("Trip #1")

    assert requests[0].method == "MKCOL"
    assert requests[0].url.raw_path.endswith(b"/albums/Trip%20%231")


async def test_add_file_keeps_the_subfolder_and_never_overwrites(requests):
    await _client(requests).add_file("My Album", "/Pictures/a b.jpg")

    [request] = requests
    assert request.method == "COPY"
    assert request.url.path == "/nextcloud/remote.php/dav/files/brad/Pictures/a b.jpg"
    assert request.headers["Destination"] == f"{HOME}/My%20Album/a%20b.jpg"
    assert request.headers["Overwrite"] == "F"


async def test_remove_file_deletes_only_the_entry(requests):
    await _client(requests).remove_file("mcp-test-1", 1835495, "a.jpg")

    assert requests[0].method == "DELETE"
    assert requests[0].url.path == f"{HOME}/mcp-test-1/1835495-a.jpg"


@pytest.mark.parametrize("name", ["", "  ", ".", "..", "a/b", "a\\b", "../x"])
def test_invalid_album_names(name):
    with pytest.raises(ValueError):
        validate_album_name(name)


@pytest.mark.parametrize("name", ["", "x/..", "../../albums"])
async def test_remove_file_cannot_reach_the_album_itself(requests, name):
    with pytest.raises(ValueError):
        await _client(requests).remove_file("mcp-test-1", 1, name)
    assert requests == []


async def test_add_file_refuses_traversal(requests):
    with pytest.raises(ValueError):
        await _client(requests).add_file("a", "../secret")
    assert requests == []


async def test_rename_album_never_replaces_another(requests):
    await _client(requests).rename_album("Old #1", "New name")

    [request] = requests
    assert request.method == "MOVE"
    assert request.url.raw_path.endswith(b"/albums/Old%20%231")
    assert request.headers["Destination"] == f"{HOME}/New%20name"
    assert request.headers["Overwrite"] == "F"


async def test_delete_album(requests):
    await _client(requests).delete_album("mcp-test-1")

    assert requests[0].method == "DELETE"
    assert requests[0].url.path == f"{HOME}/mcp-test-1"


@pytest.mark.parametrize("name", ["", ".", "..", "a/b"])
async def test_delete_album_never_reaches_beyond_one_album(requests, name):
    with pytest.raises(ValueError):
        await _client(requests).delete_album(name)
    assert requests == []
