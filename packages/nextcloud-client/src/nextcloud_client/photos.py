"""Client for the Photos app's albums, served over WebDAV.

The tree is ``/remote.php/dav/photos/<user>/albums/<album>/<fileid>-<name>``,
with albums other users shared under ``sharedalbums/``. An album entry only
references a file: removing it leaves the file alone. Deleting the *album*
collection, on the other hand, deletes the album, so removing a file must name
an entry inside one.

There is no route that answers "which albums is this file in"; callers have to
list each album.
"""

import logging
import re
import xml.etree.ElementTree as ET
from urllib.parse import unquote

from .base import BaseNextcloudClient
from .dav_urls import encode_dav_path
from .models.photos import AlbumFile, PhotoAlbum

logger = logging.getLogger(__name__)

OWN_ALBUMS = "albums"
SHARED_ALBUMS = "sharedalbums"

_NC = "{http://nextcloud.org/ns}"
_OC = "{http://owncloud.org/ns}"

#: An entry is named ``<fileid>-<filename>``.
_ENTRY_NAME = re.compile(r"\d+-[^/]+")

_PROPFIND = (
    '<?xml version="1.0" encoding="utf-8"?>'
    '<d:propfind xmlns:d="DAV:" xmlns:oc="http://owncloud.org/ns" '
    'xmlns:nc="http://nextcloud.org/ns"><d:prop>{props}</d:prop></d:propfind>'
)
_ALBUM_PROPS = "<nc:nbItems/><nc:location/>"
_FILE_PROPS = (
    "<oc:fileid/><nc:file-name/>"
    "<nc:photos-collection-file-original-filename/>"
    "<nc:photos-album-file-origin/>"
)


def validate_album_name(name: str) -> str:
    """Refuse a name that is not exactly one path segment.

    Raises:
        ValueError: ``name`` is blank, ``.``, ``..`` or contains a slash
    """
    if not name.strip() or name in (".", "..") or "/" in name or "\\" in name:
        raise ValueError(
            f"Invalid album name {name!r}: it may not be blank, '.', '..' "
            "or contain a slash"
        )
    return name


def _children(content: bytes) -> list[tuple[str, dict[str, str]]]:
    """``(name, properties)`` of each member in a Depth 1 PROPFIND answer.

    The first response is the collection itself. Properties come only from
    successful propstats, so a 404 propstat never reads as an empty value.
    """
    members = []
    for response in ET.fromstring(content).findall("{DAV:}response")[1:]:
        href = response.findtext("{DAV:}href") or ""
        props: dict[str, str] = {}
        for propstat in response.findall("{DAV:}propstat"):
            if " 200 " not in (propstat.findtext("{DAV:}status") or ""):
                continue
            for element in propstat.findall("{DAV:}prop/*"):
                if element.text:
                    props[element.tag] = element.text
        members.append((unquote(href.rstrip("/").rsplit("/", 1)[-1]), props))
    return members


def _to_int(value: str | None) -> int | None:
    try:
        return int(value) if value is not None else None
    except ValueError:
        return None


class PhotosClient(BaseNextcloudClient):
    """Client for Nextcloud Photos albums."""

    app_name = "photos"

    async def _path(self, *segments: str) -> str:
        """Encoded DAV path below the user's Photos home."""
        await self._ensure_principal_id()
        parts = ["", "remote.php", "dav", "photos", self._principal_or_username()]
        return encode_dav_path("/".join([*parts, *segments]))

    async def _propfind(self, path: str, props: str) -> bytes:
        response = await self._make_request(
            "PROPFIND",
            path,
            content=_PROPFIND.format(props=props),
            headers={"Depth": "1", "Content-Type": "application/xml"},
        )
        return response.content

    async def list_albums(self, *, shared: bool = False) -> list[PhotoAlbum]:
        """The user's own albums, or those shared with them.

        Raises:
            HTTPStatusError: 404 when the Photos app is not available
        """
        collection = SHARED_ALBUMS if shared else OWN_ALBUMS
        content = await self._propfind(await self._path(collection), _ALBUM_PROPS)
        return [
            PhotoAlbum(
                name=name,
                shared_with_you=shared,
                item_count=_to_int(props.get(f"{_NC}nbItems")),
                location=props.get(f"{_NC}location"),
            )
            for name, props in _children(content)
        ]

    async def list_album_files(
        self, album: str, *, shared: bool = False
    ) -> list[AlbumFile]:
        """Files in one album.

        Raises:
            ValueError: ``album`` is not a valid album name
            HTTPStatusError: 404 when there is no such album
        """
        collection = SHARED_ALBUMS if shared else OWN_ALBUMS
        path = await self._path(collection, validate_album_name(album))
        files = []
        for entry, props in _children(await self._propfind(path, _FILE_PROPS)):
            file_id = _to_int(props.get(f"{_OC}fileid"))
            if file_id is None:
                logger.warning("Ignoring album entry without a file id: %r", entry)
                continue
            files.append(
                AlbumFile(
                    file_id=file_id,
                    name=props.get(f"{_NC}file-name")
                    or entry.removeprefix(f"{file_id}-"),
                    path=props.get(f"{_NC}photos-collection-file-original-filename"),
                    origin=props.get(f"{_NC}photos-album-file-origin"),
                )
            )
        return files

    async def create_album(self, album: str) -> None:
        """Create an empty album.

        Raises:
            ValueError: ``album`` is not a valid album name
            HTTPStatusError: 405 when an album with that name exists
        """
        path = await self._path(OWN_ALBUMS, validate_album_name(album))
        await self._make_request("MKCOL", path)

    async def rename_album(self, album: str, new_name: str) -> None:
        """Rename one of the user's own albums, keeping its files.

        ``Overwrite: F`` is essential: with the default, sabre/dav deletes an
        album already called ``new_name`` before renaming.

        Raises:
            ValueError: either name is not a valid album name
            HTTPStatusError: 404 no such album, 412 ``new_name`` is taken
        """
        source = await self._path(OWN_ALBUMS, validate_album_name(album))
        destination = await self._path(OWN_ALBUMS, validate_album_name(new_name))
        await self._make_request(
            "MOVE",
            source,
            headers={
                "Destination": self._dav_header_uri(destination),
                "Overwrite": "F",
            },
        )

    async def delete_album(self, album: str) -> None:
        """Delete one of the user's own albums. Its files are not touched.

        Raises:
            ValueError: ``album`` is not a valid album name
            HTTPStatusError: 404 when there is no such album
        """
        path = await self._path(OWN_ALBUMS, validate_album_name(album))
        await self._make_request("DELETE", path)

    async def add_file(self, album: str, file_path: str) -> None:
        """Add one of the user's files to one of their own albums.

        Albums shared by others are deliberately not accepted: when Photos
        declines a copy there, sabre/dav falls back to a real file copy.

        ``Overwrite: F`` matters: with the default, a destination that happens
        to match an existing entry would be removed from the album first.

        Args:
            album: Album name
            file_path: Path of the file in the user's files

        Raises:
            ValueError: invalid album name or path
            HTTPStatusError: 409 already in the album, 403 not the user's file
        """
        segments = [s for s in file_path.split("/") if s not in ("", ".")]
        if not segments or ".." in segments:
            raise ValueError(f"Invalid file path: {file_path!r}")
        destination = await self._path(
            OWN_ALBUMS, validate_album_name(album), segments[-1]
        )
        source = encode_dav_path("/".join(segments))
        await self._make_request(
            "COPY",
            f"{self._get_webdav_base_path()}/{source}",
            headers={
                "Destination": self._dav_header_uri(destination),
                "Overwrite": "F",
            },
        )

    async def remove_file(self, album: str, file_id: int, name: str) -> None:
        """Remove a file's entry from one of the user's own albums.

        The file itself is not touched.

        Raises:
            ValueError: invalid album name or file name
            HTTPStatusError: 404 when the album has no such entry
        """
        entry = f"{int(file_id)}-{name}"
        if not _ENTRY_NAME.fullmatch(entry):
            raise ValueError(f"Invalid album entry: {entry!r}")
        path = await self._path(OWN_ALBUMS, validate_album_name(album), entry)
        await self._make_request("DELETE", path)
