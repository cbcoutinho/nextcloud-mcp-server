"""Resolve the collective a Collectives page belongs to.

The Collectives API addresses a page by ``(collective_id, page_id)``. The
scanner always knows the collective; a webhook event only carries it when
Astrolabe could read it from the mount. For the rest the processor tries, in
order:

1. the task metadata;
2. the collective the page was indexed under (any of its Qdrant points);
3. the user's collectives and their pages from the Collectives API, cached per
   user for :data:`COLLECTIVE_LOOKUP_TTL_SECONDS`.

``None`` means the page could not be placed; the caller drops the task and the
scanner picks the page up on its next pass.
"""

from __future__ import annotations

import logging
import time
from collections.abc import Mapping
from typing import TYPE_CHECKING

from nextcloud_mcp_server.search.context import _get_collective_id_from_qdrant
from nextcloud_mcp_server.utils.validation import is_valid_nextcloud_doc_id
from nextcloud_mcp_server.vector.collective_content import COLLECTIVE_ID_KEY

if TYPE_CHECKING:
    from nextcloud_client import NextcloudClient

logger = logging.getLogger(__name__)

#: How long a user's page -> collective map from the Collectives API is reused.
COLLECTIVE_LOOKUP_TTL_SECONDS = 60.0

#: A page missing from a cached map triggers a refresh only when the map is at
#: least this old, so a page created after the map was built is still found
#: while a stream of unresolvable pages costs at most one listing per interval.
_REFRESH_ON_MISS_AFTER_SECONDS = 5.0

# user_id -> (monotonic time the map was built, page_id -> collective_id)
_page_maps: dict[str, tuple[float, dict[int, int]]] = {}


def clear_collective_lookup_cache() -> None:
    """Forget every cached page map (tests, or after a credentials change)."""
    _page_maps.clear()


def collective_id_from_metadata(metadata: Mapping[str, object] | None) -> int | None:
    """The collective id carried in task metadata, when it is a valid id."""
    raw = (metadata or {}).get(COLLECTIVE_ID_KEY)
    if raw is None or isinstance(raw, bool) or not is_valid_nextcloud_doc_id(str(raw)):
        return None
    return int(str(raw))


async def _build_page_map(nc_client: NextcloudClient) -> dict[int, int]:
    """Map every page the user can see to its collective."""
    page_map: dict[int, int] = {}
    for collective in await nc_client.collectives.get_collectives():
        collective_id = collective.get("id")
        if not isinstance(collective_id, int):
            continue
        try:
            pages = await nc_client.collectives.get_pages(collective_id)
        except Exception:
            # One unreadable collective should not hide the pages of the rest.
            logger.warning(
                "Could not list pages of collective %s", collective_id, exc_info=True
            )
            continue
        for page in pages:
            page_id = page.get("id")
            if isinstance(page_id, int):
                page_map[page_id] = collective_id
    return page_map


async def _collective_id_from_api(
    nc_client: NextcloudClient, user_id: str, page_id: int
) -> int | None:
    now = time.monotonic()
    cached = _page_maps.get(user_id)
    if cached is not None and now - cached[0] < COLLECTIVE_LOOKUP_TTL_SECONDS:
        built_at, page_map = cached
        if page_id in page_map:
            return page_map[page_id]
        if now - built_at < _REFRESH_ON_MISS_AFTER_SECONDS:
            return None
    try:
        page_map = await _build_page_map(nc_client)
    except Exception:
        logger.warning(
            "Could not list collectives for %s to place page %s",
            user_id,
            page_id,
            exc_info=True,
        )
        return None
    _page_maps[user_id] = (now, page_map)
    return page_map.get(page_id)


async def resolve_collective_id(
    nc_client: NextcloudClient,
    user_id: str,
    page_id: str,
    metadata: Mapping[str, object] | None,
) -> int | None:
    """The collective of ``page_id`` for ``user_id``, or ``None`` if unknown."""
    collective_id = collective_id_from_metadata(metadata)
    if collective_id is not None:
        return collective_id
    if not is_valid_nextcloud_doc_id(page_id):
        return None
    collective_id = await _get_collective_id_from_qdrant(page_id)
    if collective_id is not None:
        return collective_id
    return await _collective_id_from_api(nc_client, user_id, int(page_id))
