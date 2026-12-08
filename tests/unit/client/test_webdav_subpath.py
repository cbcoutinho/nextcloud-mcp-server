"""MOVE/COPY ``Destination`` must keep the base URL's subpath."""

import httpx2
import pytest
from nextcloud_client.webdav import WebDAVClient


def _client(base_url: str):
    seen: list[httpx2.Request] = []

    def handler(request: httpx2.Request) -> httpx2.Response:
        seen.append(request)
        return httpx2.Response(201)

    http = httpx2.AsyncClient(
        base_url=base_url, transport=httpx2.MockTransport(handler)
    )
    client = WebDAVClient(http, "testuser")
    client._principal_discovered = True
    return client, seen


@pytest.mark.unit
@pytest.mark.parametrize("verb", ["move", "copy"])
@pytest.mark.parametrize(
    "base_url,prefix",
    [
        ("http://nc.test", ""),
        ("http://nc.test/", ""),
        ("http://nc.test/nextcloud", "/nextcloud"),
        ("http://nc.test/nextcloud/", "/nextcloud"),
        ("http://nc.test/a/b", "/a/b"),
    ],
)
async def test_destination_keeps_base_url_subpath(verb, base_url, prefix):
    client, seen = _client(base_url)

    await getattr(client, f"{verb}_resource")(
        "a/old.txt", "b c/new.txt", overwrite=True, if_destination_match="e1"
    )

    request = seen[-1]
    root = f"{prefix}/remote.php/dav/files/testuser"
    assert request.url.raw_path.decode() == f"{root}/a/old.txt"
    assert request.headers["Destination"] == f"{root}/b%20c/new.txt"
    assert request.headers["If"] == f'<{root}/b%20c/new.txt> (["e1"])'


@pytest.mark.unit
async def test_restore_from_trash_destination_keeps_subpath():
    client, seen = _client("http://nc.test/nextcloud")

    await client.restore_from_trash("old.txt.d123")

    assert (
        seen[-1]
        .headers["Destination"]
        .startswith("/nextcloud/remote.php/dav/trashbin/testuser/restore/")
    )


@pytest.mark.unit
async def test_restore_version_destination_keeps_subpath():
    client, seen = _client("http://nc.test/nextcloud")

    await client.restore_version("a.txt", "123", file_id="42")

    assert (
        seen[-1]
        .headers["Destination"]
        .startswith("/nextcloud/remote.php/dav/versions/testuser/restore/")
    )
