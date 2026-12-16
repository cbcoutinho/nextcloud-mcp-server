"""Client for Nextcloud's Unified Search OCS API (core, not an app).

Two routes, both served by ``core/Controller/UnifiedSearchController.php``:

* ``GET /ocs/v2.php/search/providers`` lists the search providers registered
  for the calling user, each ``{id, appId, name, icon, order, triggers,
  filters, inAppSearch, ...}``.
* ``GET /ocs/v2.php/search/providers/{providerId}/search`` runs one provider
  and answers ``{name, isPaginated, entries[], cursor}``.

Nextcloud answers 400 when a request sends a filter the provider does not
support, or when no valid filter remains (a blank ``term``). The reason is in
the OCS body, so :class:`UnifiedSearchError` carries it rather than the bare
HTTP status. ``limit`` is capped server-side by
``unified-search.max-results-per-request`` (25 by default), and ``cursor`` is
opaque: pass back what the previous page returned.

Results are filtered by Nextcloud's own ACLs for the calling user.
"""

from typing import Any
from urllib.parse import quote

from httpx2 import HTTPStatusError

from .base import BaseNextcloudClient
from .ocs import OCS_REQUEST_HEADERS, describe_ocs_failure, parse_ocs_envelope

API_BASE = "/ocs/v2.php/search/providers"


class UnifiedSearchError(Exception):
    """Nextcloud refused a Unified Search request; ``message`` is its reason."""

    def __init__(self, status_code: int, message: str):
        self.status_code = status_code
        self.message = message
        super().__init__(f"Unified Search error (HTTP {status_code}): {message}")


def _unwrap(payload: Any) -> Any:
    """``ocs.data`` of a successful envelope, else :class:`UnifiedSearchError`."""
    envelope = parse_ocs_envelope(payload)
    if not envelope.is_success:
        raise UnifiedSearchError(
            envelope.status_code,
            describe_ocs_failure(envelope.status_code, envelope.message),
        )
    return envelope.data


def _rejection_message(error: HTTPStatusError) -> str:
    """Nextcloud's reason for a 4xx answer from the search route.

    The controller returns ``DataResponse($e->getMessage(), 400)``, so the reason
    is the OCS ``data`` string; ``meta.message`` is the fallback.
    """
    try:
        body = error.response.json()
    except ValueError:
        return error.response.text[:200] or "Bad request"
    envelope = parse_ocs_envelope(body)
    if isinstance(envelope.data, str) and envelope.data:
        return envelope.data
    return envelope.message


class UnifiedSearchClient(BaseNextcloudClient):
    """Query the providers Nextcloud registered with Unified Search."""

    app_name = "unified_search"

    async def list_providers(self) -> list[dict[str, Any]]:
        """The providers available to the calling user, in Nextcloud's order."""
        response = await self._make_request(
            "GET", API_BASE, headers=dict(OCS_REQUEST_HEADERS)
        )
        data = _unwrap(response.json())
        if not isinstance(data, list):
            return []
        return [p for p in data if isinstance(p, dict)]

    async def search(
        self,
        provider_id: str,
        term: str,
        *,
        since: str | None = None,
        until: str | None = None,
        person: str | None = None,
        limit: int | None = None,
        cursor: str | int | None = None,
    ) -> dict[str, Any]:
        """Run one provider's search as the calling user.

        Optional parameters are sent only when set: a provider that does not
        support a filter answers 400 even for an empty value.

        Raises:
            UnifiedSearchError: Nextcloud rejected the request (HTTP 400, e.g. an
                unsupported filter), with its message; or the envelope reported
                a failure.
            HTTPStatusError: Any other non-2xx answer.
        """
        params: dict[str, Any] = {"term": term}
        optional = {
            "since": since,
            "until": until,
            "person": person,
            "limit": limit,
            "cursor": cursor,
        }
        params |= {k: v for k, v in optional.items() if v is not None}
        path = f"{API_BASE}/{quote(provider_id, safe='')}/search"
        try:
            response = await self._make_request(
                "GET", path, params=params, headers=dict(OCS_REQUEST_HEADERS)
            )
        except HTTPStatusError as e:
            if e.response.status_code != 400:
                raise
            raise UnifiedSearchError(400, _rejection_message(e)) from e
        data = _unwrap(response.json())
        return data if isinstance(data, dict) else {}
