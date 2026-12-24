"""MCP tools for Login Flow v2 authentication (ADR-022).

Provides tools for users to provision Nextcloud access via Login Flow v2,
check provisioning status, and update granted scopes.

These tools work alongside (not replacing) the existing OAuth provisioning
tools during the migration period.
"""

import logging
from typing import Any

import anyio
from mcp.server.mcpserver import Context, MCPServer
from mcp.types import ToolAnnotations

from nextcloud_mcp_server.auth.elicitation import present_login_url
from nextcloud_mcp_server.auth.grant_ownership import (
    caller_identities,
    grant_belongs_to_caller,
    revoke_app_password,
)
from nextcloud_mcp_server.auth.login_flow import LoginFlowV2Client
from nextcloud_mcp_server.auth.scope_authorization import (
    invalidate_scope_cache,
    require_scopes,
)
from nextcloud_mcp_server.auth.storage import (
    AppPasswordCheck,
    RefreshTokenStorage,
    get_shared_storage,
)
from nextcloud_mcp_server.auth.token_utils import (
    current_access_token,
    extract_user_id_from_token,
)
from nextcloud_mcp_server.config import get_nextcloud_ssl_verify, get_settings
from nextcloud_mcp_server.models.auth import (
    ProvisionAccessResponse,
    ProvisionStatusResponse,
    UpdateScopesResponse,
)
from nextcloud_mcp_server.observability.metrics import instrument_tool
from nextcloud_mcp_server.plugins import supported_scopes

logger = logging.getLogger(__name__)


#: Total budget, in seconds, of the stored-password check in
#: nc_auth_check_status. Clients poll that tool, so it stays short: on timeout
#: the check is inconclusive and the password counts as usable.
_INTERACTIVE_CHECK_TIMEOUT = 5.0

#: Total budget, in seconds, of the stored-password check in
#: nc_auth_provision_access. Nextcloud 30/31 delay a throttled login by up to
#: 25 s instead of answering 429, and an inconclusive check there withholds the
#: login URL, so this budget covers that delay.
_PROVISION_CHECK_TIMEOUT = 30.0

_UNRESTRICTED = "no additional restriction (bounded by your OAuth token)"


async def _check_stored_password(
    storage: RefreshTokenStorage, app_data: dict[str, Any], budget: float
) -> AppPasswordCheck:
    """Ask Nextcloud whether a stored grant still works; changes nothing.

    A user can revoke an app password in Nextcloud at any time. Reporting such a
    grant as provisioned leaves the user without a login URL while every tool
    fails with 401.

    Args:
        storage: Token storage
        app_data: Result of ``get_app_password_with_scopes``
        budget: Seconds the whole check may take; past it the result is
            ``"unknown"``.
    """
    nextcloud_host = get_settings().nextcloud_host
    if not nextcloud_host:
        return "unknown"
    with anyio.move_on_after(budget):
        return await storage.check_app_password(nextcloud_host, app_data)
    logger.warning(
        "Nextcloud did not validate the stored app password of %s within %ss",
        app_data.get("username"),
        budget,
    )
    return "unknown"


def _revoked_response(
    user_id: str, existing: dict[str, Any]
) -> ProvisionStatusResponse:
    """Report a stored grant Nextcloud rejects, with the scopes it carried.

    Shared by every branch of nc_auth_check_status that finds a rejected
    password, so their answers cannot drift apart.
    """
    scopes = existing["scopes"]
    if scopes is None:
        grant = f"Your previous grant had {_UNRESTRICTED}."
    else:
        grant = (
            f"Your previous grant was restricted to {', '.join(scopes)}. "
            "Calling nc_auth_provision_access again keeps that restriction; "
            "call nc_auth_provision_access(unrestricted=True) for an "
            "unrestricted grant instead."
        )
    return ProvisionStatusResponse(
        status="revoked",
        message=(
            "Nextcloud no longer accepts the stored app password "
            "(revoked in Nextcloud). Call nc_auth_provision_access "
            f"to log in again. {grant}"
        ),
        user_id=user_id,
        scopes=scopes,
        username=existing.get("username"),
    )


def _already_provisioned(
    user_id: str, existing: dict[str, Any], check: AppPasswordCheck
) -> ProvisionAccessResponse:
    """Answer nc_auth_provision_access for a stored grant that is kept."""
    scopes_text = existing["scopes"] or _UNRESTRICTED
    if check == "unknown":
        message = (
            f"Nextcloud could not confirm the stored app password for {user_id} "
            "(it was slow, throttled or unreachable), so the password was kept. "
            f"Scopes: {scopes_text}. Try again in a while: on recent versions "
            "Nextcloud lifts its login throttling after up to 30 minutes. If "
            "tools keep failing with 401, revoke the app password in Nextcloud "
            "under Settings → Security → Devices & sessions, then call "
            "nc_auth_provision_access again once Nextcloud answers."
        )
    else:
        message = (
            f"Nextcloud access already provisioned for {user_id}. "
            f"Scopes: {scopes_text}. "
            f"Use nc_auth_update_scopes to modify permissions."
        )
    return ProvisionAccessResponse(
        status="already_provisioned",
        message=message,
        user_id=user_id,
        requested_scopes=existing["scopes"],
    )


def register_auth_tools(mcp: MCPServer) -> None:
    """Register Login Flow v2 auth tools with the MCP server."""

    @mcp.tool(
        name="nc_auth_provision_access",
        title="Provision Nextcloud Access",
        description=(
            "Start Nextcloud Login Flow v2 to obtain an app password. "
            "This is required before using any Nextcloud tools. "
            "You will be given a URL to open in your browser to log in."
        ),
        annotations=ToolAnnotations(
            idempotent_hint=False,
            open_world_hint=True,
        ),
    )
    @require_scopes("openid")
    @instrument_tool
    async def nc_auth_provision_access(
        ctx: Context,
        scopes: list[str] | None = None,
        unrestricted: bool = False,
    ) -> ProvisionAccessResponse:
        """Provision Nextcloud access via Login Flow v2.

        Args:
            ctx: MCP context
            scopes: Requested application scopes (e.g. ["notes.read", "calendar.write"]).
                    Omit this to place no additional restriction on the app
                    password — access is then bounded by your OAuth token alone,
                    which is what the Nextcloud-side provisioning flow does too.
                    Pass an explicit list only to grant *less* than your token
                    allows. Both layers must permit a scope for a tool to run.
                    After Nextcloud revoked a restricted grant, omitting this
                    keeps the previous restriction for the new grant.
            unrestricted: After a revocation, ask for a grant with no
                    additional restriction instead of reusing the previous
                    scope list. This is the way back to an unrestricted grant.
                    Cannot be combined with ``scopes``. Changes nothing while
                    the stored grant still works.

        Returns:
            ProvisionAccessResponse with login URL or status
        """
        user_id = await extract_user_id_from_token(ctx)
        if user_id == "default_user":
            return ProvisionAccessResponse(
                status="error",
                message="Could not determine user identity from MCP token.",
                success=False,
            )

        if unrestricted and scopes is not None:
            return ProvisionAccessResponse(
                status="error",
                message=(
                    "Pass either `scopes` or `unrestricted=True`, not both: "
                    "`unrestricted=True` asks for no additional restriction, "
                    "`scopes` for a restricted grant."
                ),
                success=False,
            )

        storage = await get_shared_storage()

        # Check if already provisioned. A password Nextcloud rejects is kept,
        # not deleted: its scopes are what a new flow reuses, and it stays in
        # place until that flow completes and store_app_password_with_scopes
        # (an upsert) replaces it. A declined, cancelled, expired or failed
        # flow therefore leaves the same row, and the next call reuses its
        # scopes again instead of silently widening to NULL. If another
        # password was stored while this one was checked, that one is reported
        # instead.
        rejected: dict[str, Any] | None = None
        existing = await storage.get_app_password_with_scopes(user_id)
        if existing:
            check = await _check_stored_password(
                storage, existing, _PROVISION_CHECK_TIMEOUT
            )
            if check != "rejected":
                return _already_provisioned(user_id, existing, check)
            current = await storage.get_app_password_with_scopes(user_id)
            if current and (
                current["encrypted_password"] != existing["encrypted_password"]
            ):
                return _already_provisioned(user_id, current, "valid")
            # ``current is None``: the row went away meanwhile (the background
            # sweep), so carry on as for a user with no row.
            rejected = current

        # An empty list is rejected rather than folded into None. Both are
        # falsy, but they ask for opposite things — "restrict me to nothing"
        # versus "do not restrict me" — and silently turning the first into the
        # second widens access instead of denying it. Callers that mean the
        # latter omit the argument.
        if scopes is not None and not scopes:
            return ProvisionAccessResponse(
                status="error",
                message=(
                    "An empty scope list would grant nothing. Omit `scopes` to "
                    "place no additional restriction beyond your OAuth token, "
                    "or name the scopes you want."
                ),
                success=False,
            )

        # Determine scopes. ``None`` (no explicit request) stores NULL, which
        # means "no additional restriction beyond the OAuth token" — identical
        # to what the Nextcloud-side provisioning routes write. Snapshotting a
        # scope list here instead would go stale the moment an admin edits the
        # OIDC client's allowed scopes, which is what left semantic.read
        # permanently ungrantable for early adopters (GH #1277).
        #
        # The one exception is a revoked restricted grant: re-provisioning
        # without arguments keeps its list, so that a revocation never widens
        # access by itself. ``unrestricted=True`` opts out.
        supported = supported_scopes()
        requested_scopes = scopes
        kept_note = ""
        if (
            not unrestricted
            and scopes is None
            and rejected is not None
            and rejected["scopes"] is not None
        ):
            previous = list(rejected["scopes"])
            requested_scopes = [s for s in previous if s in supported]
            dropped = [s for s in previous if s not in supported]
            if dropped:
                logger.warning(
                    "Dropping scopes no longer supported from the revoked "
                    "grant of %s: %s",
                    user_id,
                    ", ".join(dropped),
                )
            if not requested_scopes:
                return ProvisionAccessResponse(
                    status="error",
                    message=(
                        "Nextcloud revoked your previous grant, and none of its "
                        f"scopes ({', '.join(previous)}) is supported any more. "
                        "Pass `scopes` to name the scopes you want, or "
                        "`unrestricted=True` for no additional restriction."
                    ),
                    user_id=user_id,
                    success=False,
                )
            kept_note = (
                "\n\nNextcloud revoked your previous grant; the new one keeps "
                f"its restriction to {', '.join(requested_scopes)}. Widen it "
                "after provisioning with nc_auth_update_scopes(add_scopes=...), "
                "or call nc_auth_provision_access(unrestricted=True) to remove "
                "the restriction."
            )

        # Validate requested scopes
        invalid_scopes = [s for s in (requested_scopes or []) if s not in supported]
        if invalid_scopes:
            return ProvisionAccessResponse(
                status="error",
                message=f"Invalid scopes: {', '.join(invalid_scopes)}. "
                f"Valid scopes: {', '.join(sorted(supported))}",
                success=False,
            )

        # Initiate Login Flow v2
        settings = get_settings()
        nextcloud_host = settings.nextcloud_host
        if not nextcloud_host:
            return ProvisionAccessResponse(
                status="error",
                message="NEXTCLOUD_HOST not configured on the server.",
                success=False,
            )

        try:
            flow_client = LoginFlowV2Client(
                nextcloud_host=nextcloud_host,
                verify_ssl=get_nextcloud_ssl_verify(),
                public_host=settings.nextcloud_browser_url,
            )
            init_response = await flow_client.initiate()
        except Exception as e:
            logger.error("Failed to initiate Login Flow v2: %s", e)
            return ProvisionAccessResponse(
                status="error",
                message=f"Failed to start login flow: {e}",
                success=False,
            )

        # Store the polling session
        await storage.store_login_flow_session(
            user_id=user_id,
            poll_token=init_response.poll_token,
            poll_endpoint=init_response.poll_endpoint,
            requested_scopes=requested_scopes,
        )

        # Present login URL to user via elicitation
        elicitation_result = await present_login_url(ctx, init_response.login_url)

        if elicitation_result == "declined":
            await storage.delete_login_flow_session(user_id)
            return ProvisionAccessResponse(
                status="declined",
                message="Login flow declined. Call nc_auth_provision_access again to retry.",
                user_id=user_id,
                success=False,
            )

        if elicitation_result == "cancelled":
            await storage.delete_login_flow_session(user_id)
            return ProvisionAccessResponse(
                status="cancelled",
                message="Login flow cancelled. Call nc_auth_provision_access again to retry.",
                user_id=user_id,
                success=False,
            )

        message = (
            f"Please open this URL in your browser to log in to Nextcloud:\n\n"
            f"{init_response.login_url}\n\n"
            f"After logging in, call nc_auth_check_status to complete provisioning."
        )

        if elicitation_result == "accepted":
            message = (
                "Login acknowledged. Call nc_auth_check_status to verify "
                "and complete provisioning."
            )
            return ProvisionAccessResponse(
                status="pending",
                login_url=init_response.login_url,
                message=message + kept_note,
                user_id=user_id,
                requested_scopes=requested_scopes,
            )

        return ProvisionAccessResponse(
            status="login_required",
            login_url=init_response.login_url,
            message=message + kept_note,
            user_id=user_id,
            requested_scopes=requested_scopes,
        )

    @mcp.tool(
        name="nc_auth_check_status",
        title="Check Nextcloud Access Status",
        description=(
            "Check if Nextcloud access has been provisioned. "
            "If a Login Flow is pending, this will poll for completion. "
            "Recommended polling interval: 5 seconds."
        ),
        annotations=ToolAnnotations(
            read_only_hint=True,
            idempotent_hint=True,
            open_world_hint=True,
        ),
    )
    @require_scopes("openid")
    @instrument_tool
    async def nc_auth_check_status(
        ctx: Context,
    ) -> ProvisionStatusResponse:
        """Check provisioning status and poll pending Login Flows.

        Returns:
            ProvisionStatusResponse with current status
        """
        user_id = await extract_user_id_from_token(ctx)
        if user_id == "default_user":
            return ProvisionStatusResponse(
                status="error",
                message="Could not determine user identity from MCP token.",
                success=False,
            )

        storage = await get_shared_storage()

        # A pending login flow is polled *before* the stored app password is
        # reported. nc_auth_update_scopes deliberately leaves the old password
        # in place while the new flow runs, so short-circuiting on it would
        # report the old scopes forever and never store the re-provisioned
        # grant — the scope update could never complete (GH #1431).
        try:
            session = await storage.get_login_flow_session(user_id)
        except Exception as e:
            logger.error("Failed to check login flow session for %s: %s", user_id, e)
            return ProvisionStatusResponse(
                status="error",
                message=f"Failed to check login flow session: {e}",
                user_id=user_id,
                success=False,
            )
        if not session:
            existing = await storage.get_app_password_with_scopes(user_id)
            if (
                existing
                and await _check_stored_password(
                    storage, existing, _INTERACTIVE_CHECK_TIMEOUT
                )
                == "rejected"
            ):
                return _revoked_response(user_id, existing)
            if existing:
                return ProvisionStatusResponse(
                    status="provisioned",
                    message=f"Nextcloud access is provisioned for {existing.get('username') or user_id}.",
                    user_id=user_id,
                    scopes=existing["scopes"],
                    username=existing.get("username"),
                )
            return ProvisionStatusResponse(
                status="not_initiated",
                message=(
                    "No provisioning in progress. "
                    "Call nc_auth_provision_access to start."
                ),
                user_id=user_id,
            )

        # Poll the Login Flow
        settings = get_settings()
        nextcloud_host = settings.nextcloud_host
        if not nextcloud_host:
            return ProvisionStatusResponse(
                status="error",
                message="NEXTCLOUD_HOST not configured.",
                success=False,
            )

        try:
            flow_client = LoginFlowV2Client(
                nextcloud_host=nextcloud_host,
                verify_ssl=get_nextcloud_ssl_verify(),
                public_host=settings.nextcloud_browser_url,
            )
            poll_result = await flow_client.poll(
                poll_endpoint=session["poll_endpoint"],
                poll_token=session["poll_token"],
            )
        except Exception as e:
            logger.error("Failed to poll Login Flow v2: %s", e)
            return ProvisionStatusResponse(
                status="error",
                message=f"Failed to check login status: {e}",
                success=False,
            )

        if poll_result.status == "completed":
            # Store the app password with scopes
            if poll_result.app_password is None:
                return ProvisionStatusResponse(
                    status="error",
                    message="Login Flow completed but no app password was returned.",
                    success=False,
                )

            # The login URL handed out by nc_auth_provision_access is
            # transferable: whoever opens it and clicks "Grant access" produces
            # this password, not necessarily the caller polling here. Storing it
            # unchecked hands that caller the granter's Nextcloud credential
            # (GHSA-84qv-22q6-x82r).
            identities = await caller_identities(user_id, current_access_token())
            if not await grant_belongs_to_caller(
                identities, poll_result.login_name, poll_result.app_password
            ):
                if poll_result.login_name:
                    await revoke_app_password(
                        poll_result.login_name, poll_result.app_password
                    )
                await storage.delete_login_flow_session(user_id)
                return ProvisionStatusResponse(
                    status="error",
                    message=(
                        "The Nextcloud account that granted access is not the "
                        "account you are signed in as. Nothing was stored — "
                        "call nc_auth_provision_access again and complete the "
                        "login as yourself."
                    ),
                    user_id=user_id,
                    success=False,
                )

            await storage.store_app_password_with_scopes(
                user_id=user_id,
                app_password=poll_result.app_password,
                scopes=session.get("requested_scopes"),
                username=poll_result.login_name,
            )
            invalidate_scope_cache(user_id)
            # Wake the background sync user manager so this user's scanner
            # starts now instead of after the next poll. Local import avoids an
            # app <-> server-module import cycle.
            from nextcloud_mcp_server.app import (  # noqa: PLC0415
                notify_user_provisioned,
            )

            notify_user_provisioned()

            # Clean up the flow session
            await storage.delete_login_flow_session(user_id)

            return ProvisionStatusResponse(
                status="provisioned",
                message=f"Nextcloud access provisioned successfully as {poll_result.login_name}.",
                user_id=user_id,
                scopes=session.get("requested_scopes"),
                username=poll_result.login_name,
            )

        if poll_result.status == "expired":
            # Clean up expired session
            await storage.delete_login_flow_session(user_id)
            # An expired *scope update* leaves the previous grant intact — say
            # so, rather than telling a provisioned user they have no access.
            # But check it first: an expired flow started on a revoked grant
            # leaves that grant in place, and it must still read as revoked.
            existing = await storage.get_app_password_with_scopes(user_id)
            if existing:
                check = await _check_stored_password(
                    storage, existing, _INTERACTIVE_CHECK_TIMEOUT
                )
                if check == "rejected":
                    return _revoked_response(user_id, existing)
                who = existing.get("username") or user_id
                if check == "unknown":
                    state = (
                        f"your previous access as {who} is kept, but Nextcloud "
                        "could not verify it right now."
                    )
                else:
                    state = f"your previous access as {who} is still valid."
                return ProvisionStatusResponse(
                    status="provisioned",
                    message=(
                        f"Login flow expired; {state} "
                        "Call nc_auth_update_scopes again to retry the change."
                    ),
                    user_id=user_id,
                    scopes=existing["scopes"],
                    username=existing.get("username"),
                )
            return ProvisionStatusResponse(
                status="not_initiated",
                message=(
                    "Login flow expired. "
                    "Call nc_auth_provision_access to start a new one."
                ),
                user_id=user_id,
            )

        # Still pending
        return ProvisionStatusResponse(
            status="pending",
            message=(
                "Login flow is still pending. "
                "Please complete the login in your browser, then call this tool again."
            ),
            user_id=user_id,
        )

    @mcp.tool(
        name="nc_auth_update_scopes",
        title="Update Nextcloud Access Scopes",
        description=(
            "Update the scopes for your Nextcloud access. "
            "This starts a new Login Flow with the combined scope set. "
            "The current app password remains valid until the new one is obtained."
        ),
        annotations=ToolAnnotations(
            idempotent_hint=False,
            open_world_hint=True,
        ),
    )
    @require_scopes("openid")
    @instrument_tool
    async def nc_auth_update_scopes(
        ctx: Context,
        add_scopes: list[str] | None = None,
        remove_scopes: list[str] | None = None,
    ) -> UpdateScopesResponse:
        """Update granted scopes by re-provisioning with merged scope set.

        Args:
            ctx: MCP context
            add_scopes: Scopes to add to the current set
            remove_scopes: Scopes to remove from the current set

        Returns:
            UpdateScopesResponse with new login URL or status
        """
        user_id = await extract_user_id_from_token(ctx)
        if user_id == "default_user":
            return UpdateScopesResponse(
                status="error",
                message="Could not determine user identity from MCP token.",
                success=False,
            )

        if not add_scopes and not remove_scopes:
            return UpdateScopesResponse(
                status="error",
                message="Provide add_scopes and/or remove_scopes to update.",
                success=False,
            )

        storage = await get_shared_storage()

        # Get current state - require existing provisioning
        existing = await storage.get_app_password_with_scopes(user_id)
        if existing is None:
            return UpdateScopesResponse(
                status="error",
                message="Not provisioned. Call nc_auth_provision_access first.",
                success=False,
            )

        previous_scopes = existing["scopes"]

        # Compute new scope set.
        #
        # Narrowing an unrestricted (NULL) grant has to materialise a concrete
        # list, because the stored layer expresses restrictions as an allow-list
        # — there is no "everything except X" representation. So the vocabulary
        # is snapshotted at this point, and a scope added to it later is not in
        # that frozen list even if the token would grant it. This is the same
        # staleness that made semantic.read ungrantable (GH #1277), kept here
        # deliberately: the alternative is a deny-list, a second scope
        # representation to store, validate and reason about, for a request
        # ("drop this one capability") that is rare and explicitly user-driven.
        # The escape hatch: once Nextcloud has revoked the grant, call
        # nc_auth_provision_access(unrestricted=True) to return to an
        # unrestricted grant (without it, re-provisioning keeps the list).
        current_set = (
            set(previous_scopes) if previous_scopes else set(supported_scopes())
        )
        if add_scopes:
            supported = supported_scopes()
            invalid = [s for s in add_scopes if s not in supported]
            if invalid:
                return UpdateScopesResponse(
                    status="error",
                    message=f"Invalid scopes: {', '.join(invalid)}",
                    success=False,
                )
            current_set.update(add_scopes)
        if remove_scopes:
            current_set -= set(remove_scopes)

        new_scopes = sorted(current_set)

        if not new_scopes:
            return UpdateScopesResponse(
                status="error",
                message="Cannot remove all scopes. At least one scope must remain.",
                success=False,
            )

        # No-op detection: skip Login Flow if scopes are unchanged
        previous_scopes_set = (
            set(previous_scopes) if previous_scopes else set(supported_scopes())
        )
        if set(new_scopes) == previous_scopes_set:
            # A NULL stored grant already places no restriction, so adding to it
            # is always a no-op. Say why, and point at the layer that can
            # actually still be denying the call — otherwise a caller told
            # "missing scopes, call nc_auth_update_scopes" loops here forever.
            if previous_scopes is None:
                message = (
                    "Your stored grant already places no additional restriction, "
                    "so there is nothing to add here. If a tool is still denied, "
                    "the missing scope is on your OAuth token, not this grant — "
                    "the OIDC client must allow it and you must re-authorize."
                )
            else:
                message = "Requested scopes match current scopes. No changes needed."
            return UpdateScopesResponse(
                status="unchanged",
                message=message,
                previous_scopes=previous_scopes,
                new_scopes=new_scopes,
            )

        # Initiate new Login Flow v2
        # Note: existing app password stays valid until the new flow completes.
        # store_app_password_with_scopes() does an upsert, so the old password
        # is replaced atomically when nc_auth_check_status stores the new one.
        settings = get_settings()
        nextcloud_host = settings.nextcloud_host
        if not nextcloud_host:
            return UpdateScopesResponse(
                status="error",
                message="NEXTCLOUD_HOST not configured.",
                success=False,
            )

        try:
            flow_client = LoginFlowV2Client(
                nextcloud_host=nextcloud_host,
                verify_ssl=get_nextcloud_ssl_verify(),
                public_host=settings.nextcloud_browser_url,
            )
            init_response = await flow_client.initiate()
        except Exception as e:
            logger.error("Failed to initiate Login Flow v2 for scope update: %s", e)
            return UpdateScopesResponse(
                status="error",
                message=f"Failed to start re-provisioning flow: {e}",
                success=False,
            )

        # Store new flow session
        await storage.store_login_flow_session(
            user_id=user_id,
            poll_token=init_response.poll_token,
            poll_endpoint=init_response.poll_endpoint,
            requested_scopes=new_scopes,
        )

        # Present login URL
        elicitation_result = await present_login_url(ctx, init_response.login_url)

        if elicitation_result == "declined":
            await storage.delete_login_flow_session(user_id)
            return UpdateScopesResponse(
                status="declined",
                message="Scope update declined. Call nc_auth_update_scopes again to retry.",
                previous_scopes=previous_scopes if previous_scopes else None,
                new_scopes=new_scopes,
                success=False,
            )

        if elicitation_result == "cancelled":
            await storage.delete_login_flow_session(user_id)
            return UpdateScopesResponse(
                status="cancelled",
                message="Scope update cancelled. Call nc_auth_update_scopes again to retry.",
                previous_scopes=previous_scopes if previous_scopes else None,
                new_scopes=new_scopes,
                success=False,
            )

        message = (
            f"Scope update requires re-authentication.\n\n"
            f"Please open this URL to log in:\n{init_response.login_url}\n\n"
            f"After logging in, call nc_auth_check_status to complete."
        )

        if elicitation_result == "accepted":
            message = (
                "Login acknowledged for scope update. "
                "Call nc_auth_check_status to verify and complete."
            )

        return UpdateScopesResponse(
            status="login_required",
            login_url=init_response.login_url,
            message=message,
            previous_scopes=previous_scopes if previous_scopes else None,
            new_scopes=new_scopes,
        )
