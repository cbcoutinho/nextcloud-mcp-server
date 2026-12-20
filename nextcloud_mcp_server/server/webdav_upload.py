"""File uploads outside the model's context, with the MCP Files extension (GH #1831).

``nc_webdav_write_file`` takes a file's content as a tool argument, so every
byte passes through the model. Here the client attaches a file: it sends a small
one inside the call, and uploads a larger one over HTTP to a route below
``/mcp``. The bytes are then streamed to Nextcloud, never held in memory whole.

The extension is a draft and the SDK's support for it unreleased, so this module
only imports with an SDK that has ``mcp.extensions.files``. The tool is listed
only for clients that declare the extension.

The SDK validates arguments and runs the tool *after* the upload. ``_check``
runs before it, and repeats everything that can refuse a call, so that nobody
uploads a file only to be told no.
"""

import tempfile
from typing import Annotated, Any

from httpx2 import HTTPStatusError, RequestError
from mcp.extensions.files.server import (
    FileInput,
    FileInputDescriptor,
    Files,
    LocalFileStore,
)
from mcp.server.context import ServerRequestContext
from mcp.server.mcpserver import Context
from mcp.server.mcpserver.exceptions import ToolError
from mcp.types import CallToolRequestParams, ToolAnnotations
from nextcloud_client import NextcloudClient
from nextcloud_client.webdav import normalize_etag
from pydantic import ValidationError

from nextcloud_mcp_server.auth import require_scopes
from nextcloud_mcp_server.auth.scope_authorization import ScopeAuthorizationError
from nextcloud_mcp_server.config import get_settings
from nextcloud_mcp_server.context import get_client
from nextcloud_mcp_server.errors import NextcloudMCPServer, friendly_tool_error
from nextcloud_mcp_server.models import WriteFileResponse
from nextcloud_mcp_server.observability.metrics import instrument_tool
from nextcloud_mcp_server.request_context import current_context
from nextcloud_mcp_server.server.tag_exclusion import (
    file_access_policy,
    get_excluded_file_paths,
)


async def _file_info(client: NextcloudClient, path: str) -> dict[str, Any] | None:
    """The file's properties, or ``None`` if nothing is there."""
    try:
        return await client.webdav.get_file_info(path) or {}
    except HTTPStatusError as e:
        if e.response.status_code == 404:
            return None
        raise


@require_scopes("files.write")
async def _authorize_write(
    path: str, if_match: str | None, ctx: Context
) -> NextcloudClient:
    """Refuse a write that Nextcloud or our own policy would refuse."""
    client = await get_client(ctx)
    excluded = await get_excluded_file_paths(client.webdav)
    (await file_access_policy(client.webdav, excluded)).check(path)

    info = await _file_info(client, path)
    if info is None:
        if if_match is not None:
            raise ToolError(f"{path!r} does not exist. Omit if_match to create it.")
        parent = path.strip("/").rpartition("/")[0]
        if parent and await _file_info(client, parent) is None:
            raise ToolError(f"The folder {parent!r} does not exist. Create it first.")
    elif if_match is None:
        raise ToolError(
            f"{path!r} already exists. Read it first and pass its etag as if_match "
            "to overwrite it."
        )
    elif if_match != "*" and normalize_etag(info.get("etag")) != normalize_etag(
        if_match
    ):
        raise ToolError(f"{path!r} has changed since you read it. Read it again.")
    return client


class FileUploads:
    """The Files extension, and the tool and route that belong to it.

    Two steps, because the server takes its extensions when it is built and its
    tools afterwards: pass ``extension`` to the server, then call ``register``.
    """

    def __init__(self) -> None:
        # shortcut: a directory and a random secret per process, so one replica
        # only. Upgrade to a shared FileStore and RequestStateSecurity(keys=...)
        # before running this with several.
        self._store = LocalFileStore(tempfile.mkdtemp(prefix="nextcloud-mcp-uploads-"))
        self.extension = Files(self._store, check=self._check)

    async def _check(
        self, ctx: ServerRequestContext[Any, Any], params: CallToolRequestParams
    ) -> str | None:
        """Why this call cannot succeed, or ``None``. Runs before the upload."""
        name, arguments = params.name, params.arguments or {}
        tool = self._mcp._tool_manager.get_tool(name)
        if tool is None:
            return f"Unknown tool: {name}"
        try:
            self._mcp._reject_unknown_arguments(name, arguments)
            valid = tool.fn_metadata.validate_arguments(arguments)
            await _authorize_write(
                valid["path"], valid["if_match"], current_context(self._mcp)
            )
        except ValidationError as e:
            problems = (
                f"{'.'.join(map(str, error['loc']))}: {error['msg']}"
                for error in e.errors(include_input=False, include_url=False)
            )
            return f"{name}: {', '.join(problems)}"
        except (ToolError, ScopeAuthorizationError) as e:
            return str(e)
        except (HTTPStatusError, RequestError) as e:
            return friendly_tool_error(e, name)
        return None

    def register(self, mcp: NextcloudMCPServer) -> None:
        self._mcp = mcp
        files = self.extension
        # No bearer token here: each request needs the signed ticket that the
        # tool call handed out for this one file.
        mcp.custom_route("/mcp/files/{key}", methods=["PUT"])(self._store.handle)

        max_mb = get_settings().webdav_write_max_mb
        descriptor = FileInputDescriptor(
            max_size=int(max_mb * 1024 * 1024) if max_mb else None
        )

        @mcp.tool(
            title="Upload File",
            annotations=ToolAnnotations(
                # Same etag-guarded write as nc_webdav_write_file.
                idempotent_hint=False,
                open_world_hint=True,
            ),
        )
        @require_scopes("files.write")
        @instrument_tool
        async def nc_webdav_upload_file(
            path: str,
            file: Annotated[FileInput, descriptor],
            ctx: Context,
            if_match: str | None = None,
        ) -> WriteFileResponse:
            """Save a file that the user attached to Nextcloud.

            The file goes from the client to Nextcloud without passing through
            your context, so use this for attachments of any type or size. To
            write text that you composed, use nc_webdav_write_file instead.

            An existing file is never silently overwritten.

            Args:
                path: Full path where to save the file, including its name
                file: The attached file
                if_match: Omit to create a new file. To overwrite an existing
                    one, pass the etag from nc_webdav_read_file, or "*" to
                    overwrite it whatever its version.

            Returns:
                ``WriteFileResponse`` with path, size, created and etag. Pass
                the etag as ``if_match`` on the next write.
            """
            client = await _authorize_write(path, if_match, ctx)
            result = await client.webdav.write_file(
                path,
                files.stream(file),
                file.mime_type,
                if_match=if_match,
                content_length=file.size,
            )
            status_code = result["status_code"]
            # Someone else can still change or lock the file during the upload.
            if status_code in (412, 423):
                raise ToolError(f"{result['message']} ({path!r})")
            return WriteFileResponse(
                path=path,
                status_code=status_code,
                created=status_code == 201,
                size=file.size,
                etag=result.get("etag"),
            )
