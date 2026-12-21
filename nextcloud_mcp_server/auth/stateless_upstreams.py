"""Where the stateless OAuth facade gets the Nextcloud credential (ADR-045).

Two upstreams, both built into Nextcloud:

``login_flow_v2``
    Login Flow v2 (``/index.php/login/v2``) yields an app password that never
    expires. Nextcloud authenticates it as HTTP Basic against the *loginName*
    the user typed, which may be an email address rather than the UID.

``nc_oauth2``
    The core ``oauth2`` app ("OAuth 2.0 clients", the mechanism Gitea and the
    desktop clients use) yields a one-hour access token plus a refresh token
    that rotates on every use. Phase 0 (ADR-045) showed the access token works
    as ``Bearer`` against OCS, DAV and the app APIs, but **not** as a Basic
    password against DAV, so this upstream always uses ``scheme="bearer"``.

Neither upstream keeps state: whatever must survive between two requests goes
into the sealed tokens (``auth/sealed_tokens.py``) the routes hand out.
"""

import logging
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Literal, Protocol
from urllib.parse import urlencode, urlsplit

import httpx2
from jinja2 import Environment, FileSystemLoader, select_autoescape
from nextcloud_client.auth import BearerAuth
from starlette.requests import Request
from starlette.responses import HTMLResponse, JSONResponse, Response

from nextcloud_mcp_server.api.passwords import _validate_nextcloud_credentials
from nextcloud_mcp_server.auth.login_flow import LoginFlowV2Client
from nextcloud_mcp_server.auth.sealed_tokens import TYP_LOGIN_FLOW, TokenSealer
from nextcloud_mcp_server.config import Settings, get_nextcloud_ssl_verify
from nextcloud_mcp_server.http import nextcloud_httpx_client
from nextcloud_mcp_server.user_agent import APP_PASSWORD_NAME

logger = logging.getLogger(__name__)

Scheme = Literal["basic", "bearer"]

_UPSTREAM_TIMEOUT = 15.0

# Lifetime of the sealed Login Flow v2 poll handle, and of the sealed
# authorization request inside it: every poll unseals both. Nextcloud keeps a
# flow open for 20 minutes.
LOGIN_FLOW_POLL_TTL = 1200

# Shared with stateless_routes (its pages use the same template directory).
TEMPLATES = Environment(
    loader=FileSystemLoader(Path(__file__).parent / "templates"),
    autoescape=select_autoescape(["html", "xml"]),
)


class UpstreamError(Exception):
    """The upstream refused or failed a request.

    ``rejected`` distinguishes a definitive "no" from Nextcloud (an invalid or
    revoked credential, a refresh token already used) from a transient failure
    (unreachable, 5xx). The token endpoint answers ``invalid_grant`` for the
    first and ``temporarily_unavailable`` for the second, so an MCP client
    does not throw its tokens away during a Nextcloud outage.
    """

    def __init__(self, message: str, *, rejected: bool):
        super().__init__(message)
        self.rejected = rejected


@dataclass(frozen=True)
class UpstreamGrant:
    """A Nextcloud credential for one user.

    Attributes:
        sub: Nextcloud UID.
        login: Name Nextcloud authenticates ``cred`` against (Basic only).
        cred: App password or Nextcloud OAuth2 access token.
        scheme: How ``cred`` is presented to Nextcloud.
        cred_expires_in: Seconds until ``cred`` expires; None = never.
        nc_refresh_token: Nextcloud OAuth2 refresh token, if any.
    """

    sub: str
    login: str
    cred: str
    scheme: Scheme
    cred_expires_in: int | None
    nc_refresh_token: str | None


def credential_auth(scheme: str, login: str, cred: str) -> httpx2.Auth:
    """The httpx2 auth object presenting ``cred`` to Nextcloud."""
    if scheme == "bearer":
        return BearerAuth(cred)
    return httpx2.BasicAuth(login, cred)


async def validate_credential(
    nextcloud_host: str, scheme: str, login: str, cred: str
) -> str:
    """Check a credential against OCS ``cloud/user``; return the Nextcloud UID.

    Raises:
        UpstreamError: ``rejected=True`` for 401/403, else transient.
    """
    uid, error = await _validate_nextcloud_credentials(
        nextcloud_host,
        login,
        cred,
        invalid_credential_error="Invalid credentials",
        auth=credential_auth(scheme, login, cred),
    )
    if error is not None or not uid:
        # _validate_nextcloud_credentials answers 401 for Nextcloud's 401 *and*
        # 403 (a disabled account), 502 for everything transient.
        rejected = error is not None and error.status_code == 401
        raise UpstreamError("credential validation failed", rejected=rejected)
    return uid


async def revoke_credential(
    nextcloud_host: str, scheme: str, login: str, cred: str
) -> None:
    """Delete the app password / OAuth2 token in Nextcloud.

    ``DELETE /ocs/v2.php/core/apppassword`` revokes the token that
    authenticates the call, for app passwords and OAuth2 access tokens alike;
    for the latter Nextcloud also kills the refresh token (ADR-045, phase 0).
    A 401 means the credential is already dead, which is the same outcome.

    Raises:
        UpstreamError: ``rejected=False``; Nextcloud was unreachable or did
            not confirm the deletion, so the credential may still work.
    """
    try:
        async with nextcloud_httpx_client(timeout=_UPSTREAM_TIMEOUT) as client:
            response = await client.delete(
                f"{nextcloud_host}/ocs/v2.php/core/apppassword",
                auth=credential_auth(scheme, login, cred),
                params={"format": "json"},
                headers={"Accept": "application/json"},
            )
    except httpx2.RequestError as exc:
        raise UpstreamError(f"Nextcloud unreachable: {exc}", rejected=False) from exc
    if response.status_code not in (200, 401):
        raise UpstreamError(
            f"Nextcloud answered HTTP {response.status_code} to the revocation",
            rejected=False,
        )


def same_origin(a: str, b: str) -> bool:
    """Whether two URLs name the same scheme, host and port."""
    try:
        pa, pb = urlsplit(a), urlsplit(b)
        default = {"http": 80, "https": 443}
        return (
            pa.scheme.lower() == pb.scheme.lower()
            and (pa.hostname or "").lower() == (pb.hostname or "").lower()
            and (pa.port or default.get(pa.scheme.lower()))
            == (pb.port or default.get(pb.scheme.lower()))
        )
    except ValueError:
        return False


@dataclass(frozen=True)
class ClientInfo:
    """The validated MCP client an authorization is for, for display only."""

    client_id: str
    redirect_uri: str


class StatelessUpstream(Protocol):
    """One source of per-user Nextcloud credentials.

    How the browser leg *completes* differs by design and is not part of this
    protocol: Login Flow v2 has no return URL, so the connect page polls
    (``LoginFlowV2Upstream.poll`` behind ``/oauth/lf2/poll``); Nextcloud
    OAuth2 redirects back (``NcOAuth2Upstream.complete`` behind
    ``/oauth/callback``). Each route serves only its own upstream.
    """

    name: str
    # Seconds the sealed authorization request must stay valid.
    state_ttl: int

    async def begin(self, sealed_state: str, client: ClientInfo) -> Response:
        """Start the browser leg; ``sealed_state`` resumes it afterwards."""
        ...

    async def refresh(self, rt_payload: dict[str, Any]) -> UpstreamGrant:
        """A current credential for the user in a sealed refresh token."""
        ...

    async def revoke(self, payload: dict[str, Any]) -> None:
        """Revoke the credential in a sealed access or refresh token.

        Returns once Nextcloud no longer accepts it (revoked now or already
        dead). Raises ``UpstreamError(rejected=False)`` when that is not
        certain, so the caller does not report a revocation that did not
        happen.
        """
        ...


class LoginFlowV2Upstream:
    """App passwords via Nextcloud Login Flow v2.

    ``begin`` is not a redirect: Login Flow v2 has no return URL. The facade
    serves a small page that opens Nextcloud's login page and polls
    ``/oauth/lf2/poll`` (see ``stateless_routes``), which calls ``poll``. That
    poll is how the flow completes.

    Phishable like an OAuth device flow (ADR-045, *Security*): the login URL
    is not bound to the browser that started the authorization, so whoever
    holds the poll handle receives the credential of whoever clicks "Grant
    access". Nextcloud's grant page is the only defence.
    """

    name = "login_flow_v2"
    state_ttl = LOGIN_FLOW_POLL_TTL

    def __init__(self, settings: Settings, sealer: TokenSealer):
        self.nextcloud_host = (settings.nextcloud_host or "").rstrip("/")
        self.public_host = settings.nextcloud_browser_url
        self.sealer = sealer

    def _client(self) -> LoginFlowV2Client:
        return LoginFlowV2Client(
            nextcloud_host=self.nextcloud_host,
            verify_ssl=get_nextcloud_ssl_verify(),
            public_host=self.public_host,
        )

    async def begin(self, sealed_state: str, client: ClientInfo) -> Response:
        """Start a flow and serve the "connect Nextcloud" page.

        The page names the MCP client and where it sends the result: Nextcloud's
        grant page only names this server.

        The page holds the poll handle sealed together with the authorization
        request, so the poll route needs nothing from server memory.
        """
        try:
            # The user agent names the app password in Nextcloud's
            # "Devices & sessions" list.
            init = await self._client().initiate(user_agent=APP_PASSWORD_NAME)
        except (httpx2.HTTPError, ValueError):
            # The initiate request carries no credential, so the traceback is
            # safe to log.
            logger.exception("Stateless login flow: initiate failed")
            return JSONResponse(
                {
                    "error": "temporarily_unavailable",
                    "error_description": "Nextcloud did not start a login flow",
                },
                status_code=503,
            )
        handle = self.sealer.seal(
            {
                "typ": TYP_LOGIN_FLOW,
                "poll_endpoint": init.poll_endpoint,
                "poll_token": init.poll_token,
                "state": sealed_state,
            },
            ttl=LOGIN_FLOW_POLL_TTL,
        )
        html = TEMPLATES.get_template("stateless_connect.html").render(
            login_url=init.login_url,
            poll_handle=handle,
            client_id=client.client_id,
            redirect_host=urlsplit(client.redirect_uri).hostname or "",
        )
        return HTMLResponse(
            html,
            headers={
                # The page carries a credential-bearing handle: keep it out of
                # caches and other origins' frames, and allow only our own
                # script (no inline JS).
                "Cache-Control": "no-store",
                "Referrer-Policy": "no-referrer",
                "X-Frame-Options": "DENY",
                "Content-Security-Policy": (
                    "default-src 'none'; script-src 'self'; style-src 'unsafe-inline'; "
                    "img-src 'self' data:; connect-src 'self'; frame-ancestors 'none'; "
                    "base-uri 'none'; form-action 'none'"
                ),
            },
        )

    async def poll(self, poll_endpoint: str, poll_token: str) -> UpstreamGrant | None:
        """Poll once. None while the user has not granted access yet.

        Raises:
            UpstreamError: the flow expired, Nextcloud answered for another
                server, or the app password does not authenticate.
        """
        # The poll endpoint came out of a sealed token we issued, but it must
        # still point at the configured Nextcloud: never send a poll token to
        # a host we would not otherwise talk to.
        if not same_origin(poll_endpoint, self.nextcloud_host):
            raise UpstreamError("poll endpoint is not NEXTCLOUD_HOST", rejected=True)
        try:
            result = await self._client().poll(poll_endpoint, poll_token)
        except httpx2.RequestError as exc:
            raise UpstreamError(
                f"Nextcloud unreachable: {exc}", rejected=False
            ) from exc
        except ValueError as exc:
            raise UpstreamError(
                f"malformed poll response: {exc}", rejected=False
            ) from exc
        if result.status == "pending":
            return None
        if result.status == "unavailable":
            # 429/5xx: a hiccup must not end a login the user is still in.
            raise UpstreamError("Nextcloud unavailable", rejected=False)
        if result.status != "completed" or not (
            result.login_name and result.app_password
        ):
            raise UpstreamError("login flow expired", rejected=True)

        # Nextcloud reports the server the app password belongs to. It must be
        # ours, as seen from the server or the browser side.
        server = result.server or ""
        if not (
            same_origin(server, self.nextcloud_host)
            or (self.public_host and same_origin(server, self.public_host))
        ):
            logger.warning(
                "Stateless login flow: grant is for another server (%s)", server
            )
            raise UpstreamError("grant is for another server", rejected=True)

        try:
            uid = await validate_credential(
                self.nextcloud_host, "basic", result.login_name, result.app_password
            )
        except UpstreamError as exc:
            # Nextcloud hands the result out exactly once: further polls are
            # 404 (pending) until the flow expires. A retry cannot recover
            # this grant, so end the login now, and delete the app password
            # rather than leave it orphaned in the user's device list.
            if not exc.rejected:
                logger.warning(
                    "Stateless login flow: Nextcloud unavailable right after "
                    "the grant; discarding the app password"
                )
                await self._discard(result.login_name, result.app_password)
            raise UpstreamError(
                "granted app password not usable", rejected=True
            ) from exc
        return UpstreamGrant(
            sub=uid,
            login=result.login_name,
            cred=result.app_password,
            scheme="basic",
            cred_expires_in=None,
            nc_refresh_token=None,
        )

    async def _discard(self, login: str, app_password: str) -> None:
        """Delete an app password nobody will receive, if Nextcloud lets us."""
        try:
            await revoke_credential(self.nextcloud_host, "basic", login, app_password)
        except UpstreamError as exc:
            # Nothing else can delete it: the user has to, under Settings →
            # Security → Devices & sessions.
            logger.error(
                "Stateless login flow: could not delete the unused app "
                "password of %s; it stays in their device list: %s",
                login,
                exc,
            )

    async def refresh(self, rt_payload: dict[str, Any]) -> UpstreamGrant:
        """Same app password, after Nextcloud confirmed it still works."""
        login, cred = rt_payload["login"], rt_payload["cred"]
        uid = await validate_credential(self.nextcloud_host, "basic", login, cred)
        if uid != rt_payload.get("sub"):
            raise UpstreamError("credential now belongs to another user", rejected=True)
        return UpstreamGrant(
            sub=uid,
            login=login,
            cred=cred,
            scheme="basic",
            cred_expires_in=None,
            nc_refresh_token=None,
        )

    async def revoke(self, payload: dict[str, Any]) -> None:
        await revoke_credential(
            self.nextcloud_host, payload["scheme"], payload["login"], payload["cred"]
        )


class NcOAuth2Upstream:
    """Access + refresh tokens from Nextcloud's built-in ``oauth2`` app.

    Nextcloud ignores a ``redirect_uri`` on the authorize request and always
    returns to the URI registered for the client, and it ignores PKCE (ADR-045,
    phase 0). So the client must be registered with exactly
    ``<NEXTCLOUD_MCP_SERVER_URL>/oauth/callback``, and PKCE towards the MCP
    client is enforced by the facade alone.
    """

    name = "nc_oauth2"
    # Only the round trip through Nextcloud's authorize page.
    state_ttl = 600

    def __init__(self, settings: Settings, sealer: TokenSealer):
        del sealer  # state travels in the OAuth `state` parameter
        self.nextcloud_host = (settings.nextcloud_host or "").rstrip("/")
        self.browser_host = (
            settings.nextcloud_browser_url or self.nextcloud_host
        ).rstrip("/")
        self.client_id = settings.nc_oauth2_client_id or ""
        self.client_secret = settings.nc_oauth2_client_secret or ""

    async def begin(  # NOSONAR async by interface (StatelessUpstream)
        self, sealed_state: str, client: ClientInfo
    ) -> Response:
        del client  # Nextcloud's own pages follow; nothing of ours to show
        params = {
            "response_type": "code",
            "client_id": self.client_id,
            "state": sealed_state,
        }
        url = f"{self.browser_host}/index.php/apps/oauth2/authorize?{urlencode(params)}"
        return Response(status_code=302, headers={"Location": url})

    async def _token_request(self, data: dict[str, str]) -> dict[str, Any]:
        try:
            async with nextcloud_httpx_client(timeout=_UPSTREAM_TIMEOUT) as client:
                response = await client.post(
                    f"{self.nextcloud_host}/index.php/apps/oauth2/api/v1/token",
                    data={
                        **data,
                        "client_id": self.client_id,
                        "client_secret": self.client_secret,
                    },
                    headers={"Accept": "application/json"},
                )
        except httpx2.RequestError as exc:
            raise UpstreamError(
                f"Nextcloud unreachable: {exc}", rejected=False
            ) from exc

        if response.status_code == 429 or response.status_code >= 500:
            raise UpstreamError(
                f"Nextcloud token endpoint HTTP {response.status_code}", rejected=False
            )
        if response.status_code != 200:
            # A used/unknown code or refresh token is 400 invalid_request.
            raise UpstreamError(
                f"Nextcloud token endpoint HTTP {response.status_code}", rejected=True
            )
        try:
            body = response.json()
        except ValueError:
            raise UpstreamError("non-JSON token response", rejected=False) from None
        if not isinstance(body, dict) or not all(
            isinstance(body.get(k), str) and body.get(k)
            for k in ("access_token", "refresh_token", "user_id")
        ):
            raise UpstreamError("malformed token response", rejected=False)
        return body

    def _grant(self, body: dict[str, Any]) -> UpstreamGrant:
        expires_in = body.get("expires_in")
        return UpstreamGrant(
            sub=body["user_id"],
            # Basic login is unused with bearer; the UID keeps logs readable.
            login=body["user_id"],
            cred=body["access_token"],
            scheme="bearer",
            cred_expires_in=expires_in if isinstance(expires_in, int) else 3600,
            nc_refresh_token=body["refresh_token"],
        )

    async def complete(self, request: Request) -> UpstreamGrant:
        code = request.query_params.get("code")
        if not code:
            raise UpstreamError("callback without code", rejected=True)
        body = await self._token_request(
            {"grant_type": "authorization_code", "code": code}
        )
        grant = self._grant(body)
        # Bearer, not Basic (phase 0): confirm Nextcloud accepts it that way
        # and that the UID it reports is the one the token endpoint named.
        uid = await validate_credential(
            self.nextcloud_host, "bearer", grant.login, grant.cred
        )
        if uid != grant.sub:
            raise UpstreamError(
                "token endpoint and OCS disagree on the user", rejected=True
            )
        return grant

    async def refresh(self, rt_payload: dict[str, Any]) -> UpstreamGrant:
        """Redeem the Nextcloud refresh token. It rotates: the old one is dead."""
        body = await self._token_request(
            {"grant_type": "refresh_token", "refresh_token": rt_payload["nrt"]}
        )
        grant = self._grant(body)
        if grant.sub != rt_payload.get("sub"):
            raise UpstreamError(
                "refresh token now belongs to another user", rejected=True
            )
        return grant

    async def revoke(self, payload: dict[str, Any]) -> None:
        cred = payload.get("cred")
        if cred:
            await revoke_credential(
                self.nextcloud_host, payload["scheme"], payload["login"], cred
            )
            return
        # A refresh token alone: trade it for an access token, then revoke that,
        # which also kills the refresh chain.
        try:
            grant = await self.refresh(payload)
        except UpstreamError as exc:
            if not exc.rejected:
                raise
            # Nextcloud no longer honours the refresh token: nothing to revoke.
            logger.info("Stateless revoke: refresh token already dead: %s", exc)
            return
        await revoke_credential(
            self.nextcloud_host, grant.scheme, grant.login, grant.cred
        )


# MCP_STATELESS_UPSTREAM values; the config validator checks against these.
UPSTREAMS: dict[str, type[LoginFlowV2Upstream] | type[NcOAuth2Upstream]] = {
    cls.name: cls for cls in (LoginFlowV2Upstream, NcOAuth2Upstream)
}
# Login Flow v2 can be phished (ADR-045, *Security*): it is opt-in only.
DEFAULT_UPSTREAM = NcOAuth2Upstream.name


def get_upstream(
    settings: Settings, sealer: TokenSealer
) -> LoginFlowV2Upstream | NcOAuth2Upstream:
    """The upstream selected by ``MCP_STATELESS_UPSTREAM`` (validated at startup)."""
    name = (settings.stateless_upstream or DEFAULT_UPSTREAM).strip().lower()
    return UPSTREAMS[name](settings, sealer)
