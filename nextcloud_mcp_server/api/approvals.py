"""``POST /api/v1/approvals/summary``: the summary an approval token was minted
with, for Astrolabe's host dialog (ADR-047, contract C6).

Astrolabe calls it with the user's bearer token before it asks the person to
confirm a ``person=True`` tool, and shows the answer in its own dialog, outside
the page. So the dialog shows what the server wrote, never what the page says.
It only reads: the token stays redeemable.
"""

import re

from starlette.requests import Request
from starlette.responses import JSONResponse

from nextcloud_mcp_server.api.management import authenticate
from nextcloud_mcp_server.apps.approvals import summary_for

# C1: the lowercase hex SHA-256 of the approval token.
_TOKEN_HASH = re.compile(r"[0-9a-f]{64}")
_MAX_TOOL_NAME = 128


def _bad_request(message: str) -> JSONResponse:
    return JSONResponse({"error": message}, status_code=400)


async def approval_summary(request: Request) -> JSONResponse:
    """``{"token_hash", "tool"}`` -> ``200 {"summary"}``, or ``404 {"error"}``
    for an unknown, spent or expired token, another user's or tool's, or one
    without a summary. ``400`` for a malformed body, ``401`` without a valid
    bearer token."""
    user = await authenticate(request)
    if isinstance(user, JSONResponse):
        return user
    try:
        body = await request.json()
    except ValueError:
        return _bad_request("the body is not JSON")
    if not isinstance(body, dict):
        return _bad_request("the body is not a JSON object")
    token_hash, tool = body.get("token_hash"), body.get("tool")
    if not isinstance(token_hash, str) or not _TOKEN_HASH.fullmatch(token_hash):
        return _bad_request("token_hash must be a lowercase hex SHA-256")
    if not isinstance(tool, str) or not 0 < len(tool) <= _MAX_TOOL_NAME:
        return _bad_request("tool must be a tool name")
    summary = await summary_for(token_hash, user, tool)
    if summary is None:
        # One answer for every miss, so it tells nothing about other users'
        # tokens.
        return JSONResponse({"error": "no such approval"}, status_code=404)
    return JSONResponse({"summary": summary})
