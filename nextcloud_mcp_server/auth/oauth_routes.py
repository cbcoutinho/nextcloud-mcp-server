"""
OAuth 2.0 Login Routes for ADR-004 (Offline Access Architecture) and ADR-023 (AS Proxy)

Implements dual OAuth flows with optional offline access provisioning:

Flow 1: Client Authentication (AS Proxy mode, ADR-023)
- MCP server acts as its own OAuth Authorization Server
- Proxies DCR, authorization, and token endpoints to Nextcloud
- Uses MCP server's own client_id so tokens have correct audience
- Client exchanges proxy authorization code for Nextcloud token

Flow 2: Resource Provisioning - MCP server gets delegated Nextcloud access
- Triggered by user calling provision_nextcloud_access tool
- Server requests: openid, profile, email scopes, offline_access
- Separate login flow outside MCP session, results in browser login for user
- Token audience (aud): "nextcloud", redirect/callback to mcp server
- Server receives refresh token for offline access
- Client never sees this token

"""

import hashlib
import json
import logging
import re
import secrets
import time
from base64 import b64decode, urlsafe_b64encode
from dataclasses import dataclass, field
from typing import Any
from urllib.parse import unquote, urlencode, urlsplit
from urllib.parse import urlparse as parse_url

import httpx2
from starlette.datastructures import FormData
from starlette.requests import Request
from starlette.responses import HTMLResponse, JSONResponse, RedirectResponse

from nextcloud_mcp_server.auth.cimd import (
    cimd_enabled,
    is_cimd_client_id,
    validate_cimd_client,
)
from nextcloud_mcp_server.auth.client_registry import get_client_registry
from nextcloud_mcp_server.auth.grant_ownership import ocs_whoami
from nextcloud_mcp_server.auth.storage import RefreshTokenBinding, RefreshTokenStorage
from nextcloud_mcp_server.auth.token_broker import refresh_token_lifetime
from nextcloud_mcp_server.auth.token_utils import (
    IdTokenVerificationError,
    get_oidc_discovery,
    verify_id_token,
)
from nextcloud_mcp_server.config import cfg, get_settings
from nextcloud_mcp_server.observability.metrics import record_oauth_grant

from ..http import nextcloud_httpx_client

logger = logging.getLogger(__name__)


# ---------------------------------------------------------------------------
# In-memory proxy code store for AS proxy flow (ADR-023)
# Proxy codes are ephemeral (60s TTL), single-instance, so in-memory is fine.
# ---------------------------------------------------------------------------


@dataclass
class ProxyCodeEntry:
    """Stores state for a proxy authorization code issued by the AS proxy.

    Proxy codes have a 60-second TTL as a security mitigation: they are
    single-use, ephemeral codes that bridge the AS proxy callback and the
    client's token exchange. The short window limits replay risk.
    """

    client_id: str
    client_redirect_uri: str
    client_state: str
    code_challenge: str
    code_challenge_method: str
    nc_token_response: dict[str, Any]  # Full JSON token response from Nextcloud
    created_at: float = field(default_factory=time.time)
    expires_at: float = field(default_factory=lambda: time.time() + 60)

    @property
    def is_expired(self) -> bool:
        return time.time() > self.expires_at


# Server-side state for AS proxy authorize → callback mapping
@dataclass
class ASProxySession:
    """Stores state between /oauth/authorize and the Nextcloud callback.

    Sessions have a 600-second (10 minute) TTL to allow time for the user
    to complete the browser-based authorization flow.
    """

    client_id: str
    client_redirect_uri: str
    client_state: str
    code_challenge: str
    code_challenge_method: str
    requested_scopes: str
    nonce: str
    created_at: float = field(default_factory=time.time)
    expires_at: float = field(default_factory=lambda: time.time() + 600)

    @property
    def is_expired(self) -> bool:
        return time.time() > self.expires_at


# In-memory stores (single-instance, ephemeral)
_proxy_codes: dict[str, ProxyCodeEntry] = {}
_as_proxy_sessions: dict[str, ASProxySession] = {}

# DCR rate limiting (IP → [timestamps])
_dcr_rate_limit: dict[str, list[float]] = {}
_DCR_RATE_LIMIT_MAX = 10  # max requests
_DCR_RATE_LIMIT_WINDOW = 60  # per 60 seconds

# CIMD rate limiting, same shape. A URL client_id makes /oauth/authorize
# originate an outbound HTTPS request on behalf of an unauthenticated caller,
# exactly like the DCR proxy does — and the 5-minute cache is keyed on the full
# URL, so varying the path or port defeats it. Without a cap that is a
# port-probe / amplification primitive, most sharply under CIMD_ALLOWED_HOSTS=*.
_cimd_rate_limit: dict[str, list[float]] = {}
_CIMD_RATE_LIMIT_MAX = 20  # max authorize requests with a URL client_id
_CIMD_RATE_LIMIT_WINDOW = 60  # per 60 seconds

# Bucket size past which a rate-limited request also sweeps expired IP entries.
_RATE_LIMIT_SWEEP_AT = 1000


# Fields that carry a credential and must never reach a log sink verbatim.
# Anything not listed here is logged as-is, which is the point: `scope`,
# `expires_in`, `token_type` and `error` are exactly the fields that answer
# "did the IdP issue a refresh token, and for how long".
_SECRET_FIELDS = frozenset(
    {
        "access_token",
        "refresh_token",
        "id_token",
        "code",
        "code_verifier",
        "client_secret",
        "authorization",
        "password",
    }
)


def _without_id_token(token_response: dict[str, Any]) -> dict[str, Any]:
    """Drop the IdP's ``id_token`` before handing a token response to a client.

    This proxy is an OAuth 2.1 AS, not an OpenID Provider: it advertises no
    ``jwks_uri`` and its ``issuer`` is not the id_token's ``iss``. A client
    that sees an ``id_token`` (authlib, e.g. OpenWebUI) tries to validate it
    against our metadata and fails with ``Missing "jwks_uri"`` (GH #1859).
    The proxy already verified the id_token itself in the callback.
    """
    return {k: v for k, v in token_response.items() if k != "id_token"}


def _redact_form(form: Any) -> dict[str, Any]:
    """Redact a submitted form body, preserving repeated keys.

    ``dict(FormData)`` keeps only the last value for a repeated key. A token
    request has no legitimate reason to repeat one, so a request that does is
    either a broken client or parameter pollution — exactly the case where the
    log must not quietly show a single value as though it were the only one
    sent. Repeated keys are logged as a list; the common single-value case
    still reads as a plain scalar.
    """
    grouped: dict[str, list[Any]] = {}
    for key, value in form.multi_items():
        grouped.setdefault(key, []).append(value)
    redacted = {
        key: [_redact({key: value})[key] for value in values]
        for key, values in grouped.items()
    }
    return {key: v[0] if len(v) == 1 else v for key, v in redacted.items()}


def _redact_error_body(text: str) -> dict[str, Any] | str:
    """Redact a non-200 token-endpoint body before logging.

    An OAuth error body is normally ``{"error": ..., "error_description": ...}``
    and harmless, but it arrives from an external IdP and its shape is not
    guaranteed — parse and fingerprint rather than trusting it.
    """
    try:
        return _redact(json.loads(text))
    except (ValueError, TypeError):
        return f"<unparseable len={len(text)}>"


# RFC 6749 §5.2 codes that describe the grant the client itself presented, so
# relaying them lets the client react correctly, for example by re-authorizing
# on ``invalid_grant``. ``invalid_target`` (RFC 8707) is included although the
# proxy sets ``resource`` itself: it means the IdP will not issue a token for
# this MCP server, and clients fail the request on it without discarding
# their tokens. Every other code from the IdP (``invalid_client``,
# ``unauthorized_client``, ``unsupported_grant_type``, anything unknown) is
# about the MCP server's own client credentials or the IdP's configuration,
# which the downstream client can neither see nor fix.
_REFRESH_PASSTHROUGH_ERRORS = frozenset(
    {"invalid_request", "invalid_grant", "invalid_scope", "invalid_target"}
)

# RFC 6749 §5.2 limits error_description to this character set. A bounded
# length keeps an IdP from relaying an arbitrary payload through the proxy.
_ERROR_DESCRIPTION_RE = re.compile(r"[\x20-\x21\x23-\x5b\x5d-\x7e]{1,200}")


def _refresh_unavailable() -> JSONResponse:
    """Refresh failed for a reason that may clear on retry.

    ``temporarily_unavailable`` rather than ``invalid_grant``: the TypeScript
    MCP SDK discards its tokens on ``invalid_grant`` and starts a new browser
    login, so a brief IdP outage would log the user out even though the
    refresh token is still good. On ``temporarily_unavailable`` it keeps the
    tokens and fails only the current request.
    """
    return JSONResponse(
        {
            "error": "temporarily_unavailable",
            "error_description": "The identity provider is unavailable, try again later",
        },
        status_code=503,
    )


def _refresh_error_response(response: httpx2.Response) -> JSONResponse:
    """Translate the IdP's non-200 refresh answer for the downstream client.

    - 429 or 5xx: transient, see ``_refresh_unavailable``.
    - 4xx with an OAuth error in ``_REFRESH_PASSTHROUGH_ERRORS``: relayed with
      status 400, and with ``error_description`` only when it fits the RFC
      character set and length bound.
    - Anything else, including a 3xx and an ``error`` that is not a string:
      ``server_error`` with 502, because the IdP refused the MCP server itself
      or answered with something that is not an OAuth error.
    """
    status = response.status_code
    if status == 429 or status >= 500:
        return _refresh_unavailable()

    body = None
    if 400 <= status < 500:
        try:
            body = response.json()
        except ValueError:
            body = None
    error = body.get("error") if isinstance(body, dict) else None

    if (
        isinstance(body, dict)
        and isinstance(error, str)
        and error in _REFRESH_PASSTHROUGH_ERRORS
    ):
        payload = {"error": error}
        description = body.get("error_description")
        if isinstance(description, str) and _ERROR_DESCRIPTION_RE.fullmatch(
            description
        ):
            payload["error_description"] = description
        return JSONResponse(payload, status_code=400)

    return JSONResponse(
        {
            "error": "server_error",
            "error_description": "The identity provider rejected the token refresh",
        },
        status_code=502,
    )


def _fingerprint(value: str) -> str:
    """Stable, non-reversible tag for a secret, for correlating log lines.

    Truncated SHA-256 so the *same* token can be followed across hops — "the
    refresh_token Nextcloud issued is the one we handed to the client is the
    one that came back" — without the credential itself ever being written
    down. 32 bits is ample to correlate and useless for reversing a
    high-entropy OAuth artifact, which every member of ``_SECRET_FIELDS`` is.
    Deliberately unsalted: a per-process salt would break correlation across
    the restarts this instrumentation exists to see through.
    """
    return hashlib.sha256(value.encode()).hexdigest()[:8]


def _redact(data: Any) -> dict[str, Any]:
    """Copy a token request/response with credential fields fingerprinted.

    Returns a plain dict safe to hand to ``logger``. Non-secret fields pass
    through untouched; secret fields become ``<len=N sha256=xxxxxxxx>``. A
    secret field that is present but empty becomes ``<empty>`` — distinct from
    being absent, which shows up as the key simply not appearing.
    """
    if not isinstance(data, dict):
        return {"<non-dict response>": type(data).__name__}
    out: dict[str, Any] = {}
    for key, value in data.items():
        if key.lower() not in _SECRET_FIELDS:
            out[key] = value
        elif value:
            text = str(value)
            out[key] = f"<len={len(text)} sha256={_fingerprint(text)}>"
        else:
            out[key] = "<empty>"
    return out


# OIDC standard scopes that must never be prefixed with a resource server identifier.
_OIDC_STANDARD_SCOPES = {"openid", "profile", "email", "offline_access"}


def _transform_scopes_for_idp(scopes: str, resource_server_id: str) -> str:
    """Prefix resource scopes with an IdP resource server identifier.

    IdPs like AWS Cognito require resource scopes in ``{identifier}/{scope}``
    format.  Standard OIDC scopes (openid, profile, email, offline_access) are
    forwarded unchanged.

    When *resource_server_id* is empty the original scope string is returned
    as-is.
    """
    if not resource_server_id:
        return scopes
    prefix = resource_server_id + "/"
    return " ".join(
        s
        if s in _OIDC_STANDARD_SCOPES or s.startswith(prefix)
        else f"{resource_server_id}/{s}"
        for s in scopes.split()
    )


def _client_ip(request: Request) -> str:
    """The immediate TCP peer, deliberately not ``X-Forwarded-For``.

    Behind a reverse proxy this collapses every caller into one bucket, which
    makes the limits below coarser than "per IP" suggests. That is the safer
    error: ``X-Forwarded-For`` is caller-supplied, so honouring it without
    knowing which proxies to trust would let anyone mint a fresh identity per
    request and opt out of rate limiting entirely. Revisit together with a
    trusted-proxy setting, not on its own.
    """
    return request.client.host if request.client else "unknown"


def _rate_limit_exceeded(
    bucket: dict[str, list[float]], request: Request, max_requests: int, window: int
) -> bool:
    """Sliding-window per-IP limiter; records the request when it is allowed."""
    now = time.time()
    key = _client_ip(request)
    timestamps = [t for t in bucket.get(key, []) if now - t < window]
    if len(timestamps) >= max_requests:
        bucket[key] = timestamps
        return True
    timestamps.append(now)
    bucket[key] = timestamps
    # Nothing else evicts an IP that has gone quiet, so a spray of source
    # addresses would grow the bucket without bound. Sweep the entries that
    # are wholly outside the window, and only once the bucket is large enough
    # for the O(n) pass to be worth taking.
    if len(bucket) > _RATE_LIMIT_SWEEP_AT:
        for stale in [
            k
            for k, v in bucket.items()
            if k != key and all(now - t >= window for t in v)
        ]:
            del bucket[stale]
    return False


def _issuer() -> str:
    """This AS's issuer identifier, as advertised in its RFC 8414 metadata."""
    return cfg("NEXTCLOUD_MCP_SERVER_URL", "http://localhost:8000")


_DEFAULT_PORTS = {"http": 80, "https": 443}


def _canonical_uri(uri: str) -> tuple[str, ...] | None:
    """Scheme/host case and default ports don't change which resource a URI names."""
    try:
        parts = urlsplit(uri)
        port = parts.port
    except ValueError:
        return None
    scheme = parts.scheme.lower()
    if port == _DEFAULT_PORTS.get(scheme):
        port = None
    host = (parts.hostname or "").lower()
    netloc = f"{host}:{port}" if port else host
    return (scheme, netloc, parts.path.rstrip("/"), parts.query, parts.fragment)


def _invalid_target(request: Request, resources: list[str]) -> str | None:
    """RFC 8707 section 2: this AS issues tokens only for its own MCP server.

    Returns an ``error_description`` when a requested resource is not this
    server, else None. Accepts the ``/mcp`` resource advertised in the PRM and
    the server's origin, compared against the same base URL sent to the IdP.
    """
    if not resources:
        return None
    oauth_ctx = request.app.state.oauth_context or {}
    base = (oauth_ctx.get("config", {}).get("mcp_server_url") or _issuer()).rstrip("/")
    expected = f"{base}/mcp"
    accepted = {_canonical_uri(expected), _canonical_uri(base)}
    bad = [r for r in resources if _canonical_uri(r) not in accepted]
    if not bad:
        return None
    logger.warning("Rejected unsupported resource indicator(s): %s", bad)
    return f"This server only issues tokens for {expected}"


def _invalid_target_response(description: str) -> JSONResponse:
    return JSONResponse(
        {"error": "invalid_target", "error_description": description},
        status_code=400,
    )


def _redirect_to_client(
    session: ASProxySession, params: dict[str, str]
) -> RedirectResponse:
    """Send an authorization response (success or error) to the client.

    Every response carries ``iss`` (RFC 9207) so the client can detect an
    authorization-server mix-up before redeeming the code.
    """
    query = urlencode({**params, "state": session.client_state, "iss": _issuer()})
    return RedirectResponse(f"{session.client_redirect_uri}?{query}", status_code=302)


def _cleanup_expired_proxy_codes() -> None:
    """Remove expired proxy codes and sessions."""
    now = time.time()
    expired_codes = [k for k, v in _proxy_codes.items() if now > v.expires_at]
    for k in expired_codes:
        del _proxy_codes[k]
    expired_sessions = [k for k, v in _as_proxy_sessions.items() if now > v.expires_at]
    for k in expired_sessions:
        del _as_proxy_sessions[k]


@dataclass(frozen=True)
class AuthorizationRequest:
    """The validated parameters of an ``/oauth/authorize`` request."""

    client_id: str
    redirect_uri: str
    state: str
    code_challenge: str
    code_challenge_method: str


def _bad_authorization_request(error: str, description: str) -> JSONResponse:
    return JSONResponse(
        {"error": error, "error_description": description}, status_code=400
    )


def _authorization_params(
    request: Request,
) -> AuthorizationRequest | JSONResponse:
    """The required ``/oauth/authorize`` parameters, or the 400 for the first
    one that is missing or unacceptable. The client itself is checked by the
    caller."""
    response_type = request.query_params.get("response_type")
    client_id = request.query_params.get("client_id")
    redirect_uri = request.query_params.get("redirect_uri")
    state = request.query_params.get("state")
    code_challenge = request.query_params.get("code_challenge")
    code_challenge_method = request.query_params.get("code_challenge_method", "S256")

    if response_type != "code":
        return _bad_authorization_request(
            "unsupported_response_type", "Only 'code' response_type is supported"
        )
    if not redirect_uri:
        return _bad_authorization_request("invalid_request", "redirect_uri is required")
    # Validate redirect_uri scheme security (OAuth 2.1):
    # - Localhost: HTTP allowed (RFC 8252 loopback exception for native clients)
    # - Remote hosts: HTTPS required (cloud clients like Claude AI)
    parsed_redirect = parse_url(redirect_uri)
    is_loopback = parsed_redirect.hostname in ("localhost", "127.0.0.1")
    if not (is_loopback or parsed_redirect.scheme == "https"):
        return _bad_authorization_request(
            "invalid_request", "redirect_uri must use HTTPS for non-localhost URIs"
        )
    if not state:
        return _bad_authorization_request(
            "invalid_request", "state parameter is required for CSRF protection"
        )
    if not code_challenge:
        return _bad_authorization_request(
            "invalid_request", "code_challenge is required (PKCE)"
        )
    if code_challenge_method != "S256":
        return _bad_authorization_request(
            "invalid_request", "code_challenge_method must be S256"
        )
    if not client_id:
        return _bad_authorization_request("invalid_request", "client_id is required")
    return AuthorizationRequest(
        client_id=client_id,
        redirect_uri=redirect_uri,
        state=state,
        code_challenge=code_challenge,
        code_challenge_method=code_challenge_method,
    )


async def validate_authorization_request(
    request: Request,
) -> AuthorizationRequest | JSONResponse:
    """Validate an authorization request up to and including the client.

    Split out of ``oauth_authorize`` so another authorization endpoint can
    reuse it (the stateless facade, ADR-045). Checks ``response_type``, ``redirect_uri`` (HTTPS
    unless loopback), ``state``, PKCE S256, and that the client is in
    ``ALLOWED_MCP_CLIENTS`` / DCR or resolves through CIMD with this exact
    redirect URI. Until the client and redirect URI are validated every error
    is a JSON response to the browser, never a redirect (no open redirect).
    ``resource`` is left to the caller, which redirects that error to the
    now-validated client.
    """
    params = _authorization_params(request)
    if isinstance(params, JSONResponse):
        return params

    # Validate client: a URL client_id names its own metadata document (CIMD,
    # GH #1470); anything else must be in the registry. A client that is
    # already registered wins even when its client_id happens to be an HTTPS
    # URL — an explicit ALLOWED_MCP_CLIENTS entry or a DCR registration is a
    # stronger statement of intent than the shape of the identifier, and
    # routing it through a document fetch would break it.
    registry = get_client_registry()
    if (
        is_cimd_client_id(params.client_id)
        and registry.get_client(params.client_id) is None
    ):
        # Resolving the document is an outbound request this caller triggers,
        # so it gets the same per-IP cap as the DCR proxy.
        if _rate_limit_exceeded(
            _cimd_rate_limit, request, _CIMD_RATE_LIMIT_MAX, _CIMD_RATE_LIMIT_WINDOW
        ):
            logger.warning("CIMD rate limit exceeded for %s", _client_ip(request))
            return JSONResponse(
                {
                    "error": "too_many_requests",
                    "error_description": "Rate limit exceeded for client metadata resolution",
                },
                status_code=429,
                headers={"Retry-After": str(_CIMD_RATE_LIMIT_WINDOW)},
            )
        error_msg = await validate_cimd_client(params.client_id, params.redirect_uri)
        is_valid = error_msg is None
    else:
        is_valid, error_msg = registry.validate_client(
            client_id=params.client_id,
            redirect_uri=params.redirect_uri,
            scopes=request.query_params.get("scope", "").split()
            if request.query_params.get("scope")
            else None,
        )

    if not is_valid:
        logger.warning("Client validation failed: %s", error_msg)
        return JSONResponse(
            {
                "error": "unauthorized_client",
                "error_description": error_msg,
            },
            status_code=401,
        )

    return params


async def oauth_authorize(request: Request) -> RedirectResponse | JSONResponse:
    """
    OAuth authorization endpoint — AS Proxy intermediary (ADR-023).

    The MCP server acts as its own OAuth Authorization Server, proxying
    the authorization to Nextcloud. This ensures tokens have the correct
    audience (MCP server's client_id) instead of the MCP client's client_id.

    Flow:
    1. Client sends authorize request with its own client_id + PKCE
    2. Server stores client params, generates server-side state
    3. Server redirects to Nextcloud with MCP server's own client_id
    4. Nextcloud callback returns to /oauth/callback (flow_type=as_proxy)
    5. Server exchanges code, generates proxy_code for client
    6. Client exchanges proxy_code at /oauth/token

    Query parameters:
        response_type: Must be "code"
        client_id: MCP client identifier (required)
        redirect_uri: Client's localhost redirect URI (required)
        scope: Requested scopes (optional, defaults to "openid profile email")
        state: CSRF protection state (required)
        code_challenge: PKCE code challenge from client (required)
        code_challenge_method: PKCE method, must be "S256" (required)

    Returns:
        302 redirect to Nextcloud authorization endpoint
    """
    # Clean up expired entries periodically
    _cleanup_expired_proxy_codes()

    validated = await validate_authorization_request(request)
    if isinstance(validated, JSONResponse):
        return validated
    client_id = validated.client_id
    redirect_uri = validated.redirect_uri
    state = validated.state
    code_challenge = validated.code_challenge
    code_challenge_method = validated.code_challenge_method

    # Get OAuth context from app state
    oauth_ctx = request.app.state.oauth_context
    if not oauth_ctx:
        return JSONResponse(
            {
                "error": "server_error",
                "error_description": "OAuth not configured on server",
            },
            status_code=500,
        )

    oauth_config = oauth_ctx["config"]

    if error := _invalid_target(request, request.query_params.getlist("resource")):
        # client_id and redirect_uri are validated, so the error goes back to
        # the client (RFC 6749 section 4.1.2.1), not to the user's browser.
        query = urlencode(
            {
                "error": "invalid_target",
                "error_description": error,
                "state": state,
                "iss": _issuer(),
            }
        )
        return RedirectResponse(f"{redirect_uri}?{query}", status_code=302)

    # AS Proxy: Store client's params and redirect to Nextcloud with MCP server's credentials
    # PKCE is validated locally when the client exchanges the proxy_code at /oauth/token.
    # We do NOT forward PKCE to Nextcloud — the MCP server is a confidential client.
    server_state = secrets.token_urlsafe(32)

    # OIDC nonce binds the IdP's ID token to THIS authorization request,
    # blocking ID-token replay across flows (PR #758 round-2 finding 2).
    server_nonce = secrets.token_urlsafe(32)

    requested_scope = request.query_params.get("scope", "")
    default_scopes = "openid profile email"
    resource_scopes = oauth_config.get("scopes", "")
    scopes = f"{default_scopes} {resource_scopes}".strip()
    if requested_scope:
        # Merge client-requested scopes with server defaults
        all_scopes = set(scopes.split()) | set(requested_scope.split())
        scopes = " ".join(sorted(all_scopes))

    # Store session for callback
    _as_proxy_sessions[server_state] = ASProxySession(
        client_id=client_id,
        client_redirect_uri=redirect_uri,
        client_state=state,
        code_challenge=code_challenge,
        code_challenge_method=code_challenge_method,
        requested_scopes=scopes,
        nonce=server_nonce,
    )

    # Use MCP server's own client_id with Nextcloud
    mcp_server_client_id = cfg("MCP_SERVER_CLIENT_ID", oauth_config.get("client_id"))
    mcp_server_url = oauth_config["mcp_server_url"]
    callback_uri = f"{mcp_server_url}/oauth/callback"

    logger.info("AS Proxy: Intermediary authorization flow")
    logger.info("  Client: %s", client_id)
    logger.info("  MCP server client_id: %s", mcp_server_client_id)
    logger.info("  Server callback: %s", callback_uri)
    logger.info("  Scopes: %s", scopes)

    # Discover Nextcloud authorization endpoint
    discovery_url = oauth_config.get("discovery_url")
    if not discovery_url:
        return JSONResponse(
            {
                "error": "server_error",
                "error_description": "OAuth discovery URL not configured",
            },
            status_code=500,
        )

    discovery = await get_oidc_discovery(discovery_url)
    authorization_endpoint = discovery["authorization_endpoint"]

    # Replace internal Docker hostname with public URL for browser access
    public_issuer = get_settings().nextcloud_public_issuer_url
    if public_issuer:
        internal_parsed = parse_url(oauth_config["nextcloud_host"])
        auth_parsed = parse_url(authorization_endpoint)

        if auth_parsed.hostname == internal_parsed.hostname:
            public_parsed = parse_url(public_issuer)
            authorization_endpoint = (
                f"{public_parsed.scheme}://{public_parsed.netloc}{auth_parsed.path}"
            )
            if auth_parsed.query:
                authorization_endpoint += f"?{auth_parsed.query}"
            logger.info(
                "Rewrote authorization endpoint for browser access: %s",
                authorization_endpoint,
            )

    # Prefix resource scopes with the resource server identifier if configured.
    # Required for IdPs like Cognito that use {identifier}/{scope} format.
    resource_server_id = (
        (get_settings().oidc_resource_server_id or "").strip().rstrip("/")
    )
    idp_scope_str = _transform_scopes_for_idp(scopes, resource_server_id)
    if resource_server_id:
        logger.info("  IdP scopes (prefixed): %s", idp_scope_str)

    # Redirect to Nextcloud with MCP server's own client_id (no PKCE — confidential client)
    idp_params = {
        "client_id": mcp_server_client_id,
        "redirect_uri": callback_uri,
        "response_type": "code",
        "scope": idp_scope_str,
        "state": server_state,
        "nonce": server_nonce,
        "prompt": "consent",
        "resource": f"{mcp_server_url}/mcp",  # MCP server audience
    }

    auth_url = f"{authorization_endpoint}?{urlencode(idp_params)}"
    logger.info("Redirecting to Nextcloud OIDC: %s", auth_url.split("?")[0])

    return RedirectResponse(auth_url, status_code=302)


async def oauth_authorize_nextcloud(
    request: Request,
) -> RedirectResponse | JSONResponse:
    """
    OAuth authorization endpoint for Flow 2: Resource Provisioning.

    This endpoint is used by the provision_nextcloud_access MCP tool
    to initiate delegated resource access to Nextcloud. Requires a separate
    login flow outside of the MCP session.

    Query parameters:
        state: Session state for tracking

    Returns:
        302 redirect to IdP authorization endpoint
    """
    state = request.query_params.get("state")
    if not state:
        return JSONResponse(
            {
                "error": "invalid_request",
                "error_description": "state parameter is required",
            },
            status_code=400,
        )

    # Get OAuth context
    oauth_ctx = request.app.state.oauth_context
    if not oauth_ctx:
        return JSONResponse(
            {
                "error": "server_error",
                "error_description": "OAuth not configured on server",
            },
            status_code=500,
        )

    oauth_config = oauth_ctx["config"]

    # Get MCP server's OAuth client credentials
    mcp_server_client_id = cfg("MCP_SERVER_CLIENT_ID", oauth_config.get("client_id"))
    if not mcp_server_client_id:
        return JSONResponse(
            {
                "error": "server_error",
                "error_description": "MCP server OAuth client not configured",
            },
            status_code=500,
        )

    mcp_server_url = oauth_config["mcp_server_url"]
    callback_uri = f"{mcp_server_url}/oauth/callback"

    # Flow 2: Server only needs identity + optional offline access (no resource scopes)
    # Resource scopes are requested by client in Flow 1
    scopes = "openid profile email"
    if get_settings().enable_offline_access:
        # Only include offline_access if the IdP advertises it in scopes_supported.
        # IdPs like AWS Cognito provide refresh tokens automatically without
        # supporting the offline_access scope.
        discovery_url = oauth_config.get("discovery_url")
        if discovery_url:
            disc = await get_oidc_discovery(discovery_url)
            scopes_supported = disc.get("scopes_supported")
            if scopes_supported is None or "offline_access" in scopes_supported:
                scopes += " offline_access"
        else:
            scopes += " offline_access"

    # Generate PKCE values (required by Nextcloud OIDC)
    code_verifier = secrets.token_urlsafe(32)
    digest = hashlib.sha256(code_verifier.encode()).digest()
    code_challenge = urlsafe_b64encode(digest).decode().rstrip("=")

    # OIDC nonce binds the IdP-returned ID token to THIS auth request
    # (PR #758 round-3 finding 1). Browser flow + AS proxy already do
    # this; Flow 2 is the third path and was missing it.
    nonce = secrets.token_urlsafe(32)

    # Store code_verifier + nonce in session for retrieval during callback
    storage = oauth_ctx["storage"]
    await storage.store_oauth_session(
        session_id=state,
        client_id=mcp_server_client_id,
        client_redirect_uri=callback_uri,
        state=state,
        code_challenge=code_challenge,
        code_challenge_method="S256",
        # `mcp_authorization_code` field reused to store the PKCE
        # code_verifier (one-time-use). Renaming the column requires a
        # schema migration.
        mcp_authorization_code=code_verifier,
        nonce=nonce,
        flow_type="flow2",
        ttl_seconds=600,  # 10 minutes
    )

    # Get authorization endpoint
    discovery_url = oauth_config.get("discovery_url")
    if not discovery_url:
        return JSONResponse(
            {
                "error": "server_error",
                "error_description": "OAuth discovery URL not configured",
            },
            status_code=500,
        )

    discovery = await get_oidc_discovery(discovery_url)
    authorization_endpoint = discovery["authorization_endpoint"]

    # Fix internal hostname for browser access
    public_issuer = get_settings().nextcloud_public_issuer_url
    if public_issuer:
        internal_parsed = parse_url(oauth_config["nextcloud_host"])
        auth_parsed = parse_url(authorization_endpoint)

        if auth_parsed.hostname == internal_parsed.hostname:
            public_parsed = parse_url(public_issuer)
            authorization_endpoint = (
                f"{public_parsed.scheme}://{public_parsed.netloc}{auth_parsed.path}"
            )

    # Build authorization URL
    idp_params = {
        "client_id": mcp_server_client_id,
        "redirect_uri": callback_uri,
        "response_type": "code",
        "scope": scopes,
        "state": state,
        "nonce": nonce,
        "code_challenge": code_challenge,
        "code_challenge_method": "S256",
        "prompt": "consent",  # Force consent to show resource access
        "access_type": "offline",  # Request refresh token
        "resource": oauth_config["nextcloud_resource_uri"],  # Nextcloud audience
    }

    auth_url = f"{authorization_endpoint}?{urlencode(idp_params)}"
    logger.info("Flow 2: Redirecting to IdP for resource provisioning")

    return RedirectResponse(auth_url, status_code=302)


async def oauth_callback_nextcloud(request: Request):
    """
    OAuth callback endpoint for Flow 2: Resource Provisioning.

    The IdP redirects here after user grants delegated resource access.
    Server stores the master refresh token for offline access.

    Query parameters:
        code: Authorization code from IdP
        state: State parameter (session identifier)
        error: Error code (if authorization failed)

    Returns:
        JSON response or HTML success page
    """
    # Check for errors from IdP
    error = request.query_params.get("error")
    if error:
        error_description = request.query_params.get(
            "error_description", "Authorization failed"
        )
        logger.error("Flow 2 authorization error: %s - %s", error, error_description)
        return JSONResponse(
            {
                "error": error,
                "error_description": error_description,
            },
            status_code=400,
        )

    code = request.query_params.get("code")
    state = request.query_params.get("state")

    if not code or not state:
        return JSONResponse(
            {
                "error": "invalid_request",
                "error_description": "code and state parameters are required",
            },
            status_code=400,
        )

    # Get OAuth context
    oauth_ctx = request.app.state.oauth_context
    storage: RefreshTokenStorage = oauth_ctx["storage"]
    oauth_config = oauth_ctx["config"]

    # Retrieve code_verifier + nonce from session storage (PKCE + OIDC
    # nonce binding both required for Flow 2 — round-3 finding 1). Fail
    # closed when the row is missing/expired so PKCE + nonce verification
    # are not silently bypassed (round-6 review).
    oauth_session = await storage.get_oauth_session(state)
    if not oauth_session:
        logger.warning("Flow 2 callback received unknown/expired state=%s", state[:16])
        return JSONResponse(
            {
                "error": "invalid_request",
                "error_description": (
                    "Unknown or expired session — please retry the OAuth flow"
                ),
            },
            status_code=400,
        )
    # `mcp_authorization_code` field reused to store the PKCE code_verifier
    # (one-time-use). Renaming the column requires a schema migration.
    code_verifier = oauth_session.get("mcp_authorization_code", "")
    nonce = oauth_session.get("nonce")
    logger.info("Retrieved code_verifier for Flow 2 callback (state=%s…)", state[:16])
    # One-time-use session: delete eagerly so the stored code_verifier
    # can't be replayed for the remainder of the oauth_sessions TTL.
    await storage.delete_oauth_session(state)

    # Exchange code for tokens
    mcp_server_client_id = cfg("MCP_SERVER_CLIENT_ID", oauth_config.get("client_id"))
    mcp_server_client_secret = cfg(
        "MCP_SERVER_CLIENT_SECRET", oauth_config.get("client_secret")
    )
    mcp_server_url = oauth_config["mcp_server_url"]
    callback_uri = f"{mcp_server_url}/oauth/callback"

    discovery_url = oauth_config.get("discovery_url")
    if not discovery_url:
        return JSONResponse(
            {
                "error": "server_error",
                "error_description": "OIDC discovery URL not configured",
            },
            status_code=500,
        )

    discovery = await get_oidc_discovery(discovery_url)
    token_endpoint = discovery["token_endpoint"]

    # Build token exchange params
    token_params = {
        "grant_type": "authorization_code",
        "code": code,
        "redirect_uri": callback_uri,
        "client_id": mcp_server_client_id,
        "client_secret": mcp_server_client_secret,
    }

    # Add code_verifier for PKCE (required by Nextcloud OIDC)
    if code_verifier:
        token_params["code_verifier"] = code_verifier

    # Exchange code for tokens
    async with nextcloud_httpx_client() as http_client:
        response = await http_client.post(
            token_endpoint,
            data=token_params,
        )
        response.raise_for_status()
        token_data = response.json()

    refresh_token = token_data.get("refresh_token")
    id_token = token_data.get("id_token")

    # Verify ID token signature + claims (issue #626 finding 1).
    # ``expected_nonce`` is the per-request nonce stored on the
    # oauth_session row (PR #758 round-3 finding 1). ``nonce`` is already
    # ``str | None`` and ``secrets.token_urlsafe`` never produces an empty
    # string, so passing it directly is correct — pre-migration-006 rows
    # surface as ``None`` from ``oauth_session.get("nonce")``, which
    # ``verify_id_token`` already treats as "skip the check".
    logger.info("oauth_callback_nextcloud: Verifying ID token")
    try:
        userinfo = await verify_id_token(
            id_token,
            discovery_url=discovery_url,
            expected_audience=mcp_server_client_id,
            expected_nonce=nonce,
        )
    except IdTokenVerificationError as e:
        logger.error("ID token verification failed: %s", e)
        return JSONResponse(
            {
                "error": "invalid_token",
                "error_description": "ID token failed verification",
            },
            status_code=400,
        )

    # Key storage on Nextcloud's UID, as UnifiedTokenVerifier does for every
    # later request: behind user_oidc it differs from the IdP's sub (#1326).
    nc_access_token = token_data.get("access_token")
    user_id = (
        nc_access_token and await ocs_whoami(bearer=nc_access_token)
    ) or userinfo["sub"]
    username = userinfo.get("preferred_username") or userinfo.get("email")
    logger.info(
        "Flow 2: User %s (sub=%s) provisioned resource access", username, user_id
    )

    # Store master refresh token for Flow 2
    if refresh_token:
        # Parse granted scopes from token response
        granted_scopes = (
            token_data.get("scope", "").split() if token_data.get("scope") else None
        )

        # Calculate refresh token expiration from token response
        refresh_expires_in = refresh_token_lifetime(
            token_data.get("refresh_expires_in")
        )
        refresh_expires_at = None
        if refresh_expires_in:
            refresh_expires_at = int(time.time()) + refresh_expires_in
            logger.debug("  refresh_expires_in: %ss", refresh_expires_in)
            logger.debug("  refresh_expires_at: %s", refresh_expires_at)

        # Identity-bearing fields stay at DEBUG so they don't reach
        # multi-tenant log aggregation on every Flow 2 provision (PR #758
        # round-7 minor).
        logger.debug("Storing refresh token:")
        logger.debug("  user_id: %s", user_id)
        logger.debug("  flow_type: flow2")
        logger.debug("  token_audience: nextcloud")
        logger.debug("  provisioning_client_id: %s...", state[:16])
        logger.debug("  scopes: %s", granted_scopes)
        logger.debug("  expires_at: %s", refresh_expires_at)

        await storage.store_refresh_token(
            user_id=user_id,
            refresh_token=refresh_token,
            flow_type="flow2",
            token_audience="nextcloud",
            provisioning_client_id=state,  # Store which client initiated provisioning
            scopes=granted_scopes,
            expires_at=refresh_expires_at,
        )
        logger.debug("✓ Stored Flow 2 master refresh token for user %s", user_id)
        logger.debug("=" * 60)

    # Return success HTML page
    success_html = """
    <!DOCTYPE html>
    <html>
    <head>
        <title>Nextcloud Access Provisioned</title>
        <style>
            body { font-family: Arial, sans-serif; text-align: center; margin-top: 50px; }
            .success { color: green; }
            .info { margin-top: 20px; color: #666; }
        </style>
    </head>
    <body>
        <h1 class="success">✓ Nextcloud Access Provisioned</h1>
        <p>The MCP server now has offline access to your Nextcloud resources.</p>
        <p class="info">You can close this window and return to your MCP client.</p>
    </body>
    </html>
    """

    return HTMLResponse(content=success_html, status_code=200)


async def oauth_callback(request: Request):
    """
    Unified OAuth callback endpoint supporting multiple flows.

    This endpoint consolidates all OAuth callback handling into a single URL.
    The flow type is determined by looking up the OAuth session using the
    state parameter.

    This simplifies IdP configuration by requiring only one callback URL
    to be registered: /oauth/callback

    Query parameters:
        code: Authorization code from IdP
        state: CSRF protection state (also used to lookup flow type)
        error: Error code (if authorization failed)

    Returns:
        Response from the appropriate flow handler
    """
    # Get state parameter to lookup OAuth session
    state = request.query_params.get("state")
    if not state:
        logger.warning("Unified callback called without state parameter")
        return JSONResponse(
            {
                "error": "invalid_request",
                "error_description": "state parameter is required",
            },
            status_code=400,
        )

    # Check AS proxy sessions first (in-memory, ADR-023)
    if state in _as_proxy_sessions:
        logger.info("Routing to AS proxy callback (ADR-023)")
        return await _oauth_callback_as_proxy(request, state)

    # Lookup OAuth session to determine flow type
    oauth_ctx = request.app.state.oauth_context
    if not oauth_ctx:
        logger.error("OAuth context not available")
        return JSONResponse(
            {
                "error": "server_error",
                "error_description": "OAuth not configured on server",
            },
            status_code=500,
        )

    storage = oauth_ctx["storage"]
    oauth_session = await storage.get_oauth_session(state)

    flow_type = oauth_session.get("flow_type") if oauth_session else None

    logger.info("Unified callback: flow_type=%s (from session lookup)", flow_type)

    if flow_type == "flow2":
        # Flow 2: Resource Provisioning - MCP server gets delegated Nextcloud access
        logger.info("Routing to Flow 2 (resource provisioning)")
        return await oauth_callback_nextcloud(request)

    # No AS-proxy session and no Flow 2 session for this state.
    logger.warning(
        "Unified callback: no matching OAuth session (flow_type=%s)", flow_type
    )
    return JSONResponse(
        {
            "error": "invalid_request",
            "error_description": "Unknown or expired OAuth state",
        },
        status_code=400,
    )


# ---------------------------------------------------------------------------
# AS Proxy endpoints (ADR-023)
# ---------------------------------------------------------------------------


async def _oauth_callback_as_proxy(
    request: Request, server_state: str
) -> RedirectResponse | JSONResponse:
    """
    Handle Nextcloud callback for the AS proxy flow.

    Exchanges the Nextcloud auth code for tokens server-side, generates a
    proxy authorization code, and redirects back to the client.
    """
    # Check for errors from Nextcloud
    error = request.query_params.get("error")
    if error:
        error_description = request.query_params.get(
            "error_description", "Authorization failed"
        )
        logger.error("AS proxy callback error: %s - %s", error, error_description)

        # Retrieve session to redirect back to client with error
        session = _as_proxy_sessions.pop(server_state, None)
        if session:
            return _redirect_to_client(
                session, {"error": error, "error_description": error_description}
            )
        return JSONResponse(
            {"error": error, "error_description": error_description},
            status_code=400,
        )

    code = request.query_params.get("code")
    if not code:
        return JSONResponse(
            {
                "error": "invalid_request",
                "error_description": "code parameter is required",
            },
            status_code=400,
        )

    # Retrieve and consume the session (one-time use)
    session = _as_proxy_sessions.pop(server_state, None)
    if not session:
        return JSONResponse(
            {
                "error": "invalid_request",
                "error_description": "Unknown or expired server state",
            },
            status_code=400,
        )

    if session.is_expired:
        return JSONResponse(
            {
                "error": "invalid_request",
                "error_description": "Authorization session expired",
            },
            status_code=400,
        )

    # Get OAuth context
    oauth_ctx = request.app.state.oauth_context
    oauth_config = oauth_ctx["config"]

    mcp_server_client_id = cfg("MCP_SERVER_CLIENT_ID", oauth_config.get("client_id"))
    mcp_server_client_secret = cfg(
        "MCP_SERVER_CLIENT_SECRET", oauth_config.get("client_secret")
    )

    if not mcp_server_client_id or not mcp_server_client_secret:
        return JSONResponse(
            {
                "error": "server_error",
                "error_description": "MCP server OAuth credentials not configured",
            },
            status_code=500,
        )

    mcp_server_url = oauth_config["mcp_server_url"]
    callback_uri = f"{mcp_server_url}/oauth/callback"

    # Discover token endpoint
    discovery_url = oauth_config.get("discovery_url")
    if not discovery_url:
        return JSONResponse(
            {
                "error": "server_error",
                "error_description": "OIDC discovery URL not configured",
            },
            status_code=500,
        )

    discovery = await get_oidc_discovery(discovery_url)
    token_endpoint = discovery["token_endpoint"]

    # Exchange auth code with Nextcloud (server-side, confidential client, no PKCE)
    token_params = {
        "grant_type": "authorization_code",
        "code": code,
        "redirect_uri": callback_uri,
        "client_id": mcp_server_client_id,
        "client_secret": mcp_server_client_secret,
    }

    logger.info("AS proxy: exchanging code with IdP: %s", _redact(token_params))

    async with nextcloud_httpx_client() as http_client:
        response = await http_client.post(token_endpoint, data=token_params)

    if response.status_code != 200:
        logger.error(
            "AS proxy token exchange failed: %s %s",
            response.status_code,
            _redact_error_body(response.text),
        )
        return _redirect_to_client(
            session,
            {
                "error": "server_error",
                "error_description": "Failed to exchange authorization code",
            },
        )

    nc_token_response = response.json()

    # The question this instrumentation exists to answer. Without a
    # refresh_token the client has to re-run the entire authorization flow
    # every time the access token expires, which the user experiences as being
    # logged out. `scope` is logged alongside because a missing refresh_token
    # is usually a missing `offline_access` on whichever client the IdP
    # actually applied — and that is this server's own confidential client
    # here, not the client-facing one.
    #
    # The named fields duplicate values that `fields=` also carries. That is
    # deliberate: the named ones are stable strings to alert and group on
    # (`|= "refresh_token=ABSENT"`), while `fields=` preserves whatever else
    # the IdP sent, which is what you actually need when the named three do
    # not explain the behaviour. Same pattern on the two sibling log lines.
    logger.info(
        "AS proxy: IdP token response: refresh_token=%s scope=%s expires_in=%s "
        "token_type=%s fields=%s",
        "issued" if nc_token_response.get("refresh_token") else "ABSENT",
        nc_token_response.get("scope"),
        nc_token_response.get("expires_in"),
        nc_token_response.get("token_type"),
        _redact(nc_token_response),
    )

    # Verify the ID token signature + claims before caching the response
    # (PR #758 finding 1). Without this, a compromised IdP or tampered
    # transport could plant arbitrary identity claims into the proxy code
    # entry that gets handed back to the MCP client. Mirrors the
    # verification done in oauth_callback_nextcloud.
    #
    # ``expected_nonce`` is the per-request nonce we forwarded to the IdP
    # in oauth_authorize (PR #758 round-2 finding 2). ASProxySession is
    # in-memory only and ``nonce`` is now a required field, so for any
    # session created via the current code path this is always set; the
    # ``or None`` is defence-in-depth and a no-op in practice.
    id_token = nc_token_response.get("id_token")
    try:
        await verify_id_token(
            id_token,
            discovery_url=discovery_url,
            expected_audience=mcp_server_client_id,
            expected_nonce=session.nonce or None,
        )
    except IdTokenVerificationError as e:
        logger.error("AS proxy: ID token verification failed: %s", e)
        return JSONResponse(
            {
                "error": "invalid_token",
                "error_description": "ID token failed verification",
            },
            status_code=400,
        )

    # Generate a proxy authorization code for the client
    proxy_code = secrets.token_urlsafe(32)
    _proxy_codes[proxy_code] = ProxyCodeEntry(
        client_id=session.client_id,
        client_redirect_uri=session.client_redirect_uri,
        client_state=session.client_state,
        code_challenge=session.code_challenge,
        code_challenge_method=session.code_challenge_method,
        nc_token_response=nc_token_response,
    )

    logger.info(
        "AS proxy: Redirecting to client with proxy_code (client_id=%s)",
        session.client_id,
    )
    return _redirect_to_client(session, {"code": proxy_code})


def _extract_basic_auth(request: Request) -> tuple[str | None, str | None]:
    """Extract client_id and client_secret from HTTP Basic Auth header (RFC 6749 §2.3.1)."""
    auth_header = request.headers.get("authorization", "")
    if not auth_header.startswith("Basic "):
        return None, None
    try:
        decoded = b64decode(auth_header[6:]).decode("utf-8")
        client_id, _, client_secret = decoded.partition(":")
        return unquote(client_id), unquote(client_secret) if client_secret else None
    except Exception:
        return None, None


def _verify_pkce_s256(code_verifier: str, code_challenge: str) -> bool:
    """Verify PKCE S256 code_verifier against stored code_challenge.

    Per RFC 7636 Section 4.6:
    code_challenge = BASE64URL(SHA256(ASCII(code_verifier)))
    """
    digest = hashlib.sha256(code_verifier.encode("ascii")).digest()
    computed_challenge = urlsafe_b64encode(digest).decode("ascii").rstrip("=")
    return secrets.compare_digest(computed_challenge, code_challenge)


# How long a refresh grant is kept when the IdP's token response has no usable
# ``refresh_expires_in``. Every refresh renews it, so only a client idle for
# this long has to authorize again.
_REFRESH_GRANT_DEFAULT_TTL = 90 * 24 * 3600

# A refresh token presented again this soon after it was exchanged is refused,
# but not treated as stolen: clients retry when they lose a response, and
# processes that share credentials race each other.
_REFRESH_REUSE_GRACE_SECONDS = 60


def _sha256(value: str) -> str:
    """Hash a credential, so that it can be recognised without storing it."""
    return hashlib.sha256(value.encode("utf-8")).hexdigest()


def _refresh_grant_ttl(token_response: dict[str, Any]) -> int:
    """Lifetime of a refresh grant: the token's own, when the IdP reports it."""
    return (
        refresh_token_lifetime(token_response.get("refresh_expires_in"))
        or _REFRESH_GRANT_DEFAULT_TTL
    )


def _invalid_grant(description: str) -> JSONResponse:
    return JSONResponse(
        {"error": "invalid_grant", "error_description": description},
        status_code=400,
    )


async def oauth_token_endpoint(request: Request) -> JSONResponse:
    """
    OAuth token endpoint for AS proxy (ADR-023).

    Handles:
    - grant_type=authorization_code: Exchange proxy_code for Nextcloud token
    - grant_type=refresh_token: Proxy refresh request to Nextcloud

    Form parameters:
        grant_type: "authorization_code" or "refresh_token"
        code: Proxy authorization code (for authorization_code grant)
        redirect_uri: Must match the original redirect_uri
        code_verifier: PKCE verifier (for authorization_code grant)
        client_id: Client identifier
        client_secret: Client secret (required if the client was issued one)
        refresh_token: Refresh token (for refresh_token grant)
    """
    # Parse form body
    form = await request.form()
    grant_type = form.get("grant_type")

    # The whole request, credentials fingerprinted. "Why is this client
    # re-authorizing instead of refreshing" is unanswerable without knowing
    # which grant it actually asked for, and nothing recorded that before.
    logger.info(
        "AS proxy token request: grant_type=%s params=%s",
        grant_type,
        _redact_form(form),
    )

    if grant_type == "authorization_code":
        handler = _token_authorization_code
    elif grant_type == "refresh_token":
        handler = _token_refresh
    else:
        logger.warning("AS proxy token: unsupported grant_type=%s", grant_type)
        record_oauth_grant("unsupported", "error")
        return JSONResponse(
            {
                "error": "unsupported_grant_type",
                "error_description": f"Unsupported grant_type: {grant_type}",
            },
            status_code=400,
        )

    # Failures are counted here rather than at each `return JSONResponse(...)`
    # inside the handlers. Between them the two handlers have fifteen error
    # exits — expired/replayed proxy code, client_id mismatch, redirect_uri
    # mismatch, PKCE failure, unconfigured credentials, IdP HTTP failure — and
    # instrumenting them individually means a future early-return silently
    # escapes the counter. This is the single choke point every one of them
    # passes through.
    #
    # A raised exception is a failed grant too, and it is the failure most
    # worth seeing: `get_oidc_discovery` and the IdP POST do real network I/O,
    # and `response.json()` parses a body we do not control, so an IdP that is
    # timing out or returning garbage propagates out of here rather than
    # returning a non-200. Counting only returned responses would let exactly
    # that outage vanish from the metric — the same silent gap this
    # instrumentation exists to close. Count, then re-raise so the ASGI layer
    # still produces its 500.
    #
    # `Exception`, not `BaseException`: anyio cancellation during shutdown is
    # not a failed grant and must stay uncounted. `grant_type` is one of the
    # two known literals by this point, so no client-controlled string can
    # reach the label.
    #
    # Success is recorded inside the handlers instead, because only they can
    # see whether the token response carried a refresh_token; they return 200
    # exclusively on that path, so nothing is double-counted here.
    try:
        response = await handler(request, form)
    except Exception:
        record_oauth_grant(grant_type, "error")
        raise

    if response.status_code != 200:
        record_oauth_grant(grant_type, "error")

    return response


async def _token_authorization_code(request: Request, form) -> JSONResponse:
    """Handle authorization_code grant type at the token endpoint."""
    code = form.get("code")
    redirect_uri = form.get("redirect_uri")
    code_verifier = form.get("code_verifier")
    client_id = form.get("client_id")

    # RFC 6749 §2.3.1: clients may authenticate via HTTP Basic Auth
    if not client_id:
        client_id, _ = _extract_basic_auth(request)

    logger.debug(
        "AS proxy token: received code=%s client_id=%s redirect_uri=%s "
        "code_verifier=%s",
        code[:8] + "..." if code else None,
        client_id,
        redirect_uri,
        "present" if code_verifier else "missing",
    )

    if not code:
        logger.warning("AS proxy token: Missing 'code' parameter")
        return JSONResponse(
            {"error": "invalid_request", "error_description": "code is required"},
            status_code=400,
        )

    if error := _invalid_target(request, form.getlist("resource")):
        return _invalid_target_response(error)

    # Look up and consume proxy code (one-time use)
    entry = _proxy_codes.pop(code, None)
    if not entry:
        logger.warning(
            "AS proxy token: Invalid or expired code (active_codes=%d)",
            len(_proxy_codes),
        )
        return JSONResponse(
            {
                "error": "invalid_grant",
                "error_description": "Invalid or expired authorization code",
            },
            status_code=400,
        )

    if entry.is_expired:
        age = time.time() - entry.created_at
        logger.warning("AS proxy token: Proxy code expired (age=%.1fs, TTL=60s)", age)
        return JSONResponse(
            {
                "error": "invalid_grant",
                "error_description": "Authorization code has expired",
            },
            status_code=400,
        )

    # Validate client_id (required per RFC 6749 Section 4.1.3)
    if not client_id:
        logger.warning("AS proxy token: Missing 'client_id' parameter")
        return JSONResponse(
            {
                "error": "invalid_request",
                "error_description": "client_id is required",
            },
            status_code=400,
        )

    if client_id != entry.client_id:
        logger.warning(
            "AS proxy token: client_id mismatch (got=%s, expected=%s)",
            client_id,
            entry.client_id,
        )
        return JSONResponse(
            {
                "error": "invalid_grant",
                "error_description": "client_id mismatch",
            },
            status_code=400,
        )

    # RFC 6749 §4.1.3: a client that was issued credentials must authenticate
    secret_hash = _registered_secret_hash(client_id)
    if response := _client_authentication_error(request, form, client_id, secret_hash):
        return response

    # Validate redirect_uri (required per RFC 6749 Section 4.1.3)
    if not redirect_uri:
        logger.warning("AS proxy token: Missing 'redirect_uri' parameter")
        return JSONResponse(
            {
                "error": "invalid_request",
                "error_description": "redirect_uri is required",
            },
            status_code=400,
        )

    if redirect_uri != entry.client_redirect_uri:
        logger.warning(
            "AS proxy token: redirect_uri mismatch (got=%s, expected=%s)",
            redirect_uri,
            entry.client_redirect_uri,
        )
        return JSONResponse(
            {
                "error": "invalid_grant",
                "error_description": "redirect_uri mismatch",
            },
            status_code=400,
        )

    # Verify PKCE (always required — oauth_authorize mandates code_challenge)
    if not entry.code_challenge:
        logger.error("AS proxy token: code_challenge missing from stored entry")
        return JSONResponse(
            {
                "error": "server_error",
                "error_description": "Internal state error: missing PKCE challenge",
            },
            status_code=500,
        )

    if not code_verifier:
        logger.warning("AS proxy token: Missing 'code_verifier' (PKCE required)")
        return JSONResponse(
            {
                "error": "invalid_grant",
                "error_description": "code_verifier is required (PKCE)",
            },
            status_code=400,
        )

    if not _verify_pkce_s256(code_verifier, entry.code_challenge):
        logger.warning("PKCE verification failed for client %s", entry.client_id)
        return JSONResponse(
            {
                "error": "invalid_grant",
                "error_description": "PKCE verification failed",
            },
            status_code=400,
        )

    has_refresh = bool(entry.nc_token_response.get("refresh_token"))
    if has_refresh:
        # The IdP sees only the MCP server's own client on refresh, so the
        # binding to the MCP client has to be recorded here (RFC 6749 §6).
        storage: RefreshTokenStorage = request.app.state.oauth_context["storage"]
        await storage.bind_refresh_token_client(
            _sha256(entry.nc_token_response["refresh_token"]),
            entry.client_id,
            _refresh_grant_ttl(entry.nc_token_response),
            client_secret_hash=secret_hash,
        )

    logger.info(
        "AS proxy token: returning IdP token to client %s: refresh_token=%s "
        "scope=%s expires_in=%s fields=%s",
        entry.client_id,
        "issued" if has_refresh else "ABSENT",
        entry.nc_token_response.get("scope"),
        entry.nc_token_response.get("expires_in"),
        _redact(entry.nc_token_response),
    )
    record_oauth_grant(
        "authorization_code", "success", "issued" if has_refresh else "absent"
    )

    return JSONResponse(_without_id_token(entry.nc_token_response))


def _registered_secret_hash(client_id: str) -> str | None:
    """Hash of the secret *client_id* registered with, or None if it has none."""
    client = get_client_registry().get_client(client_id)
    return client.client_secret_hash if client else None


def _presented_secret(request: Request, form: FormData, client_id: str) -> str | None:
    """The secret *client_id* sent in the form or in HTTP Basic, if any."""
    presented = form.get("client_secret")
    if not presented:
        basic_client_id, basic_secret = _extract_basic_auth(request)
        # The header must authenticate the client the form names.
        presented = basic_secret if basic_client_id == client_id else None
    # A multipart form can hold a file where the secret belongs.
    return presented if isinstance(presented, str) and presented else None


def _claim_secret_hash(request: Request, form: FormData, client_id: str) -> str | None:
    """Hash of the secret that claiming an unbound refresh token requires.

    The registry is in memory, so after the restart of an upgrade it does not
    know the clients that registered before. The secret such a client sends
    cannot be checked, but the grant can hold it to that one from now on.
    """
    if get_client_registry().get_client(client_id):
        return _registered_secret_hash(client_id)
    presented = _presented_secret(request, form, client_id)
    return _sha256(presented) if presented else None


def _client_authentication_error(
    request: Request, form: FormData, client_id: str, secret_hash: str | None
) -> JSONResponse | None:
    """Check the client's secret, or return the RFC 6749 §5.2 refusal.

    ``secret_hash`` is None for a client that was issued no secret: a public
    one, which has nothing to authenticate with. Whether the secret comes in
    the form or in HTTP Basic does not matter, whichever the client registered.
    """
    if secret_hash is None:
        return None
    presented = _presented_secret(request, form, client_id)
    if presented and secrets.compare_digest(
        _sha256(presented).encode(), secret_hash.encode()
    ):
        return None

    logger.warning(
        "AS proxy token: client authentication failed for %s (secret %s)",
        client_id,
        "wrong" if presented else "missing",
    )
    return JSONResponse(
        {
            "error": "invalid_client",
            "error_description": "Client authentication failed",
        },
        status_code=401,
        headers={"WWW-Authenticate": 'Basic realm="mcp"'},
    )


def _refresh_binding_error(binding: RefreshTokenBinding) -> str | None:
    """Why the refresh token can no longer be used, or None if it can."""
    if binding.revoked_at is not None:
        return "refresh_token has been revoked"
    if binding.consumed_at is not None:
        return "refresh_token has already been used"
    if binding.expires_at < time.time():
        return "refresh_token has expired"
    return None


async def _token_refresh(request: Request, form) -> JSONResponse:
    """Handle refresh_token grant type by proxying to Nextcloud.

    The refresh token must have been issued to the requesting ``client_id``
    (RFC 6749 §6). The IdP cannot check this: the proxy refreshes with the
    MCP server's own credentials, so the binding recorded at the
    authorization_code grant is checked here, before the IdP is contacted.
    Proxying first would let any client rotate, and so invalidate, a token
    that belongs to another.
    """
    refresh_token = form.get("refresh_token")
    if not refresh_token:
        return JSONResponse(
            {
                "error": "invalid_request",
                "error_description": "refresh_token is required",
            },
            status_code=400,
        )

    if error := _invalid_target(request, form.getlist("resource")):
        return _invalid_target_response(error)

    client_id = form.get("client_id")
    # RFC 6749 §2.3.1: clients may authenticate via HTTP Basic Auth
    if not client_id:
        client_id, _ = _extract_basic_auth(request)
    if not client_id:
        logger.warning("AS proxy refresh: Missing 'client_id' parameter")
        return JSONResponse(
            {
                "error": "invalid_request",
                "error_description": "client_id is required",
            },
            status_code=400,
        )

    # Get OAuth context
    oauth_ctx = request.app.state.oauth_context
    if not oauth_ctx:
        return JSONResponse(
            {
                "error": "server_error",
                "error_description": "OAuth not configured on server",
            },
            status_code=500,
        )

    storage: RefreshTokenStorage = oauth_ctx["storage"]
    token_hash = _sha256(refresh_token)
    binding = await storage.get_refresh_token_client(token_hash)
    if binding and binding.client_id != client_id:
        logger.warning(
            "AS proxy refresh: client_id mismatch for refresh token %s "
            "(got=%s, expected=%s)",
            _fingerprint(refresh_token),
            client_id,
            binding.client_id,
        )
        return _invalid_grant("refresh_token was not issued to this client")

    # The grant carries the secret's hash, because the client registry is in
    # memory and forgets the client on restart.
    secret_hash = (
        binding.client_secret_hash
        if binding
        else _claim_secret_hash(request, form, client_id)
    )
    if response := _client_authentication_error(request, form, client_id, secret_hash):
        return response

    if binding is None:
        # Issued before bindings were recorded, or never by this proxy.
        if not await storage.accepts_unbound_refresh_tokens():
            logger.warning(
                "AS proxy refresh: refused refresh token %s for client %s: "
                "no client recorded for it",
                _fingerprint(refresh_token),
                client_id,
            )
            return _invalid_grant("refresh_token is not recognized")
        # Fail-open, deliberately, and only for a while after the upgrade:
        # refusing at once would send every connected client back through the
        # browser login. The IdP still has to accept the token. The first
        # client to refresh it claims it, and from then on it is checked like
        # any other.
        logger.warning(
            "AS proxy refresh: no client recorded for refresh token %s; "
            "claimed by %s if the IdP accepts it",
            _fingerprint(refresh_token),
            client_id,
        )
    elif error := _refresh_binding_error(binding):
        logger.warning(
            "AS proxy refresh: refused refresh token %s for client %s: %s",
            _fingerprint(refresh_token),
            client_id,
            error,
        )
        if (
            binding.consumed_at is not None
            and binding.revoked_at is None
            and time.time() - binding.consumed_at > _REFRESH_REUSE_GRACE_SECONDS
        ):
            # RFC 9700 §4.14.2: either the client or someone else holds a stolen
            # token, and there is no telling which, so neither may go on.
            logger.warning(
                "AS proxy refresh: refresh token reuse, revoked the grant of client %s",
                client_id,
            )
            await storage.revoke_refresh_grant(binding.grant_id)
        return _invalid_grant(error)

    oauth_config = oauth_ctx["config"]

    mcp_server_client_id = cfg("MCP_SERVER_CLIENT_ID", oauth_config.get("client_id"))
    mcp_server_client_secret = cfg(
        "MCP_SERVER_CLIENT_SECRET", oauth_config.get("client_secret")
    )

    if not mcp_server_client_id or not mcp_server_client_secret:
        return JSONResponse(
            {
                "error": "server_error",
                "error_description": "MCP server OAuth credentials not configured",
            },
            status_code=500,
        )

    mcp_server_url = oauth_config["mcp_server_url"]

    # Discover token endpoint
    discovery_url = oauth_config.get("discovery_url")
    if not discovery_url:
        return JSONResponse(
            {
                "error": "server_error",
                "error_description": "OIDC discovery URL not configured",
            },
            status_code=500,
        )

    # Proxy refresh request to Nextcloud
    token_params = {
        "grant_type": "refresh_token",
        "refresh_token": refresh_token,
        "client_id": mcp_server_client_id,
        "client_secret": mcp_server_client_secret,
        "resource": f"{mcp_server_url}/mcp",
    }

    logger.info("AS proxy refresh: proxying to IdP: %s", _redact(token_params))

    # Discovery and the token request both fail over to temporarily_unavailable.
    # Log only the exception type: the message can carry the IdP's URL and says
    # nothing the type does not about whether to retry.
    try:
        discovery = await get_oidc_discovery(discovery_url)
        token_endpoint = discovery["token_endpoint"]
    except (
        httpx2.HTTPError,
        httpx2.InvalidURL,
        ValueError,
        KeyError,
        TypeError,
    ) as exc:
        # HTTPError: unreachable or non-2xx. ValueError: not JSON. KeyError,
        # TypeError: JSON without a token_endpoint, or not an object.
        logger.warning(
            "AS proxy token refresh: OIDC discovery failed: %s", type(exc).__name__
        )
        return _refresh_unavailable()

    try:
        async with nextcloud_httpx_client() as http_client:
            response = await http_client.post(token_endpoint, data=token_params)
    # TypeError: a token_endpoint that is not a string. A relative or non-http(s)
    # one raises UnsupportedProtocol, an HTTPError.
    except (httpx2.HTTPError, httpx2.InvalidURL, TypeError) as exc:
        logger.warning(
            "AS proxy token refresh: IdP unreachable: %s", type(exc).__name__
        )
        return _refresh_unavailable()

    if response.status_code != 200:
        logger.error(
            "AS proxy token refresh failed: %s %s",
            response.status_code,
            _redact_error_body(response.text),
        )
        # Counted by oauth_token_endpoint, which sees every failure exit.
        return _refresh_error_response(response)

    refreshed = response.json()
    # An absent refresh_token here is not necessarily a fault: an IdP that does
    # not rotate refresh tokens returns only a new access token, and the
    # client keeps using the one it already holds. Absent on the
    # authorization_code grant above is the broken case; absent here is
    # merely a fact worth recording.
    has_refresh = bool(refreshed.get("refresh_token"))
    logger.info(
        "AS proxy refresh: succeeded: refresh_token=%s scope=%s expires_in=%s fields=%s",
        "rotated" if has_refresh else "not-rotated",
        refreshed.get("scope"),
        refreshed.get("expires_in"),
        _redact(refreshed),
    )
    # Record whichever token the client holds now: the rotated one, or the same
    # one again, which renews the grant of an IdP that does not rotate.
    if not await storage.rotate_refresh_token_client(
        token_hash,
        _sha256(refreshed.get("refresh_token") or refresh_token),
        _refresh_grant_ttl(refreshed),
        client_id=client_id,
        client_secret_hash=secret_hash,
    ):
        # Another request exchanged or claimed the same token while this one was
        # at the IdP. That one's client has the grant's current token.
        logger.warning(
            "AS proxy refresh: refresh token %s was exchanged concurrently",
            _fingerprint(refresh_token),
        )
        return _invalid_grant("refresh_token has already been used")

    record_oauth_grant(
        "refresh_token", "success", "issued" if has_refresh else "absent"
    )

    return JSONResponse(_without_id_token(refreshed))


_NON_NATIVE_SCHEMES = {"", "http", "https", "javascript", "data", "file", "vbscript"}


def _is_native_redirect(uri: str) -> bool:
    """A loopback http redirect or a private-use scheme (RFC 8252 sections 7.1, 7.3)."""
    try:
        parsed = parse_url(uri)
        host = parsed.hostname
    except ValueError:
        return False
    if parsed.scheme == "http":
        return host in ("localhost", "127.0.0.1", "::1")
    return parsed.scheme not in _NON_NATIVE_SCHEMES


def _with_native_application_type(body: dict[str, Any]) -> dict[str, Any]:
    """Mark a public loopback/custom-scheme client as native for the upstream IdP.

    RFC 7591 defaults ``application_type`` to "web", and Nextcloud's oidc app
    rejects a public (``token_endpoint_auth_method: none``) web client whose
    redirect is plain http (400 invalid_redirect_uri). Browser-based inspectors
    and CLI clients register exactly that: a public client with a localhost
    redirect and no application_type. Such a client is native in RFC 8252
    terms, so say so. Anything else is forwarded unchanged and left to the IdP.
    """
    uris = body.get("redirect_uris")
    if (
        body.get("token_endpoint_auth_method") != "none"
        or "application_type" in body
        or not isinstance(uris, list)
        or not uris
        or not all(isinstance(u, str) and _is_native_redirect(u) for u in uris)
    ):
        return body
    return {**body, "application_type": "native"}


def _issued_secret_hash(
    registration: dict[str, Any], response: dict[str, Any]
) -> str | None:
    """Hash of the secret a new client must authenticate with, or None.

    A client is public if it asked for ``none`` or the IdP registered it so,
    even if the IdP issued a secret as well: it may never send that. Without a
    method, a client with a secret has to use it (RFC 7591 §2).
    """
    methods = {
        source.get("token_endpoint_auth_method") for source in (registration, response)
    }
    secret = response.get("client_secret")
    if "none" in methods or not isinstance(secret, str) or not secret:
        return None
    return _sha256(secret)


async def oauth_register_proxy(request: Request) -> JSONResponse:
    """
    DCR proxy endpoint for AS proxy (ADR-023).

    Proxies Dynamic Client Registration requests to Nextcloud's OIDC endpoint
    and registers the resulting client in the local ClientRegistry.

    This allows MCP clients to register via the MCP server (their AS) rather
    than directly with Nextcloud (which would produce tokens with wrong audience).
    """
    # Parse JSON body
    try:
        body = await request.json()
    except Exception:
        return JSONResponse(
            {
                "error": "invalid_request",
                "error_description": "Request body must be valid JSON",
            },
            status_code=400,
        )

    # Get OAuth context for Nextcloud endpoint
    oauth_ctx = request.app.state.oauth_context
    if not oauth_ctx:
        return JSONResponse(
            {
                "error": "server_error",
                "error_description": "OAuth not configured on server",
            },
            status_code=500,
        )

    oauth_config = oauth_ctx["config"]

    # Rate limit DCR requests per client IP
    if _rate_limit_exceeded(
        _dcr_rate_limit, request, _DCR_RATE_LIMIT_MAX, _DCR_RATE_LIMIT_WINDOW
    ):
        logger.warning("DCR rate limit exceeded for %s", _client_ip(request))
        return JSONResponse(
            {
                "error": "too_many_requests",
                "error_description": "Rate limit exceeded for client registration",
            },
            status_code=429,
            headers={"Retry-After": str(_DCR_RATE_LIMIT_WINDOW)},
        )

    # Short-circuit: if any pre-configured static client (ALLOWED_MCP_CLIENTS) already
    # accepts all requested redirect URIs, return it directly without proxying to the
    # upstream IdP. This prevents a new dynamic client from accumulating in the IdP
    # for every distinct Claude Code / MCP client installation.
    requested_redirect_uris = body.get("redirect_uris", [])
    static_match = get_client_registry().find_client_for_redirect_uris(
        requested_redirect_uris
    )
    if static_match:
        logger.info(
            "DCR: serving registration for %r using pre-configured client %r "
            "(skipping IdP proxy)",
            body.get("client_name", ""),
            static_match.client_id,
        )
        return JSONResponse(
            {
                "client_id": static_match.client_id,
                "client_name": static_match.name,
                "redirect_uris": requested_redirect_uris,
                "token_endpoint_auth_method": "none",
                "grant_types": ["authorization_code", "refresh_token"],
                "response_types": ["code"],
                "client_id_issued_at": static_match.issued_at,
            },
            status_code=201,
        )

    # Enrolling a new client is ENABLE_DCR's to allow, whatever the IdP offers.
    if not get_client_registry().allow_dynamic_registration:
        logger.warning("DCR proxy: refused, ENABLE_DCR is off")
        return JSONResponse(
            {
                "error": "registration_not_supported",
                "error_description": "Dynamic client registration is disabled on "
                "this server. Configure the client statically using "
                "ALLOWED_MCP_CLIENTS.",
            },
            status_code=400,
        )

    # Discover registration endpoint from OIDC discovery
    discovery_url = oauth_config.get("discovery_url")
    registration_endpoint = None
    if discovery_url:
        try:
            discovery = await get_oidc_discovery(discovery_url)
            registration_endpoint = discovery.get("registration_endpoint")
        except Exception:
            logger.warning("Failed to fetch OIDC discovery for DCR endpoint")

    if not registration_endpoint:
        logger.warning(
            "DCR proxy: Upstream IdP does not support dynamic client registration"
        )
        return JSONResponse(
            {
                "error": "registration_not_supported",
                "error_description": "The upstream identity provider does not support "
                "dynamic client registration. Configure the client statically using "
                "ALLOWED_MCP_CLIENTS.",
            },
            status_code=400,
        )

    logger.info("DCR proxy: Forwarding registration to %s", registration_endpoint)
    body = _with_native_application_type(body)

    async with nextcloud_httpx_client() as http_client:
        response = await http_client.post(
            registration_endpoint,
            json=body,
            headers={"Content-Type": "application/json"},
        )

    if response.status_code not in (200, 201):
        logger.error(
            "DCR proxy: Upstream registration failed: %s %s",
            response.status_code,
            # A DCR response is the one other place an IdP body can carry a
            # `client_secret`, so it gets the same treatment as the token paths.
            _redact_error_body(response.text),
        )
        return JSONResponse(
            response.json()
            if response.headers.get("content-type", "").startswith("application/json")
            else {
                "error": "server_error",
                "error_description": f"Upstream registration failed: {response.status_code}",
            },
            status_code=response.status_code,
        )

    nc_response = response.json()
    new_client_id = nc_response.get("client_id")

    if new_client_id:
        # Register in local ClientRegistry so /oauth/authorize accepts it
        redirect_uris = nc_response.get("redirect_uris", [])
        client_name = nc_response.get("client_name", "")
        registry = get_client_registry()
        registry.register_proxy_client(
            client_id=new_client_id,
            redirect_uris=redirect_uris,
            name=client_name,
            client_secret_hash=_issued_secret_hash(body, nc_response),
        )
        logger.info("DCR proxy: Registered client %s in local registry", new_client_id)

    return JSONResponse(nc_response, status_code=response.status_code)


async def _registration_supported(request: Request) -> bool:
    """Whether POST /oauth/register can succeed for at least some client.

    It can when a static client exists (the static short-circuit in
    ``oauth_register_proxy`` needs no upstream DCR) or when the upstream IdP
    advertises a registration endpoint. Otherwise advertising DCR only sends
    clients down a path that ends in ``registration_not_supported``.

    The static-client arm is deliberately approximate: metadata is served
    before any registration request exists, so it cannot know whether a given
    caller's ``redirect_uris`` are ones a configured static client would
    actually accept. With an IdP that has no DCR and a static client bound to
    one specific callback, a *different* client still sees the endpoint
    advertised and still gets ``registration_not_supported`` — a narrower form
    of the contradiction this exists to remove. Erring towards advertising is
    the safer side: suppressing the endpoint would break the clients the
    static entry was configured for.
    """
    registry = get_client_registry()
    if any(client.is_static for client in registry.list_clients()):
        return True
    if not registry.allow_dynamic_registration:
        return False
    oauth_ctx = getattr(request.app.state, "oauth_context", None)
    discovery_url = oauth_ctx["config"].get("discovery_url") if oauth_ctx else None
    if not discovery_url:
        return False
    try:
        discovery = await get_oidc_discovery(discovery_url)
    except Exception:
        # Fail open: a discovery blip must not strip DCR from working setups.
        logger.warning(
            "AS metadata: OIDC discovery failed; advertising DCR anyway",
            exc_info=True,
        )
        return True
    return bool(discovery.get("registration_endpoint"))


async def oauth_as_metadata(request: Request) -> JSONResponse:
    """
    RFC 8414 OAuth Authorization Server Metadata endpoint (ADR-023).

    Advertises the MCP server as its own OAuth Authorization Server so that
    MCP clients (e.g., Claude Code) authenticate through the proxy rather
    than directly with Nextcloud.
    """
    mcp_server_url = _issuer()

    # Dynamically discover scopes from registered tools if available
    scopes_supported = ["openid", "profile", "email"]
    app_scopes = getattr(request.app.state, "supported_scopes", None)
    if app_scopes:
        scopes_supported = app_scopes

    metadata: dict[str, Any] = {
        "issuer": mcp_server_url,
        "authorization_endpoint": f"{mcp_server_url}/oauth/authorize",
        "token_endpoint": f"{mcp_server_url}/oauth/token",
        "response_types_supported": ["code"],
        "grant_types_supported": ["authorization_code", "refresh_token"],
        "code_challenge_methods_supported": ["S256"],
        "token_endpoint_auth_methods_supported": [
            "client_secret_post",
            "client_secret_basic",
            "none",
        ],
        "scopes_supported": scopes_supported,
        "authorization_response_iss_parameter_supported": True,
        "client_id_metadata_document_supported": cimd_enabled(),
    }
    if await _registration_supported(request):
        metadata["registration_endpoint"] = f"{mcp_server_url}/oauth/register"
    return JSONResponse(metadata)
