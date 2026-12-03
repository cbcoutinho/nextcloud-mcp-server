"""MCP tools for Nextcloud file/folder sharing operations."""

import re
from datetime import date, datetime, timedelta, timezone
from typing import Any

from httpx2 import HTTPStatusError
from mcp.server.mcpserver import Context, MCPServer
from mcp.server.mcpserver.exceptions import ToolError
from mcp.types import ToolAnnotations
from nextcloud_client.ocs import parse_ocs_envelope
from nextcloud_client.sharing import PublicLinkRecipientError

from nextcloud_mcp_server.auth import require_scopes
from nextcloud_mcp_server.context import get_client
from nextcloud_mcp_server.models import PublicDownloadLinkResponse
from nextcloud_mcp_server.observability.metrics import instrument_tool
from nextcloud_mcp_server.serialization import compact_json_dumps


def _compute_link_expiry(expires_in_minutes: int, now: datetime) -> tuple[str, str]:
    """Compute ``(expire_date, expires_at)`` for the deprecated minutes form.

    Nextcloud keeps a link working through the *whole* of ``expireDate`` in the
    owner's time zone: it stores 23:59:59 on that day (see
    ``_resolve_link_expiry``). The date sent is the day after the target's UTC
    date, which outlives the requested window in any time zone, but means the
    link works until the end of that following day: up to about two days for
    a 30-minute request.

    Args:
        expires_in_minutes: Requested lifetime in minutes; must be positive.
        now: Current time (timezone-aware); injected for deterministic tests.

    Returns:
        A tuple of ``(expireDate as YYYY-MM-DD, expires_at as RFC3339 'Z')``.

    Raises:
        ToolError: If ``expires_in_minutes`` is not positive — this tool only
            creates short-lived links, never a permanent (non-expiring) one —
            or so large the expiry falls past ``datetime.max``.
    """
    if expires_in_minutes <= 0:
        raise ToolError("expires_in_minutes must be a positive number of minutes")
    try:
        target = now + timedelta(minutes=expires_in_minutes)
        expire_date = (target.date() + timedelta(days=1)).isoformat()
    except OverflowError as e:
        raise ToolError("expires_in_minutes is too large") from e
    # Match BaseResponse.serialize_timestamp: only collapse a *trailing* UTC
    # offset to "Z", rather than replacing any "+00:00" occurrence.
    iso = target.isoformat()
    expires_at = iso[:-6] + "Z" if iso.endswith("+00:00") else iso
    return expire_date, expires_at


#: ``YYYY-MM-DD`` exactly. ``date.fromisoformat`` alone also accepts
#: ``20261120`` and week dates, which Nextcloud's ``new \DateTime()`` would read
#: differently or not at all.
_ISO_DATE = re.compile(r"\d{4}-\d{2}-\d{2}")


def _resolve_link_expiry(
    expire_date: str | None, expires_in_minutes: int | None, now: datetime
) -> tuple[str, str | None]:
    """The ``expireDate`` to send, and the deprecated advisory ``expires_at``.

    Nextcloud (stable34) reads ``expireDate`` as that date in the share owner's
    time zone (``ShareAPIController::parseDate``), then sets the time to
    23:59:59 (``Share20\\Manager::validateExpirationDateLink``). The link works
    through the whole of that day and stops at its end. A date before the
    owner's today is refused by Nextcloud.

    Raises:
        ToolError: Both forms given, a malformed date, or a non-positive
            minute count. An empty date would mean "never expires" to
            Nextcloud, so it is refused like any malformed one.
    """
    if expire_date is not None and expires_in_minutes is not None:
        raise ToolError("Pass expire_date or expires_in_minutes, not both")
    if expires_in_minutes is not None:
        return _compute_link_expiry(expires_in_minutes, now)
    if expire_date is None:
        # Default: tomorrow by the UTC date. Today could already be over in an
        # owner's time zone east of UTC, and a link must never be permanent.
        return (now.date() + timedelta(days=1)).isoformat(), None
    try:
        if not _ISO_DATE.fullmatch(expire_date):
            raise ValueError(expire_date)
        date.fromisoformat(expire_date)
    except ValueError:
        raise ToolError(
            f"expire_date must be a date as YYYY-MM-DD (the last day the link "
            f"works), got {expire_date!r}"
        ) from None
    return expire_date, None


def _build_link_response(
    path: str, share_data: dict[str, Any], expires_at: str | None
) -> PublicDownloadLinkResponse:
    """Assemble the tool response from a raw OCS public-link share payload.

    Args:
        path: The shared file path (echoed back to the caller).
        share_data: Raw ``ocs.data`` dict from ``create_public_link``.
        expires_at: Advisory RFC3339 instant for the deprecated
            ``expires_in_minutes`` form, else None.

    Raises:
        ToolError: If the payload carries no ``url``. OCS always returns one
            for ``shareType=3``; its absence means the response shape changed,
            and a hard error beats handing the caller unusable empty URLs.
            ``ToolError`` rather than a bare exception because mcp 2.x replaces
            an unanticipated exception's message with "Error executing tool
            <name>" -- the model would be told the call failed but not why.
    """
    url = share_data.get("url", "")
    if not url:
        raise ToolError(
            f"Public link share {share_data.get('id')} for {path} returned no "
            "url — unexpected OCS response shape"
        )
    return PublicDownloadLinkResponse(
        path=path,
        share_id=int(share_data["id"]),
        url=url,
        # rstrip guards against a double slash if the url ever ends in "/".
        download_url=f"{url.rstrip('/')}/download",
        token=share_data.get("token"),
        permissions=int(share_data.get("permissions", 1)),
        expiration=share_data.get("expiration") or None,
        expires_at=expires_at,
    )


def configure_sharing_tools(mcp: MCPServer):
    """Configure sharing-related MCP tools.

    Args:
        mcp: MCPServer server instance
    """

    @mcp.tool(
        title="Create Share",
        annotations=ToolAnnotations(idempotent_hint=False, open_world_hint=True),
    )
    @require_scopes("sharing.write")
    @instrument_tool
    async def nc_share_create(
        path: str,
        ctx: Context,
        share_with: str | None = None,
        share_type: int = 0,
        permissions: int = 1,
    ) -> str:
        """Create a share for a file or folder in Nextcloud.

        Share a file or folder with another user or group. The authenticated user
        must own the file/folder being shared.

        Args:
            path: Path to file/folder to share (relative to your files, e.g., "/document.txt")
            share_with: Recipient identifier, required for every share type
                except a public link: user id, group id, email address,
                federated "user@remote", circle id, Talk conversation token or
                Deck card id, matching share_type. Passing a recipient together
                with share_type=3 is rejected -- a public link addresses nobody,
                and Nextcloud would silently ignore the recipient and publish
                the file to anyone holding the URL.
            share_type: Share type - 0 for user (default), 1 for group, 4 for
                email, 6 for federated, 7 for circle, 10 for Talk conversation,
                12 for Deck card. Use 3 for a public link, though
                nc_share_create_public_link is preferred for short-lived,
                read-only download links with managed expiry
            permissions: Share permissions (default: 1 for read-only):
                - 1 = read
                - 2 = update
                - 4 = create
                - 8 = delete
                - 16 = share
                - 31 = all permissions
                Common: 1 (read-only), 3 (read+update), 15 (read+update+create+delete)

        Returns:
            JSON string with share information including share ID

        Raises:
            ToolError: If the share_type/share_with pairing is invalid
        """
        client = await get_client(ctx)
        try:
            share_data = await client.sharing.create_share(
                path=path,
                share_with=share_with,
                share_type=share_type,
                permissions=permissions,
            )
        except PublicLinkRecipientError as e:
            # The redirect fits only this rejection. The client layer names no
            # tool (its own method names do not exist on the MCP side), and this
            # is the layer that knows what the caller can actually invoke.
            raise ToolError(
                f"{e} For a public download link, use nc_share_create_public_link."
            ) from e
        except ValueError as e:
            # Every other pairing rejection -- a recipient-typed share with no
            # recipient. Suggesting the public-link tool here would be a wrong
            # redirect, which is the failure this whole message path exists to
            # avoid.
            raise ToolError(str(e)) from e
        return compact_json_dumps(share_data)

    @mcp.tool(
        title="Create Public Download Link",
        annotations=ToolAnnotations(idempotent_hint=False, open_world_hint=True),
    )
    @require_scopes("sharing.write")
    @instrument_tool
    async def nc_share_create_public_link(
        path: str,
        ctx: Context,
        expire_date: str | None = None,
        expires_in_minutes: int | None = None,
    ) -> PublicDownloadLinkResponse:
        """Create a read-only public download link for a file. It always expires.

        Use this for binary files (especially images) the client needs as bytes
        rather than as text: ``nc_webdav_read_file`` base64s anything it cannot
        extract text from, which can exceed the MCP client response budget and get
        truncated, leaving the file undecodable. (For documents -- PDF, DOCX --
        prefer reading them: that tool returns their text or markdown.)
        A public link keeps the MCP response small and lets the client download
        the exact original bytes from ``download_url``.

        Expiry works by day. ``expire_date`` is the last day the link works,
        in the time zone of the Nextcloud account: the link stops at 23:59:59
        that day. A date before today is refused. ``expiration`` in the
        response is the expiry Nextcloud stored, as "YYYY-MM-DD HH:MM:SS" in
        that time zone. To end the link sooner, call ``nc_share_delete`` with
        the returned ``share_id``.

        The link is read-only: nobody can change, upload or delete files
        through it. While the Nextcloud setting "allow federation on public
        shares" (shareapi_allow_federation_on_public_shares) is on, Nextcloud
        also grants the share permission, so ``permissions`` reads 17, not 1:
        the link can then be added to another Nextcloud as a federated share,
        still read-only. Write access is intentionally not configurable here.
        Use ``nc_share_create`` (shareType=3) if you need a writable link.

        Args:
            path: Path to the file to share (relative to your files, e.g.
                "/Receipts/receipt.jpg")
            expire_date: Last day the link works, as YYYY-MM-DD. Default:
                tomorrow by the UTC date, which is the end of today or of
                tomorrow in the account's time zone, depending on the hour.
            expires_in_minutes: Deprecated, use expire_date. Kept so existing
                callers keep working. Expiry is still by day: the link works
                until the end of the day after the requested instant (UTC date
                plus one), up to about two days for a 30-minute request.
                ``expires_at`` then reports the requested instant. Pass one
                of the two, not both.

        Returns:
            PublicDownloadLinkResponse with the share URL, download URL and
            the stored ``expiration``.

        Raises:
            ToolError: For a malformed ``expire_date``, both expiry arguments,
                a non-positive ``expires_in_minutes``, a date Nextcloud
                refuses (in the past, or beyond an enforced maximum), or a
                link Nextcloud stored without an expiry (it is deleted again).
        """
        expire, expires_at = _resolve_link_expiry(
            expire_date, expires_in_minutes, datetime.now(timezone.utc)
        )

        client = await get_client(ctx)
        try:
            share_data = await client.sharing.create_public_link(
                path=path,
                permissions=1,
                expire_date=expire,
            )
        except HTTPStatusError as e:
            if 400 <= e.response.status_code < 500:
                try:
                    reason = parse_ocs_envelope(e.response.json()).message
                except ValueError:
                    reason = f"HTTP {e.response.status_code}"
                raise ToolError(
                    f"Nextcloud refused a public link for {path!r} expiring on "
                    f"{expire}: {reason}"
                ) from e
            raise

        if not share_data.get("expiration"):
            # Never hand back a link that does not expire. The create answer
            # carries the stored expiration (formatShare), so this is a
            # re-read for a server that left it out, then a refusal.
            share_data = {
                **share_data,
                **await client.sharing.get_share(int(share_data["id"])),
            }
        if not share_data.get("expiration"):
            await client.sharing.delete_share(int(share_data["id"]))
            raise ToolError(
                f"Nextcloud stored the public link for {path!r} without an "
                "expiry, so it was deleted again."
            )
        return _build_link_response(path, share_data, expires_at)

    @mcp.tool(
        title="Delete Share",
        annotations=ToolAnnotations(
            destructive_hint=True, idempotent_hint=True, open_world_hint=True
        ),
    )
    @require_scopes("sharing.write")
    @instrument_tool
    async def nc_share_delete(share_id: int, ctx: Context) -> str:
        """Delete a share by its ID.

        Remove a share that you created. You must be the owner of the share.

        Args:
            share_id: The ID of the share to delete

        Returns:
            JSON string confirming deletion
        """
        client = await get_client(ctx)
        await client.sharing.delete_share(share_id)
        return compact_json_dumps(
            {"success": True, "message": f"Share {share_id} deleted"}
        )

    @mcp.tool(
        title="Get Share Details",
        annotations=ToolAnnotations(read_only_hint=True, open_world_hint=True),
    )
    @require_scopes("sharing.write")
    @instrument_tool
    async def nc_share_get(share_id: int, ctx: Context) -> str:
        """Get information about a specific share.

        Retrieve details about a share by its ID. You must have access to the share
        (either as owner or recipient).

        Args:
            share_id: The ID of the share

        Returns:
            JSON string with share information
        """
        client = await get_client(ctx)
        share_data = await client.sharing.get_share(share_id)
        return compact_json_dumps(share_data)

    @mcp.tool(
        title="List Shares",
        annotations=ToolAnnotations(read_only_hint=True, open_world_hint=True),
    )
    @require_scopes("sharing.write")
    @instrument_tool
    async def nc_share_list(
        ctx: Context, path: str | None = None, shared_with_me: bool = False
    ) -> str:
        """List shares created by you or shared with you.

        Args:
            path: Optional path to filter shares for a specific file/folder
            shared_with_me: If True, list shares that others shared with you.
                          If False (default), list shares you created.

        Returns:
            JSON string with list of shares
        """
        client = await get_client(ctx)
        shares = await client.sharing.list_shares(
            path=path, shared_with_me=shared_with_me
        )
        return compact_json_dumps(shares)

    @mcp.tool(
        title="Update Share",
        annotations=ToolAnnotations(idempotent_hint=False, open_world_hint=True),
    )
    @require_scopes("sharing.write")
    @instrument_tool
    async def nc_share_update(share_id: int, permissions: int, ctx: Context) -> str:
        """Update the permissions of an existing share.

        Modify the permissions for a share you created. You must be the owner.

        Args:
            share_id: The ID of the share to update
            permissions: New permissions value:
                - 1 = read
                - 2 = update
                - 4 = create
                - 8 = delete
                - 16 = share
                - 31 = all permissions
                Common: 1 (read-only), 3 (read+update), 15 (read+update+create+delete)

        Returns:
            JSON string with updated share information
        """
        client = await get_client(ctx)
        share_data = await client.sharing.update_share(
            share_id=share_id, permissions=permissions
        )
        return compact_json_dumps(share_data)
