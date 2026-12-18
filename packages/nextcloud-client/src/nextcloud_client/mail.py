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
from collections import Counter
from datetime import UTC, date, datetime, timedelta
from email.message import Message
from pathlib import PurePosixPath
from typing import Any, Literal
from urllib.parse import quote

from httpx2 import HTTPStatusError, RequestError, Response, TimeoutException

from .base import BaseNextcloudClient
from .ocs import (
    OCS_REQUEST_HEADERS,
    describe_ocs_failure,
    parse_ocs_envelope,
)

logger = logging.getLogger(__name__)

# Nextcloud's primary blue. Shared with the nc_mail_create_tag tool so the two
# defaults cannot drift into creating differently-coloured tags for the same
# nominal "default".
DEFAULT_TAG_COLOR = "#0082c9"

_DATE_BOUND = re.compile(r"(?<!\S)(start|end):(\S+)")


class InvalidSearchFilter(ValueError):
    """A Mail search filter the client refuses to send."""


class DraftAttachmentsMissing(Exception):
    """The Mail app staged a draft (or an outbox message) without some of the
    attachments asked for.

    ``DraftsController::create`` never reports a Files attachment it could not
    read: ``AttachmentService::handleCloudAttachment`` returns ``null`` for a
    path that does not exist, is a folder, or is a share without download
    permission, and the draft is staged without it. :meth:`MailClient.save_draft`
    raises this instead of moving such a draft, after deleting the staged
    record (best effort), so nothing reaches the Drafts mailbox.

    Attributes:
        missing: The requested attachments that are not on the staged draft:
            the Files path for a Files attachment, the file name for one copied
            from an existing message.
    """

    def __init__(self, missing: list[str]) -> None:
        self.missing = missing
        super().__init__(f"Attachments missing from the staged draft: {missing!r}")


def cloud_attachment(path: str) -> dict[str, str]:
    """A draft attachment taken from the user's Nextcloud Files.

    Mail treats every attachment type it does not know as a Files attachment
    (the web UI sends ``"cloud"``), resolving ``fileName`` against the user's
    Files root (``/Documents/report.pdf``). The attachment keeps the file's own
    name.

    Args:
        path: The file's path relative to the user's Files root.
    """
    return {"type": "cloud", "fileName": path}


def message_attachment(
    mailbox_id: int, uid: int, attachment_id: str, file_name: str | None
) -> dict[str, Any]:
    """A draft attachment copied from a message that is already on IMAP.

    ``AttachmentService::handleForwardedAttachment`` fetches the part
    ``attachment_id`` of message ``uid`` in mailbox ``mailbox_id`` from IMAP and
    stores a copy with the part's own name, MIME type, disposition and
    Content-ID, so the source message may be deleted afterwards. Mail ignores
    ``fileName`` for this type; it is carried so the staged draft can be
    checked against what was asked for (:func:`missing_attachments`).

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


def _expected_attachment_name(spec: dict[str, Any]) -> str:
    """The name Mail gives the attachment built from ``spec``.

    A Files attachment is named after the file (``File::getName``), so the
    basename of the requested path. A copied IMAP part keeps its own name, or
    ``unknown`` when it has none (``handleForwardedAttachment``).
    """
    name = spec.get("fileName")
    if spec.get("type") == "message-attachment":
        return name if isinstance(name, str) and name else "unknown"
    return PurePosixPath(name).name if isinstance(name, str) else ""


def attachment_names(draft: dict[str, Any]) -> list[str]:
    """File names of the attachments on a staged draft (``LocalMessage``).

    ``DraftsService::saveMessage`` puts the stored ``LocalAttachment`` rows
    (``{"id", "type": "local", "fileName", ...}``) on the returned message. An
    entry without a string ``fileName`` is skipped rather than guessed at.
    """
    attachments = draft.get("attachments")
    if not isinstance(attachments, list):
        return []
    return [
        a["fileName"]
        for a in attachments
        if isinstance(a, dict) and isinstance(a.get("fileName"), str)
    ]


def missing_attachments(
    requested: list[dict[str, Any]], draft: dict[str, Any]
) -> list[str]:
    """Requested attachments that the staged ``draft`` does not carry.

    Matched by name as a multiset, so two requested files of the same name need
    two attachments of that name. A response without an ``attachments`` list
    counts as carrying none: Mail drops unreadable files without a word, so an
    unverifiable draft is treated as incomplete rather than trusted.

    Returns:
        For each attachment not found, the requested Files path (Files
        attachments) or file name (copied IMAP parts), in request order.
    """
    available = Counter(attachment_names(draft))
    missing: list[str] = []
    for spec in requested:
        name = _expected_attachment_name(spec)
        if available[name] > 0:
            available[name] -= 1
        else:
            label = spec.get("fileName")
            missing.append(label if isinstance(label, str) and label else name)
    return missing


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

        Returns:
            List of message summary dicts.

        Raises:
            MailboxNotCachedError: The mailbox is not cached and
                ``sync_if_uncached`` is false.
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

        try:
            data = await self._api_get("/messages", params=params)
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
            await self.sync_mailbox(mailbox_id)
            data = await self._api_get("/messages", params=params)
        return data if isinstance(data, list) else []

    async def sync_mailbox(
        self,
        mailbox_id: int,
        max_rounds: int = 20,
        *,
        deadline: float | None = None,
    ) -> bool:
        """Run Mail's initial IMAP→DB sync for a mailbox so it can be listed.

        Uses ``POST /index.php/apps/mail/api/mailboxes/{id}/sync`` with
        ``init=true``. A large mailbox is cached in chunks: Mail answers 202
        until the initial sync completes, so repeat until it stops. Mail keeps
        the chunks it has written, so a later call continues where this one
        stopped.

        Args:
            mailbox_id: The mailbox database ID.
            max_rounds: Upper bound on 202 retries.
            deadline: Optional time budget in seconds for all rounds together.
                Each request is sent with what is left of it as its timeout,
                and no new round starts once it is spent. A request re-sent
                after a connect failure reuses that timeout, so the budget can
                be overrun by a slow connect.

        Returns:
            True once Mail reports the initial sync complete, False when the
            rounds or the time budget ran out first.
        """
        ends_at = None if deadline is None else time.monotonic() + deadline
        for _ in range(max_rounds):
            kwargs: dict[str, Any] = {}
            if ends_at is not None:
                remaining = ends_at - time.monotonic()
                if remaining <= 0:
                    return False
                kwargs["timeout"] = remaining
            try:
                response = await self._make_request(
                    "POST",
                    f"{self.API_BASE}/mailboxes/{mailbox_id}/sync",
                    json={"init": True},
                    headers=self._API_JSON_HEADERS,
                    **kwargs,
                )
            except TimeoutException:
                if ends_at is None:
                    raise
                return False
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
            if e.response.status_code == 409:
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
        attachments: list[dict[str, Any]] | None = None,
    ) -> dict[str, Any]:
        """Build the request body shared by ``POST /api/outbox`` and ``POST /api/drafts``.

        Both routes create a Mail ``LocalMessage`` and take the same parameters
        (``OutboxController::create`` / ``DraftsController::create``), so one
        builder keeps the two from drifting apart. ``bodyPlain``/``bodyHtml``
        exist since Mail 4.2.0; earlier versions took a single ``body``.
        ``isAiGenerated`` exists since Mail 5.12.0 and is sent only for drafts
        (``ai_generated``), so the outbox body stays as it was. ``attachments``
        is only passed for drafts too (see :func:`cloud_attachment` and
        :func:`message_attachment` for the entry shapes).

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
        attachments: list[dict[str, Any]] | None = None,
    ) -> dict[str, Any]:
        """Send an email via the Mail 5.x outbox API.

        Mail 5.x uses a two-step outbox flow (both CSRF-exempt via the
        OCS-APIRequest header):
        1. POST ``/api/outbox`` to stage the message
        2. POST ``/api/outbox/{id}`` to send it

        The ``From:`` identity is derived by the Mail app from ``account_id``
        (``OutboxController::create`` has no from/email field), so it is not
        sent here.

        Mail silently leaves out an attachment it cannot read, so with
        ``attachments`` the staged message is checked first: when one is
        missing, the staged message is removed again and
        :class:`DraftAttachmentsMissing` raised, and nothing is sent. A send
        that Mail answers with an error is removed from the outbox as well, so
        Mail's background job does not retry it later behind the caller's back.

        Args:
            account_id: The mail account ID to send from.
            to: List of recipients ``[{"label": "...", "email": "..."}]``.
            subject: Subject line.
            body: Message body (plain text or HTML depending on ``is_html``).
            is_html: Whether ``body`` contains HTML.
            cc: Optional CC recipients (same format as ``to``).
            bcc: Optional BCC recipients (same format as ``to``).
            references: Optional RFC 2822 ``Message-ID`` for reply threading.
            attachments: Optional attachment entries, built with
                :func:`cloud_attachment` or :func:`message_attachment`.

        Returns:
            The response dict from the send step.

        Raises:
            DraftAttachmentsMissing: Mail could not attach every attachment.
        """
        staged = await self.stage_outbox_message(
            account_id,
            to,
            subject,
            body,
            is_html,
            cc=cc,
            bcc=bcc,
            attachments=attachments,
            in_reply_to=references,
        )
        outbox_id: int = staged["id"]
        if attachments:
            missing = missing_attachments(attachments, staged)
            if missing:
                await self._discard_outbox_message(outbox_id)
                raise DraftAttachmentsMissing(missing)
        try:
            await self.send_outbox_message(outbox_id)
        except HTTPStatusError:
            # Mail answered: the message was not sent and sits in the outbox.
            await self._discard_outbox_message(outbox_id)
            raise
        return {
            "success": True,
            "message": "Message sent successfully",
            "outbox_id": outbox_id,
            "attachments": attachment_names(staged),
        }

    async def _discard_outbox_message(self, outbox_id: int) -> None:
        """Remove a staged outbox message, logging instead of raising."""
        try:
            await self.delete_outbox_message(outbox_id)
        except (HTTPStatusError, RequestError) as e:
            logger.warning("Could not remove outbox message %s: %s", outbox_id, e)

    async def stage_outbox_message(
        self,
        account_id: int,
        to: list[dict[str, str]],
        subject: str,
        body: str,
        is_html: bool,
        *,
        cc: list[dict[str, str]] | None = None,
        bcc: list[dict[str, str]] | None = None,
        attachments: list[dict[str, Any]] | None = None,
        in_reply_to: str | None = None,
    ) -> dict[str, Any]:
        """Stage a message in the Mail app's outbox. Does not send it yet.

        Uses ``POST /index.php/apps/mail/api/outbox`` (``OutboxController::create``).
        The message is sent by :meth:`send_outbox_message`, or removed again by
        :meth:`delete_outbox_message`. Attachments are copied into Mail's own
        storage here, so the returned ``LocalMessage`` lists the ones Mail could
        read; compare it with what was asked for (:func:`missing_attachments`).
        ``in_reply_to`` is the RFC 2822 ``Message-ID`` of the message replied
        to; Mail writes ``In-Reply-To`` and ``References`` from it when sending.

        Returns:
            The staged ``LocalMessage`` dict (``id``, ``attachments``, ...).

        Raises:
            RequestError: If the response carries no numeric outbox id.
        """
        payload = self._local_message_payload(
            account_id,
            to,
            subject,
            body,
            is_html,
            cc=cc,
            bcc=bcc,
            in_reply_to=in_reply_to,
            attachments=attachments,
        )
        result = await self._api_write("POST", "/outbox", json_data=payload)
        staged = result.get("data") if isinstance(result, dict) else None
        if not isinstance(staged, dict) or not isinstance(staged.get("id"), int):
            raise RequestError(f"Outbox create returned no id; response: {result!r}")
        return staged

    async def send_outbox_message(self, outbox_id: int) -> None:
        """Send a staged outbox message now.

        Uses ``POST /index.php/apps/mail/api/outbox/{id}``. Mail answers 202 when
        the message went out and 500 when sending failed; a failed message stays
        in the outbox, where Mail's background job would retry it later, so a
        caller that gives up should :meth:`delete_outbox_message` it.
        """
        await self._api_write("POST", f"/outbox/{outbox_id}", json_data={})

    async def delete_outbox_message(self, outbox_id: int) -> None:
        """Remove a staged outbox message without sending it.

        Uses ``DELETE /index.php/apps/mail/api/outbox/{id}``.
        """
        await self._api_write("DELETE", f"/outbox/{outbox_id}")

    async def create_draft(
        self,
        account_id: int,
        to: list[dict[str, str]],
        subject: str,
        body: str,
        is_html: bool = False,
        cc: list[dict[str, str]] | None = None,
        bcc: list[dict[str, str]] | None = None,
        attachments: list[dict[str, Any]] | None = None,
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
        silently leaves out a Files attachment it cannot read; compare the
        returned ``attachments`` with what was asked for
        (:func:`missing_attachments`), as :meth:`save_draft` does.

        Args:
            account_id: The mail account the draft belongs to.
            to: Recipients ``[{"label": "...", "email": "..."}]`` (may be empty).
            subject: Subject line.
            body: Message body (plain text or HTML depending on ``is_html``).
            is_html: Whether ``body`` contains HTML.
            cc: Optional CC recipients (same format as ``to``).
            bcc: Optional BCC recipients (same format as ``to``).
            attachments: Optional attachment entries, built with
                :func:`cloud_attachment` or :func:`message_attachment`.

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
            attachments=attachments,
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
        attachments: list[dict[str, Any]] | None = None,
    ) -> dict[str, Any]:
        """Save a draft to the account's IMAP Drafts mailbox without sending it.

        The same two steps the Mail web UI takes when its composer closes:
        :meth:`create_draft` stages the draft, :meth:`move_draft_to_imap`
        writes it to IMAP. Neither step sends anything.

        If the move fails, the staged record is deleted before the error is
        re-raised. Mail would keep it marked ``failed``, and since nothing lists
        local drafts and the background move skips failed ones, it would be
        orphaned in the database.

        With ``attachments``, the staged draft is checked before the move: if
        Mail left any out (it drops unreadable Files attachments silently), the
        staged record is deleted and :class:`DraftAttachmentsMissing` raised,
        so an incomplete draft never reaches the Drafts mailbox.

        Args:
            account_id: The mail account the draft belongs to.
            to: Recipients ``[{"label": "...", "email": "..."}]`` (may be empty).
            subject: Subject line.
            body: Message body (plain text or HTML depending on ``is_html``).
            is_html: Whether ``body`` contains HTML.
            cc: Optional CC recipients (same format as ``to``).
            bcc: Optional BCC recipients (same format as ``to``).
            attachments: Optional attachment entries, built with
                :func:`cloud_attachment` or :func:`message_attachment`.

        Returns:
            ``{"draft", "response"}``: the staged ``LocalMessage`` dict, and the
            move step's response body. The staged record's ``id`` is stale once
            the move succeeds, since Mail deletes the record; its
            ``attachments`` (see :func:`attachment_names`) are what the IMAP
            draft carries.

        Raises:
            DraftAttachmentsMissing: If the staged draft lacks a requested
                attachment. Nothing was written to IMAP.
        """
        draft = await self.create_draft(
            account_id,
            to,
            subject,
            body,
            is_html=is_html,
            cc=cc,
            bcc=bcc,
            attachments=attachments,
        )
        draft_id = draft["id"]
        if attachments:
            missing = missing_attachments(attachments, draft)
            if missing:
                await self._discard_staged_draft(draft_id)
                raise DraftAttachmentsMissing(missing)
        try:
            move_result = await self.move_draft_to_imap(draft_id)
        except (HTTPStatusError, RequestError):
            await self._discard_staged_draft(draft_id)
            raise
        return {"draft": draft, "response": move_result}

    async def _discard_staged_draft(self, draft_id: int) -> None:
        """Best-effort removal of a staged draft that must not reach IMAP.

        Called after a failed move, or when the staged draft lacks requested
        attachments. Fail-open on purpose: the original error is what the
        caller needs to see, so a cleanup failure is logged instead of
        replacing it. After a failed move, a 404 here usually means the move
        did complete and only its response was lost.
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

    async def delete_message(self, message_id: int) -> None:
        """Delete a message.

        Uses ``DELETE /index.php/apps/mail/api/messages/{id}``. The Mail app
        moves it to the account's trash mailbox, or expunges it outright when
        the message is already in trash.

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
