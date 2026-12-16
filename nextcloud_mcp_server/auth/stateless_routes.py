"""Stateless OAuth 2.1 facade (``MCP_DEPLOYMENT_MODE=login_flow_stateless``).

ADR-045. The MCP server is the OAuth authorization server for MCP clients, as
in ADR-023, but keeps nothing between requests: the pending authorization, the
authorization code and the issued tokens are sealed (``sealed_tokens``) and
travel with the browser or the MCP client. The Nextcloud credential inside comes
from a ``StatelessUpstream`` (Login Flow v2 or Nextcloud's OAuth 2.0 clients).

Routes (registered by ``app.get_app`` only in this mode):

- ``GET  /oauth/authorize``  validate the client, seal the request, start the
  upstream's browser leg
- ``POST /oauth/lf2/poll``   one Login Flow v2 poll for the connect page
- ``GET  /oauth/callback``   return from Nextcloud's OAuth2 authorize page
- ``POST /oauth/token``      ``authorization_code`` and ``refresh_token``
- ``POST /oauth/revoke``     RFC 7009, revokes the credential in Nextcloud
- ``GET  /.well-known/oauth-authorization-server``  RFC 8414 metadata

The resource side is ``SealedTokenVerifier``; ``context.get_client`` builds the
Nextcloud client from the verified token.

Never log a token, a credential or a payload.
"""

import logging
import time
from pathlib import Path
from typing import Any
from urllib.parse import urlencode

from mcp.server.auth.provider import AccessToken
from starlette.requests import Request
from starlette.responses import (
    FileResponse,
    HTMLResponse,
    JSONResponse,
    RedirectResponse,
    Response,
)
from starlette.routing import BaseRoute, Route

from nextcloud_mcp_server.auth.cimd import cimd_enabled
from nextcloud_mcp_server.auth.credential_cache import ValidatedCredentialCache
from nextcloud_mcp_server.auth.oauth_routes import (
    _client_ip,
    _extract_basic_auth,
    _invalid_target,
    _invalid_target_response,
    _rate_limit_exceeded,
    _verify_pkce_s256,
    validate_authorization_request,
)
from nextcloud_mcp_server.auth.sealed_tokens import (
    TYP_ACCESS,
    TYP_CODE,
    TYP_LOGIN_FLOW,
    TYP_REFRESH,
    TYP_STATE,
    SealError,
    TokenSealer,
    UsedJtiSet,
    new_jti,
)
from nextcloud_mcp_server.auth.stateless_upstreams import (
    TEMPLATES,
    ClientInfo,
    LoginFlowV2Upstream,
    NcOAuth2Upstream,
    UpstreamError,
    UpstreamGrant,
    get_upstream,
    validate_credential,
)
from nextcloud_mcp_server.config import Settings
from nextcloud_mcp_server.observability.metrics import record_oauth_grant

logger = logging.getLogger(__name__)

CODE_TTL = 60
# nc_oauth2: hand out an access token that dies this long before the Nextcloud
# token inside it, so a request never carries an already-expired credential.
CRED_EXPIRY_MARGIN = 60

# Per-IP sliding windows; the limits per window come from the settings
# (STATELESS_*_RATE_LIMIT). The IP is the TCP peer (oauth_routes._client_ip),
# so behind a reverse proxy a limit covers the whole deployment.
_RATE_LIMIT_WINDOW = 60

_STATIC_DIR = Path(__file__).parent / "static"

_NO_STORE = {"Cache-Control": "no-store", "Pragma": "no-cache"}


def _too_many_requests() -> JSONResponse:
    """Plain 429: a limited request is answered before anything is validated,
    so there is no redirect URI to send an error to."""
    return JSONResponse(
        {"error": "too_many_requests", "error_description": "Slow down"},
        status_code=429,
        headers={"Retry-After": str(_RATE_LIMIT_WINDOW), **_NO_STORE},
    )


def _oauth_error(error: str, description: str, status: int = 400) -> JSONResponse:
    return JSONResponse(
        {"error": error, "error_description": description},
        status_code=status,
        headers=_NO_STORE,
    )


def _redirect_with(redirect_uri: str, params: dict[str, str]) -> str:
    """``redirect_uri`` with ``params`` added to any query it already has."""
    separator = "&" if "?" in redirect_uri else "?"
    return f"{redirect_uri}{separator}{urlencode(params)}"


class StatelessFacade:
    """Everything the stateless routes and the verifier share.

    One instance per process, installed by ``app.get_app`` (``install_facade``)
    and read by the routes, the verifier and ``context.get_client``. The only
    mutable state is
    in-memory and disposable: used code identifiers, the validated-credential
    cache and the rate-limit buckets. A restart loses them and nothing else.
    """

    def __init__(self, settings: Settings, supported_scopes: list[str] | None = None):
        if not settings.token_encryption_key:
            raise ValueError(
                "TOKEN_ENCRYPTION_KEY is required for login_flow_stateless"
            )
        if not settings.nextcloud_host or not settings.nextcloud_mcp_server_url:
            raise ValueError(
                "NEXTCLOUD_HOST and NEXTCLOUD_MCP_SERVER_URL are required for "
                "login_flow_stateless"
            )
        self.settings = settings
        self.sealer = TokenSealer(settings.token_encryption_key)
        self.upstream = get_upstream(settings, self.sealer)
        self.nextcloud_host = settings.nextcloud_host.rstrip("/")
        self.issuer = settings.nextcloud_mcp_server_url.rstrip("/")
        self.audience = f"{self.issuer}/mcp"
        self.callback_uri = f"{self.issuer}/oauth/callback"
        self.access_ttl = settings.stateless_access_token_ttl
        self.refresh_ttl = settings.stateless_refresh_token_ttl
        self.supported_scopes: list[str] = list(supported_scopes or [])
        self.used_codes = UsedJtiSet()
        self.credential_cache = ValidatedCredentialCache()
        self.authorize_rate_limit: dict[str, list[float]] = {}
        self.poll_rate_limit: dict[str, list[float]] = {}
        self.token_rate_limit: dict[str, list[float]] = {}
        self.verifier = SealedTokenVerifier(self)

    # ── issuing ────────────────────────────────────────────────────────────

    def granted_scopes(self, requested: str | None) -> list[str] | None:
        """The scopes to grant for a ``scope`` parameter; None if none fit.

        No parameter means every supported scope. Otherwise the requested
        scopes this server knows, so a client that asks for ``notes.read``
        gets a token that passes ``@require_scopes`` for that and nothing
        else (ADR-045, *Scopes*).
        """
        if not requested or not requested.split():
            return list(self.supported_scopes)
        supported = set(self.supported_scopes)
        granted = sorted({s for s in requested.split() if s in supported})
        return granted or None

    def seal_state(
        self,
        client_id: str,
        redirect_uri: str,
        code_challenge: str,
        client_state: str,
        scopes: list[str],
    ) -> str:
        return self.sealer.seal(
            {
                "typ": TYP_STATE,
                "cid": client_id,
                "redirect_uri": redirect_uri,
                "code_challenge": code_challenge,
                "client_state": client_state,
                "scope": " ".join(scopes),
            },
            # Each upstream knows how long its browser leg may take.
            ttl=self.upstream.state_ttl,
        )

    def _grant_claims(self, grant: UpstreamGrant) -> dict[str, Any]:
        return {
            "up": self.upstream.name,
            "sub": grant.sub,
            "login": grant.login,
            "scheme": grant.scheme,
        }

    def issue_code_redirect(self, state: dict[str, Any], grant: UpstreamGrant) -> str:
        """Seal an authorization code; return the client redirect carrying it."""
        payload: dict[str, Any] = {
            "typ": TYP_CODE,
            **self._grant_claims(grant),
            "cred": grant.cred,
            "cid": state["cid"],
            "redirect_uri": state["redirect_uri"],
            "code_challenge": state["code_challenge"],
            "scope": state.get("scope", ""),
            "aud": self.audience,
            "jti": new_jti(),
        }
        if grant.cred_expires_in is not None:
            payload["cred_exp"] = int(time.time()) + grant.cred_expires_in
        if grant.nc_refresh_token:
            payload["nrt"] = grant.nc_refresh_token
        code = self.sealer.seal(payload, ttl=CODE_TTL)
        return _redirect_with(
            state["redirect_uri"],
            {"code": code, "state": state["client_state"], "iss": self.issuer},
        )

    def issue_tokens(
        self,
        claims: dict[str, Any],
        cred: str,
        cred_exp: int | None,
        nc_refresh_token: str | None,
        client_id: str,
        scope: str,
    ) -> dict[str, Any]:
        """A fresh access/refresh token pair (RFC 6749 §5.1 body).

        ``scope`` is the space-separated grant, sealed into both tokens.
        """
        access_ttl = self.access_ttl
        if cred_exp is not None:
            access_ttl = min(
                access_ttl, cred_exp - int(time.time()) - CRED_EXPIRY_MARGIN
            )
            if access_ttl <= 0:
                # The Nextcloud token is about to expire; nothing useful to hand out.
                raise UpstreamError(
                    "upstream credential expires too soon", rejected=False
                )
        access_token = self.sealer.seal(
            {
                "typ": TYP_ACCESS,
                **claims,
                "cred": cred,
                "cid": client_id,
                "scope": scope,
                "aud": self.audience,
            },
            ttl=access_ttl,
        )
        refresh: dict[str, Any] = {
            "typ": TYP_REFRESH,
            **claims,
            "cid": client_id,
            "scope": scope,
            "aud": self.audience,
        }
        if nc_refresh_token:
            # nc_oauth2: the refresh token carries the Nextcloud refresh token,
            # never the short-lived access token.
            refresh["nrt"] = nc_refresh_token
        else:
            # login_flow_v2: the app password is the only credential there is.
            refresh["cred"] = cred
        refresh_token = self.sealer.seal(refresh, ttl=self.refresh_ttl)
        body: dict[str, Any] = {
            "access_token": access_token,
            "token_type": "Bearer",
            "expires_in": access_ttl,
            "refresh_token": refresh_token,
        }
        if scope:
            body["scope"] = scope
        return body

    # ── verifying ──────────────────────────────────────────────────────────

    async def credential_is_valid(
        self, scheme: str, login: str, cred: str, sub: str
    ) -> bool:
        """Whether Nextcloud still accepts ``cred`` as the user ``sub``.

        A success is cached for the cache TTL, a rejection briefly too: each
        rejected check is a failed login at Nextcloud from this server's IP,
        and a client retrying a revoked token would otherwise feed Nextcloud's
        brute-force throttle for every user of this deployment.

        Raises:
            UpstreamError: Nextcloud could not be asked (not cached).
        """
        material = _cache_material(scheme, login, cred, sub)
        if self.credential_cache.is_fresh(material):
            return True
        if self.credential_cache.is_rejected(material):
            return False
        try:
            uid = await validate_credential(self.nextcloud_host, scheme, login, cred)
        except UpstreamError as exc:
            if exc.rejected:
                self.credential_cache.reject(material)
                return False
            raise
        if uid != sub:
            # The same check refresh makes: a token must act as the user it
            # was issued for, never as whoever the credential now names.
            logger.warning(
                "Credential in an access token for %s authenticates as %s",
                sub,
                uid,
            )
            self.credential_cache.reject(material)
            return False
        self.credential_cache.remember(material)
        return True


def _scopes_of(payload: dict[str, Any], supported: list[str]) -> list[str]:
    """The scopes sealed into a token; every supported scope for a token
    sealed before scopes were (no ``scope`` claim)."""
    scope = payload.get("scope")
    if not isinstance(scope, str):
        return list(supported)
    return scope.split()


def _cache_material(scheme: str, login: str, cred: str, sub: str) -> bytes:
    return f"{scheme}\0{login}\0{cred}\0{sub}".encode()


def _cache_material_of(payload: dict[str, Any]) -> bytes | None:
    """Cache key of the credential in a sealed payload, if it carries one."""
    scheme, login, cred, sub = (
        payload.get(k) for k in ("scheme", "login", "cred", "sub")
    )
    if not (
        isinstance(scheme, str)
        and isinstance(login, str)
        and isinstance(cred, str)
        and isinstance(sub, str)
    ):
        return None
    return _cache_material(scheme, login, cred, sub)


class SealedTokenVerifier:
    """MCP ``TokenVerifier`` for sealed access tokens (ADR-045).

    Unseals the token (type ``at``, audience ``<server>/mcp``), then checks the
    Nextcloud credential inside against Nextcloud, with the same 60-second
    cache as ``BasicAuthMiddleware``: a credential revoked in Nextcloud stops
    working here within that window even though the access token is still
    valid. Fails closed when Nextcloud cannot be reached.

    ``AccessToken.resource`` carries the Nextcloud UID, as with
    ``UnifiedTokenVerifier`` (``token_utils.extract_user_id_from_token``).
    """

    def __init__(self, facade: StatelessFacade):
        self.facade = facade

    def unseal(self, token: str) -> dict[str, Any] | None:
        try:
            return self.facade.sealer.unseal(
                token, typ=TYP_ACCESS, aud=self.facade.audience
            )
        except SealError as exc:
            logger.debug("Sealed access token rejected: %s", exc)
            return None

    async def verify_token(self, token: str) -> AccessToken | None:
        payload = self.unseal(token)
        if payload is None:
            return None
        try:
            valid = await self.facade.credential_is_valid(
                payload["scheme"], payload["login"], payload["cred"], payload["sub"]
            )
        except UpstreamError as exc:
            logger.warning(
                "Sealed access token for %s not verified, Nextcloud unavailable: %s",
                payload.get("sub"),
                exc,
            )
            return None
        except KeyError:
            logger.warning("Sealed access token without credential fields")
            return None
        if not valid:
            logger.info(
                "Nextcloud rejected the credential in an access token for %s",
                payload.get("sub"),
            )
            return None
        return AccessToken(
            token=token,
            client_id=payload.get("cid", ""),
            scopes=_scopes_of(payload, self.facade.supported_scopes),
            expires_at=payload["exp"],
            resource=payload["sub"],
            # The SDK binds session ownership to (client_id, iss, subject).
            # Without a subject every user of one MCP client (a shared
            # LibreChat, say) would be the same principal.
            subject=payload["sub"],
            claims={"iss": self.facade.issuer},
        )


_facade: StatelessFacade | None = None


def install_facade(facade: StatelessFacade | None) -> None:
    """Make ``facade`` the one the routes and ``get_client`` use."""
    global _facade
    _facade = facade


def get_stateless_facade() -> StatelessFacade | None:
    return _facade


def get_facade(request: Request) -> StatelessFacade:
    del request  # routes take the request; the facade is process-wide
    if _facade is None:
        raise RuntimeError("stateless facade not installed")
    return _facade


# ── /oauth/authorize ───────────────────────────────────────────────────────


async def stateless_authorize(request: Request) -> Response:
    """Validate the MCP client, seal the request, hand over to the upstream."""
    facade = get_facade(request)
    # Each call can open a Login Flow v2 in Nextcloud (or a CIMD fetch), so
    # it is limited like the token endpoint.
    if _rate_limit_exceeded(
        facade.authorize_rate_limit,
        request,
        facade.settings.stateless_authorize_rate_limit,
        _RATE_LIMIT_WINDOW,
    ):
        logger.warning("Authorize rate limit exceeded for %s", _client_ip(request))
        return _too_many_requests()
    validated = await validate_authorization_request(request)
    if isinstance(validated, JSONResponse):
        return validated

    if error := _invalid_target(request, request.query_params.getlist("resource")):
        # The client and redirect URI are validated, so the error goes back to
        # the client (RFC 6749 §4.1.2.1).
        return RedirectResponse(
            _redirect_with(
                validated.redirect_uri,
                {
                    "error": "invalid_target",
                    "error_description": error,
                    "state": validated.state,
                    "iss": facade.issuer,
                },
            ),
            status_code=302,
        )

    scopes = facade.granted_scopes(request.query_params.get("scope"))
    if scopes is None:
        return RedirectResponse(
            _redirect_with(
                validated.redirect_uri,
                {
                    "error": "invalid_scope",
                    "error_description": "None of the requested scopes is supported",
                    "state": validated.state,
                    "iss": facade.issuer,
                },
            ),
            status_code=302,
        )
    sealed_state = facade.seal_state(
        validated.client_id,
        validated.redirect_uri,
        validated.code_challenge,
        validated.state,
        scopes,
    )
    logger.info(
        "Stateless authorize: client=%s upstream=%s",
        validated.client_id,
        facade.upstream.name,
    )
    return await facade.upstream.begin(
        sealed_state,
        ClientInfo(validated.client_id, validated.redirect_uri),
    )


# ── /oauth/lf2/poll ────────────────────────────────────────────────────────


async def stateless_lf2_poll(request: Request) -> JSONResponse:
    """One Login Flow v2 poll on behalf of the connect page.

    Never waits: the page polls every two seconds and this asks Nextcloud
    exactly once per call.
    """
    facade = get_facade(request)
    upstream = facade.upstream
    if not isinstance(upstream, LoginFlowV2Upstream):
        return _oauth_error("invalid_request", "Login Flow v2 is not enabled", 404)

    if _rate_limit_exceeded(
        facade.poll_rate_limit,
        request,
        facade.settings.stateless_poll_rate_limit,
        _RATE_LIMIT_WINDOW,
    ):
        logger.warning(
            "Login flow poll rate limit exceeded for %s", _client_ip(request)
        )
        return _too_many_requests()

    form = await request.form()
    handle = form.get("s")
    if not isinstance(handle, str) or not handle:
        return _oauth_error("invalid_request", "s is required")
    try:
        flow = facade.sealer.unseal(handle, typ=TYP_LOGIN_FLOW)
        state = facade.sealer.unseal(flow["state"], typ=TYP_STATE)
    except (SealError, KeyError, TypeError, AttributeError):
        return _oauth_error(
            "invalid_request",
            "This login attempt has expired. Start again from your application.",
        )

    try:
        grant = await upstream.poll(flow["poll_endpoint"], flow["poll_token"])
    except UpstreamError as exc:
        if exc.rejected:
            logger.info("Stateless login flow failed: %s", exc)
            return _oauth_error(
                "access_denied",
                "The connection to Nextcloud could not be completed. "
                "Start again from your application.",
            )
        logger.warning("Stateless login flow poll failed: %s", exc)
        return _oauth_error(
            "temporarily_unavailable", "Nextcloud is unavailable, retrying", 503
        )
    if grant is None:
        return JSONResponse({"pending": True}, headers=_NO_STORE)

    logger.info("Stateless login flow: granted for %s", grant.sub)
    return JSONResponse(
        {"redirect": facade.issue_code_redirect(state, grant)}, headers=_NO_STORE
    )


# ── /oauth/callback ────────────────────────────────────────────────────────


async def stateless_callback(request: Request) -> Response:
    """Return leg from Nextcloud's OAuth2 authorize page (``nc_oauth2``)."""
    facade = get_facade(request)
    upstream = facade.upstream
    if not isinstance(upstream, NcOAuth2Upstream):
        return _oauth_error("invalid_request", "nc_oauth2 is not enabled", 404)

    raw_state = request.query_params.get("state")
    if not raw_state:
        return _oauth_error("invalid_request", "state is required")
    try:
        state = facade.sealer.unseal(raw_state, typ=TYP_STATE)
    except SealError:
        # No trustworthy redirect_uri: answer the browser, never redirect.
        return _oauth_error(
            "invalid_request",
            "This login attempt has expired. Start again from your application.",
        )

    def back_to_client(params: dict[str, str]) -> Response:
        return _return_page(
            _redirect_with(
                state["redirect_uri"],
                {**params, "state": state["client_state"], "iss": facade.issuer},
            ),
            "Access not granted",
        )

    if nc_error := request.query_params.get("error"):
        logger.info("Stateless callback: Nextcloud returned error=%s", nc_error)
        # Pass Nextcloud's error code through only if it is a plain token.
        error = nc_error if nc_error.replace("_", "").isalnum() else "access_denied"
        return back_to_client(
            {"error": error, "error_description": "Nextcloud did not grant access"}
        )

    try:
        grant = await upstream.complete(request)
    except UpstreamError as exc:
        logger.warning("Stateless callback: upstream failed: %s", exc)
        if exc.rejected:
            return back_to_client(
                {
                    "error": "access_denied",
                    "error_description": "Nextcloud did not grant access",
                }
            )
        return back_to_client(
            {
                "error": "temporarily_unavailable",
                "error_description": "Nextcloud is unavailable, try again later",
            }
        )

    logger.info("Stateless callback: granted for %s", grant.sub)
    return _return_page(
        facade.issue_code_redirect(state, grant), "Nextcloud account connected"
    )


def _return_page(redirect_url: str, title: str) -> Response:
    """End the browser's redirect chain here, then move on to the MCP client.

    Nextcloud's consent page sends ``form-action 'self' <registered
    redirect_uri>``, and browsers apply ``form-action`` to every hop of the
    form's redirect chain: a 302 from here to the MCP client's
    ``redirect_uri`` is blocked (ADR-045). A page that navigates on its own
    starts a fresh navigation that Nextcloud's policy does not cover.
    """
    html = TEMPLATES.get_template("stateless_return.html").render(
        redirect_url=redirect_url, title=title
    )
    return HTMLResponse(
        html,
        headers={
            **_NO_STORE,
            # The URL carries an authorization code: no referrer, no framing,
            # no script.
            "Referrer-Policy": "no-referrer",
            "X-Frame-Options": "DENY",
            "Content-Security-Policy": (
                "default-src 'none'; style-src 'unsafe-inline'; "
                "frame-ancestors 'none'; base-uri 'none'; form-action 'none'"
            ),
        },
    )


# ── /oauth/token ───────────────────────────────────────────────────────────


def _client_id(request: Request, form: Any) -> str | None:
    client_id = form.get("client_id")
    if not client_id:
        client_id, _ = _extract_basic_auth(request)
    return client_id if isinstance(client_id, str) and client_id else None


async def stateless_token(request: Request) -> JSONResponse:
    facade = get_facade(request)
    if _rate_limit_exceeded(
        facade.token_rate_limit,
        request,
        facade.settings.stateless_token_rate_limit,
        _RATE_LIMIT_WINDOW,
    ):
        logger.warning("Token endpoint rate limit exceeded for %s", _client_ip(request))
        return _too_many_requests()

    form = await request.form()
    grant_type = form.get("grant_type")
    if grant_type == "authorization_code":
        handler = _token_authorization_code
    elif grant_type == "refresh_token":
        handler = _token_refresh
    else:
        record_oauth_grant("unsupported", "error")
        return _oauth_error("unsupported_grant_type", "Unsupported grant_type")

    resources = [r for r in form.getlist("resource") if isinstance(r, str)]
    if error := _invalid_target(request, resources):
        record_oauth_grant(grant_type, "error")
        return _invalid_target_response(error)

    try:
        response = await handler(request, facade, form)
    except Exception:
        record_oauth_grant(grant_type, "error")
        raise
    record_oauth_grant(
        grant_type,
        "success" if response.status_code == 200 else "error",
        "issued" if response.status_code == 200 else "unknown",
    )
    return response


async def _token_authorization_code(  # NOSONAR async to match _token_refresh
    request: Request, facade: StatelessFacade, form: Any
) -> JSONResponse:
    code = form.get("code")
    redirect_uri = form.get("redirect_uri")
    code_verifier = form.get("code_verifier")
    client_id = _client_id(request, form)
    if not isinstance(code, str) or not code:
        return _oauth_error("invalid_request", "code is required")
    if not client_id:
        return _oauth_error("invalid_request", "client_id is required")
    if not isinstance(redirect_uri, str) or not redirect_uri:
        return _oauth_error("invalid_request", "redirect_uri is required")
    if not isinstance(code_verifier, str) or not code_verifier:
        return _oauth_error("invalid_grant", "code_verifier is required (PKCE)")

    try:
        payload = facade.sealer.unseal(code, typ=TYP_CODE, aud=facade.audience)
    except SealError:
        return _oauth_error("invalid_grant", "Invalid or expired authorization code")

    # All checks run before the code is consumed, so a failed attempt leaves
    # it usable. That is safe: without the PKCE verifier nobody else can
    # redeem it, and it expires after CODE_TTL anyway.
    if payload.get("cid") != client_id:
        logger.warning("Stateless token: client_id mismatch for code")
        return _oauth_error("invalid_grant", "client_id mismatch")
    if payload.get("redirect_uri") != redirect_uri:
        logger.warning("Stateless token: redirect_uri mismatch for code")
        return _oauth_error("invalid_grant", "redirect_uri mismatch")
    try:
        pkce_ok = _verify_pkce_s256(code_verifier, payload.get("code_challenge", ""))
    except UnicodeEncodeError:
        pkce_ok = False
    if not pkce_ok:
        logger.warning("Stateless token: PKCE verification failed for %s", client_id)
        return _oauth_error("invalid_grant", "PKCE verification failed")
    if not facade.used_codes.consume(payload["jti"], payload["exp"]):
        logger.warning("Stateless token: authorization code replayed by %s", client_id)
        return _oauth_error("invalid_grant", "Authorization code already used")

    claims = {k: payload[k] for k in ("up", "sub", "login", "scheme")}
    try:
        body = facade.issue_tokens(
            claims,
            payload["cred"],
            payload.get("cred_exp"),
            payload.get("nrt"),
            client_id,
            " ".join(_scopes_of(payload, facade.supported_scopes)),
        )
    except UpstreamError:
        return _oauth_error(
            "invalid_grant", "The Nextcloud credential expired; authorize again"
        )
    logger.info(
        "Stateless token: issued tokens for %s to %s", payload["sub"], client_id
    )
    return JSONResponse(body, headers=_NO_STORE)


async def _token_refresh(
    request: Request, facade: StatelessFacade, form: Any
) -> JSONResponse:
    payload = _refresh_payload(request, facade, form)
    if isinstance(payload, JSONResponse):
        return payload

    # A refresh token whose credential Nextcloud just refused is not asked
    # again: every refused check is a failed login at Nextcloud from this
    # server's IP (see credential_is_valid). nc_oauth2 refresh tokens carry
    # no credential to look up; Nextcloud's token endpoint is not throttled
    # on a used refresh token the way logins are.
    cached = _cache_material_of(payload)
    if cached is not None and facade.credential_cache.is_rejected(cached):
        return _oauth_error("invalid_grant", "Nextcloud no longer accepts this grant")
    try:
        grant = await facade.upstream.refresh(payload)
    except UpstreamError as exc:
        return _refresh_failed(facade, payload, cached, exc)
    except KeyError:
        return _oauth_error("invalid_grant", "Malformed refresh token")

    cred_exp = (
        int(time.time()) + grant.cred_expires_in
        if grant.cred_expires_in is not None
        else None
    )
    try:
        body = facade.issue_tokens(
            facade._grant_claims(grant),
            grant.cred,
            cred_exp,
            grant.nc_refresh_token,
            payload["cid"],
            " ".join(_scopes_of(payload, facade.supported_scopes)),
        )
    except UpstreamError:
        return _oauth_error(
            "temporarily_unavailable",
            "Nextcloud issued a token that expires too soon",
            503,
        )
    logger.info(
        "Stateless refresh: issued tokens for %s to %s", grant.sub, payload["cid"]
    )
    return JSONResponse(body, headers=_NO_STORE)


def _refresh_payload(
    request: Request, facade: StatelessFacade, form: Any
) -> dict[str, Any] | JSONResponse:
    """The unsealed refresh token of a refresh request, or the error."""
    refresh_token = form.get("refresh_token")
    client_id = _client_id(request, form)
    if not isinstance(refresh_token, str) or not refresh_token:
        return _oauth_error("invalid_request", "refresh_token is required")
    if not client_id:
        return _oauth_error("invalid_request", "client_id is required")
    try:
        payload = facade.sealer.unseal(
            refresh_token, typ=TYP_REFRESH, aud=facade.audience
        )
    except SealError:
        return _oauth_error("invalid_grant", "Invalid or expired refresh token")
    if payload.get("cid") != client_id:
        logger.warning("Stateless refresh: client_id mismatch")
        return _oauth_error("invalid_grant", "client_id mismatch")
    if payload.get("up") != facade.upstream.name:
        # The operator switched MCP_STATELESS_UPSTREAM; the old credential
        # cannot be refreshed through the new upstream.
        return _oauth_error("invalid_grant", "Refresh token from another upstream")
    return payload


def _refresh_failed(
    facade: StatelessFacade,
    payload: dict[str, Any],
    cached: bytes | None,
    exc: UpstreamError,
) -> JSONResponse:
    """``invalid_grant`` for a refusal, ``temporarily_unavailable`` otherwise:
    MCP clients drop their tokens on ``invalid_grant``."""
    if not exc.rejected:
        logger.warning("Stateless refresh: upstream unavailable: %s", exc)
        return _oauth_error(
            "temporarily_unavailable",
            "Nextcloud is unavailable, try again later",
            503,
        )
    if cached is not None:
        facade.credential_cache.reject(cached)
    logger.info(
        "Stateless refresh: Nextcloud rejected the credential for %s",
        payload.get("sub"),
    )
    return _oauth_error("invalid_grant", "Nextcloud no longer accepts this grant")


# ── /oauth/revoke ──────────────────────────────────────────────────────────


async def stateless_revoke(request: Request) -> Response:
    """RFC 7009 revocation: revoke the Nextcloud credential behind a token.

    200 once Nextcloud no longer accepts the credential, and for an unknown or
    already invalid token (RFC 7009 §2.2). 503 when Nextcloud could not
    confirm it (RFC 7009 §2.2.1): the credential may still work, and the
    client should retry rather than believe it is disconnected.
    """
    facade = get_facade(request)
    form = await request.form()
    token = form.get("token")
    if not isinstance(token, str) or not token:
        return _oauth_error("invalid_request", "token is required")
    payload = _revocable_payload(facade, token, _client_id(request, form))
    if payload is None:
        return Response(status_code=200, headers=_NO_STORE)

    # Stop honouring the credential on this replica now, not when the cache
    # entry ages out; other replicas still take up to the cache TTL (ADR-045).
    material = _cache_material_of(payload)
    if material is not None:
        facade.credential_cache.forget(material)
    try:
        await facade.upstream.revoke(payload)
    except UpstreamError as exc:
        logger.warning(
            "Stateless revoke: Nextcloud did not confirm the revocation for %s: %s",
            payload.get("sub"),
            exc,
        )
        return _oauth_error(
            "temporarily_unavailable",
            "Nextcloud could not confirm the revocation, try again later",
            503,
        )
    except KeyError:
        logger.warning("Stateless revoke: token without credential fields")
        return Response(status_code=200, headers=_NO_STORE)
    if material is None:
        # An nc_oauth2 refresh token names no access token, yet the one the
        # client last used may be cached as valid here. Nextcloud killed it
        # with the refresh chain; dropping every cached success makes each
        # user's next request re-check (one OCS call each), so it dies on
        # this replica now as well.
        facade.credential_cache.forget_all()
    logger.info("Stateless revoke: revoked credential for %s", payload.get("sub"))
    return Response(status_code=200, headers=_NO_STORE)


def _revocable_payload(
    facade: StatelessFacade, token: str, client_id: str | None
) -> dict[str, Any] | None:
    """The payload of ``token`` if this server should revoke it, else None."""
    for typ in (TYP_ACCESS, TYP_REFRESH):
        try:
            payload = facade.sealer.unseal(token, typ=typ, aud=facade.audience)
            break
        except SealError:
            continue
    else:
        return None
    if client_id and payload.get("cid") != client_id:
        # RFC 7009 §2.1: a token issued to another client is not revoked.
        logger.warning("Stateless revoke: token of another client ignored")
        return None
    if payload.get("up") != facade.upstream.name:
        # As in refresh: the operator switched MCP_STATELESS_UPSTREAM, and the
        # current upstream cannot speak for the old credential.
        logger.warning("Stateless revoke: token from another upstream ignored")
        return None
    return payload


# ── metadata ───────────────────────────────────────────────────────────────


async def stateless_as_metadata(  # NOSONAR Starlette runs sync endpoints in a thread
    request: Request,
) -> JSONResponse:
    """RFC 8414 metadata. No ``registration_endpoint``: there is no DCR."""
    facade = get_facade(request)
    issuer = facade.issuer
    return JSONResponse(
        {
            "issuer": issuer,
            "authorization_endpoint": f"{issuer}/oauth/authorize",
            "token_endpoint": f"{issuer}/oauth/token",
            "revocation_endpoint": f"{issuer}/oauth/revoke",
            "response_types_supported": ["code"],
            "grant_types_supported": ["authorization_code", "refresh_token"],
            "code_challenge_methods_supported": ["S256"],
            "token_endpoint_auth_methods_supported": ["none"],
            "revocation_endpoint_auth_methods_supported": ["none"],
            "scopes_supported": facade.supported_scopes,
            "authorization_response_iss_parameter_supported": True,
            "client_id_metadata_document_supported": cimd_enabled(),
        }
    )


async def stateless_connect_script(  # NOSONAR Starlette runs sync endpoints in a thread
    request: Request,
) -> FileResponse:
    return FileResponse(
        _STATIC_DIR / "stateless_connect.js",
        media_type="text/javascript",
        headers={"Cache-Control": "no-cache", "X-Content-Type-Options": "nosniff"},
    )


def stateless_routes() -> list[BaseRoute]:
    """The facade's routes; ``install_facade`` must have run."""
    return [
        Route("/oauth/authorize", stateless_authorize, methods=["GET"]),
        Route("/oauth/lf2/poll", stateless_lf2_poll, methods=["POST"]),
        Route("/oauth/callback", stateless_callback, methods=["GET"]),
        Route("/oauth/token", stateless_token, methods=["POST"]),
        Route("/oauth/revoke", stateless_revoke, methods=["POST"]),
        Route(
            "/.well-known/oauth-authorization-server",
            stateless_as_metadata,
            methods=["GET"],
        ),
        Route(
            "/oauth/static/stateless_connect.js",
            stateless_connect_script,
            methods=["GET"],
        ),
    ]
