"""Single-use approvals for view tools that change existing files.

ADR-043 §4 refuses an in-place tool unless the client can elicit, which no
current host can. An approval is the alternative for a plugin's own page: the
page asks for the exact changes, gets them with a token, shows them, and passes
the token back when the user agrees. The token is bound to the user, the tool
and those changes, works once and expires.

What it proves: the caller was shown exactly these changes, moments ago. Not
that a person clicked: that rests on the host, so a client that cannot show the
page (``client_supports_apps``) is refused.
"""

import hashlib
import inspect
import secrets
import time
from collections.abc import Callable
from functools import wraps
from typing import Any

from mcp.server.apps import client_supports_apps
from mcp.server.mcpserver.exceptions import ToolError

from nextcloud_mcp_server.auth.storage import get_shared_storage
from nextcloud_mcp_server.context import get_client

_TTL_SECONDS = 600


class ApprovalExpired(Exception):
    """The token is unknown, spent, expired, or for something else."""

    def __init__(self) -> None:
        super().__init__("Not changed: this approval has expired. Review it again.")


def _hash(token: str) -> str:
    return hashlib.sha256(token.encode()).hexdigest()


async def mint(user: str, operation: str, subject: str) -> str:
    """A token letting ``user`` do ``operation`` once for ``subject`` (a digest
    of the changes shown)."""
    token, now = secrets.token_urlsafe(24), int(time.time())
    async with (await get_shared_storage()).acquire() as db:
        await db.execute("DELETE FROM basket_approvals WHERE expires_at < ?", (now,))
        await db.execute(
            "INSERT INTO basket_approvals "
            "(token_hash, user_id, operation, subject, expires_at) "
            "VALUES (?, ?, ?, ?, ?)",
            (_hash(token), user, operation, subject, now + _TTL_SECONDS),
        )
        await db.commit()
    return token


async def redeem(token: str, user: str, operation: str) -> str:
    """What ``token`` approved. It is spent either way."""
    async with (await get_shared_storage()).acquire() as db:
        spent = await db.execute(
            "DELETE FROM basket_approvals WHERE token_hash = ? "
            "RETURNING user_id, operation, subject, expires_at",
            (_hash(token),),
        )
        row = await spent.fetchone()
        await db.commit()
    if (
        row is None
        or (row[0], row[1]) != (user, operation)
        or row[3] < int(time.time())
    ):
        raise ApprovalExpired
    return row[2]


def require_approval(fn: Callable[..., Any]) -> Callable[..., Any]:
    """Swap the ``approval`` token for what it approved, or refuse."""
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
        try:
            bound.arguments["approval"] = await redeem(
                bound.arguments["approval"], user, name
            )
        except ApprovalExpired as e:
            raise ToolError(str(e)) from e
        return await fn(*bound.args, **bound.kwargs)

    return wrapper
