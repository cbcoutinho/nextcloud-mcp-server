"""Pydantic responses for the Photos album tools."""

from nextcloud_client.models.photos import AlbumFile, PhotoAlbum
from pydantic import Field

from nextcloud_mcp_server.models.base import BaseResponse


class ListAlbumsResponse(BaseResponse):
    albums: list[PhotoAlbum]


class AlbumFilesResponse(BaseResponse):
    album: str
    files: list[AlbumFile]
    total: int = Field(description="Visible files in the album, across all pages")
    next_offset: int | None = Field(
        default=None, description="Pass as `offset` to read on; None at the end"
    )


class FileAlbum(PhotoAlbum):
    """An album holding the requested file."""

    origin: str | None = Field(
        default=None,
        description="'user' when added by hand; anything else means an album "
        "filter matched it",
    )


class FileAlbumsResponse(BaseResponse):
    file_id: int
    albums: list[FileAlbum]
    albums_checked: int = Field(description="Albums searched for the file")


class AlbumCreatedResponse(BaseResponse):
    album: str


class AlbumRenamedResponse(BaseResponse):
    album: str = Field(description="The album's new name")
    previous_name: str


class AlbumDeletedResponse(BaseResponse):
    album: str
    files: list[AlbumFile] = Field(
        description="What the album held. The files themselves are kept"
    )


class AlbumFileChangeResponse(BaseResponse):
    album: str
    file_id: int
    changed: bool = Field(
        description="False when the album already was in the requested state"
    )
