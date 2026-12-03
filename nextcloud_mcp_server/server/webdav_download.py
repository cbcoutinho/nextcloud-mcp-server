"""Original file bytes for MCP clients, outside the model's context (GH #2005).

``nc_webdav_read_file`` returns a binary file as base64 inside its JSON, which
lands in the model's context: unusable well before its 5 MB cap. Here the tool
``nc_webdav_download_file`` returns only a ``ResourceLink`` and metadata, and
the client fetches the bytes with ``resources/read`` on
``nc://Files/{file_id}/{etag}``, which the SDK serves as one
``BlobResourceContents``.

The URI is never the authorization (ADR-043 §5). Every read resolves the file
id again with the caller's own Nextcloud credentials, refuses folders and
``EXCLUDED_TAGS`` paths, checks the etag and the size cap, and keeps nothing
from the time the link was issued. With no server state, the resource works the
same across stateless replicas and in single-user mode, and a link stays
readable until the file changes or the caller loses access to it.

Kept apart from ``server/webdav.py`` like ``webdav_image.py``. It registers as
part of the WebDAV tools.
"""

import logging
import mimetypes
import posixpath
from typing import Annotated, Any
from urllib.parse import quote

from httpx2 import HTTPStatusError
from mcp.server.mcpserver import Context, MCPServer
from mcp.server.mcpserver.exceptions import (
    ResourceError,
    ResourceNotFoundError,
    ToolError,
)
from mcp.types import CallToolResult, ResourceLink, TextContent, ToolAnnotations
from nextcloud_client.webdav import OversizeDownload, normalize_etag

from nextcloud_mcp_server.astrolabe_links import astrolabe_browser_base
from nextcloud_mcp_server.auth import require_scopes
from nextcloud_mcp_server.config import get_settings
from nextcloud_mcp_server.context import get_client
from nextcloud_mcp_server.links import file_url
from nextcloud_mcp_server.models.webdav import DownloadFileResponse
from nextcloud_mcp_server.observability.metrics import instrument_tool
from nextcloud_mcp_server.server.tag_exclusion import (
    get_excluded_file_paths,
    is_path_excluded,
)
from nextcloud_mcp_server.utils.text_edit import normalize_content_type

logger = logging.getLogger(__name__)

#: Template of the resource. Addressed by file id, never by path, so no file
#: name reaches a URI (ADR-043 §5). The etag binds a link to one version.
FILE_URI_TEMPLATE = "nc://Files/{file_id}/{etag}"

#: The MIME type of every read. In mcp 2.3 a resource template has one fixed
#: MIME type for all its reads. The file's own type is on the ResourceLink.
BLOB_MIME_TYPE = "application/octet-stream"


def max_download_bytes() -> int:
    """The whole-file cap on a resource read, from ``WEBDAV_DOWNLOAD_MAX_MB``."""
    return int(get_settings().webdav_download_max_mb * 1024 * 1024)


def file_uri(file_id: int, etag: str) -> str:
    """The resource URI of one version of a file.

    The etag is percent-encoded: Nextcloud's are hex, but a proxy may hand out
    anything, and the SDK decodes template parameters again on read.
    """
    return f"nc://Files/{int(file_id)}/{quote(etag, safe='')}"


def _mime_type(content_type: str | None, name: str) -> str:
    """The file's bare MIME type, guessed from its name when Nextcloud has none.

    ``application/octet-stream`` when neither says anything more specific.
    """
    media_type = normalize_content_type(content_type)
    if media_type and media_type != BLOB_MIME_TYPE:
        return media_type
    guessed, _ = mimetypes.guess_type(name)
    return guessed or BLOB_MIME_TYPE


def _too_large(what: str, size: int, cap: int) -> str:
    return (
        f"{what} is {size} bytes, larger than the {cap}-byte download cap "
        f"(WEBDAV_DOWNLOAD_MAX_MB). No data was returned."
    )


@require_scopes("files.read")
@instrument_tool
async def nc_webdav_download_file(
    path: str,
    ctx: Context,
) -> Annotated[CallToolResult, DownloadFileResponse]:
    """Get a link to the original bytes of a file, for the client and not for you.

    Use this when the user or the client needs the file itself (a ZIP archive,
    an Office document, a PDF, an image) rather than its text. The result is a
    resource link: the client fetches the bytes with resources/read on the
    returned uri, so they never pass through your context. To read a document's
    text, use nc_webdav_read_file instead.

    The uri names the file by id and is bound to this version of it: a read
    fails with a conflict once the file changes, and then a new link is needed.
    Each read checks the user's access again. Folders, files tagged with an
    EXCLUDED_TAGS tag and files over the download cap (WEBDAV_DOWNLOAD_MAX_MB,
    10 MB by default) are refused.

    Clients have their own limits on one response. The Python MCP SDK client,
    with its default settings, rejects a server-sent event over 1 MiB, which
    is a file of about 780 KB once base64-encoded. A client that cannot read
    the link gets an error from resources/read, not truncated data.

    Args:
        path: Path of the file, relative to the user's files root

    Returns:
        A resource link (uri, file name, MIME type, size), a short text
        fallback, and ``DownloadFileResponse`` with the same metadata plus the
        etag and a link that opens the file in Nextcloud. Never the bytes.
    """
    client = await get_client(ctx)
    excluded = await get_excluded_file_paths(client.webdav)
    if is_path_excluded(path, excluded):
        raise ToolError(f"Access denied: {path!r} is tagged with an excluded tag")

    try:
        info = await client.webdav.get_file_info(path)
    except HTTPStatusError as e:
        if e.response.status_code == 404:
            raise ToolError(f"File not found: {path!r}") from None
        raise
    if not info or info.get("id") is None:
        raise ToolError(f"Could not resolve a file id for {path!r}")
    if info.get("is_directory"):
        raise ToolError(f"{path!r} is a folder. Only files can be downloaded.")

    cap = max_download_bytes()
    size = int(info.get("size") or 0)
    if size > cap:
        raise ToolError(_too_large(repr(path), size, cap))
    etag = info.get("etag")
    if not etag:
        raise ToolError(
            f"Nextcloud reported no etag for {path!r}, so no link can be bound "
            f"to its current version."
        )

    file_id = int(info["id"])
    name = posixpath.basename(path.rstrip("/")) or str(info.get("name") or file_id)
    mime_type = _mime_type(info.get("content_type"), name)
    uri = file_uri(file_id, etag)
    response = DownloadFileResponse(
        uri=uri,
        path=path,
        name=name,
        mime_type=mime_type,
        size=size,
        file_id=file_id,
        etag=etag,
        max_bytes=cap,
        url=file_url(astrolabe_browser_base(), file_id),
    )
    return CallToolResult(
        content=[
            ResourceLink(
                type="resource_link",
                uri=uri,
                name=name,
                mime_type=mime_type,
                size=size,
            ),
            TextContent(
                type="text",
                text=(
                    f"{name} ({size} bytes, {mime_type}) is available as {uri}. "
                    f"Call resources/read on that URI to get the original bytes."
                ),
            ),
        ],
        structured_content=response.model_dump(mode="json", by_alias=True),
    )


def _not_found(file_id: int) -> ResourceNotFoundError:
    # One message for every refusal that must not reveal whether the file
    # exists: unknown id, no access, a folder, an excluded tag.
    return ResourceNotFoundError(f"File {file_id} not found or not accessible")


@require_scopes("files.read")
async def nc_files_get_file_resource(file_id: int, etag: str, ctx: Context) -> bytes:
    """Original bytes of one version of a file (link from nc_webdav_download_file).

    Every read checks the caller's access again: the URI grants nothing by
    itself. Fails with a conflict once the file has changed since the link was
    issued, and above the download cap (WEBDAV_DOWNLOAD_MAX_MB).
    """
    client = await get_client(ctx)
    # The caller's own credentials resolve the id, so Nextcloud's ACLs decide.
    rows = await client.webdav.find_files_by_ids([file_id])
    if not rows:
        raise _not_found(file_id)
    excluded = await get_excluded_file_paths(client.webdav)
    # A file shared twice has a row per path. One excluded path is enough.
    if any(is_path_excluded(str(r.get("path", "")), excluded) for r in rows):
        logger.info("Refused a read of file %s: excluded by tag", file_id)
        raise _not_found(file_id)
    path = str(rows[0]["path"])

    try:
        info: dict[str, Any] | None = await client.webdav.get_file_info(path)
    except HTTPStatusError as e:
        if e.response.status_code == 404:
            raise _not_found(file_id) from None
        raise
    if not info or info.get("is_directory"):
        raise _not_found(file_id)

    wanted = normalize_etag(etag)
    current = info.get("etag")
    if current != wanted:
        raise _conflict(file_id)

    cap = max_download_bytes()
    listed = int(info.get("size") or 0)
    if listed > cap:
        raise ResourceError(_too_large(f"File {file_id}", listed, cap))

    # Streamed and aborted at the cap, so a wrong or missing listed size never
    # puts more than the cap in memory.
    try:
        data, _, read_etag = await client.webdav.read_file_capped(path, cap)
    except OversizeDownload as e:
        # Not the exception's own text: it names the path, and a refusal here
        # names only the file id.
        if e.size is None:
            raise ResourceError(
                f"File {file_id} is larger than the {cap}-byte download cap "
                f"(WEBDAV_DOWNLOAD_MAX_MB). No data was returned."
            ) from None
        raise ResourceError(_too_large(f"File {file_id}", e.size, cap)) from None
    # The file may have changed between the PROPFIND and the GET.
    if read_etag is not None and read_etag != wanted:
        raise _conflict(file_id)
    return data


def _conflict(file_id: int) -> ResourceError:
    return ResourceError(
        f"Conflict: file {file_id} has changed since this link was issued. Call "
        f"nc_webdav_download_file again for a link to the current version."
    )


def configure_webdav_download_tools(mcp: MCPServer) -> None:
    """Register the download tool and its resource template.

    Called from ``configure_webdav_tools``.
    """
    mcp.tool(
        title="Download File",
        annotations=ToolAnnotations(read_only_hint=True, open_world_hint=True),
    )(nc_webdav_download_file)
    mcp.resource(
        FILE_URI_TEMPLATE,
        title="Nextcloud file (original bytes)",
        mime_type=BLOB_MIME_TYPE,
    )(nc_files_get_file_resource)
