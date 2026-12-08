"""Client for the Nextcloud Mail app API.

Uses two endpoint types:

1. **OCS routes** — ``/ocs/v2.php/apps/mail/message/...`` — for reading full messages
   (body + metadata) and the raw RFC 2822 source. Works with Basic Auth (App
   Password) via the OCS-APIRequest header. These routes are registered in the
   ``'ocs'`` section of the Mail app's ``routes.php``.

2. **Direct app routes** — ``/index.php/apps/mail/api/...`` — for listing accounts,
   mailboxes, and messages, downloading attachments, the two-step outbox send, the
   two-step draft save, and every write operation (flags, tags, move, delete),
   none of which has an OCS equivalent. These REST resource routes (from
   ``'resources'`` in ``routes.php``) are CSRF-gated for browser sessions, but
   Nextcloud exempts any request carrying the ``OCS-APIRequest: true`` header from
   the CSRF check — so Basic Auth (App Password) + that header is sufficient. No
   ``requesttoken`` round-trip is needed (verified end-to-end against a live Mail
   5.x backend; see the GreenMail integration tests).

Attachment downloads use the direct route ``/api/messages/{id}/attachment/{id}``,
which returns the raw file bytes (via core's ``DownloadResponse``). The OCS
``/message/{id}/attachment/{id}`` route is unreliable across Mail versions — on
some setups it returns HTTP 200 with an empty, non-JSON body (see GH #989).
"""

import base64
import logging
import re
import time
from collections.abc import Awaitable, Callable
from datetime import UTC, date, datetime, timedelta
from email.message import Message
from typing import Any, Literal, TypeVar
from urllib.parse import quote

import anyio
from httpx2 import HTTPStatusError, RequestError, Response, TimeoutException

from .base import BaseNextcloudClient
from .ocs import (
    OCS_REQUEST_HEADERS,
    describe_ocs_failure,
    parse_ocs_envelope,
)

logger = logging.getLogger(__name__)

T = TypeVar("T")

# Nextcloud's primary blue. Shared with the nc_mail_create_tag tool so the two
# defaults cannot drift into creating differently-coloured tags for the same
# nominal "default".
DEFAULT_TAG_COLOR = "#0082c9"

# Pause between two attempts at a locked mailbox: doubles up to the maximum.
_LOCK_RETRY_MIN_SECONDS = 0.25
_LOCK_RETRY_MAX_SECONDS = 1.0

_DATE_BOUND = re.compile(r"(?<!\S)(start|end):(\S+)")


class InvalidSearchFilter(ValueError):
    """A Mail search filter the client refuses to send."""


class AttachmentsDroppedError(Exception):
    """Mail kept fewer attachments than were asked for. Nothing was sent.

    Mail drops a ``cloud`` attachment without any error when it cannot read
    the file (missing, in a share with download disabled) or cannot store its
    copy (``UploadException``), see ``AttachmentService::handleCloudAttachment``.
    The create response lists the attachments it kept, so the staged message is
    discarded and this is raised instead of sending or saving it without them.

    Attributes:
        requested: What was asked for, in order: the file name of each
            attachment copied from another message, then the Files paths.
        kept: The file names of the attachments Mail kept.
    """

    def __init__(self, requested: list[str], kept: list[str]):
        self.requested = requested
        self.kept = kept
        super().__init__(
            f"Mail kept {len(kept)} of {len(requested)} attachment(s); "
            f"dropped: {', '.join(self.dropped) or 'unknown'}"
        )

    @property
    def dropped(self) -> list[str]:
        """Requested paths whose file name is not among the kept ones.

        Best effort: Mail reports file names, not paths, so two requested
        files with the same name are told apart by count only.
        """
        remaining = list(self.kept)
        dropped = []
        for path in self.requested:
            name = path.rstrip("/").rsplit("/", 1)[-1]
            if name in remaining:
                remaining.remove(name)
            else:
                dropped.append(path)
        return dropped


class MailboxNotCachedError(Exception):
    """Mail has never copied this mailbox from IMAP into its cache.

    Raised by :meth:`MailClient.list_messages` with ``sync_if_uncached=False``,
    so the caller can run the initial sync under its own time budget.
    """

    def __init__(self, mailbox_id: int):
        super().__init__(f"Mailbox {mailbox_id} is not cached yet")
        self.mailbox_id = mailbox_id


#: Outcome of :meth:`MailClient.sync_mailbox_changes`.
#:
#: * ``synced`` -- Mail applied what IMAP reported.
#: * ``timed_out`` -- no answer within the time budget. Mail keeps working on
#:   the request; the cache may still be behind.
#: * ``busy`` -- another sync of the mailbox holds its lock (HTTP 409).
#: * ``not_cached`` -- the mailbox has no cache to update yet (HTTP 428).
MailboxSyncResult = Literal["synced", "timed_out", "busy", "not_cached"]


def _is_not_cached_error(error: HTTPStatusError) -> bool:
    """True for Mail's answer to listing a mailbox it has never synced.

    Mail answers 400 with ``MailboxNotCachedException`` in the body. 400 is
    overloaded (bad filter/cursor too), so the exception type decides.
    """
    return (
        error.response.status_code == 400
        and "MailboxNotCachedException" in error.response.text
    )


def is_mailbox_locked_error(error: HTTPStatusError) -> bool:
    """True for Mail's answer while a sync holds the mailbox (HTTP 409).

    Mail refuses to list a locked mailbox at all, even from its cache
    (``MailboxLockedException``).
    """
    return error.response.status_code == 409


async def _wait_while_locked(request: Callable[[], Awaitable[T]], wait: float) -> T:
    """Send *request*, again if the mailbox is locked, for up to *wait* seconds.

    Raises the last 409 when the mailbox stays locked. Never sleeps past the
    end of the wait, so every attempt starts with time left.
    """
    ends_at = time.monotonic() + wait
    pause = _LOCK_RETRY_MIN_SECONDS
    while True:
        try:
            return await request()
        except HTTPStatusError as e:
            if not is_mailbox_locked_error(e) or ends_at - time.monotonic() <= pause:
                raise
        logger.debug("Mailbox locked by another sync; retrying in %.2fs", pause)
        await anyio.sleep(pause)
        pause = min(pause * 2, _LOCK_RETRY_MAX_SECONDS)


def message_attachment(
    mailbox_id: int, uid: int, attachment_id: str, file_name: str | None
) -> dict[str, Any]:
    """A draft attachment copied from a message that is already on IMAP.

    ``AttachmentService::handleForwardedAttachment`` fetches the part
    ``attachment_id`` of message ``uid`` in mailbox ``mailbox_id`` from IMAP and
    stores a copy with the part's own name, MIME type, disposition and
    Content-ID, so the source message may be deleted afterwards. Mail ignores
    ``fileName`` for this type; it is carried so an attachment Mail left out can
    be named (:class:`AttachmentsDroppedError`).

    Args:
        mailbox_id: Database id of the mailbox holding the source message.
        uid: IMAP UID of the source message in that mailbox.
        attachment_id: The attachment's ``id`` from the source message.
        file_name: The attachment's ``fileName`` from the source message.
    """
    spec: dict[str, Any] = {
        "type": "message-attachment",
        "mailboxId": mailbox_id,
        "uid": uid,
        "id": attachment_id,
    }
    if file_name is not None:
        spec["fileName"] = file_name
    return spec


def attachment_names(staged: dict[str, Any]) -> list[str]:
    """File names of the attachments Mail kept on a staged message.

    *staged* is the ``LocalMessage`` a create call returned
    (``LocalMessage::jsonSerialize``, which lists its attachments in every Mail
    version since 4.2). A response without the list counts as no attachments.
    """
    kept = staged.get("attachments")
    return [
        a.get("fileName") or ""
        for a in (kept if isinstance(kept, list) else [])
        if isinstance(a, dict)
    ]


def _to_epoch(token: str, value: str) -> str:
    """Convert one ``start:``/``end:`` value to Unix seconds.

    Mail binds these as ``PARAM_INT`` against ``sent_at`` without validating
    them, so an ISO date reaches the database and fails with a 500 (GH #1876).
    """
    if value.isascii() and value.isdigit():
        return value
    try:
        if len(value) == 10:  # bare YYYY-MM-DD
            day = datetime.combine(date.fromisoformat(value), datetime.min.time(), UTC)
            if token == "end":  # a bare end date includes that whole day
                day += timedelta(days=1, seconds=-1)
            return str(int(day.timestamp()))
        moment = datetime.fromisoformat(value)
    except ValueError:
        raise InvalidSearchFilter(
            f"{token}: expects an ISO date/datetime or Unix seconds, got {value!r}"
        ) from None
    if moment.tzinfo is None:
        moment = moment.replace(tzinfo=UTC)
    return str(int(moment.timestamp()))


def normalize_date_bounds(search_filter: str) -> str:
    """Rewrite ISO ``start:``/``end:`` values in a Mail filter to Unix seconds.

    Naive dates are taken as UTC. Raises ``InvalidSearchFilter`` for an
    unparseable value.
    """
    return _DATE_BOUND.sub(lambda m: f"{m[1]}:{_to_epoch(m[1], m[2])}", search_filter)


def _ocs_response(response: Response) -> Any:
    """Unwrap the OCS envelope from a response and validate the meta status.

    Args:
        response: The httpx2 response object from an OCS endpoint.

    Returns:
        The ``ocs.data`` payload.

    Raises:
        HTTPStatusError: If the OCS meta indicates failure.
        RequestError: If the response is not valid JSON.
    """
    try:
        body = response.json()
    except Exception:
        raise RequestError(
            f"Response is not valid JSON: {response.text[:200]}"
        ) from None

    if not isinstance(body, dict):
        raise RequestError(
            f"Unexpected response format: expected dict, got {type(body).__name__}"
        )

    # These shape checks are not redundant with parse_ocs_envelope: it reports
    # a malformed body as a 500 envelope, whereas this client's contract is to
    # raise RequestError for a body that is not an OCS response at all. Callers
    # distinguish "the server said no" from "that was not OCS", so the checks
    # stay ahead of the shared parser.
    ocs = body.get("ocs")
    if not isinstance(ocs, dict):
        raise RequestError(
            f"Unexpected OCS format: expected dict, got {type(ocs).__name__}"
        )

    # Parsing and failure wording are shared with the other OCS clients; the
    # >= 400 rule and the HTTPStatusError contract stay local, since callers
    # here branch on status_code and a stricter rule would be a behaviour
    # change rather than a refactor.
    envelope = parse_ocs_envelope(body)

    if envelope.status_code >= 400:
        message = describe_ocs_failure(envelope.status_code, envelope.message)
        # Synthesise a Response-like object so callers can check status_code
        synthetic = Response(status_code=envelope.status_code, text=message)
        raise HTTPStatusError(message, request=response.request, response=synthetic)

    return envelope.data


class MailClient(BaseNextcloudClient):
    """Client for the Nextcloud Mail app API.

    Uses a combination of OCS and direct routes to cover the full mail workflow
    (list accounts → browse mailboxes → list messages → read message → send
    reply) with the correct authentication for each endpoint.

    Requests go through :meth:`BaseNextcloudClient._make_request`, which routes
    bare ``/apps/...`` paths through ``_resolve_url`` (prepending ``/index.php``,
    the universal entry point that works without pretty-URL rewriting — issue
    #732), applies 429 retry, tracing, and ``raise_for_status``. ``/ocs/...``
    paths pass through ``_resolve_url`` unchanged.
    """

    # OCS endpoints — work with Basic Auth + OCS‑APIRequest header alone.
    OCS_BASE = "/ocs/v2.php/apps/mail"

    # Direct API endpoints — CSRF-exempt via the OCS-APIRequest header. Written
    # as bare ``/apps/...`` paths (``_resolve_url`` prepends ``/index.php``).
    API_BASE = "/apps/mail/api"

    # Both route families want JSON, so they share this ``Accept``-only set. The
    # OCS-APIRequest header that authenticates the OCS routes and CSRF-exempts
    # the direct ones is not in it: the httpx2 client sends that on every request
    # (``nextcloud_client.http.NEXTCLOUD_DEFAULT_HEADERS``).
    _API_JSON_HEADERS = dict(OCS_REQUEST_HEADERS)

    app_name = "mail"

    # ------------------------------------------------------------------
    # Low‑level request helpers
    # ------------------------------------------------------------------

    async def _ocs_get(self, path: str, params: dict[str, Any] | None = None) -> Any:
        """GET an OCS endpoint and unwrap its envelope.

        Args:
            path: Path relative to :attr:`OCS_BASE` (e.g. ``/message/1``).
            params: Optional query-string parameters.

        Returns:
            The ``ocs.data`` payload (list or dict).
        """
        query: dict[str, Any] = {"format": "json"}
        if params:
            query.update(params)

        response = await self._make_request(
            "GET",
            f"{self.OCS_BASE}{path}",
            params=query,
            headers=self._API_JSON_HEADERS,
        )
        # ``_make_request`` (base) already raised on any non-2xx status; an OCS
        # meta failure arrives as HTTP 200 and is handled by ``_ocs_response``.
        return _ocs_response(response)

    async def _api_get(self, path: str, params: dict[str, Any] | None = None) -> Any:
        """GET a direct API endpoint (CSRF-exempt via the OCS-APIRequest header).

        Args:
            path: Path relative to :attr:`API_BASE` (e.g. ``/accounts``).
            params: Optional query-string parameters.

        Returns:
            The parsed JSON response body.
        """
        response = await self._make_request(
            "GET",
            f"{self.API_BASE}{path}",
            params=params,
            headers=self._API_JSON_HEADERS,
        )
        # ``_make_request`` (base) already raised on any non-2xx status.
        return response.json()

    async def _api_write(
        self, method: str, path: str, json_data: dict[str, Any] | None = None
    ) -> Any:
        """Send a mutating request to a direct API endpoint.

        CSRF-exempt via the OCS-APIRequest header, exactly like the GETs — the
        Mail app's write routes carry no ``@NoCSRFRequired``, so the header is
        what makes them reachable with an app password.

        Args:
            method: ``POST``, ``PUT`` or ``DELETE``.
            path: Path relative to :attr:`API_BASE` (e.g. ``/outbox``).
            json_data: JSON body to send, or ``None`` for a bodyless call.

        Returns:
            The parsed JSON response body, or ``{}`` when there is no body.
        """
        # Only declare a JSON content type when there is actually a body: the
        # tag assign/remove and delete routes take none, and announcing
        # application/json for a bodyless request is misleading.
        headers = dict(self._API_JSON_HEADERS)
        if json_data is not None:
            headers["Content-Type"] = "application/json"

        response = await self._make_request(
            method,
            f"{self.API_BASE}{path}",
            json=json_data,
            headers=headers,
        )
        # ``_make_request`` (base) already raised on any non-2xx status. Several
        # write routes legitimately return an empty body (setFlags returns a
        # bare JSONResponse; the outbox send step can 204), so don't choke
        # trying to JSON-decode nothing.
        return response.json() if response.content else {}

    # ------------------------------------------------------------------
    # Public API methods
    # ------------------------------------------------------------------

    async def list_accounts(self) -> list[dict[str, Any]]:
        """List all configured mail accounts.

        Uses ``GET /index.php/apps/mail/api/accounts`` (direct resource route).

        Returns:
            List of raw account dicts. Mail 5.x keys the address as
            ``emailAddress`` (the server layer maps it onto ``MailAccount.email``
            via the field alias).
        """
        data = await self._api_get("/accounts")
        return data if isinstance(data, list) else []

    async def get_mailboxes(self, account_id: int) -> list[dict[str, Any]]:
        """List mailboxes (folders) for a given account.

        Uses ``GET /index.php/apps/mail/api/mailboxes?accountId=X``.

        Mail 5.x wraps the folders in an account envelope —
        ``{"id", "email", "mailboxes": [...], "delimiter"}`` — so the list is
        nested under ``mailboxes`` rather than returned at the top level.

        Args:
            account_id: The account ID.

        Returns:
            List of mailbox dicts.
        """
        data = await self._api_get("/mailboxes", params={"accountId": account_id})
        if isinstance(data, dict):
            mailboxes = data.get("mailboxes", [])
            return mailboxes if isinstance(mailboxes, list) else []
        # Defensive: tolerate a bare list if a future/older version returns one.
        return data if isinstance(data, list) else []

    async def list_messages(
        self,
        mailbox_id: int,
        *,
        cursor: int | None = None,
        search_filter: str | None = None,
        limit: int = 20,
        view: str | None = None,
        sync_if_uncached: bool = True,
        lock_wait: float = 0,
    ) -> list[dict[str, Any]]:
        """List messages in a mailbox.

        Uses ``GET /index.php/apps/mail/api/messages?mailboxId=X``.

        Args:
            mailbox_id: The mailbox database ID.
            cursor: Pagination cursor (the ``databaseId`` of the last message
                    from the previous page).
            search_filter: Optional search/filter string. ISO ``start:``/
                    ``end:`` values are converted to Unix seconds.
            limit: Max messages to return (clamped to 1‑100).
            view: ``"singleton"`` or ``"threaded"`` (default is threaded).
            sync_if_uncached: Run the initial sync and retry when Mail has never
                cached the mailbox (default). ``False`` raises
                :class:`MailboxNotCachedError` instead.
            lock_wait: Seconds to keep trying while another sync holds the
                mailbox, because Mail does not list it until that is done. By
                default a locked mailbox fails at once, for callers such as
                search that would rather go on without it. Applies to each
                request, including those of the initial sync.

        Returns:
            List of message summary dicts.

        Raises:
            MailboxNotCachedError: The mailbox is not cached and
                ``sync_if_uncached`` is false.
            HTTPStatusError: Mail refused the request, with status 409 if the
                mailbox was still locked after ``lock_wait``.
        """
        params: dict[str, Any] = {
            "mailboxId": mailbox_id,
            "limit": min(max(1, limit), 100),
        }
        if cursor is not None:
            params["cursor"] = cursor
        if search_filter is not None:
            params["filter"] = normalize_date_bounds(search_filter)
        if view is not None:
            params["view"] = view

        async def read() -> Any:
            return await self._api_get("/messages", params=params)

        try:
            data = await _wait_while_locked(read, lock_wait)
        except HTTPStatusError as e:
            # Mail answers 400 (MailboxNotCachedException) for a mailbox it has
            # never synced from IMAP. Background sync only covers INBOX, so
            # subfolders stay uncached until opened in the web UI (GH #1636).
            # Do what the UI does — run the initial sync — and retry once.
            if not _is_not_cached_error(e):
                raise
            if not sync_if_uncached:
                raise MailboxNotCachedError(mailbox_id) from e
            logger.debug("Mailbox %s not cached; running initial sync", mailbox_id)
            await self.sync_mailbox(mailbox_id, lock_wait=lock_wait)
            data = await _wait_while_locked(read, lock_wait)
        return data if isinstance(data, list) else []

    async def sync_mailbox(
        self,
        mailbox_id: int,
        max_rounds: int = 20,
        *,
        deadline: float | None = None,
        lock_wait: float = 0,
    ) -> bool:
        """Run Mail's initial IMAP→DB sync for a mailbox so it can be listed.

        Uses ``POST /index.php/apps/mail/api/mailboxes/{id}/sync`` with
        ``init=true``. A large mailbox is cached in chunks: Mail answers 202
        until the initial sync completes, so repeat until it stops. Mail keeps
        the chunks it has written, so a later call continues where this one
        stopped. While another sync holds the mailbox, a round is repeated
        for as long as the budget allows, or ``lock_wait`` without one.

        Args:
            mailbox_id: The mailbox database ID.
            max_rounds: Upper bound on 202 retries.
            deadline: Optional time budget in seconds for all rounds together.
                Each request is sent with what is left of it as its timeout,
                and no new round starts once it is spent. A request re-sent
                after a connect failure reuses that timeout, so the budget can
                be overrun by a slow connect.
            lock_wait: Seconds each round may wait for a locked mailbox. Only
                used without a ``deadline``.

        Returns:
            True once Mail reports the initial sync complete, False when the
            rounds or the time budget ran out first.

        Raises:
            HTTPStatusError: Mail refused the request. A mailbox that stays
                locked raises (409) only without a ``deadline``.
        """
        if deadline is None:
            return await self._run_initial_sync(mailbox_id, max_rounds, None, lock_wait)
        try:
            return await self._run_initial_sync(
                mailbox_id, max_rounds, time.monotonic() + deadline, lock_wait
            )
        except TimeoutException:
            return False
        except HTTPStatusError as e:
            if not is_mailbox_locked_error(e):
                raise
            return False

    async def _run_initial_sync(
        self,
        mailbox_id: int,
        max_rounds: int,
        ends_at: float | None,
        lock_wait: float,
    ) -> bool:
        """The rounds of :meth:`sync_mailbox`, up to *ends_at* if it is set."""

        async def sync_round() -> Response:
            kwargs: dict[str, Any] = {}
            if ends_at is not None:
                kwargs["timeout"] = ends_at - time.monotonic()
            return await self._make_request(
                "POST",
                f"{self.API_BASE}/mailboxes/{mailbox_id}/sync",
                json={"init": True},
                headers=self._API_JSON_HEADERS,
                **kwargs,
            )

        for _ in range(max_rounds):
            if ends_at is not None:
                lock_wait = ends_at - time.monotonic()
                if lock_wait <= 0:
                    return False
            response = await _wait_while_locked(sync_round, lock_wait)
            if response.status_code != 202:
                return True
        logger.warning(
            "Initial sync of mailbox %s still incomplete after %d rounds",
            mailbox_id,
            max_rounds,
        )
        return False

    async def sync_mailbox_changes(
        self,
        mailbox_id: int,
        known_ids: list[int],
        *,
        deadline: float,
    ) -> MailboxSyncResult:
        """Fetch what changed on IMAP since Mail last looked at a mailbox.

        This is the request the Mail web UI sends when a mailbox is opened:
        ``POST /index.php/apps/mail/api/mailboxes/{id}/sync`` with
        ``init=false`` and the database ids of the messages it shows. Mail
        adds new messages to its cache, and updates or removes the *known*
        ones whose flags changed or that vanished. Messages outside
        ``known_ids`` are left to Mail's background sync. Mail also records
        the call as use of the app, which keeps its background sync of the
        account at the shorter interval.

        Args:
            mailbox_id: The mailbox database ID.
            known_ids: Database ids of the cached messages to check, normally
                the page the caller is about to return.
            deadline: Seconds to wait for Mail's answer. A sync that takes
                longer is not retried; Mail finishes it on its own.

        Returns:
            One of :data:`MailboxSyncResult`.
        """
        try:
            await self._make_request(
                "POST",
                f"{self.API_BASE}/mailboxes/{mailbox_id}/sync",
                json={"ids": known_ids, "init": False},
                headers=self._API_JSON_HEADERS,
                timeout=deadline,
            )
        except TimeoutException:
            return "timed_out"
        except HTTPStatusError as e:
            if is_mailbox_locked_error(e):
                return "busy"
            if e.response.status_code == 428:
                return "not_cached"
            raise
        return "synced"

    async def get_message(self, message_id: int) -> dict[str, Any]:
        """Get a single message with full body content and metadata.

        Uses the OCS route ``GET /ocs/v2.php/apps/mail/message/{id}``
        which works with Basic Auth (App Password).

        Args:
            message_id: The message database ID.

        Returns:
            Full message dict with ``body``, ``attachments``, ``from``, ``to``,
            ``subject``, ``flags``, etc.
        """
        data = await self._ocs_get(f"/message/{message_id}")
        return data if isinstance(data, dict) else {}

    async def get_message_body(self, message_id: int) -> dict[str, Any]:
        """Get a message the way the Mail web UI loads it, with its location.

        Uses the direct route ``GET /index.php/apps/mail/api/messages/{id}/body``
        (``MessagesController::getBody``). The payload is the same
        ``IMAPMessage::getFullMessage`` data as :meth:`get_message`, plus what
        the OCS route leaves out: ``accountId`` and ``mailboxId`` (the
        message's database location) and ``databaseId``. That location is what
        tells a draft (a message in the account's ``draftsMailboxId``) apart
        from any other message.

        Shape notes, from the Mail 5.x source:

        - ``body`` is display-ready, not the stored text: an HTML body is
          sanitized for the web UI (remote images proxied, ``cid:`` references
          rewritten to download URLs), and a plain body has its links turned
          into HTML anchors and the ``-- `` signature split off into
          ``signature``. Use :meth:`get_message_raw` for the stored text.
        - For an HTML message, ``attachments`` holds the regular attachments
          and ``inlineAttachments`` the parts the HTML body embeds. For a plain
          message both are merged into ``attachments``.
        - Mail answers 403 (not 404) for an id it does not know.

        Args:
            message_id: The message database ID.

        Returns:
            The message dict, or ``{}`` if the response is not a JSON object.
        """
        data = await self._api_get(f"/messages/{message_id}/body")
        return data if isinstance(data, dict) else {}

    async def download_attachment(
        self, message_id: int, attachment_id: str
    ) -> tuple[bytes, str, str]:
        """Download an attachment's raw bytes from a message.

        Uses the direct route
        ``GET /index.php/apps/mail/api/messages/{id}/attachment/{id}``
        (CSRF-exempt via the OCS-APIRequest header), which returns the raw file
        bytes. The OCS ``/message/{id}/attachment/{id}`` route is unreliable
        across Mail versions — on some setups it returns HTTP 200 with an empty,
        non-JSON body (GH #989).

        The ``attachment_id`` is URL‑encoded to prevent path traversal.

        Args:
            message_id: The message database ID.
            attachment_id: The attachment ID string.

        Returns:
            ``(content, mime, name)``: the raw bytes, the MIME type without
            parameters (``application/octet-stream`` when the response has
            none), and the file name.
        """
        safe_id = quote(attachment_id, safe="")
        # Binary download: unlike the JSON helpers, don't send
        # ``Accept: application/json`` (mirrors ``DeckClient.get_attachment_file``).
        # The client-wide ``OCS-APIRequest`` header still CSRF-exempts this route.
        response = await self._make_request(
            "GET",
            f"{self.API_BASE}/messages/{message_id}/attachment/{safe_id}",
            max_response_bytes=None,  # Attachment content, not a listing.
        )
        # ``_make_request`` (base) already raised on any non-2xx status.
        ctype = (response.headers.get("content-type", "") or "").split(";")[0].strip()

        # Recover the real filename from the Content-Disposition header (core's
        # DownloadResponse sets ``attachment; filename="..."``); fall back to a
        # synthetic name when the header is absent or has no filename.
        name = (
            self._filename_from_disposition(response.headers.get("content-disposition"))
            or f"attachment_{message_id}_{attachment_id}"
        )

        return response.content, ctype or "application/octet-stream", name

    async def get_attachment(
        self, message_id: int, attachment_id: str
    ) -> dict[str, Any]:
        """Get an attachment's content from a message, base64-encoded.

        See :meth:`download_attachment` for the route and the id encoding.

        Args:
            message_id: The message database ID.
            attachment_id: The attachment ID string.

        Returns:
            Attachment dict with keys ``name``, ``mime``, ``size``, ``content``.
            ``content`` is the raw attachment bytes base64-encoded.
        """
        raw, mime, name = await self.download_attachment(message_id, attachment_id)
        return {
            "name": name,
            "mime": mime,
            "size": len(raw),
            "content": base64.b64encode(raw).decode("ascii"),
        }

    @staticmethod
    def _filename_from_disposition(header: str | None) -> str | None:
        """Extract the filename from a Content-Disposition header, if present.

        Uses ``email.message.Message`` so quoted and RFC 2231-encoded filenames
        are handled without the deprecated ``cgi`` module. Returns ``None`` when
        the header is missing or carries no filename.
        """
        if not header:
            return None
        msg = Message()
        msg["content-disposition"] = header
        return msg.get_filename()

    @staticmethod
    def _local_message_payload(
        account_id: int,
        to: list[dict[str, str]],
        subject: str,
        body: str,
        is_html: bool,
        *,
        cc: list[dict[str, str]] | None,
        bcc: list[dict[str, str]] | None,
        in_reply_to: str | None = None,
        ai_generated: bool = False,
        attachment_paths: list[str] | None = None,
        copied_attachments: list[dict[str, Any]] | None = None,
    ) -> dict[str, Any]:
        """Build the request body shared by ``POST /api/outbox`` and ``POST /api/drafts``.

        Both routes create a Mail ``LocalMessage`` and take the same parameters
        (``OutboxController::create`` / ``DraftsController::create``), so one
        builder keeps the two from drifting apart. ``bodyPlain``/``bodyHtml``
        exist since Mail 4.2.0; earlier versions took a single ``body``.
        ``isAiGenerated`` exists since Mail 5.12.0 and is sent only for drafts
        (``ai_generated``), so the outbox body stays as it was.

        ``attachment_paths`` become ``{"type": "cloud", "fileName": path}``
        entries, which Mail resolves against the user's own files
        (``AttachmentService::handleCloudAttachment``). Mail silently drops an
        entry whose path does not resolve to a readable file, so callers must
        check the paths first if a missing attachment matters.
        ``copied_attachments`` are :func:`message_attachment` entries, passed
        for drafts only.

        ``draftId`` is deliberately never sent. On create it triggers Mail's
        ``DeleteDraftListener``, which flags the given message's UID as deleted
        *in the account's Drafts mailbox* without checking that the message
        lives there, and does so at create time, before the new draft has
        reached IMAP. Replacing a draft is done by deleting the old message
        after the new one is safely stored instead.
        """
        payload: dict[str, Any] = {
            "accountId": account_id,
            "subject": subject,
            "isHtml": is_html,
            "smimeSign": False,
            "smimeEncrypt": False,
            "to": to,
        }
        if is_html:
            payload["bodyHtml"] = body
        else:
            payload["bodyPlain"] = body
        if cc:
            payload["cc"] = cc
        if bcc:
            payload["bcc"] = bcc
        if in_reply_to:
            payload["inReplyToMessageId"] = in_reply_to
        if ai_generated:
            payload["isAiGenerated"] = True
        attachments = [
            *(copied_attachments or []),
            *({"type": "cloud", "fileName": path} for path in attachment_paths or []),
        ]
        if attachments:
            payload["attachments"] = attachments
        return payload

    async def send_message(
        self,
        account_id: int,
        to: list[dict[str, str]],
        subject: str,
        body: str,
        is_html: bool = False,
        cc: list[dict[str, str]] | None = None,
        bcc: list[dict[str, str]] | None = None,
        references: str | None = None,
        attachment_paths: list[str] | None = None,
    ) -> dict[str, Any]:
        """Send an email via the Mail 5.x outbox API.

        Mail 5.x uses a two-step outbox flow (both CSRF-exempt via the
        OCS-APIRequest header):
        1. POST ``/api/outbox`` to stage the message
        2. POST ``/api/outbox/{id}`` to send it

        The ``From:`` identity is derived by the Mail app from ``account_id``
        (``OutboxController::create`` has no from/email field), so it is not
        sent here.

        Args:
            account_id: The mail account ID to send from.
            to: List of recipients ``[{"label": "...", "email": "..."}]``.
            subject: Subject line.
            body: Message body (plain text or HTML depending on ``is_html``).
            is_html: Whether ``body`` contains HTML.
            cc: Optional CC recipients (same format as ``to``).
            bcc: Optional BCC recipients (same format as ``to``).
            references: Optional RFC 2822 ``Message-ID`` for reply threading.

        Returns:
            The response dict from the send step.

        Raises:
            AttachmentsDroppedError: Mail kept fewer attachments than
                requested. The staged message is discarded and not sent.
        """
        create_data = self._local_message_payload(
            account_id,
            to,
            subject,
            body,
            is_html,
            cc=cc,
            bcc=bcc,
            in_reply_to=references,
            attachment_paths=attachment_paths,
        )

        create_result = await self._api_write("POST", "/outbox", json_data=create_data)
        outbox_id = create_result.get("data", {}).get("id")
        if not outbox_id:
            # Raise (don't return an error dict) so the server tool's
            # ``except RequestError`` surfaces it — otherwise the discarded
            # return value would let the tool report success on a covert failure.
            raise RequestError(
                f"Outbox create returned no id; response: {create_result!r}"
            )

        try:
            self._check_kept_attachments(create_result["data"], attachment_paths)
        except AttachmentsDroppedError:
            await self._discard_staged_outbox(outbox_id)
            raise

        send_result = await self._api_write(
            "POST", f"/outbox/{outbox_id}", json_data={}
        )

        return {
            "success": True,
            "message": "Message sent successfully",
            "outbox_id": outbox_id,
            "response": send_result,
        }

    @staticmethod
    def _check_kept_attachments(
        staged: dict[str, Any],
        attachment_paths: list[str] | None,
        copied_attachments: list[dict[str, Any]] | None = None,
    ) -> None:
        """Raise :class:`AttachmentsDroppedError` if Mail kept fewer files.

        *staged* is the ``LocalMessage`` the create call returned. Its
        attachment count (:func:`attachment_names`) is compared with
        everything requested: the attachments copied from another message
        plus the Files paths.
        """
        # Mail names a copied part without a file name "unknown"
        # (``AttachmentService::handleForwardedAttachment``).
        requested = [
            *(a.get("fileName") or "unknown" for a in copied_attachments or []),
            *(attachment_paths or []),
        ]
        kept = attachment_names(staged)
        if len(kept) < len(requested):
            raise AttachmentsDroppedError(requested, kept)

    async def _discard_staged_outbox(self, outbox_id: int) -> None:
        """Best-effort removal of a staged outbox message that must not be sent.

        Uses ``DELETE /index.php/apps/mail/api/outbox/{id}``
        (``OutboxController::destroy``). Fail-open like
        :meth:`_discard_staged_draft`: the reason it is discarded is what the
        caller needs to see, so a cleanup failure is logged, not raised. A
        message left behind is not sent on its own: the outbox only sends
        messages with a send time, and this one was staged without one.
        """
        try:
            await self._api_write("DELETE", f"/outbox/{outbox_id}")
        except (HTTPStatusError, RequestError) as e:
            logger.warning(
                "Could not discard staged outbox message %s: %s", outbox_id, e
            )

    async def create_draft(
        self,
        account_id: int,
        to: list[dict[str, str]],
        subject: str,
        body: str,
        is_html: bool = False,
        cc: list[dict[str, str]] | None = None,
        bcc: list[dict[str, str]] | None = None,
        attachment_paths: list[str] | None = None,
        copied_attachments: list[dict[str, Any]] | None = None,
    ) -> dict[str, Any]:
        """Stage a draft in the Mail app's database. Never sends anything.

        Uses ``POST /index.php/apps/mail/api/drafts`` (``DraftsController::create``,
        Mail 2.2.0+), which answers 201 with the new ``LocalMessage`` wrapped in
        ``data``. At this point the draft exists only in Nextcloud's database;
        no mail client, including the Mail web UI, lists it until
        :meth:`move_draft_to_imap` writes it to the account's Drafts mailbox.

        No reply reference is sent. Mail would store ``inReplyToMessageId`` on
        the local record, but writing the draft to IMAP does not turn it into
        ``In-Reply-To``/``References`` headers, so the move drops it.

        The draft is always marked as AI-generated (``isAiGenerated``): every
        draft this client writes comes from an agent. Mail 5.12+ writes an
        ``X-AI-Generated: 1`` header into the IMAP draft and shows the marker,
        which the person sending can remove. Older versions ignore the field.

        Attachments are copied into Mail's own attachment storage while the
        draft is staged, so the move writes them into the IMAP draft. Mail
        silently leaves out an attachment it cannot read; compare the returned
        ``attachments`` with what was asked for, as :meth:`save_draft` does.

        Args:
            account_id: The mail account the draft belongs to.
            to: Recipients ``[{"label": "...", "email": "..."}]`` (may be empty).
            subject: Subject line.
            body: Message body (plain text or HTML depending on ``is_html``).
            is_html: Whether ``body`` contains HTML.
            cc: Optional CC recipients (same format as ``to``).
            bcc: Optional BCC recipients (same format as ``to``).
            attachment_paths: Optional Nextcloud file paths to attach (see
                :meth:`send_message`).
            copied_attachments: Optional attachments copied from a message on
                IMAP, built with :func:`message_attachment`.

        Returns:
            The staged ``LocalMessage`` dict (``id``, ``accountId``, ``subject``,
            ``attachments``, ...).

        Raises:
            RequestError: If the response carries no numeric draft id.
        """
        payload = self._local_message_payload(
            account_id,
            to,
            subject,
            body,
            is_html,
            cc=cc,
            bcc=bcc,
            ai_generated=True,
            attachment_paths=attachment_paths,
            copied_attachments=copied_attachments,
        )
        result = await self._api_write("POST", "/drafts", json_data=payload)
        draft = result.get("data") if isinstance(result, dict) else None
        if not isinstance(draft, dict) or not isinstance(draft.get("id"), int):
            # Raise rather than return, for the same reason as send_message: the
            # caller would otherwise go on to move a draft that does not exist.
            raise RequestError(f"Draft create returned no id; response: {result!r}")
        return draft

    async def move_draft_to_imap(self, draft_id: int) -> dict[str, Any]:
        """Write a staged draft to the account's IMAP Drafts mailbox.

        Uses ``POST /index.php/apps/mail/api/drafts/move/{id}`` (Mail 3.3.0+),
        bodyless, answering 202. Nothing is sent, even though the controller
        calls ``DraftsService::sendMessage``: Mail APPENDs the message to the
        Drafts mailbox with the ``\\Draft`` flag. An account without a Drafts
        mailbox gets one named ``Drafts`` created on the spot.

        On success Mail deletes the local record, so ``draft_id`` is stale
        afterwards: update, delete and a second move all answer 404. On failure
        Mail keeps the record but marks it ``failed``, which also excludes it
        from Mail's own background move (``DraftsJob``).

        Args:
            draft_id: The staged draft's id from :meth:`create_draft`.

        Returns:
            The response body, ``{"status": "success", "data": "Message moved to IMAP"}``.
        """
        return await self._api_write("POST", f"/drafts/move/{draft_id}")

    async def delete_local_draft(self, draft_id: int) -> None:
        """Delete a draft that is still staged in the Mail app's database.

        Uses ``DELETE /index.php/apps/mail/api/drafts/{id}``. This only reaches
        the local record: it never touches IMAP, and it answers 404 once
        :meth:`move_draft_to_imap` has succeeded.

        Args:
            draft_id: The staged draft's id from :meth:`create_draft`.
        """
        await self._api_write("DELETE", f"/drafts/{draft_id}")

    async def save_draft(
        self,
        account_id: int,
        to: list[dict[str, str]],
        subject: str,
        body: str,
        is_html: bool = False,
        cc: list[dict[str, str]] | None = None,
        bcc: list[dict[str, str]] | None = None,
        attachment_paths: list[str] | None = None,
        copied_attachments: list[dict[str, Any]] | None = None,
    ) -> dict[str, Any]:
        """Save a draft to the account's IMAP Drafts mailbox without sending it.

        The same two steps the Mail web UI takes when its composer closes:
        :meth:`create_draft` stages the draft, :meth:`move_draft_to_imap`
        writes it to IMAP. Neither step sends anything.

        If the move fails, the staged record is deleted before the error is
        re-raised. Mail would keep it marked ``failed``, and since nothing lists
        local drafts and the background move skips failed ones, it would be
        orphaned in the database.

        Args:
            account_id: The mail account the draft belongs to.
            to: Recipients ``[{"label": "...", "email": "..."}]`` (may be empty).
            subject: Subject line.
            body: Message body (plain text or HTML depending on ``is_html``).
            is_html: Whether ``body`` contains HTML.
            cc: Optional CC recipients (same format as ``to``).
            bcc: Optional BCC recipients (same format as ``to``).
            attachment_paths: Optional Nextcloud file paths to attach (see
                :meth:`send_message`).
            copied_attachments: Optional attachments copied from a message on
                IMAP, built with :func:`message_attachment`.

        Returns:
            ``{"draft", "response"}``: the staged ``LocalMessage`` dict, and the
            move step's response body. The staged record's ``id`` is stale once
            the move succeeds, since Mail deletes the record; its
            ``attachments`` (see :func:`attachment_names`) are what the IMAP
            draft carries.

        Raises:
            AttachmentsDroppedError: Mail kept fewer attachments than
                requested. The staged draft is discarded, not moved.
        """
        draft = await self.create_draft(
            account_id,
            to,
            subject,
            body,
            is_html=is_html,
            cc=cc,
            bcc=bcc,
            attachment_paths=attachment_paths,
            copied_attachments=copied_attachments,
        )
        draft_id = draft["id"]
        try:
            self._check_kept_attachments(draft, attachment_paths, copied_attachments)
        except AttachmentsDroppedError:
            await self._discard_staged_draft(draft_id)
            raise
        try:
            move_result = await self.move_draft_to_imap(draft_id)
        except (HTTPStatusError, RequestError):
            await self._discard_staged_draft(draft_id)
            raise
        return {"draft": draft, "response": move_result}

    async def _discard_staged_draft(self, draft_id: int) -> None:
        """Best-effort removal of a staged draft that must not reach IMAP.

        Called after the move failed, or before it when Mail dropped an
        attachment. Fail-open on purpose: the original error is what the caller
        needs to see, so a cleanup failure is logged instead of replacing it. A
        404 after a failed move usually means the move did complete and only
        its response was lost.
        """
        try:
            await self.delete_local_draft(draft_id)
        except (HTTPStatusError, RequestError) as e:
            logger.warning(
                "Could not discard staged mail draft %s: %s",
                draft_id,
                e,
            )

    async def set_flags(self, message_id: int, flags: dict[str, bool]) -> None:
        """Set IMAP flags on a message.

        Uses ``PUT /index.php/apps/mail/api/messages/{id}/flags``. Note the body
        shape: a *map* of flag name → bool, not a list of ``\\Seen``-style IMAP
        flag names. Only the keys passed are touched; omitted flags are left
        alone.

        System flags (always applied): ``seen``, ``answered``, ``flagged``,
        ``deleted``, ``draft``, ``recent``. Any other key is treated as a custom
        IMAP keyword (e.g. ``$junk``) and is silently ignored by the server
        unless the mailbox advertises it in ``PERMANENTFLAGS``.

        Args:
            message_id: The message database ID.
            flags: Flag name → desired state.
        """
        await self._api_write(
            "PUT", f"/messages/{message_id}/flags", json_data={"flags": flags}
        )

    async def ensure_tag(
        self, display_name: str, color: str = DEFAULT_TAG_COLOR
    ) -> dict[str, Any]:
        """Create a mail tag, or return the existing one with that name.

        Uses ``POST /index.php/apps/mail/api/tags``, which is idempotent:
        ``MailManager::createTag`` derives the IMAP label from the display name
        and returns the existing row when one matches. That matters because the
        Mail app exposes **no** tag-listing route — this is the only way to
        resolve a tag's per-user database ID.

        Display names are normalised into the IMAP label as
        ``'$' + lowercase(name with spaces as underscores)``, so ``"AI Index"``,
        ``"ai index"`` and ``"ai_index"`` all resolve to the same tag.

        Args:
            display_name: Tag display name (max 128 characters).
            color: Hex colour used only when the tag is created.

        Returns:
            The tag dict — ``{"id", "displayName", "imapLabel", "color", ...}``.
            Note this route returns the bare tag, *not* wrapped in ``data`` the
            way the outbox routes are.
        """
        tag = await self._api_write(
            "POST", "/tags", json_data={"displayName": display_name, "color": color}
        )
        # Both callers depend on these: the id addresses the tag in a ``tags:``
        # listing filter, the imapLabel addresses it in the assign/remove routes.
        # Fail loudly here rather than KeyError-ing at the use site.
        if not isinstance(tag, dict) or "id" not in tag or "imapLabel" not in tag:
            raise RequestError(
                f"Tag create returned an unusable tag for {display_name!r}: {tag!r}"
            )
        return tag

    async def set_tag(self, message_id: int, imap_label: str) -> None:
        """Assign an existing tag to a message.

        Uses ``PUT /index.php/apps/mail/api/messages/{id}/tags/{imapLabel}``.
        The label must already exist for this user (see :meth:`ensure_tag`); the
        server answers 403 for an unknown one.

        Args:
            message_id: The message database ID.
            imap_label: The tag's ``imapLabel`` (e.g. ``$vector_index``).
        """
        await self._api_write(
            "PUT", f"/messages/{message_id}/tags/{quote(imap_label, safe='')}"
        )

    async def remove_tag(self, message_id: int, imap_label: str) -> None:
        """Remove a tag from a message.

        Uses ``DELETE /index.php/apps/mail/api/messages/{id}/tags/{imapLabel}``.

        Args:
            message_id: The message database ID.
            imap_label: The tag's ``imapLabel``.
        """
        await self._api_write(
            "DELETE", f"/messages/{message_id}/tags/{quote(imap_label, safe='')}"
        )

    async def move_message(self, message_id: int, destination_mailbox_id: int) -> None:
        """Move a message to another mailbox.

        Uses ``POST /index.php/apps/mail/api/messages/{id}/move``.

        Args:
            message_id: The message database ID.
            destination_mailbox_id: Target mailbox database ID.
        """
        await self._api_write(
            "POST",
            f"/messages/{message_id}/move",
            json_data={"destFolderId": destination_mailbox_id},
        )

    async def get_message_location(self, message_id: int) -> dict[str, int | None]:
        """Look up which account and mailbox a message is cached in.

        Uses ``GET /index.php/apps/mail/api/messages/{id}/body``. The OCS
        route :meth:`get_message` uses does not return ``mailboxId`` or
        ``accountId``; this one does (Mail 5.13 and 6.x). An unknown id
        raises ``HTTPStatusError`` (the Mail app answers 403).

        Args:
            message_id: The message database ID.

        Returns:
            ``{"account_id": ..., "mailbox_id": ...}``; a value is ``None``
            when the response leaves it out.
        """
        data = await self._api_get(f"/messages/{message_id}/body")
        if not isinstance(data, dict):
            data = {}
        return {
            "account_id": data.get("accountId"),
            "mailbox_id": data.get("mailboxId"),
        }

    async def delete_message(self, message_id: int) -> None:
        """Delete a message.

        Uses ``DELETE /index.php/apps/mail/api/messages/{id}``. The Mail app
        moves it to the account's trash mailbox, or expunges it outright when
        the message is already in trash. A ``DELETE`` on a message in Trash
        therefore destroys it for good; on Mail 6.x the id stays valid after
        the first trashing, so a repeated call expunges.

        Args:
            message_id: The message database ID.
        """
        await self._api_write("DELETE", f"/messages/{message_id}")

    async def get_message_raw(self, message_id: int) -> str | None:
        """Get the raw RFC 2822 source of a message.

        Uses the OCS route ``GET /ocs/v2.php/apps/mail/message/{id}/raw``.

        Args:
            message_id: The message database ID.

        Returns:
            The raw email source string, or ``None`` if not found.
        """
        data = await self._ocs_get(f"/message/{message_id}/raw")
        return data if isinstance(data, str) else None
