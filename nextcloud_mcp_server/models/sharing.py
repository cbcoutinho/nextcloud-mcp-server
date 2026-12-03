"""Pydantic models for Nextcloud sharing responses."""

from pydantic import Field

from .base import BaseResponse


class PublicDownloadLinkResponse(BaseResponse):
    """Response for an expiring public download link (OCS ``shareType=3``).

    Lets MCP clients fetch the original binary file out-of-band (via
    ``download_url``) instead of receiving a base64 payload inline, which can
    exceed the client response budget and get truncated.
    """

    path: str = Field(description="Path of the shared file/folder")
    share_id: int = Field(description="OCS share ID (use to delete the link early)")
    url: str = Field(description="Public share page URL (e.g. https://host/s/<token>)")
    download_url: str = Field(
        description="Direct download URL for the original file (url + '/download')"
    )
    token: str | None = Field(
        None, description="Public share token embedded in the URL"
    )
    permissions: int = Field(
        description=(
            "Granted permissions. 1 is read-only. 17 is read-only plus the "
            "share permission, which Nextcloud adds to link shares while "
            "federation on public shares is allowed"
        )
    )
    expiration: str | None = Field(
        None,
        description=(
            "The expiry Nextcloud stored, 'YYYY-MM-DD HH:MM:SS' in the share "
            "owner's time zone. Always 23:59:59 on the last day the link works"
        ),
    )
    expires_at: str | None = Field(
        None,
        description=(
            "Deprecated: only set for the expires_in_minutes form, as the RFC3339 "
            "instant that was requested. The link works until 'expiration', "
            "which is later"
        ),
    )
