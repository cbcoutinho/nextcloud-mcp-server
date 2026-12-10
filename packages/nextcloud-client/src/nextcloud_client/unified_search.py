"""Client for Nextcloud's Unified Search OCS API (core).

Unified Search is the search behind the magnifier in the Nextcloud header. Every
app can register a provider (``files``, ``calendar``, ``mail``, ``talk-message``,
``fulltextsearch``, ...), and a search is always run against one provider:

* ``GET /ocs/v2.php/search/providers`` lists the providers visible to the user.
* ``GET /ocs/v2.php/search/providers/{providerId}/search?term=...`` runs one.

Three properties of that API shape this client:

* **Paging is provider-defined.** ``cursor`` is opaque: an offset for some
  providers, a timestamp or id for others. It is passed back unchanged.
* **``limit`` is clamped by the server** to the core app setting
  ``unified_search.max_results_per_request``; a larger value is not an error.
* **An unknown provider is not a 404.** Nextcloud throws an
  ``InvalidArgumentException`` that is not caught in the controller, so the
  answer is a 5xx. Callers that want a clean error check the id against
  :meth:`UnifiedSearchClient.list_providers`.
"""

import re
from typing import Any

from .base import BaseNextcloudClient
from .ocs import OCS_REQUEST_HEADERS

API_BASE = "/ocs/v2.php/search/providers"

#: Provider ids are app-defined slugs (``files``, ``talk-message``,
#: ``paperless_unified_search``). The id is a path segment, so anything else
#: (a slash, a leading dot) could walk to another OCS route.
PROVIDER_ID = re.compile(r"[A-Za-z0-9_-][A-Za-z0-9_.-]*")


class UnifiedSearchClient(BaseNextcloudClient):
    """Client for the Nextcloud Unified Search providers."""

    app_name = "unified_search"

    async def list_providers(self) -> list[dict[str, Any]]:
        """The search providers visible to the user, in display order."""
        response = await self._make_request(
            "GET", API_BASE, headers=dict(OCS_REQUEST_HEADERS)
        )
        return response.json()["ocs"]["data"] or []

    async def search(
        self,
        provider: str,
        term: str,
        limit: int = 20,
        cursor: int | str | None = None,
    ) -> dict[str, Any]:
        """Run one provider's search.

        Args:
            provider: Provider id from :meth:`list_providers`
            term: The search term
            limit: Entries to return; the server clamps it
            cursor: ``cursor`` of the previous page, to read on

        Returns:
            The OCS ``data``: ``name``, ``isPaginated``, ``entries``, ``cursor``.

        Raises:
            ValueError: ``provider`` is not a valid provider id
            HTTPStatusError: 400 for a term below the instance's minimum
                length or an unsupported filter; 5xx for an unknown provider
        """
        if not PROVIDER_ID.fullmatch(provider):
            raise ValueError(f"Invalid unified search provider id: {provider!r}")
        params: dict[str, Any] = {"term": term, "limit": limit}
        if cursor is not None:
            params["cursor"] = cursor
        response = await self._make_request(
            "GET",
            f"{API_BASE}/{provider}/search",
            params=params,
            headers=dict(OCS_REQUEST_HEADERS),
        )
        return response.json()["ocs"]["data"]
