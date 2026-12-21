"""Keep file names, paths and user ids out of logs and trace attributes.

Two helpers, shared by the client package and the server (which imports them
from here, because this package must not import the server):

* :func:`sanitize_url` / :func:`sanitize_url_path` -- the one URL sanitiser.
  The query string, the fragment and any ``user:password@`` are dropped, and a
  DAV URL that holds a user and a path is reduced to a template:

  - ``/remote.php/dav/files/{user}/{path}``
  - ``/remote.php/dav/trashbin/{user}/{path}``
  - ``/remote.php/dav/versions/{user}/{path}``
  - ``/remote.php/dav/calendars/{user}/{path}``
  - ``/remote.php/dav/addressbooks/users/{user}/{path}``
  - ``/remote.php/dav/photos/{user}/{path}``

  ``/{path}`` is left out when nothing follows the user segment. Every other
  path (``meta/<id>``, ``systemtags/<id>``, OCS, app routes) is kept as it is,
  and so is a prefix before ``/remote.php/`` (Nextcloud under a sub-path).

* :func:`describe_file` -- the file placeholder for a log message,
  ``file_id=<int|none> ext=<lowercase ext|none>``, plus the ``file_id`` and
  ``file_ext`` fields for the record's ``extra``. It never holds the name,
  the path, the folder or the owner.
"""

from __future__ import annotations

import posixpath
from dataclasses import dataclass, field
from typing import Any
from urllib.parse import urlsplit

__all__ = [
    "FileDescriptor",
    "describe_file",
    "sanitize_url",
    "sanitize_url_path",
    "template_dav_path",
]

_DAV_MARKER = "/remote.php/dav/"

# DAV roots whose next segment is the user principal, mapped to the number of
# literal segments kept before it (``addressbooks/users/<user>`` keeps two).
_DAV_USER_ROOTS: dict[str, tuple[str, ...]] = {
    "files": ("files",),
    "trashbin": ("trashbin",),
    "versions": ("versions",),
    "calendars": ("calendars",),
    "photos": ("photos",),
    "addressbooks": ("addressbooks", "users"),
}

# An extension longer than this, or with a non-alphanumeric character, is
# not an extension worth recording ("report.final draft" -> none).
_MAX_EXT_LEN = 10


def template_dav_path(path: str) -> str:
    """Replace the user and the rest of a user-holding DAV path by placeholders.

    ``path`` is the path part of a URL only (no query). A path outside the
    user-holding DAV roots is returned unchanged.
    """
    idx = path.find(_DAV_MARKER)
    if idx < 0:
        return path
    prefix = path[:idx]
    segments = path[idx + len(_DAV_MARKER) :].split("/")
    literal = _DAV_USER_ROOTS.get(segments[0])
    if literal is None or tuple(segments[: len(literal)]) != literal:
        return path
    user_index = len(literal)
    if len(segments) <= user_index or not segments[user_index]:
        # The root itself (``/remote.php/dav/files/``): nothing to hide.
        return path
    template = f"{prefix}{_DAV_MARKER}{'/'.join(literal)}/{{user}}"
    if any(segments[user_index + 1 :]):
        template += "/{path}"
    return template


def sanitize_url_path(url: object) -> str:
    """Return the templated path of ``url``: no scheme, host, query or fragment."""
    return template_dav_path(urlsplit(str(url)).path)


def sanitize_url(url: object) -> str:
    """Return ``url`` with a templated path and no query, fragment or user info.

    An absolute URL keeps its scheme, host and port; a relative one comes back
    as its templated path. Accepts a ``str`` or any URL object (``httpx.URL``,
    ``httpx2.URL``) through its string form.
    """
    parts = urlsplit(str(url))
    path = template_dav_path(parts.path)
    if not parts.scheme and not parts.netloc:
        return path
    host = parts.hostname or ""
    if ":" in host:  # IPv6 literal
        host = f"[{host}]"
    try:
        port = parts.port
    except ValueError:
        port = None
    authority = f"{host}:{port}" if port is not None else host
    return f"{parts.scheme}://{authority}{path}"


def _file_id(value: object) -> int | None:
    if isinstance(value, bool):
        return None
    if isinstance(value, int):
        return value
    if isinstance(value, str) and value.strip().isdigit():
        return int(value.strip())
    return None


def _file_ext(name_or_path: object) -> str | None:
    if not isinstance(name_or_path, str) or not name_or_path:
        return None
    base = posixpath.basename(name_or_path.rstrip("/").replace("\\", "/"))
    stem, dot, ext = base.rpartition(".")
    if not dot or not stem or not ext:
        # No dot, a dotfile (".profile") or a trailing dot.
        return None
    if len(ext) > _MAX_EXT_LEN or not ext.isascii() or not ext.isalnum():
        return None
    return ext.lower()


@dataclass(frozen=True)
class FileDescriptor:
    """A loggable stand-in for a file: its id and extension, never its name.

    ``str()`` gives the message fragment; :attr:`extra` the record fields.
    """

    file_id: int | None
    file_ext: str | None
    details: dict[str, Any] = field(default_factory=dict)

    @property
    def fragment(self) -> str:
        parts = [
            f"file_id={'none' if self.file_id is None else self.file_id}",
            f"ext={self.file_ext or 'none'}",
        ]
        parts.extend(f"{key}={value}" for key, value in self.details.items())
        return " ".join(parts)

    @property
    def extra(self) -> dict[str, Any]:
        return {"file_id": self.file_id, "file_ext": self.file_ext, **self.details}

    def __str__(self) -> str:
        return self.fragment


def describe_file(
    file_id: object,
    name_or_path: object = None,
    *,
    doc_type: str | None = None,
    size: int | None = None,
    content_type: str | None = None,
) -> FileDescriptor:
    """Describe a file for a log line by its id and extension only.

    ``file_id`` is an int (or a string of digits); anything else is recorded
    as ``none``. ``name_or_path`` is used only for its extension, taken from
    the part after the last dot of the base name when that part is short and
    alphanumeric. ``doc_type``, ``size`` and ``content_type`` are appended
    when given.

    >>> str(describe_file(4711, "/Some Folder/Report.PDF"))
    'file_id=4711 ext=pdf'
    """
    details: dict[str, Any] = {}
    if doc_type is not None:
        details["doc_type"] = doc_type
    if size is not None:
        details["size"] = size
    if content_type is not None:
        # Only the media type; parameters such as ``name=`` can hold a file name.
        details["content_type"] = content_type.split(";", 1)[0].strip()
    return FileDescriptor(_file_id(file_id), _file_ext(name_or_path), details)
