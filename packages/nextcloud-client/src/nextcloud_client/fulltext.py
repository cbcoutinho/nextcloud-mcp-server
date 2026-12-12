"""Nextcloud Full Text Search client (apps ``fulltextsearch`` + ``files_fulltextsearch``).

Searches file *contents* through Nextcloud, never Elasticsearch directly, so
Nextcloud's sharing/ACL rules decide what the calling user sees.

Endpoint: ``GET /index.php/apps/fulltextsearch/v1/remote?request=<json>``
(``ApiController::searchFromRemote``: ``@NoAdminRequired``, ``@NoCSRFRequired``).
``request`` is the JSON form of ``OCA\\FullTextSearch\\Model\\SearchRequest``.
The answer is ``{"result": [{"provider": {...}, "documents": [...],
"meta": {...}}], "status": 1, ...}``. For the ``files`` provider a document's
``id`` is the Nextcloud file id. On failure (Elasticsearch unreachable, unknown
provider) the controller answers HTTP 500 with ``{"status": -1, "exception":
..., "message": ...}``.
"""

import json
import logging
import math
from typing import Any

from httpx2 import HTTPStatusError, Response

from .base import BaseNextcloudClient

logger = logging.getLogger(__name__)

FILES_PROVIDER_ID = "files"


def _score(value: Any) -> float:
    """``IndexDocument::$score`` is a PHP string ("0", "1.23"). Non-numbers → 0."""
    try:
        score = float(value)
    except (TypeError, ValueError):
        return 0.0
    return score if math.isfinite(score) else 0.0


def build_search_request(query: str, page: int, size: int) -> dict[str, Any]:
    """The ``SearchRequest`` JSON for a files-provider search (``page`` is 1-based)."""
    return {
        "providers": [FILES_PROVIDER_ID],
        "search": query,
        "page": page,
        "size": size,
        "options": {},
        "tags": [],
        "subtags": [],
        "parts": [],
    }


def _parse_document(doc: Any) -> dict[str, Any] | None:
    if not isinstance(doc, dict):
        return None
    try:
        file_id = int(doc["id"])
    except (KeyError, TypeError, ValueError, OverflowError):
        return None
    excerpts = doc.get("excerpts")
    first = excerpts[0] if isinstance(excerpts, list) and excerpts else None
    excerpt = first.get("excerpt") if isinstance(first, dict) else None
    return {
        "file_id": file_id,
        "title": str(doc.get("title") or ""),
        "score": _score(doc.get("score")),
        # Plain text: fulltextsearch_elasticsearch highlights with
        # ``pre_tags => ['']`` (SearchMappingService), so there is no markup.
        "excerpt": excerpt.strip() if isinstance(excerpt, str) else "",
    }


def _provider_total(provider_result: dict[str, Any]) -> int:
    """``meta.total`` of one provider group, 0 when absent or not an int."""
    meta = provider_result.get("meta")
    total = meta.get("total") if isinstance(meta, dict) else None
    if isinstance(total, int) and not isinstance(total, bool):
        return total
    return 0


def _provider_hits(provider_result: dict[str, Any]) -> list[dict[str, Any]]:
    """The usable documents of one provider group, others skipped (logged)."""
    documents = provider_result.get("documents")
    hits: list[dict[str, Any]] = []
    for doc in documents if isinstance(documents, list) else []:
        hit = _parse_document(doc)
        if hit is None:
            logger.debug("Skipping unusable full-text document: %r", doc)
            continue
        hits.append(hit)
    return hits


def parse_search_response(data: Any, page: int, size: int) -> dict[str, Any]:
    """Map the ``/v1/remote`` body to ``{"hits": [...], "has_more": bool}``.

    Never raises: documents without a numeric file id, or of an unexpected
    shape, are skipped (logged at debug). Each hit carries ``file_id``,
    ``title``, ``score`` and the first ``excerpt`` ("" if none).
    """
    results = data.get("result") if isinstance(data, dict) else None
    groups = (
        [r for r in results if isinstance(r, dict)] if isinstance(results, list) else []
    )
    hits = [hit for group in groups for hit in _provider_hits(group)]
    total = sum(_provider_total(group) for group in groups)
    return {"hits": hits, "has_more": page * size < total}


def server_error_detail(response: Response) -> str | None:
    """The controller's ``exception: message`` from a failed answer, if present."""
    try:
        body = response.json()
    except ValueError:
        return None
    if not isinstance(body, dict):
        return None
    message = body.get("message")
    exception = body.get("exception")
    if not message and not exception:
        return None
    return ": ".join(str(p) for p in (exception, message) if p)


class FullTextSearchClient(BaseNextcloudClient):
    """Client for the Nextcloud Full Text Search remote API."""

    app_name = "fulltextsearch"

    async def search_files(
        self, query: str, page: int = 1, size: int = 20
    ) -> dict[str, Any]:
        """Search file contents.

        Returns ``{"hits": [...], "has_more": bool, "message": str | None}``.
        A 404 (``fulltextsearch`` not installed/enabled for the user) yields an
        empty result with a message. Other HTTP errors (401, 5xx, e.g.
        Elasticsearch unreachable) propagate as ``HTTPStatusError``. 429 is
        retried by ``_make_request``.
        """
        payload = json.dumps(build_search_request(query, page, size))
        try:
            response = await self._make_request(
                "GET",
                "/apps/fulltextsearch/v1/remote",
                params={"request": payload},
                headers={"Accept": "application/json"},
            )
        except HTTPStatusError as e:
            if e.response.status_code == 404:
                logger.debug("fulltextsearch endpoint returned 404: %s", e)
                return {
                    "hits": [],
                    "has_more": False,
                    "message": (
                        "Full-text search is not available: the fulltextsearch "
                        "app is not enabled for this user."
                    ),
                }
            raise

        try:
            data = response.json()
        except ValueError:
            logger.warning(
                "fulltextsearch answered %s with a non-JSON body (%s)",
                response.status_code,
                response.headers.get("content-type"),
            )
            return {
                "hits": [],
                "has_more": False,
                "message": "Full-text search returned an unreadable response.",
            }
        result = parse_search_response(data, page, size)
        result["message"] = None
        return result
