"""Client for the Nextcloud Pantry app (``pantry``).

Covers houses, checklists, categories and checklist items: what a household
shopping list needs. Inventories, templates, photos, notes, stores and shopping
sessions are deliberately not wrapped yet.

See https://github.com/chenasraf/nextcloud-pantry (``openapi.json``).
"""

import logging
from typing import Any

from .base import BaseNextcloudClient
from .ocs import OCS_REQUEST_HEADERS

logger = logging.getLogger(__name__)

#: The largest page each route accepts. Pantry answers 500 above it.
MAX_PAGE = 500  # houses, lists, categories: int<1, 500>
MAX_ITEMS = 1000  # checklist items: int<1, 1000>


class PantryClient(BaseNextcloudClient):
    """Client for Nextcloud Pantry app operations."""

    app_name = "pantry"

    API_BASE = "/ocs/v2.php/apps/pantry/api"

    # Own copy -- see the note in GroupsClient.
    _OCS_HEADERS: dict[str, str] = dict(OCS_REQUEST_HEADERS)

    async def _ocs(self, method: str, path: str, **kwargs: Any) -> Any:
        """Issue an OCS request and hand back ``ocs.data``.

        ``/ocs/v2.php`` mirrors the OCS status onto the HTTP status, which
        ``_make_request`` already raises on, so unwrapping is all that is left.
        """
        response = await self._make_request(
            method, f"{self.API_BASE}{path}", headers=self._OCS_HEADERS, **kwargs
        )
        if not response.content:
            return None
        return response.json()["ocs"]["data"]

    # --- Houses ---

    async def get_houses(self) -> list[dict[str, Any]]:
        """Get every house the user is a member of."""
        return await self._ocs("GET", "/houses", params={"limit": MAX_PAGE})

    # --- Checklists ---

    async def get_lists(self, house_id: int) -> list[dict[str, Any]]:
        """Get the active (not archived, not deleted) checklists of a house."""
        return await self._ocs(
            "GET", f"/houses/{house_id}/lists", params={"limit": MAX_PAGE}
        )

    # --- Categories ---

    async def get_categories(self, house_id: int) -> list[dict[str, Any]]:
        """Get the item categories of a house."""
        return await self._ocs(
            "GET", f"/houses/{house_id}/categories", params={"limit": MAX_PAGE}
        )

    # --- Items ---

    async def get_items(self, house_id: int, list_id: int) -> list[dict[str, Any]]:
        """Get the items of a checklist, done ones included.

        shortcut: one page of ``MAX_ITEMS`` items; page with ``offset`` if a real
        list ever grows past it.
        """
        return await self._ocs(
            "GET",
            f"/houses/{house_id}/lists/{list_id}/items",
            params={"limit": MAX_ITEMS},
        )

    async def add_item(
        self,
        house_id: int,
        list_id: int,
        name: str,
        quantity: str | None = None,
        category_id: int | None = None,
        description: str | None = None,
    ) -> dict[str, Any]:
        """Add an item to a checklist.

        Raises:
            HTTPStatusError: 404 if the house or list is missing, 403 without
                permission to add items.
        """
        payload: dict[str, Any] = {"name": name}
        if quantity is not None:
            payload["quantity"] = quantity
        if category_id is not None:
            payload["categoryId"] = category_id
        if description is not None:
            payload["description"] = description
        return await self._ocs(
            "POST", f"/houses/{house_id}/lists/{list_id}/items", json=payload
        )

    async def update_item(
        self, house_id: int, list_id: int, item_id: int, fields: dict[str, Any]
    ) -> dict[str, Any]:
        """Update an item's fields.

        Args:
            fields: Pantry field names (``name``, ``quantity``, ``categoryId``,
                ``description``, ...). Only the keys present are changed.
        """
        return await self._ocs(
            "PATCH", f"/houses/{house_id}/lists/{list_id}/items/{item_id}", json=fields
        )

    async def set_item_done(
        self, house_id: int, list_id: int, item_id: int, done: bool
    ) -> dict[str, Any]:
        """Toggle an item towards ``done``.

        Pantry 0.39 and later honour ``done`` as the target state. Older
        versions ignore it and always flip, so call this only for an item whose
        current state differs from ``done``.
        """
        return await self._ocs(
            "POST",
            f"/houses/{house_id}/lists/{list_id}/items/{item_id}/toggle",
            json={"done": done},
        )

    async def delete_items(self, house_id: int, item_ids: list[int]) -> dict[str, Any]:
        """Move several items to the house trash, where they can be restored."""
        return await self._ocs(
            "POST",
            f"/houses/{house_id}/items/batch/delete",
            json={"itemIds": item_ids, "permanent": False},
        )
