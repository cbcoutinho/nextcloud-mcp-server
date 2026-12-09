"""MCP tools for Nextcloud Mail app (read, send, drafts, flags, tags, move, delete)."""

import email
import email.policy
import html
import logging
import mimetypes
import re
from collections.abc import Awaitable, Callable, Generator
from contextlib import contextmanager
from email.message import EmailMessage
from typing import Annotated, Any

from httpx2 import HTTPStatusError, RequestError
from mcp.server.mcpserver import Context, MCPServer
from mcp.shared.exceptions import MCPError
from mcp.types import CallToolResult, ToolAnnotations
from nextcloud_client import NextcloudClient
from nextcloud_client.mail import (
    DEFAULT_TAG_COLOR,
    DraftAttachmentsMissing,
    InvalidSearchFilter,
    MailboxNotCachedError,
    attachment_names,
    cloud_attachment,
    message_attachment,
)
from pydantic import Field

from nextcloud_mcp_server.auth import require_scopes
from nextcloud_mcp_server.context import get_client
from nextcloud_mcp_server.models.mail import (
    GetAttachmentResponse,
    GetMessageResponse,
    GetMessageSourceResponse,
    ListAccountsResponse,
    ListMailboxesResponse,
    ListMessagesResponse,
    ListSyncStatus,
    MailAccount,
    MailActionResponse,
    MailMailbox,
    MailMessage,
    MailMessageSummary,
    MailRecipient,
    MailTag,
    MailTagResponse,
    SaveDraftResponse,
    SendDraftResponse,
    SendMessageResponse,
    UpdateDraftResponse,
    ViewMailAttachmentResponse,
)
from nextcloud_mcp_server.observability.metrics import instrument_tool
from nextcloud_mcp_server.utils.image_view import (
    DEFAULT_MAX_SIZE,
    MAX_SIZE,
    ImageError,
    PreparedImage,
    image_tool_result,
    prepare_image_in_thread,
)

logger = logging.getLogger(__name__)

# Recipient parameters are typed as an array, so the tool schema advertises one.
# Callers written against the old string signature keep working: for any
# annotation other than ``str``, the SDK's ``pre_parse_json`` decodes a JSON
# string argument before validation. A malformed list, an entry without an
# address, or a list encoded twice fails that validation with an error naming
# the parameter, before any request reaches the Mail app.
Recipients = list[MailRecipient]

# A file in the user's Nextcloud Files, by its path from the Files root
# ("/Documents/report.pdf"), as the draft tools take attachments.
FilesPaths = list[Annotated[str, Field(min_length=1)]]

# How long nc_mail_list_messages waits for Mail to fetch a mailbox's changes
# from IMAP before it answers from the cache. Long enough for an ordinary
# mailbox, short enough that a slow IMAP server does not stall the agent.
SYNC_TIMEOUT_SECONDS = 5.0
# The same with force_sync=true: for the first load of a large mailbox.
FORCE_SYNC_TIMEOUT_SECONDS = 120.0


@contextmanager
def _mail_errors(action: str) -> Generator[None]:
    """Map client transport errors onto ``MCPError`` with a consistent message.

    Args:
        action: Present-participle description used in the message, e.g.
            ``"setting flags on message 42"``.
    """
    try:
        yield
    except RequestError as e:
        raise MCPError(code=-1, message=f"Network error {action}: {str(e)}") from e
    except HTTPStatusError as e:
        raise MCPError(
            code=-1, message=f"Failed {action}: HTTP {e.response.status_code}"
        ) from e


# Hard cap on inlined attachment content. The Mail attachment endpoint returns
# the full attachment body (base64-encoded) in the response, which then has to
# fit in the host LLM's context window; replace anything larger with a sentinel
# so a 20 MB design file can't blow up the MCP response. Callers can still see
# the real size via the message's attachment list.
#
# NOTE: the cap is deliberately measured against the *base64-encoded* string —
# that encoded footprint (~1.33x the raw file) is exactly what lands in the MCP
# response, which is the thing we're bounding. Sizing off the raw byte count
# would let a correspondingly larger payload through into the response.
MAX_ATTACHMENT_CONTENT_BYTES = 5 * 1024 * 1024


def _cap_attachment_content(content: str | None) -> str | None:
    """Replace oversized attachment content with a size sentinel.

    Measures the UTF-8 byte length of the (base64-encoded) content — i.e. the
    footprint that actually lands in the MCP response / LLM context — not the
    raw file size or character count. Non-string content is returned unchanged.
    """
    if not isinstance(content, str):
        return content
    content_bytes = len(content.encode("utf-8"))
    if content_bytes > MAX_ATTACHMENT_CONTENT_BYTES:
        return (
            f"[attachment too large to inline: {content_bytes} bytes "
            f"(> {MAX_ATTACHMENT_CONTENT_BYTES})]"
        )
    return content


_HTML_TAG = re.compile(r"</?[a-zA-Z][^>]*>")
_BLOCK_END = re.compile(r"(?i)<br\s*/?>|</(?:p|div|li|tr|h[1-6])\s*>")
_SIG_SEPARATOR = re.compile(r"-- ?\r?\n")
# shortcut: matches the <a href="..."> form Mail's editor writes, with plain
# link text; other forms lose the URL (text kept). Linear, no backtracking.
_LINK = re.compile(r'(?i)<a href="([^"]*)"[^>]*>([^<]*)</a>')


def _looks_like_html(text: str) -> bool:
    """Whether ``text`` contains an actual tag.

    Stricter than the Mail composer's ``detect()`` (any ``>``), so a plain
    ``a > b`` or a ``> quoted`` line stays plain text. Used for signatures
    instead of ``signatureMode``: Mail's settings UI never writes that field,
    so it stays 0 (plain) even for the HTML it saves.
    """
    return _HTML_TAG.search(text) is not None


def _plain_to_html(text: str) -> str:
    return html.escape(text.replace("\r\n", "\n")).replace("\n", "<br>")


def _link_to_text(m: re.Match[str]) -> str:
    href, label = m[1], m[2]
    return label if label.strip() == href else f"{label} ({href})"


def _html_to_text(text: str) -> str:
    # shortcut: list bullets and other formatting are dropped; use a real
    # converter if that matters. markdownify is an optional extra, so not here.
    text = _LINK.sub(_link_to_text, text)
    text = _HTML_TAG.sub("", _BLOCK_END.sub("\n", text))
    return re.sub(r"\n{3,}", "\n\n", html.unescape(text)).strip()


def _append_signature(body: str, is_html: bool, signature: str) -> str:
    """Append ``signature`` to ``body``, converted to the body's format.

    Mirrors the Mail composer: the RFC 3676 ``-- `` separator goes only into
    plain-text bodies; an HTML body gets the signature without one.
    """
    sig_html = _looks_like_html(signature)
    if is_html:
        if not sig_html:
            signature = _plain_to_html(signature)
        # The <br> keeps the signature off the body's last line when the body
        # does not end in a block element; an extra blank line is harmless.
        return f'{body}<br><div class="signature">{signature}</div>'
    if sig_html:
        signature = _html_to_text(signature)
    # Some users store the separator in the signature itself; don't double it.
    if not _SIG_SEPARATOR.match(signature):
        signature = f"-- \n{signature}"
    return f"{body}\n\n{signature}"


async def _compose_body(
    client: NextcloudClient,
    account_id: int,
    body: str,
    is_html: bool | None,
    include_signature: bool,
) -> tuple[str, bool]:
    """Resolve the body format and signature the Mail composer would apply.

    ``is_html=None`` follows the account's ``editorMode`` (``richtext`` is
    HTML); a plain-text body is then converted, so its line breaks survive.
    An account the listing does not return falls back to plain text without
    a signature. A failed listing raises rather than falling back, so a mail
    never goes out silently missing the signature the user configured.
    """
    if is_html is not None and not include_signature:
        return body, is_html
    account = await _find_account(client, account_id)
    return _format_for_account(account, account_id, body, is_html, include_signature)


def _format_for_account(
    account: dict[str, Any] | None,
    account_id: int,
    body: str,
    is_html: bool | None,
    include_signature: bool,
) -> tuple[str, bool]:
    """:func:`_compose_body` for an account already fetched (``None``: not listed)."""
    if account is None:
        # Mail rejects an unknown account on the write itself; this only picks
        # the defaults the request goes out with.
        logger.warning(
            "Mail account %s not in the account list; using plain text, no signature",
            account_id,
        )
        account = {}
    if is_html is None:
        is_html = account.get("editorMode") == "richtext"
        if is_html and not _looks_like_html(body):
            body = _plain_to_html(body)
    signature = _account_signature(account)
    if include_signature and signature:
        body = _append_signature(body, is_html, signature)
    return body, is_html


async def _find_account(
    client: NextcloudClient, account_id: int
) -> dict[str, Any] | None:
    """The account dict from ``/api/accounts`` with ``account_id``, if listed."""
    return next(
        (a for a in await client.mail.list_accounts() if a.get("id") == account_id),
        None,
    )


def _account_signature(account: dict[str, Any]) -> str:
    """The account's signature, stripped, or ``""`` when it has none."""
    signature = account.get("signature")
    return signature.strip() if isinstance(signature, str) else ""


def _drafts_mailbox_id(account: dict[str, Any] | None) -> int | None:
    """The account's Drafts mailbox id (``draftsMailboxId``), if it has one.

    ``None`` both for an account without a Drafts mailbox yet (Mail creates
    one on the first draft save) and for a value that is not an integer.
    """
    value = account.get("draftsMailboxId") if account else None
    return value if isinstance(value, int) and not isinstance(value, bool) else None


def _int_field(data: dict[str, Any], key: str) -> int | None:
    """``data[key]`` if it is an integer (not a bool), else ``None``."""
    value = data.get(key)
    return value if isinstance(value, int) and not isinstance(value, bool) else None


# How many of the newest messages in the Drafts mailbox are compared to find a
# draft just saved (the listing maximum). The new draft carries the newest
# Date header, so on Mail's default newest-first listing it is on this page.
_DRAFT_LOOKUP_LIMIT = 100

# Sync rounds the lookup waits for a Drafts mailbox Mail is still caching
# (sync_mailbox's own default is 20).
_DRAFT_SYNC_ROUNDS = 2

# Appended to a response when the new draft's id is unknown.
_FIND_IT_YOURSELF = (
    "Find it in the Drafts mailbox (nc_mail_list_mailboxes, then "
    "nc_mail_list_messages)."
)


class _NewDraftLookup:
    """Best-effort identification of the draft a save writes to IMAP.

    The Mail app returns no id for it: the move to IMAP deletes the staged
    record, and the IMAP copy only gets a database id once Mail syncs the
    Drafts mailbox. So the ids of the Drafts messages with the draft's subject
    are recorded before the save (:meth:`snapshot`), the mailbox is synced
    after it, and the one id that appeared is the new draft (:meth:`resolve`).

    Conservative by design: anything but exactly one new message with that
    subject yields no id. That covers a draft another client saved meanwhile,
    a Drafts mailbox Mail had not synced before the save (older drafts with
    the subject then show up as "new" too), and a listing that may have
    missed the draft. A failed request yields no id either, never an error:
    the draft is saved at that point, and the save must not be reported as
    failed.
    """

    def __init__(
        self,
        client: NextcloudClient,
        account_id: int,
        subject: str,
        drafts_mailbox_id: int | None = None,
    ) -> None:
        self._client = client
        self._account_id = account_id
        self._subject = subject.strip()
        self._mailbox_id = drafts_mailbox_id
        self._before: set[int] = set()

    async def snapshot(self) -> None:
        """Record the Drafts messages that already carry the subject.

        Fail-open: without the record, :meth:`resolve` still accepts a match
        when it is the only draft with the subject in the listing, so the
        lookup degrades to "unknown" rather than to a wrong id.
        """
        try:
            if self._mailbox_id is None:
                self._mailbox_id = _drafts_mailbox_id(
                    await _find_account(self._client, self._account_id)
                )
            if self._mailbox_id is not None:
                self._before = await self._ids_with_subject(self._mailbox_id) or set()
        except (HTTPStatusError, RequestError, ValueError) as e:
            logger.warning(
                "Could not list drafts of account %s before saving: %s",
                self._account_id,
                e,
            )

    async def resolve(self, exclude: int | None = None) -> tuple[int | None, str]:
        """The new draft's id, or ``None`` and the reason it is unknown.

        Args:
            exclude: A message id that is not the new draft even if it looks
                like one (the draft being replaced).
        """
        try:
            if self._mailbox_id is None:
                # The move creates a Drafts mailbox for an account without one.
                self._mailbox_id = _drafts_mailbox_id(
                    await _find_account(self._client, self._account_id)
                )
            if self._mailbox_id is None:
                return None, "the account reports no Drafts mailbox"
            # Few rounds: a Drafts mailbox still in its first sync is the
            # rare case, and an unlisted draft only leaves its id unknown.
            await self._client.mail.sync_mailbox(
                self._mailbox_id, max_rounds=_DRAFT_SYNC_ROUNDS
            )
            listed = await self._ids_with_subject(self._mailbox_id)
        except (HTTPStatusError, RequestError, ValueError) as e:
            # Fail-open: the draft is already saved; only its id is unknown.
            # ValueError covers a response body that is not JSON.
            logger.warning(
                "Could not look up the new draft of account %s: %s",
                self._account_id,
                e,
            )
            return None, f"looking it up failed ({e})"
        if listed is None:
            return None, "the Drafts listing is sorted oldest first and full"
        candidates = listed - self._before - {exclude}
        if len(candidates) == 1:
            return candidates.pop(), ""
        if not candidates:
            return None, "it is not in the Drafts mailbox listing yet"
        return (
            None,
            f"{len(candidates)} new drafts in the Drafts mailbox share its subject",
        )

    async def _ids_with_subject(self, mailbox_id: int) -> set[int] | None:
        """Ids of the listed Drafts messages whose subject matches.

        ``None`` when the listing may not contain the newest drafts: Mail sorts
        by the user's ``sort-order`` preference, so a full page in oldest-first
        order says nothing about the newest messages.
        """
        listing = await self._client.mail.list_messages(
            mailbox_id, limit=_DRAFT_LOOKUP_LIMIT, view="singleton"
        )
        messages = [m for m in listing if isinstance(m, dict)]
        dates = [d for m in messages if (d := _int_field(m, "dateInt")) is not None]
        if len(messages) >= _DRAFT_LOOKUP_LIMIT and dates and dates[0] < dates[-1]:
            return None
        return {
            message_id
            for m in messages
            if (message_id := _int_field(m, "databaseId")) is not None
            and str(m.get("subject") or "").strip() == self._subject
        }


@require_scopes("mail.read")
@instrument_tool
async def nc_mail_list_accounts(ctx: Context) -> ListAccountsResponse:
    """List the user's configured mail accounts (requires mail.read scope)."""
    client = await get_client(ctx)
    try:
        accounts_data = await client.mail.list_accounts()
        accounts = [MailAccount(**a) for a in accounts_data]
        return ListAccountsResponse(results=accounts, total_count=len(accounts))
    except RequestError as e:
        raise MCPError(code=-1, message=f"Network error listing accounts: {str(e)}")
    except HTTPStatusError as e:
        raise MCPError(
            code=-1,
            message=f"Failed to list accounts: {e.response.status_code}",
        )


@require_scopes("mail.read")
@instrument_tool
async def nc_mail_list_mailboxes(
    account_id: int, ctx: Context
) -> ListMailboxesResponse:
    """List the mailboxes (folders) of a mail account (requires mail.read scope).

    Args:
        account_id: Account ID (from nc_mail_list_accounts)

    Returns:
        ListMailboxesResponse with mailboxes. Use a mailbox's ``database_id``
        with nc_mail_list_messages.
    """
    client = await get_client(ctx)
    try:
        mailboxes_data = await client.mail.get_mailboxes(account_id)
        mailboxes = [MailMailbox(**m) for m in mailboxes_data]
        return ListMailboxesResponse(results=mailboxes, total_count=len(mailboxes))
    except RequestError as e:
        raise MCPError(code=-1, message=f"Network error listing mailboxes: {str(e)}")
    except HTTPStatusError as e:
        raise MCPError(
            code=-1,
            message=f"Failed to list mailboxes: {e.response.status_code}",
        )


@require_scopes("mail.read")
@instrument_tool
async def nc_mail_list_messages(
    mailbox_id: int,
    ctx: Context,
    cursor: int | None = None,
    search_filter: str | None = None,
    limit: int = 20,
    sync: bool = True,
    force_sync: bool = False,
) -> ListMessagesResponse:
    """List message envelopes in a mailbox, newest first (requires mail.read scope).

    Reads envelope metadata from Nextcloud Mail's cache. Does not fetch
    bodies. Use nc_mail_get_message to fetch a full body.

    Mail fills its cache from IMAP in the background, for INBOX and the
    mailboxes set to sync in the background, and only every 15 minutes to
    6 hours. So before the first page is read, this tool asks Mail to fetch
    the mailbox's changes from IMAP, as the Mail web UI does when a mailbox
    is opened: new messages appear, and messages of the page that were
    deleted or changed elsewhere are updated. ``sync_status`` in the answer
    says how that went:

    * ``synced`` -- the results are current.
    * ``initial_sync`` -- the mailbox had no cache yet and was loaded now.
    * ``timed_out`` / ``busy`` / ``failed`` -- Mail did not finish in time,
      another sync was running, or the sync failed. The results come from the cache and may be behind,
      ``notice`` says what to do.
    * ``skipped`` -- ``sync`` was false, or a later page was read (only the
      first page syncs, so paging stays consistent).

    A mailbox Mail has never cached has no results to fall back on. If its
    first load does not finish in time, the call fails with an error saying
    so instead of returning an empty list. Call again with
    ``force_sync=true`` to wait longer. Mail keeps what it loaded, so a
    retry continues where the last one stopped.

    Args:
        mailbox_id: Numeric mailbox id (``database_id`` from nc_mail_list_mailboxes)
        cursor: Pagination cursor from a prior page
        search_filter: Optional filter query — space-separated ``token:value``
            terms, ANDed together. Supported tokens:

            * ``is:``/``not:`` — ``read``, ``unread``, ``starred``,
              ``answered``, ``important``
            * ``from:``, ``to:``, ``cc:``, ``bcc:`` — substring match on the
              address or display name
            * ``subject:``, ``body:`` — substring match (``body:`` searches
              IMAP server-side and is slower)
            * ``tags:`` — comma-separated tag *database ids* (not names,
              get one from nc_mail_create_tag)
            * ``start:``, ``end:`` — sent-date bounds, as an ISO date or
              datetime (``2026-11-01``, ``2026-11-01T09:00+01:00``), or Unix
              seconds. Without an offset the time is taken as UTC. A bare
              ``end:`` date includes that whole day.
            * ``flags:`` — comma-separated ``read``/``unread``/``starred``/
              ``answered``/``important``/``attachments``
            * ``match:anyof`` — OR the from/to/cc/bcc/subject/body terms
              instead of ANDing them

            Example: ``is:unread from:alice subject:invoice``
        limit: Max messages to return (1-100, default 20)
        sync: Fetch the mailbox's changes from IMAP before reading the first
            page (default true, waits up to 5 seconds). False reads the cache
            only.
        force_sync: Wait up to 120 seconds instead, for the first load of a
            large mailbox or after ``timed_out``. Implies ``sync``.

    Returns:
        ListMessagesResponse with message summaries. ``has_more`` is a
        heuristic (true when exactly ``limit`` messages were returned), so it
        can be a false positive when a mailbox holds exactly ``limit``
        messages. Page with ``cursor`` and stop on an empty result.
    """
    client = await get_client(ctx)
    # Clamp to the same window the client/OCS API enforce so the has_more
    # heuristic compares against the limit actually applied (a caller passing
    # limit<=0 otherwise gets a misleading count).
    effective_limit = min(max(1, limit), 100)
    budget = FORCE_SYNC_TIMEOUT_SECONDS if force_sync else SYNC_TIMEOUT_SECONDS

    async def read_page(*, sync_if_uncached: bool) -> list[dict]:
        return await client.mail.list_messages(
            mailbox_id,
            cursor=cursor,
            search_filter=search_filter,
            limit=effective_limit,
            sync_if_uncached=sync_if_uncached,
        )

    sync_status: ListSyncStatus = "skipped"
    notice: str | None = None
    try:
        if cursor is not None or not (sync or force_sync):
            messages_data = await read_page(sync_if_uncached=True)
            if cursor is not None and force_sync:
                notice = (
                    "force_sync applies to the first page only; later pages "
                    "read the cache the first page synced."
                )
        else:
            messages_data, sync_status, notice = await _read_first_page_synced(
                client, mailbox_id, read_page, budget, force_sync
            )
        messages = [MailMessageSummary(**m) for m in messages_data]
        return ListMessagesResponse(
            results=messages,
            total_count=len(messages),
            has_more=len(messages) == effective_limit,
            sync_status=sync_status,
            notice=notice,
        )
    except MailboxNotCachedError as e:
        # The mailbox was cached a moment ago and is gone from the cache now
        # (reset by Mail). Rare; report it like a failed first load.
        raise MCPError(
            code=-1, message=_not_cached_message(mailbox_id, budget, force_sync)
        ) from e
    except InvalidSearchFilter as e:
        raise MCPError(code=-1, message=f"Invalid search_filter: {e}") from e
    except RequestError as e:
        raise MCPError(code=-1, message=f"Network error listing messages: {str(e)}")
    except HTTPStatusError as e:
        raise MCPError(
            code=-1,
            message=f"Failed to list messages: {e.response.status_code}",
        )


async def _read_first_page_synced(
    client: NextcloudClient,
    mailbox_id: int,
    read_page: Callable[..., Awaitable[list[dict]]],
    budget: float,
    force_sync: bool,
) -> tuple[list[dict], ListSyncStatus, str | None]:
    """Read the first page after asking Mail to fetch the mailbox's changes.

    Returns the page, its ``sync_status`` and ``notice``.
    """
    try:
        messages_data = await read_page(sync_if_uncached=False)
    except MailboxNotCachedError:
        if not await client.mail.sync_mailbox(mailbox_id, deadline=budget):
            raise MCPError(
                code=-1,
                message=_not_cached_message(mailbox_id, budget, force_sync),
            ) from None
        return await read_page(sync_if_uncached=False), "initial_sync", None

    known_ids = [
        m["databaseId"] for m in messages_data if isinstance(m.get("databaseId"), int)
    ]
    result = await _sync_changes(client, mailbox_id, known_ids, budget)
    if result == "synced":
        return await read_page(sync_if_uncached=False), "synced", None
    sync_status, notice = _stale_notice(result, budget, force_sync)
    return messages_data, sync_status, notice


async def _sync_changes(
    client: NextcloudClient, mailbox_id: int, known_ids: list[int], budget: float
) -> str:
    """``sync_mailbox_changes``, with any failure reported as ``"failed"``."""
    try:
        return await client.mail.sync_mailbox_changes(
            mailbox_id, known_ids, deadline=budget
        )
    except (HTTPStatusError, RequestError):
        # The cached page is still an answer: a failed sync (IMAP unreachable,
        # Mail 5xx) must not turn it into an error.
        logger.warning(
            "Sync of mailbox %s failed; answering from the cache",
            mailbox_id,
            exc_info=True,
        )
        return "failed"


def _not_cached_message(mailbox_id: int, budget: float, force_sync: bool) -> str:
    """The error for a mailbox whose first load did not finish in time."""
    retry = (
        "Call again later; Mail keeps what it loaded and continues from there."
        if force_sync
        else "Call again with force_sync=true to wait up to "
        f"{FORCE_SYNC_TIMEOUT_SECONDS:.0f} seconds; Mail keeps what it loaded "
        "and continues from there."
    )
    return (
        f"Mailbox {mailbox_id} has no cached messages yet, and loading it from "
        f"IMAP did not finish within {budget:.0f} seconds, so there is nothing "
        f"to list. This is not an empty mailbox. {retry}"
    )


def _stale_notice(
    result: str, budget: float, force_sync: bool
) -> tuple[ListSyncStatus, str]:
    """``sync_status`` and ``notice`` for results served from a stale cache."""
    if result == "failed":
        return (
            "failed",
            "Mail could not fetch changes from IMAP, so these results come "
            "from its cache and may miss recent changes. Call again later.",
        )
    if result == "busy":
        return (
            "busy",
            "Another sync of this mailbox was running, so these results come "
            "from Mail's cache and may miss the latest changes. Call again in "
            "a moment for current results.",
        )
    # "timed_out", or "not_cached": listing found a cache and the sync did
    # not, because Mail reset the mailbox in between. Either way, what was
    # listed is all there is for now.
    hint = (
        "Call again later."
        if force_sync
        else "Call again, or with force_sync=true to wait up to "
        f"{FORCE_SYNC_TIMEOUT_SECONDS:.0f} seconds."
    )
    return (
        "timed_out",
        f"Mail did not finish fetching changes from IMAP within {budget:.0f} "
        "seconds, so these results come from its cache and may miss recent "
        f"changes. Mail continues in the background. {hint}",
    )


@require_scopes("mail.read")
@instrument_tool
async def nc_mail_get_message(message_id: int, ctx: Context) -> GetMessageResponse:
    """Get a single mail message with its full body (requires mail.read scope).

    The Mail app fetches the body from IMAP server-side.

    Args:
        message_id: Numeric message id (``database_id`` from nc_mail_list_messages)

    Returns:
        GetMessageResponse with the full message including body and attachments.
        Fetch an attachment with nc_mail_get_attachment, or look at an image
        one with nc_mail_view_attachment. Attachments with ``id: null`` are
        inline body parts and cannot be fetched by either (both require a
        string id).
    """
    client = await get_client(ctx)
    try:
        message_data = await client.mail.get_message(message_id)
        # An empty payload (OCS data=null with a 200 meta) would make
        # MailMessage(**{}) raise an uncaught ValidationError; treat it as
        # not-found instead.
        if not message_data:
            raise MCPError(code=-1, message=f"Message {message_id} not found")
        message = MailMessage(**message_data)
        return GetMessageResponse(message=message)
    except RequestError as e:
        raise MCPError(
            code=-1,
            message=f"Network error getting message {message_id}: {str(e)}",
        )
    except HTTPStatusError as e:
        if e.response.status_code == 404:
            raise MCPError(code=-1, message=f"Message {message_id} not found")
        raise MCPError(
            code=-1,
            message=f"Failed to get message {message_id}: {e.response.status_code}",
        )


@require_scopes("mail.send")
@instrument_tool
async def nc_mail_send_message(
    account_id: int,
    to: Recipients,
    subject: str,
    body: str,
    ctx: Context,
    is_html: bool | None = None,
    cc: Recipients | None = None,
    bcc: Recipients | None = None,
    references: str | None = None,
    include_signature: bool = True,
    attachments: FilesPaths | None = None,
) -> SendMessageResponse:
    """Send an email through a configured Nextcloud Mail account (requires mail.send scope).

    The ``From:`` identity is derived by the Mail app from ``account_id``.
    Recipients are arrays of ``{"label": "...", "email": "..."}`` objects
    (``label`` is optional). Example for ``to``::

        [{"label": "John Doe", "email": "john@example.com"}]

    Args:
        account_id: Mail account ID to send from (from nc_mail_list_accounts)
        to: Array of To recipients (``[]`` when sending only to cc/bcc)
        subject: Email subject
        body: Email body without a signature (plain text unless is_html
            is true)
        is_html: Whether body contains HTML. Omit to follow the account's
            editor mode (see nc_mail_list_accounts), as the Mail app does.
            Pass false for plain text that contains literal tags like <div>.
        cc: Optional array of CC recipients
        bcc: Optional array of BCC recipients. At least one recipient is
            needed across to, cc and bcc.
        references: Optional RFC 2822 Message-ID for reply threading
        include_signature: Append the account's signature, converted to the
            body format, as the Mail app does (default true). No-op when the
            account has none.
        attachments: Optional Nextcloud Files paths to attach, from the Files
            root (e.g. ``["/Documents/offer.pdf"]``), as for
            nc_mail_save_draft. Mail silently leaves out a file it cannot
            read, so the staged message is checked first: if any attachment
            is missing, nothing is sent and the call fails naming it.

    Returns:
        SendMessageResponse with success status, optional message and the
        names of the attachments sent
    """
    to_list = _recipient_dicts(to)
    cc_list = _recipient_dicts(cc)
    bcc_list = _recipient_dicts(bcc)
    if not (to_list or cc_list or bcc_list):
        raise MCPError(
            code=-1,
            message="No recipients: to, cc and bcc are all empty. Nothing was sent.",
        )

    client = await get_client(ctx)
    try:
        body, is_html = await _compose_body(
            client, account_id, body, is_html, include_signature
        )
        result = await client.mail.send_message(
            account_id=account_id,
            to=to_list,
            subject=subject,
            body=body,
            is_html=is_html,
            cc=cc_list or None,
            bcc=bcc_list or None,
            references=references or None,
            attachments=[cloud_attachment(path) for path in attachments or []] or None,
        )
        return SendMessageResponse(
            success=True,
            message="Message sent successfully",
            attachments=list(result.get("attachments") or [])
            if isinstance(result, dict)
            else [],
        )
    except DraftAttachmentsMissing as e:
        raise MCPError(
            code=-1,
            message="The Mail app could not attach "
            + ", ".join(repr(m) for m in e.missing)
            + ": a Files path must name an existing file you may download. "
            "Nothing was sent.",
        ) from e
    except RequestError as e:
        raise MCPError(code=-1, message=f"Network error sending message: {str(e)}")
    except HTTPStatusError as e:
        raise MCPError(
            code=-1,
            message=f"Failed to send message: {e.response.status_code} "
            f"{e.response.text[:500]}",
        )


def _recipient_dicts(recipients: list[MailRecipient] | None) -> list[dict[str, str]]:
    """Turn validated recipients into the ``{"email", "label"?}`` dicts Mail takes.

    ``label`` is left out when empty, so the Mail app falls back to the address
    itself. Validation (shape, required ``email``) has already run in the SDK.
    """
    return [
        {"email": r.email, "label": r.label} if r.label else {"email": r.email}
        for r in recipients or []
    ]


def _missing_attachments_error(missing: list[str], *, replacing: bool) -> MCPError:
    """The error for a draft Mail staged without some requested attachments."""
    unchanged = "The old draft is unchanged. " if replacing else ""
    return MCPError(
        code=-1,
        message="The Mail app could not attach "
        + ", ".join(repr(m) for m in missing)
        + ": a Files path must name an existing file you may download (Mail "
        "leaves out any other without an error). The draft was discarded, not "
        f"saved. {unchanged}Nothing was sent.",
    )


def _move_confirmation(result: dict[str, Any]) -> str | None:
    """The Mail app's confirmation from a ``save_draft`` result, if any.

    Mail 3.3-6.0 answer the move with {"status", "data": "Message moved to
    IMAP"}. The confirmation is informational only, so an unexpected shape
    leaves it empty rather than failing a save that already succeeded.
    """
    move_response = result.get("response")
    move_result = move_response.get("data") if isinstance(move_response, dict) else None
    return move_result if isinstance(move_result, str) else None


def _saved_attachment_names(result: dict[str, Any]) -> list[str]:
    """Attachment names on the staged draft of a ``save_draft`` result."""
    draft = result.get("draft")
    return attachment_names(draft) if isinstance(draft, dict) else []


@require_scopes("mail.draft")
@instrument_tool
async def nc_mail_save_draft(
    account_id: int,
    to: Recipients,
    subject: str,
    body: str,
    ctx: Context,
    is_html: bool | None = None,
    cc: Recipients | None = None,
    bcc: Recipients | None = None,
    include_signature: bool = True,
    attachments: FilesPaths | None = None,
) -> SaveDraftResponse:
    """Save an email as a draft WITHOUT sending it (requires mail.draft scope).

    Nothing is delivered to anyone. The draft is written to the account's
    Drafts mailbox (created as "Drafts" if the account has none), where the
    user can review, edit and send it from Nextcloud Mail or any other mail
    client. Use this to prepare a message, for example a reply, that a person
    sends themselves.

    The ``From:`` identity is derived by the Mail app from ``account_id``.
    Recipients are arrays of ``{"label": "...", "email": "..."}`` objects
    (``label`` is optional), as for nc_mail_send_message. Example for ``to``::

        [{"label": "John Doe", "email": "john@example.com"}]

    To draft a reply, set the subject (e.g. "Re: <original subject>") and the
    recipients yourself. There is no reply-reference parameter: the Mail app
    does not keep In-Reply-To/References on drafts it writes to the Drafts
    mailbox, so a reply sent from the draft is not linked to the original
    message by those headers.

    Every call saves a new draft. To revise a saved draft, pass its
    ``message_id`` to nc_mail_update_draft.

    Files from the user's Nextcloud Files can be attached by path. The Mail
    app silently leaves out a path that is not a file the user may download,
    so the draft is checked: if any requested file is missing from it, the
    draft is discarded and the call fails naming the files.

    To find the new draft's id, the Drafts mailbox is listed before the save
    and synced and listed again after it (a few extra requests). If the
    draft cannot be identified with certainty, ``message_id`` is null and
    ``message`` says why. The draft is saved either way.

    The draft is marked as AI-generated, which Nextcloud Mail (5.12 and
    later) shows when the draft is opened. The person sending it can remove
    the marker.

    Args:
        account_id: Mail account ID to save the draft in (from nc_mail_list_accounts)
        to: Array of To recipients (``[]`` for none yet)
        subject: Email subject
        body: Email body without a signature (plain text unless is_html
            is true)
        is_html: Whether body contains HTML. Omit to follow the account's
            editor mode (see nc_mail_list_accounts), as the Mail app does.
            Pass false for plain text that contains literal tags like <div>.
        cc: Optional array of CC recipients
        bcc: Optional array of BCC recipients
        include_signature: Append the account's signature, converted to the
            body format, as the Mail app does (default true). No-op when the
            account has none.
        attachments: Optional array of Nextcloud Files paths to attach, from
            the Files root (e.g. ``["/Documents/offer.pdf"]``). Each file is
            attached under its own name.

    Returns:
        SaveDraftResponse confirming the draft was saved, with the names of
        its attachments and, when it could be identified, its ``message_id``
        in the Drafts mailbox.
    """
    to_list = _recipient_dicts(to)
    cc_list = _recipient_dicts(cc)
    bcc_list = _recipient_dicts(bcc)
    attachment_specs = [cloud_attachment(path) for path in attachments or []]

    client = await get_client(ctx)
    try:
        # One account fetch serves both the body format and the draft lookup.
        account = await _find_account(client, account_id)
        body, is_html = _format_for_account(
            account, account_id, body, is_html, include_signature
        )
        lookup = _NewDraftLookup(
            client, account_id, subject, _drafts_mailbox_id(account)
        )
        await lookup.snapshot()
        result = await client.mail.save_draft(
            account_id=account_id,
            to=to_list,
            subject=subject,
            body=body,
            is_html=is_html,
            cc=cc_list or None,
            bcc=bcc_list or None,
            attachments=attachment_specs or None,
        )
    except DraftAttachmentsMissing as e:
        raise _missing_attachments_error(e.missing, replacing=False) from e
    except RequestError as e:
        raise MCPError(
            code=-1, message=f"Network error saving draft: {e}. Nothing was sent."
        ) from e
    except HTTPStatusError as e:
        raise MCPError(
            code=-1,
            message=f"Failed to save draft: {e.response.status_code} "
            f"{e.response.text[:500]}. Nothing was sent.",
        ) from e

    message_id, unknown_reason = await lookup.resolve()
    message = f"Draft saved to the Drafts mailbox of account {account_id}. "
    if message_id is None:
        message += (
            f"Its id could not be determined: {unknown_reason}. {_FIND_IT_YOURSELF} "
        )
    return SaveDraftResponse(
        account_id=account_id,
        subject=subject,
        move_result=_move_confirmation(result),
        attachments=_saved_attachment_names(result),
        message_id=message_id,
        message=message + "Nothing was sent.",
    )


class _BodyNotReusable(Exception):
    """The stored body of a draft cannot be carried into its replacement."""


def _stored_body(raw: str | None) -> tuple[str, bool]:
    """The body a draft is stored with on IMAP, and whether it is HTML.

    Read from the draft's RFC 2822 source, because the body the Mail app's
    message routes return is display-ready rather than stored: HTML sanitized
    for the web UI (remote images proxied, ``cid:`` references rewritten),
    plain text with links turned into anchors and the signature split off.
    Writing that back would corrupt the draft.

    The HTML alternative is preferred, as Mail's own composer writes the HTML
    part last (preferred) and derives the plain part from it.

    Raises:
        _BodyNotReusable: If there is no source or no text body part (an
            encrypted draft, say), if the plain text is ``format=flowed``
            (its soft line breaks would turn hard), or if the HTML embeds
            inline images by ``cid:`` (they cannot be carried over reliably).
    """
    if not raw:
        raise _BodyNotReusable("the Mail app returned no source for it")
    try:
        # Parse bytes, not the str: for an 8bit part (Mail writes UTF-8 drafts
        # with Content-Transfer-Encoding: 8bit) the str parser turns every
        # non-ASCII character into U+FFFD ("löschen" -> "l�schen").
        parsed = email.message_from_bytes(
            raw.encode("utf-8", "surrogateescape"),
            _class=EmailMessage,
            policy=email.policy.default,
        )
        part = parsed.get_body(preferencelist=("html", "plain"))
        content = part.get_content() if part is not None else None
    except (LookupError, ValueError, TypeError) as e:
        # LookupError: an unknown charset; the others: a malformed part.
        raise _BodyNotReusable(f"its body could not be decoded ({e})") from e
    if part is None or not isinstance(content, str):
        raise _BodyNotReusable("it has no plain-text or HTML body part")
    is_html = part.get_content_subtype() == "html"
    if not is_html and str(part.get_param("format", "")).lower() == "flowed":
        raise _BodyNotReusable("its plain-text body is format=flowed")
    if is_html and "cid:" in content.lower():
        raise _BodyNotReusable("its HTML body embeds inline images")
    return content.replace("\r\n", "\n"), is_html


def _existing_recipients(addresses: Any) -> list[dict[str, str]]:
    """Recipient dicts for ``to``/``cc``/``bcc`` read back from a message.

    Mail returns addresses as ``[{"label", "email"}]``, with the address
    itself as the label when there is no display name. Entries without an
    address are skipped; a label equal to the address is dropped, as
    :func:`_recipient_dicts` does for an empty one.
    """
    result: list[dict[str, str]] = []
    for entry in addresses if isinstance(addresses, list) else []:
        address = entry.get("email") if isinstance(entry, dict) else None
        if not isinstance(address, str) or not address.strip():
            continue
        label = entry.get("label")
        if isinstance(label, str) and label.strip() and label != address:
            result.append({"email": address, "label": label})
        else:
            result.append({"email": address})
    return result


def _nothing_changed(text: str) -> MCPError:
    return MCPError(code=-1, message=f"{text} Nothing was changed. Nothing was sent.")


async def _load_draft(
    client: NextcloudClient, message_id: int, *, purpose: str = "only replaces drafts"
) -> tuple[dict[str, Any], dict[str, Any], int]:
    """Fetch a message and prove it is a draft: ``(message, account, mailbox)``.

    A draft here is a message in the Drafts mailbox of its own account
    (``mailboxId == draftsMailboxId``), as both come from the Mail app's
    database. Anything else is refused before any change, without echoing the
    message's content, so the replacing tool can never be used to delete (or
    read) other mail.

    The draft must also carry Mail's AI marker (``X-AI-Generated: 1``, read
    back as ``hasAiGeneratedHeader`` since Mail 5.12.0). ``mail.draft`` only
    covers drafts an assistant wrote: a draft a person wrote, or one whose
    marker the person removed, is theirs and is refused, as is every draft on
    a Mail too old to report the marker.
    """
    try:
        message = await client.mail.get_message_body(message_id)
        account_id = _int_field(message, "accountId")
        mailbox_id = _int_field(message, "mailboxId")
        account = (
            await _find_account(client, account_id) if account_id is not None else None
        )
    except RequestError as e:
        raise _nothing_changed(f"Network error loading draft {message_id}: {e}.") from e
    except ValueError as e:
        # The body route answered with something that is not JSON.
        raise _nothing_changed(
            f"Unexpected response loading draft {message_id}: {e}."
        ) from e
    except HTTPStatusError as e:
        if e.response.status_code in (403, 404):
            # Mail answers 403 for a message id it does not know.
            raise _nothing_changed(f"Message {message_id} not found.") from e
        raise _nothing_changed(
            f"Failed to load draft {message_id}: HTTP {e.response.status_code}."
        ) from e
    if account_id is None or mailbox_id is None or account is None:
        raise _nothing_changed(
            f"Could not determine the account and mailbox of message {message_id}."
        )
    drafts_id = _drafts_mailbox_id(account)
    if drafts_id is None or mailbox_id != drafts_id:
        raise _nothing_changed(
            f"Message {message_id} is not in the Drafts mailbox of account "
            f"{account_id}; this tool {purpose}."
        )
    if message.get("hasAiGeneratedHeader") is not True:
        raise _nothing_changed(
            f"Draft {message_id} is not marked as AI-generated (or Nextcloud "
            "Mail is older than 5.12), so it is the user's own; "
            "nc_mail_update_draft only replaces drafts an assistant saved. "
            "Save a new draft with nc_mail_save_draft instead."
        )
    return message, account, mailbox_id


def _carried_attachments(
    message: dict[str, Any],
    mailbox_id: int,
    remove: list[str],
    message_id: int,
) -> tuple[list[dict[str, Any]], list[str]]:
    """Attachment entries copying the old draft's attachments, and warnings.

    Every attachment is copied from the old draft on IMAP
    (``message-attachment``) unless its file name is in ``remove``. The parts
    an HTML body embeds (``inlineAttachments``) are not copied: a reused body
    that references them is refused by :func:`_stored_body`, and a new body
    does not reference them. Dropping them is reported as a warning.

    Raises:
        MCPError: For a name in ``remove`` the draft has no attachment of, or
            an attachment that cannot be copied (no id, or no IMAP UID).
    """
    existing = [a for a in message.get("attachments") or [] if isinstance(a, dict)]
    names = {a.get("fileName") for a in existing}
    unknown = [name for name in remove if name not in names]
    if unknown:
        raise _nothing_changed(
            f"Draft {message_id} has no attachment named "
            + ", ".join(repr(n) for n in unknown)
            + ". Its attachments: "
            + (", ".join(repr(n) for n in sorted(map(str, names))) or "none")
            + "."
        )
    kept = [a for a in existing if a.get("fileName") not in remove]
    uid = _int_field(message, "uid")
    specs: list[dict[str, Any]] = []
    for attachment in kept:
        attachment_id = attachment.get("id")
        file_name = attachment.get("fileName")
        if not isinstance(attachment_id, str) or not attachment_id or uid is None:
            raise _nothing_changed(
                f"Attachment {file_name!r} of draft {message_id} cannot be "
                "copied into the new draft. Remove it with remove_attachments, "
                "or edit the draft in Nextcloud Mail."
            )
        specs.append(
            message_attachment(
                mailbox_id,
                uid,
                attachment_id,
                file_name if isinstance(file_name, str) else None,
            )
        )
    inline = [a for a in message.get("inlineAttachments") or [] if isinstance(a, dict)]
    warnings = (
        [
            f"{len(inline)} inline image(s) embedded in the old draft's HTML body "
            "were not carried over."
        ]
        if inline
        else []
    )
    return specs, warnings


@require_scopes("mail.draft")
@instrument_tool
async def nc_mail_update_draft(
    message_id: int,
    ctx: Context,
    subject: str | None = None,
    body: str | None = None,
    is_html: bool | None = None,
    to: Recipients | None = None,
    cc: Recipients | None = None,
    bcc: Recipients | None = None,
    add_attachments: FilesPaths | None = None,
    remove_attachments: list[str] | None = None,
    include_signature: bool = False,
) -> UpdateDraftResponse:
    """Revise a saved draft WITHOUT sending it (requires mail.draft scope).

    Nothing is delivered to anyone. IMAP messages cannot be edited in place,
    so the draft is replaced, the way mail clients save an edited draft: a new
    draft with the changes is written to the Drafts mailbox, and only once it
    is stored is the old one deleted (moved to the account's trash). The new
    draft gets a new ``message_id``.

    Only drafts an assistant saved can be revised: ``message_id`` must be a
    message in its account's Drafts mailbox that carries the AI-generated
    marker. Every draft nc_mail_save_draft writes carries it, on Nextcloud
    Mail 5.12 or later. A draft the user wrote, or whose marker they
    removed, is refused, as is any other message, and nothing changes.

    Every field you omit is kept from the old draft: subject, body and its
    format, To/Cc/Bcc and attachments. Recipients you pass replace that list
    entirely (``[]`` clears it). Attachments are kept unless named in
    ``remove_attachments``, and ``add_attachments`` adds files from Nextcloud
    Files. As with nc_mail_save_draft, the new draft is discarded and the
    call fails, leaving the old draft as it was, if the Mail app leaves out
    any attachment.

    The old body is reused as it is stored on IMAP. A body that cannot be
    reused faithfully (encrypted, format=flowed plain text, or HTML with
    inline images) is refused: pass ``body`` then. The old body already
    contains any signature it had, so ``include_signature`` defaults to false.

    Requests: the draft, its source when the body is kept, the account list,
    the save itself, the delete, and the Drafts listing used to identify the
    new draft. If the old draft cannot be deleted, the call still succeeds:
    both drafts then exist, which ``warnings`` says, with both ids.

    The new draft is marked as AI-generated, like every draft these tools save.

    Args:
        message_id: Database id of the draft to revise (``database_id`` from
            nc_mail_list_messages on the Drafts mailbox, or ``message_id``
            from nc_mail_save_draft)
        subject: New subject. Omit to keep the old one.
        body: New body without a signature. Omit to keep the old one.
        is_html: Whether ``body`` is HTML. Omit to keep the old draft's
            format (a plain body is converted for an HTML draft). Without
            ``body``, it must be omitted or match the old format.
        to: New array of To recipients. Omit to keep the old ones.
        cc: New array of CC recipients. Omit to keep the old ones.
        bcc: New array of BCC recipients. Omit to keep the old ones.
        add_attachments: Nextcloud Files paths to attach, from the Files root
            (e.g. ``["/Documents/offer.pdf"]``)
        remove_attachments: File names of the old draft's attachments to
            leave out (every attachment with that name)
        include_signature: Append the account's signature to the body
            (default false)

    Returns:
        UpdateDraftResponse with the old and (when it could be identified)
        the new ``message_id``, the new draft's attachment names, and any
        warnings.
    """
    if (
        subject is None
        and body is None
        and is_html is None
        and to is None
        and cc is None
        and bcc is None
        and not add_attachments
        and not remove_attachments
        and not include_signature
    ):
        raise _nothing_changed("No changes given.")

    client = await get_client(ctx)
    message, account, mailbox_id = await _load_draft(client, message_id)
    account_id: int = account["id"]
    old_is_html = message.get("hasHtmlBody") is True

    if body is None:
        try:
            raw = await client.mail.get_message_raw(message_id)
            body, stored_is_html = _stored_body(raw)
        except _BodyNotReusable as e:
            raise _nothing_changed(
                f"The body of draft {message_id} cannot be kept: {e}. Pass body."
            ) from e
        except RequestError as e:
            raise _nothing_changed(
                f"Network error loading the body of draft {message_id}: {e}."
            ) from e
        except HTTPStatusError as e:
            raise _nothing_changed(
                f"Failed to load the body of draft {message_id}: "
                f"HTTP {e.response.status_code}."
            ) from e
        if is_html is not None and is_html != stored_is_html:
            raise _nothing_changed(
                "is_html differs from the draft's format; pass the body in the "
                "new format as well."
            )
        is_html = stored_is_html
    elif is_html is None:
        is_html = old_is_html
        if is_html and not _looks_like_html(body):
            body = _plain_to_html(body)
    signature = _account_signature(account)
    if include_signature and signature:
        body = _append_signature(body, is_html, signature)

    new_subject = subject if subject is not None else str(message.get("subject") or "")
    carried, warnings = _carried_attachments(
        message, mailbox_id, remove_attachments or [], message_id
    )
    specs = carried + [cloud_attachment(path) for path in add_attachments or []]

    # Omitted lists are kept from the old draft; a passed one replaces it.
    to_list = _recipient_dicts(to) if to is not None else None
    cc_list = _recipient_dicts(cc) if cc is not None else None
    bcc_list = _recipient_dicts(bcc) if bcc is not None else None
    if to_list is None:
        to_list = _existing_recipients(message.get("to"))
    if cc_list is None:
        cc_list = _existing_recipients(message.get("cc"))
    if bcc_list is None:
        bcc_list = _existing_recipients(message.get("bcc"))

    lookup = _NewDraftLookup(client, account_id, new_subject, mailbox_id)
    await lookup.snapshot()
    try:
        result = await client.mail.save_draft(
            account_id=account_id,
            to=to_list,
            subject=new_subject,
            body=body,
            is_html=is_html,
            cc=cc_list or None,
            bcc=bcc_list or None,
            attachments=specs or None,
        )
    except DraftAttachmentsMissing as e:
        raise _missing_attachments_error(e.missing, replacing=True) from e
    except RequestError as e:
        raise _nothing_changed(f"Network error saving the revised draft: {e}.") from e
    except HTTPStatusError as e:
        raise _nothing_changed(
            f"Failed to save the revised draft: {e.response.status_code} "
            f"{e.response.text[:500]}."
        ) from e

    # The new draft is on IMAP; only now may the old one go. This delete is
    # restricted to the message _load_draft verified to be a draft.
    old_draft_deleted = True
    try:
        await client.mail.delete_message(message_id)
    except (HTTPStatusError, RequestError) as e:
        # Fail-open: the revision is saved, so the call must not read as a
        # failure; the caller is told to remove the duplicate instead.
        logger.warning("Could not delete replaced draft %s: %s", message_id, e)
        old_draft_deleted = False

    new_id, unknown_reason = await lookup.resolve(exclude=message_id)
    if not old_draft_deleted:
        warnings.append(
            f"The old draft (message_id {message_id}) could not be deleted, so "
            "both drafts now exist: the old one and the revised one (message_id "
            f"{new_id if new_id is not None else 'unknown'}). Delete the old one "
            "in the mail client."
        )

    if old_draft_deleted:
        message_text = (
            f"Draft {message_id} replaced by a revised draft in the Drafts "
            f"mailbox of account {account_id}; the old one was moved to trash. "
        )
    else:
        message_text = (
            f"Revised draft saved to the Drafts mailbox of account {account_id}, "
            f"but the old draft {message_id} is still there (see warnings). "
        )
    if new_id is None:
        message_text += (
            f"The new draft's id could not be determined: {unknown_reason}. "
            f"{_FIND_IT_YOURSELF} "
        )
    return UpdateDraftResponse(
        account_id=account_id,
        old_message_id=message_id,
        old_draft_deleted=old_draft_deleted,
        message_id=new_id,
        subject=new_subject,
        attachments=_saved_attachment_names(result),
        move_result=_move_confirmation(result),
        warnings=warnings,
        message=message_text + "Nothing was sent.",
    )


def _addresses(entries: Any) -> list[str]:
    """Lower-cased addresses of a message's ``to``/``cc``/``bcc`` list."""
    return [r["email"].strip().lower() for r in _existing_recipients(entries)]


def _confirm_mismatches(
    message: dict[str, Any],
    to: list[str],
    cc: list[str],
    bcc: list[str],
    subject: str,
    attachments: list[str],
) -> list[str]:
    """Where the draft differs from what the caller confirmed it to be."""
    problems: list[str] = []
    for field, confirmed in (("to", to), ("cc", cc), ("bcc", bcc)):
        actual = sorted(_addresses(message.get(field)))
        expected = sorted(a.strip().lower() for a in confirmed)
        if actual != expected:
            problems.append(
                f"{field} is {actual or 'empty'}, not {expected or 'empty'}"
            )
    actual_subject = str(message.get("subject") or "")
    if actual_subject != subject:
        problems.append(f"subject is {actual_subject!r}, not {subject!r}")
    actual_names = sorted(
        str(a.get("fileName"))
        for a in message.get("attachments") or []
        if isinstance(a, dict)
    )
    if actual_names != sorted(attachments):
        problems.append(
            f"attachments are {actual_names or 'none'}, not {sorted(attachments) or 'none'}"
        )
    return problems


@require_scopes("mail.send")
@instrument_tool
async def nc_mail_send_draft(
    message_id: int,
    to: list[str],
    subject: str,
    attachments: list[str],
    ctx: Context,
    cc: list[str] | None = None,
    bcc: list[str] | None = None,
    in_reply_to_message_id: int | None = None,
) -> SendDraftResponse:
    """Send a saved draft exactly as it is (requires mail.send scope).

    Sends the draft ``message_id`` from its account's Drafts mailbox through
    Nextcloud Mail: its recipients, subject, body and attachments, unchanged.
    Use it after the person has reviewed the draft and asked for it to be
    sent. To change anything first, use nc_mail_update_draft.

    ``to``, ``subject`` and ``attachments`` (and ``cc``/``bcc`` when the draft
    has any) state what you are about to send: the addresses, the exact
    subject and the attachment file names. They are checked against the
    draft, and nothing is sent when they differ. They make the call show
    what goes out, for example in an approval prompt, and keep a stale
    message id from sending something else.

    ``in_reply_to_message_id`` makes the message a reply in the thread of an
    earlier message (``database_id`` of that message): Mail sets
    ``In-Reply-To`` and ``References`` from its Message-ID.

    The draft is checked first and the message staged. If Mail cannot attach
    every attachment, the staged message is removed and nothing is sent. If
    sending fails, the staged message is removed as well, so it is not sent
    later. After sending, the draft is moved to trash. If that fails, the call
    still succeeds and ``warnings`` says so.

    Args:
        message_id: Database id of the draft (``database_id`` from
            nc_mail_list_messages on the Drafts mailbox, or ``message_id``
            from nc_mail_save_draft / nc_mail_update_draft)
        to: Email addresses of the draft's To recipients
        subject: The draft's exact subject
        attachments: File names of the draft's attachments (``[]`` for none)
        cc: Email addresses of the draft's Cc recipients (omit for none)
        bcc: Email addresses of the draft's Bcc recipients (omit for none)
        in_reply_to_message_id: Database id of the message this replies to

    Returns:
        SendDraftResponse with what was sent and whether the draft was removed.
    """
    client = await get_client(ctx)
    message, account, mailbox_id = await _load_draft(
        client, message_id, purpose="only sends drafts"
    )
    account_id: int = account["id"]

    problems = _confirm_mismatches(
        message, to, cc or [], bcc or [], subject, attachments
    )
    if problems:
        raise _nothing_changed(
            f"Draft {message_id} is not what was confirmed: "
            + "; ".join(problems)
            + ". Check the draft (nc_mail_get_message) and call again with its "
            "actual values."
        )
    to_list = _existing_recipients(message.get("to"))
    cc_list = _existing_recipients(message.get("cc"))
    bcc_list = _existing_recipients(message.get("bcc"))
    if not (to_list or cc_list or bcc_list):
        raise _nothing_changed(f"Draft {message_id} has no recipients.")

    try:
        raw = await client.mail.get_message_raw(message_id)
        body, is_html = _stored_body(raw)
    except _BodyNotReusable as e:
        raise _nothing_changed(
            f"The body of draft {message_id} cannot be sent as stored: {e}. "
            "Send it from Nextcloud Mail."
        ) from e
    except (RequestError, HTTPStatusError) as e:
        raise _nothing_changed(
            f"Failed to load the body of draft {message_id}: {e}."
        ) from e

    specs, warnings = _carried_attachments(message, mailbox_id, [], message_id)
    if warnings:
        # Inline images would be lost; _stored_body refuses bodies that
        # reference them, so this is a draft with unreferenced inline parts.
        raise _nothing_changed(
            f"Draft {message_id} has inline images that cannot be sent this way. "
            "Send it from Nextcloud Mail."
        )

    reply_to_id: str | None = None
    if in_reply_to_message_id is not None:
        try:
            original = await client.mail.get_message(in_reply_to_message_id)
        except (RequestError, HTTPStatusError) as e:
            raise _nothing_changed(
                f"Message {in_reply_to_message_id} to reply to could not be loaded: {e}."
            ) from e
        reply_to_id = original.get("messageId")
        if not isinstance(reply_to_id, str) or not reply_to_id:
            raise _nothing_changed(
                f"Message {in_reply_to_message_id} has no Message-ID to reply to."
            )

    try:
        result = await client.mail.send_message(
            account_id=account_id,
            to=to_list,
            subject=subject,
            body=body,
            is_html=is_html,
            cc=cc_list or None,
            bcc=bcc_list or None,
            references=reply_to_id,
            attachments=specs or None,
        )
    except DraftAttachmentsMissing as e:
        raise _nothing_changed(
            "The Mail app could not attach "
            + ", ".join(repr(m) for m in e.missing)
            + f" from draft {message_id}."
        ) from e
    except HTTPStatusError as e:
        raise _nothing_changed(
            f"Sending failed: HTTP {e.response.status_code} {e.response.text[:300]}. "
            "The draft is unchanged."
        ) from e
    except RequestError as e:
        # Ambiguous: the request may have reached Mail. Do not claim either way.
        raise MCPError(
            code=-1,
            message=f"Network error while sending draft {message_id}: {e}. It is "
            "unknown whether the message was sent: check the Sent mailbox before "
            "trying again. The draft is unchanged.",
        ) from e

    draft_deleted = True
    try:
        await client.mail.delete_message(message_id)
    except (HTTPStatusError, RequestError) as e:
        logger.warning("Could not remove sent draft %s: %s", message_id, e)
        draft_deleted = False
        warnings.append(
            f"The message was sent, but the draft (message_id {message_id}) could "
            "not be removed. Delete it in the mail client so it is not sent twice."
        )

    return SendDraftResponse(
        account_id=account_id,
        draft_message_id=message_id,
        subject=subject,
        to=[r["email"] for r in to_list],
        cc=[r["email"] for r in cc_list],
        bcc=[r["email"] for r in bcc_list],
        attachments=list(result.get("attachments") or []),
        in_reply_to=reply_to_id,
        draft_deleted=draft_deleted,
        warnings=warnings,
        message=f"Draft {message_id} sent from account {account_id}"
        + ("; the draft was moved to trash." if draft_deleted else "."),
    )


@require_scopes("mail.read")
@instrument_tool
async def nc_mail_get_attachment(
    message_id: int, attachment_id: str, ctx: Context
) -> GetAttachmentResponse:
    """Get a single mail attachment's metadata and content (requires mail.read scope).

    For an image you want to look at, use nc_mail_view_attachment instead: it
    shows the picture, where this returns base64 text.

    Args:
        message_id: Numeric message id
        attachment_id: Attachment id (a string, from the message's attachments)

    Returns:
        GetAttachmentResponse with name, mime, size, and content. ``content``
        is the attachment body base64-encoded. Large attachments produce a
        correspondingly large response, so prefer the ``size`` from the
        message's attachment list before fetching.
    """
    client = await get_client(ctx)
    try:
        data = await client.mail.get_attachment(message_id, attachment_id)
        return GetAttachmentResponse(
            name=data.get("name"),
            mime=data.get("mime"),
            size=data.get("size"),
            content=_cap_attachment_content(data.get("content")),
        )
    except RequestError as e:
        raise MCPError(code=-1, message=f"Network error getting attachment: {str(e)}")
    except HTTPStatusError as e:
        if e.response.status_code == 404:
            raise MCPError(code=-1, message="Attachment not found")
        raise MCPError(
            code=-1,
            message=f"Failed to get attachment: {e.response.status_code}",
        )


def _not_an_image(mime: str, name: str) -> str | None:
    """The type an attachment is refused for, or None when it may be an image.

    ``image/*`` goes on. A generic ``application/octet-stream`` (or no type at
    all) says nothing about the content, so the file name decides: a guess that
    is not an image is refused, an image guess or no guess is tried. Any other
    type is refused.
    """
    mime = mime.lower()
    if mime.startswith("image/"):
        return None
    if mime in ("", "application/octet-stream"):
        guessed, _ = mimetypes.guess_type(name)
        return None if guessed is None or guessed.startswith("image/") else guessed
    return mime


@require_scopes("mail.read")
@instrument_tool
async def nc_mail_view_attachment(
    message_id: int,
    attachment_id: str,
    ctx: Context,
    max_size: Annotated[int, Field(ge=64, le=MAX_SIZE)] = DEFAULT_MAX_SIZE,
) -> Annotated[CallToolResult, ViewMailAttachmentResponse]:
    """Show an image attachment so you can look at it (requires mail.read scope).

    Returns the image itself, which a vision model sees as a picture, not as
    text. Use this instead of nc_mail_get_attachment for images (photos,
    screenshots, scans): that tool returns base64 text, which you cannot look
    at.

    The image is scaled down to at most ``max_size`` pixels on its longer
    edge, 1568 by default, the right size for a vision model. Raise it (up to
    2576) to read small print, lower it to save tokens. A photo is turned
    upright according to its orientation data.

    The attachment is decoded on the MCP server (JPEG, PNG, GIF, WebP, BMP,
    TIFF), which takes at most 80 megapixels for JPEG and 24 for the other
    formats. Formats such as HEIC are not supported for mail attachments, since
    Nextcloud renders no preview for them. Attachments that are not images are
    refused. Use nc_mail_get_attachment for those. Inline body parts
    (attachments with ``id: null``) cannot be fetched, as with
    nc_mail_get_attachment.

    Args:
        message_id: Numeric message id
        attachment_id: Attachment id (a string, from the message's attachments)
        max_size: Longest edge of the image you receive, in pixels (64-2576)

    Returns:
        The image, followed by ``ViewMailAttachmentResponse``: its size and
        format, and the size of the attachment it was made from (larger than
        the image you got means a higher ``max_size`` would show more detail).
    """
    client = await get_client(ctx)
    try:
        raw, mime, name = await client.mail.download_attachment(
            message_id, attachment_id
        )
    except RequestError as e:
        raise MCPError(
            code=-1, message=f"Network error getting attachment: {str(e)}"
        ) from e
    except HTTPStatusError as e:
        if e.response.status_code == 404:
            raise MCPError(code=-1, message="Attachment not found") from e
        raise MCPError(
            code=-1,
            message=f"Failed to get attachment: {e.response.status_code}",
        ) from e

    refused = _not_an_image(mime, name)
    if refused is not None:
        raise MCPError(
            code=-1,
            message=f"Attachment {name!r} is not an image ({refused}). "
            "Use nc_mail_get_attachment to fetch it.",
        )

    try:
        prepared: PreparedImage = await prepare_image_in_thread(raw, max_size)
    except ImageError as e:
        raise MCPError(code=-1, message=f"Cannot show attachment {name!r}: {e}.") from e

    return image_tool_result(
        prepared,
        ViewMailAttachmentResponse(
            message_id=message_id,
            attachment_id=attachment_id,
            name=name,
            mime_type=prepared.mime_type,
            width=prepared.width,
            height=prepared.height,
            source_width=prepared.source_width,
            source_height=prepared.source_height,
            size=len(prepared.data),
        ),
    )


@require_scopes("mail.read")
@instrument_tool
async def nc_mail_get_message_source(
    message_id: int, ctx: Context
) -> GetMessageSourceResponse:
    """Get a message's raw RFC 2822 source (requires mail.read scope).

    The complete original message including all headers — use this when the
    parsed view from nc_mail_get_message is not enough (checking
    Received/DKIM headers, List-Unsubscribe, custom X- headers).

    Args:
        message_id: Numeric message id

    Returns:
        GetMessageSourceResponse with the raw source. ``source`` is None if
        the Mail app returns no content for the message.
    """
    client = await get_client(ctx)
    with _mail_errors(f"getting source of message {message_id}"):
        source = await client.mail.get_message_raw(message_id)
    return GetMessageSourceResponse(message_id=message_id, source=source)


@require_scopes("mail.write")
@instrument_tool
async def nc_mail_set_flags(
    message_id: int,
    ctx: Context,
    seen: bool | None = None,
    flagged: bool | None = None,
    answered: bool | None = None,
    junk: bool | None = None,
) -> MailActionResponse:
    """Set IMAP flags on a message, e.g. mark it read (requires mail.write scope).

    Only the flags you pass are changed. Omitted ones are left alone. Use
    ``seen=True`` after processing a message so it does not look unhandled,
    and ``seen=False`` to mark it unread again.

    Args:
        message_id: Numeric message id (``database_id`` from nc_mail_list_messages)
        seen: Mark read (True) or unread (False)
        flagged: Star (True) or unstar (False)
        answered: Mark as replied-to
        junk: Mark as junk/spam. Unlike the others this is a custom IMAP
            keyword, so the mail server silently ignores it unless the
            mailbox permits custom keywords.

    Returns:
        MailActionResponse naming the flags that were applied. Passing no
        flags at all is an error rather than a silent no-op.
    """
    flags = {
        name: value
        for name, value in (
            ("seen", seen),
            ("flagged", flagged),
            ("answered", answered),
            ("$junk", junk),
        )
        if value is not None
    }
    if not flags:
        raise MCPError(
            code=-1,
            message="No flags given; pass at least one of seen, flagged, "
            "answered, junk",
        )

    client = await get_client(ctx)
    with _mail_errors(f"setting flags on message {message_id}"):
        await client.mail.set_flags(message_id, flags)

    applied = ", ".join(f"{name}={value}" for name, value in flags.items())
    return MailActionResponse(
        message_id=message_id, message=f"Flags updated: {applied}"
    )


@require_scopes("mail.write")
@instrument_tool
async def nc_mail_create_tag(
    display_name: Annotated[str, Field(max_length=128)],
    ctx: Context,
    color: str = DEFAULT_TAG_COLOR,
) -> MailTagResponse:
    """Create a mail tag, or return the existing one (requires mail.write scope).

    Tags are IMAP keywords private to the user. The Mail app has no
    tag-listing endpoint, so this is also how you look a tag up — calling it
    for an existing name returns that tag rather than creating a duplicate.

    Names normalise to a lowercase IMAP label with spaces as underscores, so
    "AI Index", "ai index" and "ai_index" are all the same tag.

    Args:
        display_name: Tag name (max 128 characters)
        color: Hex colour, applied only when the tag is created

    Returns:
        MailTagResponse with the tag, including the ``id`` needed for the
        ``tags:<id>`` filter of nc_mail_list_messages.
    """
    client = await get_client(ctx)
    with _mail_errors(f"creating tag {display_name!r}"):
        tag = await client.mail.ensure_tag(display_name, color)
    return MailTagResponse(tag=MailTag(**tag))


@require_scopes("mail.write")
@instrument_tool
async def nc_mail_set_tag(
    message_id: int, tag: Annotated[str, Field(max_length=128)], ctx: Context
) -> MailTagResponse:
    """Assign a tag to a message (requires mail.write scope).

    The tag is created if it does not exist yet, so this works without a
    separate nc_mail_create_tag call.

    Args:
        message_id: Numeric message id
        tag: Tag display name

    Returns:
        MailTagResponse with the assigned tag.
    """
    client = await get_client(ctx)
    with _mail_errors(f"tagging message {message_id} with {tag!r}"):
        # Resolve through create-or-get: it yields the server's own
        # imapLabel, so we never have to re-derive the label encoding.
        tag_data = await client.mail.ensure_tag(tag)
        await client.mail.set_tag(message_id, tag_data["imapLabel"])
    return MailTagResponse(tag=MailTag(**tag_data), message_id=message_id)


@require_scopes("mail.write")
@instrument_tool
async def nc_mail_remove_tag(
    message_id: int, tag: Annotated[str, Field(max_length=128)], ctx: Context
) -> MailTagResponse:
    """Remove a tag from a message (requires mail.write scope).

    Args:
        message_id: Numeric message id
        tag: Tag display name

    Returns:
        MailTagResponse with the removed tag.
    """
    client = await get_client(ctx)
    with _mail_errors(f"removing tag {tag!r} from message {message_id}"):
        # Resolve the same way as tagging. For a name that has never been
        # used this creates an empty tag row before removing nothing from
        # the message — harmless, and it keeps one resolution path.
        tag_data = await client.mail.ensure_tag(tag)
        await client.mail.remove_tag(message_id, tag_data["imapLabel"])
    return MailTagResponse(tag=MailTag(**tag_data), message_id=message_id)


@require_scopes("mail.write")
@instrument_tool
async def nc_mail_move_message(
    message_id: int, destination_mailbox_id: int, ctx: Context
) -> MailActionResponse:
    """Move a message to another mailbox (requires mail.write scope).

    Args:
        message_id: Numeric message id
        destination_mailbox_id: Target mailbox id (``database_id`` from
            nc_mail_list_mailboxes)

    Returns:
        MailActionResponse. ``message_id`` echoes what you passed in and is
        **stale on return**: the move invalidates it, and the message is
        re-cached in the destination under a new id. Re-list the destination
        mailbox to address it again — do not retry this call with the same
        id, which fails rather than repeating the move.
    """
    client = await get_client(ctx)
    with _mail_errors(f"moving message {message_id}"):
        await client.mail.move_message(message_id, destination_mailbox_id)
    return MailActionResponse(
        message_id=message_id,
        message=f"Message moved to mailbox {destination_mailbox_id}",
    )


@require_scopes("mail.write")
@instrument_tool
async def nc_mail_delete_message(message_id: int, ctx: Context) -> MailActionResponse:
    """Delete a message (requires mail.write scope).

    The Mail app moves the message to the account's trash mailbox, or
    expunges it permanently if it is already in trash. Requires the account
    to have a trash mailbox — without one the Mail app rejects the call
    ("No trash mailbox configured").

    Args:
        message_id: Numeric message id

    Returns:
        MailActionResponse confirming the deletion. ``message_id`` echoes
        the input and is **stale on return** — trashing re-caches the
        message under a new id, so retrying with the same id fails.
    """
    client = await get_client(ctx)
    with _mail_errors(f"deleting message {message_id}"):
        await client.mail.delete_message(message_id)
    return MailActionResponse(message_id=message_id, message="Message deleted")


def configure_mail_tools(mcp: MCPServer):
    """Configure Mail app MCP tools (read, send, drafts, flags, tags, move, delete)."""

    mcp.tool(
        title="List Mail Accounts",
        annotations=ToolAnnotations(read_only_hint=True, open_world_hint=True),
    )(nc_mail_list_accounts)

    mcp.tool(
        title="List Mail Mailboxes",
        annotations=ToolAnnotations(read_only_hint=True, open_world_hint=True),
    )(nc_mail_list_mailboxes)

    mcp.tool(
        title="List Mail Messages",
        annotations=ToolAnnotations(read_only_hint=True, open_world_hint=True),
    )(nc_mail_list_messages)

    mcp.tool(
        title="Get Mail Message",
        annotations=ToolAnnotations(read_only_hint=True, open_world_hint=True),
    )(nc_mail_get_message)

    mcp.tool(
        title="Send Mail Message",
        annotations=ToolAnnotations(
            idempotent_hint=False,  # Stages a new outbox entry each call (ADR-017)
            open_world_hint=True,
        ),
    )(nc_mail_send_message)

    mcp.tool(
        title="Send Mail Draft",
        annotations=ToolAnnotations(
            # Sends mail and removes the draft afterwards.
            destructive_hint=True,
            idempotent_hint=False,
            open_world_hint=True,
        ),
    )(nc_mail_send_draft)

    mcp.tool(
        title="Save Mail Draft",
        annotations=ToolAnnotations(
            # MCP defaults destructive_hint to true for any tool that is not
            # read-only, so say explicitly that this one only adds a draft.
            destructive_hint=False,
            idempotent_hint=False,  # Saves a new draft each call (ADR-017)
            open_world_hint=True,
        ),
    )(nc_mail_save_draft)

    mcp.tool(
        title="Update Mail Draft",
        annotations=ToolAnnotations(
            # Replaces the draft: the old message is deleted (moved to trash)
            # once the revision is stored.
            destructive_hint=True,
            # Not idempotent: each call writes a new draft under a new id and
            # deletes the one passed in, so a retry with the same id is refused.
            idempotent_hint=False,
            open_world_hint=True,
        ),
    )(nc_mail_update_draft)

    mcp.tool(
        title="Get Mail Attachment",
        annotations=ToolAnnotations(read_only_hint=True, open_world_hint=True),
    )(nc_mail_get_attachment)

    mcp.tool(
        title="View Mail Attachment",
        annotations=ToolAnnotations(read_only_hint=True, open_world_hint=True),
    )(nc_mail_view_attachment)

    mcp.tool(
        title="Get Mail Message Source",
        annotations=ToolAnnotations(read_only_hint=True, open_world_hint=True),
    )(nc_mail_get_message_source)

    mcp.tool(
        title="Set Mail Message Flags",
        annotations=ToolAnnotations(
            # Same inputs -> same end state (a flag set twice stays set).
            idempotent_hint=True,
            open_world_hint=True,
        ),
    )(nc_mail_set_flags)

    mcp.tool(
        title="Create Mail Tag",
        annotations=ToolAnnotations(
            # Create-or-get: the Mail app returns the existing tag for a name
            # that already resolves to the same IMAP label.
            idempotent_hint=True,
            open_world_hint=True,
        ),
    )(nc_mail_create_tag)

    mcp.tool(
        title="Tag Mail Message",
        annotations=ToolAnnotations(
            idempotent_hint=True,  # Re-tagging a tagged message is a no-op
            open_world_hint=True,
        ),
    )(nc_mail_set_tag)

    mcp.tool(
        title="Untag Mail Message",
        annotations=ToolAnnotations(
            idempotent_hint=True,  # Removing an absent tag leaves the same state
            open_world_hint=True,
        ),
    )(nc_mail_remove_tag)

    mcp.tool(
        title="Move Mail Message",
        annotations=ToolAnnotations(
            # NOT idempotent. The move drops the cached row and the message is
            # re-cached in the destination under a *new* database id, so a retry
            # with the same message_id is rejected (the Mail app answers 403)
            # rather than being a harmless no-op. Verified against a live Mail
            # app -- see test_move_message_between_mailboxes.
            idempotent_hint=False,
            open_world_hint=True,
        ),
    )(nc_mail_move_message)

    mcp.tool(
        title="Delete Mail Message",
        annotations=ToolAnnotations(
            destructive_hint=True,  # Removes the message from its mailbox
            # NOT idempotent, unlike most deletes. Trashing is a move, so it
            # invalidates the id: a retry is rejected (403) instead of being a
            # no-op, and if the message was already in trash the first call
            # expunges it permanently. Verified against a live Mail app.
            idempotent_hint=False,
            open_world_hint=True,
        ),
    )(nc_mail_delete_message)
