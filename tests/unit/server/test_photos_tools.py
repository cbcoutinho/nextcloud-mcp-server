"""Unit tests for the Photos album tools."""

from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from httpx2 import HTTPStatusError, Request, Response
from mcp.server.mcpserver import MCPServer
from mcp.server.mcpserver.exceptions import ToolError
from nextcloud_client.models.photos import AlbumFile, PhotoAlbum

from nextcloud_mcp_server.server.photos import configure_photos_tools
from nextcloud_mcp_server.server.tag_exclusion import FileAccessPolicy

pytestmark = pytest.mark.unit

MODULE = "nextcloud_mcp_server.server.photos"
CTX = SimpleNamespace(request_context=SimpleNamespace())

ONE = AlbumFile(file_id=1, name="a.jpg", path="/Pictures/a.jpg", origin="user")
TWO = AlbumFile(file_id=2, name="b.jpg", path="/Private/b.jpg", origin="user")
OTHERS = AlbumFile(file_id=3, name="c.jpg", origin="user")
FILTERED = AlbumFile(file_id=4, name="d.jpg", path="/d.jpg", origin="filters")


def _status(code: int) -> HTTPStatusError:
    request = Request("PROPFIND", "https://cloud.example/")
    return HTTPStatusError(
        "x", request=request, response=Response(code, request=request)
    )


@pytest.fixture(autouse=True)
def basicauth_mode(mocker):
    mocker.patch(
        "nextcloud_mcp_server.auth.scope_authorization.get_settings",
        return_value=SimpleNamespace(enable_login_flow=False),
    )


@pytest.fixture
def policy(mocker):
    """Set the tag policy the tools see; inactive by default."""
    mocker.patch(f"{MODULE}.get_excluded_file_paths", AsyncMock(return_value=set()))
    build = mocker.patch(
        f"{MODULE}.file_access_policy", AsyncMock(return_value=FileAccessPolicy())
    )

    def _set(**kwargs):
        build.return_value = FileAccessPolicy(**kwargs)

    return _set


@pytest.fixture
def client(mocker, policy):
    albums = {"first": [ONE, TWO, OTHERS, FILTERED], "second": [TWO]}
    fake = SimpleNamespace(webdav=AsyncMock(), photos=AsyncMock())

    async def list_albums(*, shared=False):
        return [] if shared else [PhotoAlbum(name=n) for n in albums]

    async def list_album_files(album, *, shared=False):
        if album not in albums:
            raise _status(404)
        return albums[album]

    fake.photos.list_albums.side_effect = list_albums
    fake.photos.list_album_files.side_effect = list_album_files
    mocker.patch(f"{MODULE}.get_client", AsyncMock(return_value=fake))
    mocker.patch(f"{MODULE}.resolve_tool_file_info", AsyncMock(return_value={"id": 9}))
    return fake


@pytest.fixture
def tools() -> dict:
    mcp = MCPServer(name="test-photos")
    configure_photos_tools(mcp)
    return {t.name: t.fn for t in mcp._tool_manager.list_tools()}


async def test_file_albums(client, tools):
    result = await tools["nc_photos_get_file_albums"](ctx=CTX, file_id=2)

    assert [a.name for a in result.albums] == ["first", "second"]
    assert result.albums_checked == 2


async def test_file_albums_fails_rather_than_answering_partially(client, tools):
    client.photos.list_album_files.side_effect = _status(500)

    with pytest.raises(ToolError, match="HTTP 500"):
        await tools["nc_photos_get_file_albums"](ctx=CTX, file_id=2)


async def test_tag_policy_hides_entries(client, tools, policy):
    policy(excluded={"Private"})

    page = await tools["nc_photos_list_album_files"](ctx=CTX, album="first")
    found = await tools["nc_photos_get_file_albums"](ctx=CTX, file_id=2)

    # The excluded file, and the one whose path cannot be checked, are gone.
    assert [f.file_id for f in page.files] == [1, 4]
    assert page.total == 2
    assert found.albums == []
    with pytest.raises(ToolError, match="not found"):
        await tools["nc_photos_remove_file_from_album"](
            ctx=CTX, album="first", file_id=2
        )
    client.photos.remove_file.assert_not_called()


async def test_paging(client, tools):
    page = await tools["nc_photos_list_album_files"](
        ctx=CTX, album="first", limit=3, offset=0
    )

    assert (len(page.files), page.total, page.next_offset) == (3, 4, 3)


async def test_unknown_album(client, tools):
    with pytest.raises(ToolError, match="No album named"):
        await tools["nc_photos_list_album_files"](ctx=CTX, album="nope")


async def test_add(client, tools):
    result = await tools["nc_photos_add_file_to_album"](
        ctx=CTX, album="second", path="x.jpg"
    )

    assert result.changed is True
    client.photos.add_file.assert_awaited_once_with("second", "x.jpg")


async def test_add_to_missing_album_sends_nothing(client, tools):
    with pytest.raises(ToolError, match="No album named"):
        await tools["nc_photos_add_file_to_album"](ctx=CTX, album="nope", path="x")
    client.photos.add_file.assert_not_called()


async def test_remove(client, tools):
    result = await tools["nc_photos_remove_file_from_album"](
        ctx=CTX, album="first", file_id=1
    )
    again = await tools["nc_photos_remove_file_from_album"](
        ctx=CTX, album="second", file_id=1
    )

    assert (result.changed, again.changed) == (True, False)
    client.photos.remove_file.assert_awaited_once_with("first", 1, "a.jpg")


async def test_filter_matched_files_are_not_removed(client, tools):
    with pytest.raises(ToolError, match="album filter"):
        await tools["nc_photos_remove_file_from_album"](
            ctx=CTX, album="first", file_id=4
        )
    client.photos.remove_file.assert_not_called()


async def test_create_existing_album(client, tools):
    client.photos.create_album.side_effect = _status(405)

    with pytest.raises(ToolError, match="already exists"):
        await tools["nc_photos_create_album"](ctx=CTX, album="first")


async def test_rename_to_a_taken_name(client, tools):
    client.photos.rename_album.side_effect = _status(412)

    with pytest.raises(ToolError, match="already exists"):
        await tools["nc_photos_rename_album"](ctx=CTX, album="first", new_name="second")


async def test_delete_album_reports_what_it_held(client, tools):
    result = await tools["nc_photos_delete_album"](ctx=CTX, album="second")

    assert [f.file_id for f in result.files] == [2]
    client.photos.delete_album.assert_awaited_once_with("second")


async def test_delete_album_with_hidden_files_is_refused(client, tools, policy):
    policy(excluded={"Private"})

    with pytest.raises(ToolError, match="may not access"):
        await tools["nc_photos_delete_album"](ctx=CTX, album="second")
    client.photos.delete_album.assert_not_called()
