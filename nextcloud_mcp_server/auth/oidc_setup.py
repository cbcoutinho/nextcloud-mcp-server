"""Startup OIDC setup that survives an unreachable Nextcloud or IdP.

OIDC discovery used to be fatal: a pod started while Nextcloud answered 503
retried a few times and then exited, and kept crashlooping until the outage
ended (Deck card #2451). Now startup runs a short *foreground burst* of
attempts (``OIDC_DISCOVERY_MAX_ATTEMPTS``). When the burst succeeds, setup is
complete before the server serves, as before. When it fails transiently, the
server starts anyway and a background task keeps retrying, without a limit,
until setup completes. Meanwhile the routes that need setup answer 503 with
``Retry-After: 30`` (:class:`OidcSetupPendingMiddleware`).

Objects built before discovery (the MCP server's token verifier, lifespan
contexts) hold a :class:`DeferredTokenVerifier`, which reads the real verifier
from the :class:`OidcSetup` holder once setup has filled it in.
"""

from __future__ import annotations

import json
import logging
import random
from collections.abc import Awaitable, Callable
from typing import Any, Literal, TypeVar

import anyio
import httpx2
from nextcloud_client.log_safety import sanitize_url
from starlette.responses import JSONResponse
from starlette.types import ASGIApp, Receive, Scope, Send

from nextcloud_mcp_server.observability.metrics import set_oidc_discovery_state

logger = logging.getLogger(__name__)

#: ``Retry-After`` sent while setup is pending. A fixed value, deliberately not
#: the current backoff delay: clients should not learn the retry schedule.
RETRY_AFTER_SECONDS = 30

State = Literal["pending", "ok", "error", "not_applicable"]
_Kind = Literal["transient", "error"]
T = TypeVar("T")


class OidcSetup:
    """Holder for the state of startup OIDC setup.

    ``state`` is ``pending`` until the first attempt, then ``pending`` after a
    transient failure, ``error`` after a 4xx or a configuration problem, and
    ``ok`` once setup completed. ``detail`` carries the last cause.
    """

    def __init__(self, discovery_url: str) -> None:
        self.discovery_url = discovery_url
        self.state: State = "pending"
        self.detail: str | None = "not attempted yet"
        self.attempts = 0
        #: Backoff to sleep before the first background attempt.
        self.next_delay = 0.0
        self._ready_event: anyio.Event | None = None
        set_oidc_discovery_state("pending")

    @property
    def ready(self) -> bool:
        return self.state == "ok"

    def _set(self, state: State, detail: str | None) -> None:
        self.state = state
        self.detail = detail
        set_oidc_discovery_state(state)

    def mark_pending(self, cause: str) -> None:
        self._set("pending", cause)

    def mark_error(self, detail: str) -> None:
        self._set("error", detail)

    def mark_ok(self) -> None:
        self._set("ok", None)
        if self._ready_event is not None:
            self._ready_event.set()

    async def wait_ready(self) -> None:
        """Wait until setup has completed (returns at once when it has)."""
        if self.ready:
            return
        # Created lazily: an anyio.Event needs a running event loop, and the
        # holder is built before uvicorn starts one.
        if self._ready_event is None:
            self._ready_event = anyio.Event()
        await self._ready_event.wait()

    def readiness_detail(self) -> str:
        """The ``oidc_discovery`` value reported by ``/health/ready``."""
        if self.state in ("ok", "not_applicable"):
            return self.state
        return f"{self.state}: {self.detail}"


def report_not_applicable() -> None:
    """Set the gauge for a mode without startup discovery."""
    set_oidc_discovery_state("not_applicable")


def _describe(exc: BaseException, discovery_url: str) -> str:
    """A loggable cause: status and URL for HTTP errors, never a body or token."""
    if isinstance(exc, httpx2.HTTPStatusError):
        return f"HTTP {exc.response.status_code} from {discovery_url}"
    if isinstance(exc, json.JSONDecodeError):
        return f"malformed discovery document from {discovery_url}"
    if isinstance(exc, httpx2.RequestError):
        return f"{type(exc).__name__} reaching {discovery_url}: {exc}"
    if isinstance(exc, KeyError):
        return f"discovery document from {discovery_url} lacks {exc}"
    return f"{type(exc).__name__}: {exc}"


def _classify(exc: BaseException) -> _Kind:
    """Transient failures (network, 5xx, malformed body) vs. errors (4xx, config)."""
    if isinstance(exc, httpx2.HTTPStatusError):
        return "transient" if exc.response.status_code >= 500 else "error"
    # JSONDecodeError is a ValueError: check it before the config errors.
    if isinstance(exc, (httpx2.RequestError, json.JSONDecodeError)):
        return "transient"
    return "error"


def _backoff(attempt: int, base: float, cap: float) -> float:
    """Capped exponential backoff with full jitter for the given attempt (1-based)."""
    base = max(0.0, base)
    cap = max(0.0, cap)
    ceiling = min(cap, base * 2 ** min(attempt - 1, 32))
    return random.uniform(0, ceiling)


async def run_oidc_setup_attempts(
    setup: OidcSetup,
    attempt: Callable[[], Awaitable[T]],
    *,
    backoff_base: float,
    backoff_max: float,
    max_attempts: int | None,
    fatal_errors: bool,
) -> T | None:
    """Run ``attempt`` (discovery plus everything built on it) until it succeeds.

    With ``max_attempts`` set this is the foreground burst: it returns ``None``
    once the burst is spent on transient failures (the caller hands off to the
    background), and also, when ``fatal_errors`` is false, at the first error.
    With ``fatal_errors`` an error (a 4xx, or a configuration problem in the
    document) is re-raised, so startup fails fast as before.

    With ``max_attempts=None`` this is the background loop: it retries every
    failure, errors included, until ``attempt`` succeeds.

    Each failed attempt logs one line with its cause and the next delay: a
    warning for a transient failure, an error for a 4xx or configuration
    problem. Success after a failure logs one info line with the attempt count.
    """
    if max_attempts is not None:
        max_attempts = max(1, max_attempts)
    burst_start = setup.attempts
    while True:
        setup.attempts += 1
        number = setup.attempts
        try:
            result = await attempt()
        except Exception as exc:
            kind = _classify(exc)
            if kind == "error" and fatal_errors:
                raise
            cause = _describe(exc, setup.discovery_url)
            delay = _backoff(number, backoff_base, backoff_max)
            if kind == "error":
                setup.mark_error(cause)
                # An unexpected exception type deserves its traceback.
                known = isinstance(exc, (httpx2.HTTPStatusError, KeyError, ValueError))
                logger.error(
                    "OIDC setup failed (attempt %d): %s; retrying in %.1fs",
                    number,
                    cause,
                    delay,
                    exc_info=not known,
                )
            else:
                setup.mark_pending(cause)
                logger.warning(
                    "OIDC discovery attempt %d failed: %s; retrying in %.1fs",
                    number,
                    cause,
                    delay,
                )
            burst_spent = (
                max_attempts is not None and number - burst_start >= max_attempts
            )
            if max_attempts is not None and (burst_spent or kind == "error"):
                setup.next_delay = delay
                return None
            await anyio.sleep(delay)
            continue
        if number > 1:
            logger.info("OIDC setup completed after %d attempts", number)
        setup.mark_ok()
        return result


async def run_oidc_setup_in_background(
    setup: OidcSetup,
    attempt: Callable[[], Awaitable[Any]],
    *,
    backoff_base: float,
    backoff_max: float,
) -> None:
    """The unbounded background loop that follows a failed foreground burst."""
    logger.warning(
        "OIDC setup pending: retrying %s in the background; routes that need "
        "it answer 503 until it completes",
        sanitize_url(setup.discovery_url),
    )
    await anyio.sleep(setup.next_delay)
    await run_oidc_setup_attempts(
        setup,
        attempt,
        backoff_base=backoff_base,
        backoff_max=backoff_max,
        max_attempts=None,
        fatal_errors=False,
    )


class DeferredTokenVerifier:
    """A stable token verifier that delegates to the one setup builds later.

    ``NextcloudMCPServer`` takes its verifier at construction time, before a
    deferred setup has run. This object is what it gets; ``get_verifier``
    returns the real :class:`UnifiedTokenVerifier` once setup completed, and
    ``None`` before (requests are then refused by the 503 middleware first).
    """

    def __init__(self, get_verifier: Callable[[], Any]) -> None:
        self._get_verifier = get_verifier

    async def verify_token(self, token: str) -> Any:
        verifier = self._get_verifier()
        if verifier is None:
            return None
        return await verifier.verify_token(token)

    def __getattr__(self, name: str) -> Any:
        # Only reached for names not defined here (verify_token_for_management_api, …).
        verifier = self.__dict__["_get_verifier"]()
        if verifier is None:
            raise AttributeError(
                f"OIDC setup is pending; token verifier has no {name!r} yet"
            )
        return getattr(verifier, name)


def pending_response() -> JSONResponse:
    """The 503 every route that needs OIDC setup answers while it is pending."""
    return JSONResponse(
        {
            "error": "oidc_setup_pending",
            "error_description": (
                "Nextcloud or the identity provider is unavailable; "
                "OAuth setup is pending. Retry later."
            ),
        },
        status_code=503,
        headers={"Retry-After": str(RETRY_AFTER_SECONDS)},
    )


class OidcSetupPendingMiddleware:
    """Answer 503 + ``Retry-After`` on routes that need OIDC setup until it completes."""

    def __init__(
        self,
        app: ASGIApp,
        setup: OidcSetup,
        needs_setup: Callable[[str], bool],
    ) -> None:
        self.app = app
        self.setup = setup
        self.needs_setup = needs_setup

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if (
            scope["type"] == "http"
            and not self.setup.ready
            and self.needs_setup(scope["path"])
        ):
            await pending_response()(scope, receive, send)
            return
        await self.app(scope, receive, send)


#: ``/api/v1`` routes that need no authentication, so no OIDC setup.
PUBLIC_API_PATHS = frozenset({"/api/v1/status", "/api/v1/vector-sync/status"})


def path_needs_setup(path: str, *, guard_mcp: bool) -> bool:
    """Whether a request path needs completed OIDC setup.

    ``guard_mcp`` covers the MCP endpoint and the browser app, which use OAuth
    only in LOGIN_FLOW mode; in the multi-user BasicAuth hybrid they keep being
    served while setup is pending.
    """

    def under(prefix: str) -> bool:
        return path == prefix or path.startswith(prefix + "/")

    if under("/oauth") or path.startswith("/.well-known/oauth-"):
        return True
    if under("/api/v1") and path not in PUBLIC_API_PATHS:
        return True
    return guard_mcp and (under("/mcp") or under("/app"))
