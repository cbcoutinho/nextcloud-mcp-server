"""Operator re-drive of terminal dead-letter markers (Deck card #523).

``POST /api/v1/admin/dead-letters/redrive`` removes the terminal dead-letter
markers that match a filter, so the next scan re-queues those documents through
the normal freshness gate. It is the targeted alternative to changing
``tiers_sig`` (for example via ``DOCUMENT_MAX_PDF_SIZE_MB``), which invalidates
every dead letter at once.

Request body (JSON)::

    {"dry_run": true, "reason": "error", "failed_after": 1700000000,
     "failed_before": 1700086400, "doc_type": "file", "path_prefix": "/Scans/"}

``dry_run`` defaults to true; at least one filter key is required, so an empty
body cannot clear everything by accident. The response is
``{"dry_run", "matched", "deleted", "sample", "by_reason"}`` with at most 20
sample entries. Failed placeholders are cleared too when ``reason`` is absent
or ``placeholder_failed`` (Deck #2826), through the same core function as the
control-plane route ``/internal/vector-store/failed-documents/clear``.
"""

from __future__ import annotations

import json
import logging
from typing import Any

from starlette.requests import Request
from starlette.responses import JSONResponse

from nextcloud_mcp_server.api.management import (
    AdminScopeRequired,
    require_admin_scope,
)
from nextcloud_mcp_server.config import get_settings
from nextcloud_mcp_server.vector.dead_letter import RedriveError, redrive_dead_letters

logger = logging.getLogger(__name__)

_STR_FILTERS = ("reason", "doc_type", "path_prefix")
_INT_FILTERS = ("failed_after", "failed_before")
FILTER_KEYS = _STR_FILTERS + _INT_FILTERS
_ALLOWED_KEYS = frozenset(FILTER_KEYS) | {"dry_run"}


def _bad_request(message: str) -> JSONResponse:
    return JSONResponse({"error": message}, status_code=400)


def _parse_body(raw: Any) -> dict[str, Any] | JSONResponse:
    """Validate the request body; return the redrive kwargs or a 400."""
    if not isinstance(raw, dict):
        return _bad_request("request body must be a JSON object")
    unknown = sorted(set(raw) - _ALLOWED_KEYS)
    if unknown:
        return _bad_request(f"unknown key(s): {', '.join(unknown)}")

    dry_run = raw.get("dry_run", True)
    if not isinstance(dry_run, bool):
        return _bad_request("dry_run must be a boolean")

    kwargs: dict[str, Any] = {"dry_run": dry_run}
    for key in _STR_FILTERS:
        if raw.get(key) is None:
            continue
        value = raw[key]
        if not isinstance(value, str) or not value:
            return _bad_request(f"{key} must be a non-empty string")
        kwargs[key] = value
    for key in _INT_FILTERS:
        if raw.get(key) is None:
            continue
        value = raw[key]
        if not isinstance(value, int) or isinstance(value, bool):
            return _bad_request(f"{key} must be an integer (unix seconds)")
        kwargs[key] = value

    if not any(key in kwargs for key in FILTER_KEYS):
        return _bad_request(
            f"at least one filter is required: {', '.join(FILTER_KEYS)}"
        )
    after, before = kwargs.get("failed_after"), kwargs.get("failed_before")
    if after is not None and before is not None and after > before:
        return _bad_request("failed_after must not be later than failed_before")
    return kwargs


async def handle_dead_letter_redrive(request: Request) -> JSONResponse:
    # Same auth shape as payload_backfill: a clean 404 when there is no OAuth
    # context, 403 without the admin scope, 401 on any other auth failure.
    if getattr(request.app.state, "oauth_context", None) is None:
        return JSONResponse(
            {"error": "admin API requires an OAuth-capable deployment"},
            status_code=404,
        )
    try:
        await require_admin_scope(request)
    except AdminScopeRequired:
        return JSONResponse({"error": "admin scope required"}, status_code=403)
    except Exception:
        return JSONResponse({"error": "unauthorized"}, status_code=401)

    settings = get_settings()
    if not settings.vector_sync_enabled:
        return JSONResponse({"error": "vector sync disabled"}, status_code=404)

    try:
        raw = await request.json()
    except (json.JSONDecodeError, UnicodeDecodeError):
        return _bad_request("request body must be valid JSON")
    parsed = _parse_body(raw)
    if isinstance(parsed, JSONResponse):
        return parsed

    # Log the filter keys and values, but never a document path: path_prefix is
    # an operator-supplied path, so only whether it was given is logged.
    log_filter = {
        k: ("<set>" if k == "path_prefix" else v)
        for k, v in parsed.items()
        if k != "dry_run"
    }
    try:
        result = await redrive_dead_letters(**parsed)
    except RedriveError as e:
        logger.exception(
            "Dead-letter re-drive failed (dry_run=%s, filter=%s): matched=%s "
            "deleted=%s before the error",
            parsed["dry_run"],
            log_filter,
            e.matched,
            e.deleted,
        )
        return JSONResponse(
            {
                "error": str(e),
                "dry_run": parsed["dry_run"],
                "matched": e.matched,
                "deleted": e.deleted,
                "by_reason": e.by_reason,
            },
            status_code=503,
        )

    logger.info(
        "Dead-letter re-drive (dry_run=%s, filter=%s): matched=%s deleted=%s",
        result["dry_run"],
        log_filter,
        result["matched"],
        result["deleted"],
    )
    return JSONResponse(result)
