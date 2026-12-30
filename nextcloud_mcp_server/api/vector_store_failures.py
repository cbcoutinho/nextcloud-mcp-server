"""``POST /internal/vector-store/failed-documents/clear`` (Deck #2826).

The platform route the control plane calls to retry a tenant's failed
documents. It clears terminal dead-letter markers and failed placeholders
through :func:`clear_failed_documents`, so the next scan queues those
documents again through its normal gate; it queues nothing itself.

The route exists only when vector sync is enabled and
``VECTOR_STORE_FAILURES_TOKEN`` is set; a request must carry that token as a
bearer. It has its own secret rather than the status route's: the status route
only reads, this one deletes failure state, so each secret can be issued,
rotated or withdrawn alone.

Request body (JSON)::

    {"dry_run": true, "reasons": ["timeout", "placeholder_failed"]}

``dry_run`` defaults to true; without ``reasons`` every reason is cleared. The
response is ``{"dry_run", "complete", "matched", "cleared", "by_reason"}``;
a store error answers 503 with the counts so far and ``"complete": false``.
"""

from __future__ import annotations

import hmac
import json
import logging
from typing import Any

from starlette.requests import Request
from starlette.responses import JSONResponse, Response
from starlette.routing import Route

from nextcloud_mcp_server.config import get_settings

logger = logging.getLogger(__name__)

PATH = "/internal/vector-store/failed-documents/clear"
_ALLOWED_KEYS = frozenset({"dry_run", "reasons"})


def _bad_request(message: str) -> JSONResponse:
    return JSONResponse({"error": message}, status_code=400)


def parse_body(raw: Any) -> dict[str, Any] | str:
    """The clear kwargs for a valid body, else the 400 message."""
    if not isinstance(raw, dict):
        return "request body must be a JSON object"
    unknown = sorted(set(raw) - _ALLOWED_KEYS)
    if unknown:
        return f"unknown key(s): {', '.join(unknown)}"
    dry_run = raw.get("dry_run", True)
    if not isinstance(dry_run, bool):
        return "dry_run must be a boolean"
    kwargs: dict[str, Any] = {"dry_run": dry_run, "reasons": None}
    if "reasons" in raw:
        reasons = raw["reasons"]
        if not isinstance(reasons, list) or not reasons:
            return "reasons must be a non-empty list"
        if not all(isinstance(r, str) and r for r in reasons):
            return "each reason must be a non-empty string"
        kwargs["reasons"] = reasons
    return kwargs


def _body(
    *, dry_run: bool, complete: bool, matched: int, cleared: int, by_reason: dict
) -> dict[str, Any]:
    return {
        "dry_run": dry_run,
        "complete": complete,
        "matched": matched,
        "cleared": cleared,
        "by_reason": {
            reason: {"matched": c["matched"], "cleared": c["cleared"]}
            for reason, c in by_reason.items()
            if c["matched"] > 0
        },
    }


def _authorized(request: Request) -> bool:
    token = get_settings().vector_store_failures_token or ""
    provided = request.headers.get("authorization", "").encode("utf-8")
    expected = f"Bearer {token}".encode("utf-8")
    return bool(token) and hmac.compare_digest(provided, expected)


async def clear_failed_documents_route(request: Request) -> Response:
    if not _authorized(request):
        return Response(status_code=401)
    try:
        raw = await request.json()
    except (json.JSONDecodeError, UnicodeDecodeError):
        return _bad_request("request body must be valid JSON")
    parsed = parse_body(raw)
    if isinstance(parsed, str):
        return _bad_request(parsed)

    # Imported here, not at module load: dead_letter pulls in the semantic
    # stack (fastembed), which a core-only install lacks. The route is mounted
    # only with vector sync on, which already needs that stack.
    from nextcloud_mcp_server.vector.dead_letter import (  # noqa: PLC0415
        RedriveError,
        clear_failed_documents,
    )

    # One summary line per call: flag, reasons and counts, never ids or paths.
    try:
        result = await clear_failed_documents(**parsed)
    except RedriveError as e:
        body = _body(
            dry_run=parsed["dry_run"],
            complete=False,
            matched=e.matched,
            cleared=e.deleted,
            by_reason=e.by_reason,
        )
        logger.error(
            "Failed-documents clear interrupted (dry_run=%s, reasons=%s): "
            "matched=%s cleared=%s by_reason=%s: %s",
            parsed["dry_run"],
            parsed["reasons"],
            body["matched"],
            body["cleared"],
            body["by_reason"],
            type(e.__cause__).__name__ if e.__cause__ else "error",
        )
        return JSONResponse(body, status_code=503)

    body = _body(
        dry_run=result["dry_run"],
        complete=True,
        matched=result["matched"],
        cleared=result["cleared"],
        by_reason=result["by_reason"],
    )
    logger.info(
        "Failed-documents clear (dry_run=%s, reasons=%s): matched=%s cleared=%s "
        "by_reason=%s",
        body["dry_run"],
        parsed["reasons"],
        body["matched"],
        body["cleared"],
        body["by_reason"],
    )
    return JSONResponse(body)


def vector_store_failures_routes(settings) -> list[Route]:
    """The route when vector sync is on and the token is set, else none."""
    if not (settings.vector_sync_enabled and settings.vector_store_failures_token):
        return []
    return [Route(PATH, clear_failed_documents_route, methods=["POST"])]
