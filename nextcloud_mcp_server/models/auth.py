"""Pydantic response models for Login Flow v2 auth tools."""

from pydantic import Field

from nextcloud_mcp_server.models.base import BaseResponse


class ProvisionAccessResponse(BaseResponse):
    """Response from nc_auth_provision_access tool."""

    status: str = Field(
        description="Provisioning status: 'login_required', 'already_provisioned', 'declined', 'cancelled', 'error'"
    )
    login_url: str | None = Field(
        None, description="URL to open in browser for Nextcloud login"
    )
    message: str = Field(description="Human-readable status message")
    user_id: str | None = Field(None, description="MCP user ID")
    requested_scopes: list[str] | None = Field(
        None, description="Scopes requested in this provisioning flow"
    )


class ProvisionStatusResponse(BaseResponse):
    """Response from nc_auth_check_status tool."""

    status: str = Field(
        description=(
            "Status: 'provisioned', 'pending', 'not_initiated', 'revoked' "
            "(Nextcloud no longer accepts the stored app password), 'error'"
        )
    )
    message: str = Field(description="Human-readable status message")
    user_id: str | None = Field(None, description="MCP user ID")
    scopes: list[str] | None = Field(
        None,
        description=(
            "Stored scope restriction. None means no additional restriction, "
            "so access is bounded by your OAuth token alone. A list restricts "
            "further than the token does. Both layers must permit a scope."
        ),
    )
    username: str | None = Field(None, description="Nextcloud username (loginName)")


class UpdateScopesResponse(BaseResponse):
    """Response from nc_auth_update_scopes tool."""

    status: str = Field(
        description="Status: 'login_required', 'unchanged', 'declined', 'cancelled', 'error'"
    )
    login_url: str | None = Field(
        None, description="URL for re-provisioning with new scopes"
    )
    message: str = Field(description="Human-readable status message")
    previous_scopes: list[str] | None = Field(
        None, description="Previously granted scopes"
    )
    new_scopes: list[str] | None = Field(None, description="Updated scope set")


# The server's own application-level scopes. Plugins add theirs:
# ``plugins.supported_scopes()`` is the full vocabulary, and what every
# grant/validation path checks against.
#
# Every scope named in a ``@require_scopes`` decorator must be supported: a
# scope outside the vocabulary cannot be granted by any provisioning path, so
# the tool requiring it is permanently unreachable in Login Flow v2 mode. That is
# how ``semantic.read`` shipped dead (GH #1277) and how ``mail.send`` did before
# it. ``test_every_tool_scope_is_grantable`` enforces the invariant.
CORE_SCOPES: frozenset[str] = frozenset(
    {
        "notes.read",
        "notes.write",
        "calendar.read",
        "calendar.write",
        "todo.read",
        "todo.write",
        "contacts.read",
        "contacts.write",
        "files.read",
        "files.write",
        "tables.read",
        "tables.write",
        "deck.read",
        "deck.write",
        "cookbook.read",
        "cookbook.write",
        "sharing.read",
        "sharing.write",
        "news.read",
        "news.write",
        "mail.read",
        "mail.write",
        "mail.send",
        # Saving drafts only. Deliberately not implied by, and not implying,
        # mail.send or mail.write: it lets an agent prepare a message that a
        # person reviews and sends, on a deployment that withholds mail.send.
        "mail.draft",
        "talk.read",
        "talk.write",
        "collectives.read",
        "collectives.write",
        "shopping_list.read",
        "shopping_list.write",
        "pantry.read",
        "pantry.write",
        "whiteboard.read",
        "whiteboard.write",
        "photos.read",
        "photos.write",
        "lucarne.read",
        "lucarne.write",
        # Nextcloud Unified Search (nc_search*). Per-provider app scopes narrow
        # it further: see PROVIDER_SCOPES in server/unified_search.py.
        "search.read",
        "activity.read",
        # MCP-server-level rather than a Nextcloud app, but it gates tools the
        # same way, so it lives in the same vocabulary. Advertised in DCR only
        # when vector sync is enabled — see app.py.
        "semantic.read",
    }
)
