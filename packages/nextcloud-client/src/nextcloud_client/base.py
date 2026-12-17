"""Base client for Nextcloud operations with shared authentication."""

import logging
import random
import time
import xml.etree.ElementTree as ET
from abc import ABC
from contextlib import asynccontextmanager
from functools import wraps
from urllib.parse import unquote

import anyio
from httpx2 import (
    URL,
    AsyncClient,
    ConnectError,
    ConnectTimeout,
    HTTPError,
    HTTPStatusError,
    PoolTimeout,
    RequestError,
    Response,
    TransportError,
    UnsupportedProtocol,
    codes,
)

from . import instrumentation
from .dav_errors import enrich_dav_error
from .dav_urls import is_valid_principal_id

#: Marks a request whose body the caller intends to consume incrementally.
#:
#: httpx2 runs response event hooks BEFORE the body is fetched, so a hook that
#: calls ``aread()`` pulls the whole body into memory and leaves nothing for the
#: caller's ``aiter_bytes()`` loop -- silently turning a streamed download into a
#: buffered one. ``log_response`` checks for this marker and skips reading.
STREAMING_REQUEST_EXTENSION = "nextcloud_mcp_streaming"

logger = logging.getLogger(__name__)


#: Attempts allowed for a rate-limited (429) call, and the fixed wait between
#: them. 429 means "slow down", so the wait is long and flat.
MAX_RETRIES = 5
RATE_LIMIT_BACKOFF_SECONDS = 5

#: Retries allowed for a lock-contended (423) call, and the base backoff.
#:
#: 423 is a different failure from 429 and wants a different policy. Nextcloud
#: raises ``OCP\Lock\LockedException`` when it cannot upgrade a shared lock to
#: an exclusive one. Observed in CI as a note create and a concurrent note
#: LIST both calling ``mkdir`` on the same Notes folder: each holds a shared
#: lock on the path and each wants to upgrade, so neither can.
#:
#: **The jitter is the load-bearing part, not the doubling.** With a fixed
#: schedule both callers -- they are both this client, since the vector-sync
#: scanner reads the same user's notes -- back off by the same amount and
#: retry at the same instant, so they re-collide on every attempt. That is not
#: a hypothesis: a CI run showed the two requests failing at four identical
#: timestamps in a row before the budget ran out. Randomising the wait
#: desynchronises them so one acquires the exclusive lock and the other
#: follows.
#:
#: The budget is deliberately small and the original 423 is re-raised once it
#: is spent: a lock held by a long upload or an open editing session is a real
#: refusal, and this must never turn one into an unbounded wait.
LOCK_MAX_RETRIES = 3
LOCK_BACKOFF_SECONDS = 0.5


def _lock_backoff(attempt: int) -> float:
    """Jittered backoff for the *attempt*-th (1-based) lock retry.

    Equal jitter: half the doubling schedule is fixed, half is random, so the
    wait stays in ``[base * 2**(n-1) / 2, base * 2**(n-1)]``. Full jitter
    (uniform from zero) would break lockstep too, but lets a retry fire almost
    immediately, which is the opposite of what a contended lock needs.
    """
    ceiling = LOCK_BACKOFF_SECONDS * 2 ** (attempt - 1)
    # The marker below silences python:S2245 (pseudorandom generator). Not a
    # security decision: this only chooses how long to wait before retrying a
    # file lock, and predictability costs nothing here.
    #
    # Bare, not parenthesised -- a rule id in parentheses makes Sonar reject
    # the comment as malformed (python:S7632) and suppress nothing.
    return ceiling / 2 + random.uniform(0, ceiling / 2)  # NOSONAR


#: Retry policy for transient server (5xx) and transport failures.
#:
#: ``SERVER_ERROR_MAX_ATTEMPTS`` counts every send, the first included. Waits
#: double from ``SERVER_ERROR_BACKOFF_SECONDS`` with equal jitter (as for 423),
#: are capped at ``SERVER_ERROR_MAX_BACKOFF_SECONDS`` each, and no wait is
#: started that would end after ``SERVER_ERROR_RETRY_DEADLINE_SECONDS`` from the
#: first attempt. The budget is separate from the 429 and 423 budgets.
SERVER_ERROR_MAX_ATTEMPTS = 4
SERVER_ERROR_BACKOFF_SECONDS = 1.0
SERVER_ERROR_MAX_BACKOFF_SECONDS = 8.0
SERVER_ERROR_RETRY_DEADLINE_SECONDS = 30.0

#: HTTP statuses that mean "the server failed for now", worth another try.
RETRYABLE_SERVER_STATUSES = frozenset({500, 502, 503, 504})

#: Methods that may be re-sent after an ambiguous failure: sending them twice
#: has the same effect as sending them once.
IDEMPOTENT_METHODS = frozenset(
    {"GET", "HEAD", "OPTIONS", "PROPFIND", "REPORT", "PUT", "DELETE"}
)

#: Transport errors raised before the request left this process, so even a
#: POST can be re-sent safely.
_NOT_SENT_TRANSPORT_ERRORS = (ConnectError, ConnectTimeout, PoolTimeout)

#: Clock read by the deadline check. Module-level so tests can patch it.
_monotonic = time.monotonic


def _server_error_backoff(retry: int) -> float:
    """Jittered, capped backoff before the *retry*-th (1-based) 5xx retry."""
    ceiling = min(
        SERVER_ERROR_BACKOFF_SECONDS * 2 ** (retry - 1),
        SERVER_ERROR_MAX_BACKOFF_SECONDS,
    )
    # Not a security decision; see _lock_backoff.
    return ceiling / 2 + random.uniform(0, ceiling / 2)  # NOSONAR


def _is_retryable_failure(error: Exception) -> bool:
    """True for a 500/502/503/504 or a transport error worth retrying."""
    if isinstance(error, (RetriesExhaustedHTTPError, RetriesExhaustedTransportError)):
        return False
    if isinstance(error, HTTPStatusError):
        return error.response.status_code in RETRYABLE_SERVER_STATUSES
    # An unsupported URL scheme is a configuration error, not a blip.
    return isinstance(error, TransportError) and not isinstance(
        error, UnsupportedProtocol
    )


def is_ambiguous_failure(error: Exception) -> bool:
    """True when a retryable failure may have been processed by the server.

    A 503 (maintenance mode, "unavailable") and a connect/pool failure mean
    the request never reached the app; a 500/502/504, a read or write timeout
    or a protocol error after sending mean it may have. Only the former may be
    retried for a non-idempotent request.
    """
    if not _is_retryable_failure(error):
        return False
    if isinstance(error, HTTPStatusError):
        return error.response.status_code != codes.SERVICE_UNAVAILABLE
    return not isinstance(error, _NOT_SENT_TRANSPORT_ERRORS)


def _describe_error(error: Exception) -> str:
    if isinstance(error, HTTPStatusError):
        return f"HTTP {error.response.status_code} ({type(error).__name__}: {error})"
    return f"{type(error).__name__}: {error}"


class RetriesExhaustedHTTPError(HTTPStatusError):
    """A retryable HTTP status persisted until the 5xx budget or deadline ran out.

    Still an ``HTTPStatusError``, so existing handlers catch it. ``last_error``
    (also ``__cause__``) is the final attempt's error, enriched DAV type
    included.
    """

    def __init__(self, *, operation: str, attempts: int, last_error: HTTPStatusError):
        self.operation = operation
        self.attempts = attempts
        self.last_error = last_error
        super().__init__(
            f"{operation} failed after {attempts} attempt(s): "
            f"{_describe_error(last_error)}",
            request=last_error.request,
            response=last_error.response,
        )


class RetriesExhaustedTransportError(TransportError):
    """A transport error persisted until the retry budget or deadline ran out.

    Still a ``TransportError`` (so a ``RequestError``). ``last_error`` (also
    ``__cause__``) is the final attempt's error.
    """

    def __init__(self, *, operation: str, attempts: int, last_error: TransportError):
        self.operation = operation
        self.attempts = attempts
        self.last_error = last_error
        try:
            request = last_error.request
        except RuntimeError:
            request = None
        super().__init__(
            f"{operation} failed after {attempts} attempt(s): "
            f"{_describe_error(last_error)}",
            request=request,
        )


class ServerErrorRetryBudget:
    """Attempts and wall-clock deadline shared by the sends of one operation.

    ``retry_on_429`` creates one per call. ``DeckClient.create_comment`` passes
    its own (``retry_budget=``) so its landed check and re-sends share one
    budget.
    """

    def __init__(self, *, operation: str, app: str | None = None):
        self.operation = operation
        self.app = app
        #: Sends made, 429/423 retries included; reported in the error.
        self.attempts = 0
        #: 5xx/transport failures; what SERVER_ERROR_MAX_ATTEMPTS bounds.
        self.failures = 0
        self._deadline: float | None = None

    def record_attempt(self) -> None:
        if self._deadline is None:
            self._deadline = _monotonic() + SERVER_ERROR_RETRY_DEADLINE_SECONDS
        self.attempts += 1

    def exhausted_error(self, error: Exception) -> Exception:
        if isinstance(error, HTTPStatusError):
            return RetriesExhaustedHTTPError(
                operation=self.operation, attempts=self.attempts, last_error=error
            )
        assert isinstance(error, TransportError)
        return RetriesExhaustedTransportError(
            operation=self.operation, attempts=self.attempts, last_error=error
        )

    async def wait_or_raise(self, error: Exception) -> None:
        """Sleep before the next attempt, or raise the retries-exhausted error.

        Raises when the attempts are spent or the wait would end after the
        deadline; never starts such a wait.
        """
        self.failures += 1
        if self.failures >= SERVER_ERROR_MAX_ATTEMPTS:
            logger.warning("%s: all %s attempts failed", self.operation, self.attempts)
            raise self.exhausted_error(error) from error
        delay = _server_error_backoff(self.failures)
        if self._deadline is None or _monotonic() + delay > self._deadline:
            logger.warning(
                "%s: retry deadline of %ss reached after %s attempt(s)",
                self.operation,
                SERVER_ERROR_RETRY_DEADLINE_SECONDS,
                self.attempts,
            )
            raise self.exhausted_error(error) from error
        reason = "5xx" if isinstance(error, HTTPStatusError) else "transport"
        logger.warning(
            "%s failed with %s, retrying in %.2fs (attempt %s of %s)",
            self.operation,
            _describe_error(error),
            delay,
            self.failures,
            SERVER_ERROR_MAX_ATTEMPTS,
        )
        if self.app is not None:
            instrumentation.hooks.on_api_retry(app=self.app, reason=reason)
        await anyio.sleep(delay)


def _describe_operation(func, args, kwargs) -> tuple[str | None, str]:
    """``(method, "METHOD /resolved/path")`` for a ``_make_request``-shaped call.

    Falls back to the function name when the call does not carry a method and
    URL (``self, method, url``).
    """
    method = args[1] if len(args) > 1 else kwargs.get("method")
    url = args[2] if len(args) > 2 else kwargs.get("url")
    if not isinstance(method, str):
        return None, getattr(func, "__qualname__", repr(func))
    if isinstance(url, str) and args and hasattr(args[0], "_resolve_url"):
        url = args[0]._resolve_url(url)
    return method, f"{method} {url}" if url is not None else method


def retry_on_429(func):
    """Retry the two Nextcloud responses that mean "not now" rather than "no".

    The `func` is assumed to be a method that is similar to `httpx2.Client.get`,
    and returns an `httpx2.Response` object.

    * **429 Too Many Requests** -- the server is rate limiting. Waits
      ``RATE_LIMIT_BACKOFF_SECONDS`` and retries, up to ``MAX_RETRIES``
      attempts, then raises ``RuntimeError``.
    * **423 Locked** -- another request holds a lock on the path. Retries
      ``LOCK_MAX_RETRIES`` times with a short *jittered* backoff (see
      :func:`_lock_backoff`), then re-raises the original ``HTTPStatusError``
      so a genuinely locked resource still surfaces as 423 rather than as a
      retry-exhausted error.

    * **500/502/503/504 and transport errors** (connect errors, timeouts,
      protocol errors) -- retried with a jittered, capped exponential backoff
      for up to ``SERVER_ERROR_MAX_ATTEMPTS`` attempts and within
      ``SERVER_ERROR_RETRY_DEADLINE_SECONDS``, then raised as
      :class:`RetriesExhaustedHTTPError` / :class:`RetriesExhaustedTransportError`
      (subclasses of the original kind). A non-idempotent method (POST, PATCH,
      MKCOL, MOVE, ...) is only re-sent when the request certainly was not
      processed: a 503, or a connect/connect-timeout/pool-timeout error. Other
      failures are raised as they are. The wrapped call may take keyword-only
      ``idempotent`` (override the default from the HTTP method) and
      ``retry_budget`` (a shared :class:`ServerErrorRetryBudget`); both are
      consumed here and not passed on.

    A call whose ``content`` is not ``bytes`` or ``str`` (a streamed body) is
    sent once and never retried, because a retry could not resend the body.

    The budgets are counted separately: a lock wait is not a rate-limit
    attempt, and spending one on the other would make either failure arrive
    early. Neither is spent by a 5xx or transport retry.

    (The name predates the 423 handling and is kept because every client
    imports it.)
    """

    @wraps(func)
    async def wrapper(*args, **kwargs):
        retries = 0
        lock_retries = 0
        method, operation = _describe_operation(func, args, kwargs)
        idempotent = kwargs.pop("idempotent", None)
        if idempotent is None:
            idempotent = method is not None and method.upper() in IDEMPOTENT_METHODS
        budget = kwargs.pop("retry_budget", None)
        if budget is None:
            app = getattr(args[0], "app_name", None) if args else None
            budget = ServerErrorRetryBudget(operation=operation, app=app)

        content = kwargs.get("content")
        if content is not None and not isinstance(content, (bytes, str)):
            # A streamed body is used up by the first attempt, so a retry
            # would send it empty and could overwrite a file with 0 bytes
            # (GH #1681). Send it once and let any error surface.
            return await func(*args, **kwargs)

        def should_retry(error: Exception) -> bool:
            return _is_retryable_failure(error) and (
                idempotent or not is_ambiguous_failure(error)
            )

        while True:
            try:
                retries += 1
                budget.record_attempt()
                response = await func(*args, **kwargs)
                break

            except HTTPStatusError as e:
                if should_retry(e):
                    # A server-error wait is not a rate-limit attempt.
                    retries -= 1
                    await budget.wait_or_raise(e)
                    continue
                # If we get a '429 Client Error: Too Many Requests'
                # error we wait a couple of seconds and do a retry
                if e.response.status_code == codes.TOO_MANY_REQUESTS:
                    logger.warning(
                        "429 Client Error: Too Many Requests, Number of attempts: %s",
                        retries,
                    )
                    # Record retry metric (extract app name from args if available)
                    if len(args) > 0 and hasattr(args[0], "app_name"):
                        instrumentation.hooks.on_api_retry(
                            app=args[0].app_name, reason="429"
                        )
                    await anyio.sleep(RATE_LIMIT_BACKOFF_SECONDS)
                    # Sleep first, then give up: preserves the original
                    # accounting, where the last attempt also waited.
                    if retries >= MAX_RETRIES:
                        logger.warning("All API call retries failed")
                        raise RuntimeError(
                            f"Maximum number of retries ({MAX_RETRIES}) exceeded "
                            "without success"
                        ) from e
                elif e.response.status_code == codes.LOCKED:
                    if lock_retries >= LOCK_MAX_RETRIES:
                        logger.warning(
                            "423 Locked persisted after %s retries: %s",
                            lock_retries,
                            e,
                        )
                        raise
                    lock_retries += 1
                    # A lock wait is not a rate-limit attempt.
                    retries -= 1
                    # One value, used by both the log line and the sleep. It
                    # is random, so recomputing it for the log would print a
                    # wait that never happened.
                    delay = _lock_backoff(lock_retries)
                    logger.warning(
                        "423 Locked, retrying in %.2fs (attempt %s of %s): %s",
                        delay,
                        lock_retries,
                        LOCK_MAX_RETRIES,
                        e,
                    )
                    if len(args) > 0 and hasattr(args[0], "app_name"):
                        instrumentation.hooks.on_api_retry(
                            app=args[0].app_name, reason="423"
                        )
                    await anyio.sleep(delay)
                elif e.response.status_code == 404:
                    # 404 errors are often expected (e.g., checking if attachments exist)
                    # Log as debug instead of warning
                    logger.debug(
                        "HTTPStatusError %s: %s, Number of attempts: %s",
                        e.response.status_code,
                        e,
                        retries,
                    )
                    raise
                else:
                    logger.warning(
                        "HTTPStatusError %s: %s, Number of attempts: %s",
                        e.response.status_code,
                        e,
                        retries,
                    )
                    raise
            except RequestError as e:
                if should_retry(e):
                    retries -= 1
                    await budget.wait_or_raise(e)
                    continue
                logger.warning(
                    "RequestError %s: %s, Number of attempts: %s",
                    e.request.url,
                    e,
                    retries,
                )
                raise

        return response

    return wrapper


class BaseNextcloudClient(ABC):
    """Base class for all Nextcloud app clients."""

    # Subclasses should set this to identify the app for metrics/tracing
    app_name: str = "unknown"

    def __init__(self, http_client: AsyncClient, username: str):
        """Initialize with shared HTTP client and username.

        Args:
            http_client: Authenticated AsyncClient instance
            username: Nextcloud username for WebDAV operations
        """
        self._client = http_client
        self.username = username
        self._principal_id: str | None = None
        self._principal_discovered = False

    def _get_webdav_base_path(self) -> str:
        """Helper to get the base WebDAV path for the authenticated user."""
        return f"/remote.php/dav/files/{self._principal_or_username()}"

    async def _ensure_principal_id(self) -> None:
        """Discover the canonical DAV principal id via current-user-principal."""
        if getattr(self, "_principal_discovered", False):
            return

        body = (
            '<?xml version="1.0" encoding="utf-8"?>'
            '<d:propfind xmlns:d="DAV:"><d:prop>'
            "<d:current-user-principal/>"
            "</d:prop></d:propfind>"
        )

        try:
            response = await self._make_request(
                "PROPFIND",
                "/remote.php/dav/",
                content=body,
                headers={"Depth": "0", "Content-Type": "application/xml"},
            )
            root = ET.fromstring(response.content)
            href = None
            for element in root.iter():
                if element.tag.split("}")[-1] != "current-user-principal":
                    continue
                for child in element.iter():
                    if child.tag.split("}")[-1] == "href" and child.text:
                        href = child.text.strip()
                        break
                if href:
                    break

            if not href:
                logger.warning(
                    "DAV principal discovery returned no href; using username path"
                )
                return

            principal_id = unquote(href.rstrip("/").split("/")[-1])
            if not is_valid_principal_id(principal_id):
                # The refused id is deliberately left out of the message.
                logger.warning(
                    "DAV principal discovery returned an empty or invalid "
                    "principal id; using username path"
                )
                return

            self._principal_id = principal_id
            self._principal_discovered = True
        except (HTTPError, ET.ParseError, ValueError) as e:
            logger.warning("DAV principal discovery failed; using username path: %s", e)

    def _principal_or_username(self) -> str:
        """Return the discovered DAV principal id, falling back to username."""
        return getattr(self, "_principal_id", None) or self.username

    def _dav_header_uri(self, path: str) -> str:
        """Return ``path`` as the absolute URI a DAV *header* must carry.

        Request URLs are merged with the http client's ``base_url`` by httpx2,
        so a Nextcloud served from a subpath (``https://host/nextcloud``) keeps
        its prefix there. Headers that name a resource (``Destination``, the
        tagged-list ``If:``) get no such merge, and sabre/dav rejects a URI
        outside its base URI with 403 "out of base uri". This prepends the
        ``base_url`` path, as httpx2 holds it (already percent-encoded, so not
        encoded again), without scheme or host: sabre only compares the path,
        and leaving the host out avoids leaking an internal hostname behind a
        reverse proxy. ``path`` must already be encoded (see ``_webdav_path``).
        On a root install the result equals ``path``.
        """
        base_url = getattr(self._client, "base_url", None)
        prefix = ""
        if isinstance(base_url, URL):
            prefix = base_url.raw_path.decode("ascii").split("?", 1)[0].rstrip("/")
        return prefix + path

    @staticmethod
    def _resolve_url(url: str) -> str:
        """Prefix bare ``/apps/...`` and ``/core/...`` paths with ``/index.php``.

        Pretty URLs (URL rewriting that strips ``index.php``) are an opt-in
        Nextcloud feature; without them, ``/apps/<app>/...`` returns 404 — see
        issue #732. ``/index.php/apps/<app>/...`` is the universal entry point
        and works on every Nextcloud install regardless of web-server config,
        so we route all app-API calls through it. Core routes such as
        ``/core/preview.png`` go through the same front controller and need the
        same prefix. ``/remote.php/dav/...`` and ``/ocs/...`` have their own
        dedicated entry points and are unaffected.
        """
        if url.startswith(("/apps/", "/core/")):
            return "/index.php" + url
        return url

    @asynccontextmanager
    async def _stream_request(self, method: str, url: str, **kwargs):
        """Streaming sibling of :meth:`_make_request`, yielding an unread Response.

        Shares ``_resolve_url``, tracing and the API-call metric, so a streamed
        download is not a second, untraced transport path. The body is NOT read
        here -- the caller consumes ``aiter_bytes()`` inside the ``async with``.

        ``retry_on_429`` deliberately does not apply: it re-invokes a coroutine
        that returns a fully-read Response, and a partially-consumed stream
        cannot be replayed. Retry only the connect+status phase instead, before
        any body byte is yielded; a mid-body failure surfaces as the retryable
        transport error it already is.
        """
        url = self._resolve_url(url)
        logger.debug("Making streaming %s request to %s", method, url)

        # Tell the response event hook to keep its hands off this body. Without
        # it, log_response's aread() consumes the whole document before the
        # caller's aiter_bytes() loop runs -- the download is then buffered, not
        # streamed, and peak memory scales with file size again.
        stream_extensions = {
            **kwargs.pop("extensions", {}),
            STREAMING_REQUEST_EXTENSION: True,
        }

        max_retries = 5
        for attempt in range(1, max_retries + 1):
            start_time = time.time()
            # Status is recorded in a finally so the request is metered however
            # the block ends. Without that, a failure raised by the CALLER's body
            # loop (OversizeDownload, or the short-read RemoteProtocolError) is
            # neither an HTTPStatusError nor a normal return, so the request went
            # entirely unrecorded on mcp_nextcloud_api_requests_total.
            status_code = 0
            try:
                with instrumentation.hooks.trace_api_call(
                    app=self.app_name, method=method, path=url
                ):
                    try:
                        async with self._client.stream(
                            method, url, extensions=stream_extensions, **kwargs
                        ) as response:
                            status_code = response.status_code
                            # Raised inside the stream context so the connection
                            # is released before the 429 handler sleeps and retries.
                            response.raise_for_status()
                            yield response
                    finally:
                        # Inside the span, so a hook can tag it with the status.
                        # A retried 429 is metered as its own attempt, matching
                        # how retry_on_429 accounts for the buffered path.
                        instrumentation.hooks.on_api_call(
                            app=self.app_name,
                            method=method,
                            status_code=status_code,
                            duration=time.time() - start_time,
                        )
                return
            except HTTPStatusError as e:
                status_code = e.response.status_code
                if status_code == codes.TOO_MANY_REQUESTS and attempt < max_retries:
                    logger.warning(
                        "429 Too Many Requests on streaming download, attempt %s",
                        attempt,
                    )
                    instrumentation.hooks.on_api_retry(app=self.app_name, reason="429")
                    await anyio.sleep(5)
                    continue
                # Same typing as the buffered path. The body is unread here (the
                # status is raised inside the stream context), so this degrades
                # to status-only typing -- a 507 download still arrives as
                # DavInsufficientStorage, just without the server's wording.
                enriched = enrich_dav_error(e)
                if enriched is not e:
                    raise enriched from e
                raise
        raise RuntimeError(
            f"Maximum number of retries ({max_retries}) exceeded without success"
        )

    @retry_on_429
    async def _make_request(self, method: str, url: str, **kwargs) -> Response:
        """Common request wrapper with logging, tracing, and error handling.

        Args:
            method: HTTP method
            url: Request URL
            **kwargs: Additional request parameters

        Returns:
            Response object
        """
        url = self._resolve_url(url)
        logger.debug("Making %s request to %s", method, url)

        # Start timer for metrics
        start_time = time.time()
        status_code = 0

        try:
            with instrumentation.hooks.trace_api_call(
                app=self.app_name,
                method=method,
                path=url,
            ):
                # on_api_call runs inside the span, on success and failure
                # alike, so a hook can tag the span with the status code.
                # status_code stays 0 for a transport error.
                try:
                    response = await self._client.request(method, url, **kwargs)
                    status_code = response.status_code
                    response.raise_for_status()
                    return response
                finally:
                    instrumentation.hooks.on_api_call(
                        app=self.app_name,
                        method=method,
                        status_code=status_code,
                        duration=time.time() - start_time,
                    )

        except (HTTPStatusError, RequestError) as e:
            # Attach the server's own explanation before re-raising. DAV replies
            # name the concrete failure in the body (Sabre s:exception/s:message)
            # and 412/423/507 become distinguishable types. Non-DAV responses are
            # returned unchanged, and the result still subclasses HTTPStatusError,
            # so every existing handler -- including retry_on_429's status check
            # around this method -- is unaffected.
            if isinstance(e, HTTPStatusError):
                enriched = enrich_dav_error(e)
                # ``enrich_dav_error`` hands back the *same* object when there is
                # no DAV document to add, and ``raise e from e`` would set
                # ``e.__cause__ = e`` -- an exception caused by itself. Re-raise
                # it plainly instead, so ``from`` always means a real wrapping.
                if enriched is not e:
                    raise enriched from e
                raise

            # Re-raise the exception
            raise
