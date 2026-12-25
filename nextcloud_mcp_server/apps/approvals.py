"""Single-use approvals for view tools that change existing files.

ADR-043 §4 refuses an in-place tool unless the client can elicit, which no
current host can. An approval is the alternative for a plugin's own page: the
page asks for the exact changes, gets them with a token, shows them, and passes
the token back when the user agrees. The token is bound to the user, the tool
and those changes, works once and expires.

What it proves: the caller was shown exactly these changes, moments ago. Not
that a person clicked: that rests on the host, so a client that cannot show the
page (``client_supports_apps``) is refused.

A ``person=True`` tool (ADR-047) also needs proof that a person confirmed: the
token must carry a server-written ``summary``, and Astrolabe must hand over a
confirmation its host page recorded, after the person accepted a dialog showing
that summary, for the same user, tool and token. Astrolabe is asked server to
server with this server's own client credentials, so nothing an MCP client
sends can stand in for it. Without one the call is refused, failing closed.
"""

import hashlib
import inspect
import logging
import secrets
import time
import unicodedata
from collections.abc import Callable
from functools import cache, wraps
from typing import Any, NamedTuple

from mcp.server.apps import client_supports_apps
from mcp.server.mcpserver.exceptions import ToolError

from nextcloud_mcp_server.auth.astrolabe_client import AstrolabeClient
from nextcloud_mcp_server.auth.storage import get_shared_storage
from nextcloud_mcp_server.config import get_settings
from nextcloud_mcp_server.context import get_client

logger = logging.getLogger(__name__)

_TTL_SECONDS = 600
_SUMMARY_MAX_CHARS = 200
# Control and format characters, and the Unicode line and paragraph
# separators: a summary is one line of plain text.
_NOT_IN_A_SUMMARY = frozenset({"Cc", "Cf", "Zl", "Zp"})


class ApprovalExpired(Exception):
    """The token is unknown, spent, expired, or for something else."""

    def __init__(self) -> None:
        super().__init__("Not changed: this approval has expired. Review it again.")


class PersonNotConfirmed(Exception):
    """A ``person=True`` tool's token has no summary, or no person confirmed it."""

    def __init__(self) -> None:
        super().__init__(
            "Not changed: a person must confirm this change on its page in "
            "Nextcloud. Review it again."
        )


def _hash(token: str) -> str:
    """The token's key: the lowercase hex SHA-256 of its UTF-8 bytes. Astrolabe
    records a confirmation under the same key (ADR-047, C1)."""
    return hashlib.sha256(token.encode()).hexdigest()


def _checked_summary(summary: str) -> str:
    """``summary`` trimmed, or ``ValueError`` unless it is one line of 1 to 200
    characters of plain text."""
    if any(unicodedata.category(c) in _NOT_IN_A_SUMMARY for c in summary):
        raise ValueError("an approval summary is one line, without control characters")
    text = summary.strip()
    if not 1 <= len(text) <= _SUMMARY_MAX_CHARS:
        raise ValueError(
            f"an approval summary has 1 to {_SUMMARY_MAX_CHARS} characters, "
            f"not {len(text)}"
        )
    return text


async def mint(
    user: str, operation: str, subject: str, summary: str | None = None
) -> str:
    """A token letting ``user`` do ``operation`` once for ``subject`` (a digest
    of the changes shown).

    ``summary`` is a short description of the change for a person to confirm,
    which Astrolabe's host dialog shows for a ``person=True`` tool (ADR-047),
    and which such a tool requires. Write it in the prepare tool from what it
    computed (e.g. "Rename 2 files"), never from arguments the client sent: it
    is what the server vouches for. One line of plain text, 1 to 200
    characters after trimming, else ``ValueError``.
    """
    stored = None if summary is None else _checked_summary(summary)
    token, now = secrets.token_urlsafe(24), int(time.time())
    async with (await get_shared_storage()).acquire() as db:
        await db.execute("DELETE FROM basket_approvals WHERE expires_at < ?", (now,))
        await db.execute(
            "INSERT INTO basket_approvals "
            "(token_hash, user_id, operation, subject, expires_at, summary) "
            "VALUES (?, ?, ?, ?, ?, ?)",
            (_hash(token), user, operation, subject, now + _TTL_SECONDS, stored),
        )
        await db.commit()
    return token


class _Spent(NamedTuple):
    user: str
    operation: str
    subject: str
    expires_at: int
    summary: str | None

    def valid_for(self, user: str, operation: str) -> bool:
        return (self.user, self.operation) == (user, operation) and (
            self.expires_at >= int(time.time())
        )


async def _spend(token: str) -> _Spent | None:
    """Delete ``token``'s row and return it, or None for an unknown or already
    spent token."""
    async with (await get_shared_storage()).acquire() as db:
        spent = await db.execute(
            "DELETE FROM basket_approvals WHERE token_hash = ? "
            "RETURNING user_id, operation, subject, expires_at, summary",
            (_hash(token),),
        )
        row = await spent.fetchone()
        await db.commit()
    return None if row is None else _Spent(*row)


async def redeem(token: str, user: str, operation: str) -> str:
    """What ``token`` approved. It is spent either way."""
    row = await _spend(token)
    if row is None or not row.valid_for(user, operation):
        raise ApprovalExpired
    return row.subject


async def summary_for(token_hash: str, user: str, operation: str) -> str | None:
    """The summary of the unexpired token ``token_hash`` minted for ``user`` and
    ``operation``, or None. Reads only: the token stays redeemable."""
    async with (await get_shared_storage()).acquire() as db:
        found = await db.execute(
            "SELECT summary FROM basket_approvals WHERE token_hash = ? "
            "AND user_id = ? AND operation = ? AND expires_at >= ?",
            (token_hash, user, operation, int(time.time())),
        )
        row = await found.fetchone()
    return row[0] if row and row[0] else None


@cache
def _astrolabe(host: str, client_id: str, client_secret: str) -> AstrolabeClient:
    # One client per configuration, so its client-credentials token is reused.
    return AstrolabeClient(host, client_id, client_secret)


async def _person_confirmed(user: str, tool: str, token_hash: str) -> bool:
    """Consume Astrolabe's confirmation for (user, tool, token_hash). False for
    anything but a confirmation: none recorded, Astrolabe unreachable or
    erroring, or this server without client credentials. Fails closed."""
    settings = get_settings()
    if not (
        settings.nextcloud_host
        and settings.oidc_client_id
        and settings.oidc_client_secret
    ):
        logger.warning(
            "Refused %s: person-confirmed tools need the OIDC client credentials "
            "to ask Astrolabe for the confirmation, and none are configured",
            tool,
        )
        return False
    client = _astrolabe(
        settings.nextcloud_host, settings.oidc_client_id, settings.oidc_client_secret
    )
    try:
        confirmed_at = await client.consume_approval_confirmation(
            user, tool, token_hash
        )
    except Exception:
        # Fail closed: without Astrolabe's answer no person is known to have
        # confirmed, so the call is refused.
        logger.warning(
            "Refused %s: Astrolabe could not be asked for the confirmation",
            tool,
            exc_info=True,
        )
        return False
    return confirmed_at is not None


async def redeem_confirmed(token: str, user: str, operation: str) -> str:
    """What ``token`` approved, for a ``person=True`` tool: the token must carry
    a summary and Astrolabe must hand over a person's confirmation for it.

    Both are spent whatever fails, so a refused call can't be retried with the
    same token: the token first, then the confirmation, under the user and tool
    of the spent row (the caller's for an unknown token).
    """
    row = await _spend(token)
    owner, tool = (row.user, row.operation) if row else (user, operation)
    confirmed = await _person_confirmed(owner, tool, _hash(token))
    if row is None or not row.valid_for(user, operation):
        logger.info("Refused %s: the approval is unknown, spent or expired", operation)
        raise ApprovalExpired
    if not row.summary:
        logger.info("Refused %s: the approval was minted without a summary", operation)
        raise PersonNotConfirmed
    if not confirmed:
        logger.info(
            "Refused %s: no person confirmed this approval in Astrolabe", operation
        )
        raise PersonNotConfirmed
    return row.subject


def require_approval(
    fn: Callable[..., Any], *, person: bool = False
) -> Callable[..., Any]:
    """Swap the ``approval`` token for what it approved, or refuse.

    ``person=True`` also needs a person's confirmation (``redeem_confirmed``);
    without it Astrolabe is never asked."""
    name = getattr(fn, "__name__", repr(fn))
    signature = inspect.signature(fn)
    if not {"ctx", "approval"} <= set(signature.parameters):
        raise TypeError(f"{name!r} needs ctx and approval parameters")

    @wraps(fn)
    async def wrapper(*args: Any, **kwargs: Any) -> Any:
        bound = signature.bind(*args, **kwargs)
        ctx = bound.arguments["ctx"]
        if not client_supports_apps(ctx):
            raise ToolError(
                "Not changed: this edits existing files, so it runs only from "
                "the page where you reviewed the changes."
            )
        user = (await get_client(ctx)).username
        spend = redeem_confirmed if person else redeem
        try:
            bound.arguments["approval"] = await spend(
                bound.arguments["approval"], user, name
            )
        except (ApprovalExpired, PersonNotConfirmed) as e:
            raise ToolError(str(e)) from e
        return await fn(*bound.args, **bound.kwargs)

    return wrapper
