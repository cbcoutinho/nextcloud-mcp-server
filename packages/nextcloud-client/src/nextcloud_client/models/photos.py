"""Models for Nextcloud Photos albums."""

from pydantic import BaseModel, Field


class PhotoAlbum(BaseModel):
    """One album in the Photos app."""

    name: str = Field(description="Album name, as used by the other album tools")
    shared_with_you: bool = Field(
        default=False,
        description="Another user's album shared with you (read-only here)",
    )
    item_count: int | None = Field(default=None, description="Files in the album")
    location: str | None = Field(default=None, description="Location set on the album")


class AlbumFile(BaseModel):
    """A file's entry in an album. The file itself lives in the user's files."""

    file_id: int = Field(description="Nextcloud file id")
    name: str = Field(description="File name")
    path: str | None = Field(
        default=None,
        description="Path in your files. None when someone else owns the file",
    )
    origin: str | None = Field(
        default=None,
        description="'user' when added by hand; anything else means an album "
        "filter matched it",
    )
