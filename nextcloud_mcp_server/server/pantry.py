"""MCP tools for the Nextcloud Pantry app.

Pantry nests everything under a house: lists, categories and items all live at
``/houses/{houseId}/...``. The tools take the house and the checklist by name or
ID, so a caller can say "add milk to Groceries" without listing IDs first. A
name that matches several entries is refused with the candidates, so the model
asks rather than guesses.
"""

import logging
import re
from collections.abc import Generator
from contextlib import contextmanager
from typing import Any

from httpx2 import HTTPStatusError, RequestError
from mcp.server.mcpserver import Context, MCPServer
from mcp.shared.exceptions import MCPError
from mcp.types import INTERNAL_ERROR, INVALID_PARAMS, ToolAnnotations
from nextcloud_client import NextcloudClient

from nextcloud_mcp_server.auth import require_scopes
from nextcloud_mcp_server.capabilities import require_capability
from nextcloud_mcp_server.context import get_client
from nextcloud_mcp_server.errors import error_code_for_status
from nextcloud_mcp_server.models.pantry import (
    AddPantryItemsResponse,
    ListPantryCategoriesResponse,
    ListPantryHousesResponse,
    ListPantryItemsResponse,
    ListPantryListsResponse,
    PantryCategory,
    PantryHouse,
    PantryItem,
    PantryItemInput,
    PantryItemResponse,
    PantryItemsResponse,
    PantryList,
    RemovePantryItemsResponse,
)
from nextcloud_mcp_server.observability.metrics import instrument_tool

logger = logging.getLogger(__name__)


@contextmanager
def _pantry_errors(action: str) -> Generator[None]:
    """Re-raise a Pantry failure as the message the model should act on."""
    try:
        yield
    except RequestError as e:
        raise MCPError(code=INTERNAL_ERROR, message=f"Network error {action}: {e}")
    except HTTPStatusError as e:
        status = e.response.status_code
        if status == 404:
            detail = "not found, or you are not a member of that house"
        elif status == 403:
            detail = "you do not have permission for this in that house"
        else:
            detail = f"server error ({status})"
        raise MCPError(
            code=error_code_for_status(status), message=f"Failed {action}: {detail}"
        )


def pick(kind: str, query: str, options: list[dict[str, Any]]) -> dict[str, Any]:
    """The one entry of ``options`` that ``query`` names, by ID or by name.

    An exact (case-insensitive) name wins over a partial one, so "Casa" picks
    "Casa" even when "Casa playa" exists. Anything other than a single match
    raises with the candidates, so the model can ask the user.
    """
    wanted = query.strip().casefold()
    if wanted.isdigit():
        by_id = [o for o in options if o["id"] == int(wanted)]
        if by_id:
            return by_id[0]
    exact = [o for o in options if o["name"].casefold() == wanted]
    matches = exact or [o for o in options if wanted in o["name"].casefold()]
    if len(matches) == 1:
        return matches[0]
    candidates = matches or options
    listed = ", ".join(f"'{o['name']}' (id {o['id']})" for o in candidates)
    if not matches:
        raise MCPError(
            code=INVALID_PARAMS, message=f"No {kind} matches '{query}'. Have: {listed}"
        )
    raise MCPError(
        code=INVALID_PARAMS, message=f"'{query}' matches several {kind}s: {listed}"
    )


async def _house_id(client: NextcloudClient, house: str | None) -> int:
    with _pantry_errors("listing Pantry houses"):
        houses = await client.pantry.get_houses()
    if house is not None:
        return pick("house", house, houses)["id"]
    if len(houses) == 1:
        return houses[0]["id"]
    if not houses:
        raise MCPError(
            code=INTERNAL_ERROR, message="You are not a member of any Pantry house"
        )
    listed = ", ".join(f"'{h['name']}' (id {h['id']})" for h in houses)
    raise MCPError(code=INVALID_PARAMS, message=f"Say which house: {listed}")


async def _house_and_list(
    client: NextcloudClient, house: str | None, checklist: str
) -> tuple[int, int]:
    house_id = await _house_id(client, house)
    with _pantry_errors(f"listing checklists of house {house_id}"):
        lists = await client.pantry.get_lists(house_id)
    return house_id, pick("checklist", checklist, lists)["id"]


async def _category_id(
    client: NextcloudClient, house_id: int, category: str, cache: list[dict]
) -> int:
    """Resolve a category name or ID, fetching the categories at most once."""
    if not cache:
        with _pantry_errors(f"listing categories of house {house_id}"):
            cache.extend(await client.pantry.get_categories(house_id))
    return pick("category", category, cache)["id"]


# A leading amount: "2", "1.5", "1,5", "1/2", "1 1/2", "1½" or "½".
_FRACTIONS = {"½": 1 / 2, "⅓": 1 / 3, "⅔": 2 / 3, "¼": 1 / 4, "¾": 3 / 4, "⅛": 1 / 8}
_AMOUNT = re.compile(
    r"\s*(\d+\s+\d+/\d+|\d+/\d+|\d+(?:[.,]\d+)?[½⅓⅔¼¾⅛]?|[½⅓⅔¼¾⅛])\s*(.*)",
    re.DOTALL,
)
# shortcut: a fixed list of English and Spanish units; an unknown unit stays
# in the name ("2 sprigs thyme"), which still reads fine on a shopping list.
_UNITS = frozenset(
    "g gr kg mg ml cl dl l lt oz lb lbs tsp tbsp cup cups pinch clove cloves can cans"
    " cucharada cucharadas cucharadita cucharaditas taza tazas pizca pizcas"
    " diente dientes lata latas sobre sobres".split()
)
_FILLER = re.compile(r"^(?:de|of)\s+", re.IGNORECASE)


def _amount(text: str) -> float:
    total = 0.0
    for part in text.replace(",", ".").split():
        if part[-1] in _FRACTIONS:
            total += _FRACTIONS[part[-1]] + (float(part[:-1]) if part[:-1] else 0)
        elif "/" in part:
            num, den = part.split("/")
            total += int(num) / int(den) if int(den) else 0
        else:
            total += float(part)
    return total


def ingredient_to_item(text: str, factor: float, description: str) -> PantryItemInput:
    """Split a Cookbook ingredient line into a Pantry item, scaling its amount.

    "200 g de harina" at ``factor=2`` becomes name "harina", quantity "400 g".
    A line with no leading amount is kept whole as the name.
    """
    match = _AMOUNT.match(text)
    if match is None or not match.group(2).strip():
        return PantryItemInput(name=text.strip()[:255], description=description)
    amount, rest = match.groups()
    if factor != 1:
        amount = f"{round(_amount(amount) * factor, 2):g}"
    unit, _, name = rest.partition(" ")
    if unit.rstrip(".").casefold() in _UNITS and name.strip():
        amount = f"{amount} {unit}"
        rest = name
    name = _FILLER.sub("", rest.strip()) or rest.strip()
    return PantryItemInput(
        name=name[:255], quantity=amount[:64], description=description
    )


def _servings(recipe_yield: object) -> int:
    """Cookbook's ``recipeYield`` as a positive int (it may be "4 servings")."""
    found = re.search(r"\d+", str(recipe_yield))
    return max(int(found.group()), 1) if found else 1


async def _add_items(
    client: NextcloudClient, house_id: int, list_id: int, items: list[PantryItemInput]
) -> AddPantryItemsResponse:
    """Add ``items`` to a checklist, skipping or reopening ones already there."""
    with _pantry_errors(f"listing items of checklist {list_id}"):
        current = await client.pantry.get_items(house_id, list_id)
    pending = {i["name"].strip().casefold(): i for i in current if not i["done"]}
    done = {i["name"].strip().casefold(): i for i in current if i["done"]}

    categories: list[dict] = []
    added: list[PantryItem] = []
    reopened: list[PantryItem] = []
    skipped: list[PantryItem] = []
    for item in items:
        key = item.name.strip().casefold()
        if key in pending:
            skipped.append(PantryItem(**pending[key]))
            continue
        category_id = (
            await _category_id(client, house_id, item.category, categories)
            if item.category is not None
            else None
        )
        progress = f"({len(added) + len(reopened)} of {len(items)} already done)"
        with _pantry_errors(f"adding '{item.name}' to checklist {list_id} {progress}"):
            if key in done:
                item_id = done[key]["id"]
                fields = {
                    "quantity": item.quantity,
                    "categoryId": category_id,
                    "description": item.description,
                }
                fields = {k: v for k, v in fields.items() if v is not None}
                if fields:
                    await client.pantry.update_item(house_id, list_id, item_id, fields)
                data = await client.pantry.set_item_done(
                    house_id, list_id, item_id, False
                )
                reopened.append(PantryItem(**data))
            else:
                data = await client.pantry.add_item(
                    house_id,
                    list_id,
                    name=item.name,
                    quantity=item.quantity,
                    category_id=category_id,
                    description=item.description,
                )
                added.append(PantryItem(**data))
        # The same name twice in one call is added once.
        pending[key] = data

    return AddPantryItemsResponse(
        house_id=house_id,
        list_id=list_id,
        added=added,
        reopened=reopened,
        skipped=skipped,
    )


def configure_pantry_tools(mcp: MCPServer):
    """Configure Pantry app MCP tools."""

    @mcp.tool(
        title="List Pantry Houses",
        annotations=ToolAnnotations(read_only_hint=True, open_world_hint=True),
    )
    @require_scopes("pantry.read")
    @instrument_tool
    async def nc_pantry_list_houses(ctx: Context) -> ListPantryHousesResponse:
        """List the Pantry houses (households) the user is a member of."""
        client = await get_client(ctx)
        with _pantry_errors("listing Pantry houses"):
            houses = [PantryHouse(**h) for h in await client.pantry.get_houses()]
        return ListPantryHousesResponse(houses=houses, total_count=len(houses))

    @mcp.tool(
        title="List Pantry Checklists",
        annotations=ToolAnnotations(read_only_hint=True, open_world_hint=True),
    )
    @require_scopes("pantry.read")
    @instrument_tool
    async def nc_pantry_list_lists(
        ctx: Context, house: str | None = None
    ) -> ListPantryListsResponse:
        """List the active checklists of a Pantry house.

        Args:
            house: House name or ID. Omit it when the user belongs to a single
                house.
        """
        client = await get_client(ctx)
        house_id = await _house_id(client, house)
        with _pantry_errors(f"listing checklists of house {house_id}"):
            lists = [PantryList(**x) for x in await client.pantry.get_lists(house_id)]
        return ListPantryListsResponse(
            house_id=house_id, lists=lists, total_count=len(lists)
        )

    @mcp.tool(
        title="List Pantry Categories",
        annotations=ToolAnnotations(read_only_hint=True, open_world_hint=True),
    )
    @require_scopes("pantry.read")
    @instrument_tool
    async def nc_pantry_list_categories(
        ctx: Context, house: str | None = None
    ) -> ListPantryCategoriesResponse:
        """List the item categories of a Pantry house.

        Args:
            house: House name or ID. Omit it when the user belongs to a single
                house.
        """
        client = await get_client(ctx)
        house_id = await _house_id(client, house)
        with _pantry_errors(f"listing categories of house {house_id}"):
            categories = [
                PantryCategory(**c)
                for c in await client.pantry.get_categories(house_id)
            ]
        return ListPantryCategoriesResponse(
            house_id=house_id, categories=categories, total_count=len(categories)
        )

    @mcp.tool(
        title="Get Pantry Checklist Items",
        annotations=ToolAnnotations(read_only_hint=True, open_world_hint=True),
    )
    @require_scopes("pantry.read")
    @instrument_tool
    async def nc_pantry_get_items(
        checklist: str,
        ctx: Context,
        house: str | None = None,
        include_done: bool = False,
    ) -> ListPantryItemsResponse:
        """Get the items on a Pantry checklist.

        Args:
            checklist: Checklist name or ID, e.g. 'Groceries'.
            house: House name or ID. Omit it when the user belongs to a single
                house.
            include_done: Also return the items already checked off.
        """
        client = await get_client(ctx)
        house_id, list_id = await _house_and_list(client, house, checklist)
        with _pantry_errors(f"listing items of checklist {list_id}"):
            raw = await client.pantry.get_items(house_id, list_id)
        items = [PantryItem(**i) for i in raw if include_done or not i["done"]]
        return ListPantryItemsResponse(
            house_id=house_id, list_id=list_id, items=items, total_count=len(items)
        )

    @mcp.tool(
        title="Add Pantry Items",
        annotations=ToolAnnotations(idempotent_hint=False, open_world_hint=True),
    )
    @require_scopes("pantry.write")
    @instrument_tool
    async def nc_pantry_add_items(
        checklist: str,
        items: list[PantryItemInput],
        ctx: Context,
        house: str | None = None,
    ) -> AddPantryItemsResponse:
        """Add one or more items to a Pantry checklist without duplicating them.

        Takes a list so a whole shopping run lands in one call, e.g.
        ``[{"name": "milk", "quantity": "2 l"}, {"name": "eggs"}]``.

        Names are compared case-insensitively with what is already on the list:

        - already pending: left as it is and returned under ``skipped``.
        - on the list but checked off: unchecked (and given the new quantity,
          category or description, if any) and returned under ``reopened``.
        - otherwise: created and returned under ``added``.

        Pantry has no bulk endpoint, so items are sent one at a time. A failure
        partway leaves the earlier ones in place and the error says how many.

        Args:
            checklist: Checklist name or ID, e.g. 'Groceries'.
            items: Items to add. Only ``name`` is required.
            house: House name or ID. Omit it when the user belongs to a single
                house.
        """
        if not items:
            raise MCPError(code=INVALID_PARAMS, message="No items given to add")

        client = await get_client(ctx)
        house_id, list_id = await _house_and_list(client, house, checklist)
        return await _add_items(client, house_id, list_id, items)

    @mcp.tool(
        title="Update Pantry Item",
        # No etag or version on an item: the same fields twice leave the same
        # end state (ADR-017, HTTP PUT without version control).
        annotations=ToolAnnotations(idempotent_hint=True, open_world_hint=True),
    )
    @require_scopes("pantry.write")
    @instrument_tool
    async def nc_pantry_update_item(
        checklist: str,
        item_id: int,
        ctx: Context,
        house: str | None = None,
        name: str | None = None,
        quantity: str | None = None,
        category: str | None = None,
        description: str | None = None,
    ) -> PantryItemResponse:
        """Change an item's name, quantity, category or description.

        Only the arguments given are changed. Pass an empty string to clear the
        quantity, the category or the description. Use
        ``nc_pantry_check_items`` to check an item off.

        Args:
            checklist: Checklist name or ID the item is on.
            item_id: Item ID, from nc_pantry_get_items.
            house: House name or ID. Omit it when the user belongs to a single
                house.
            category: Category name or ID. An empty string removes the category.
        """
        client = await get_client(ctx)
        house_id, list_id = await _house_and_list(client, house, checklist)
        fields: dict[str, Any] = {
            k: v
            for k, v in {
                "name": name,
                "quantity": quantity,
                "description": description,
            }.items()
            if v is not None
        }
        if category is not None:
            # Pantry clears the category on 0.
            fields["categoryId"] = (
                await _category_id(client, house_id, category, []) if category else 0
            )
        if not fields:
            raise MCPError(code=INVALID_PARAMS, message="No fields given to update")

        with _pantry_errors(f"updating item {item_id} on checklist {list_id}"):
            data = await client.pantry.update_item(house_id, list_id, item_id, fields)
        return PantryItemResponse(item=PantryItem(**data))

    @mcp.tool(
        title="Check Pantry Items",
        annotations=ToolAnnotations(idempotent_hint=True, open_world_hint=True),
    )
    @require_scopes("pantry.write")
    @instrument_tool
    async def nc_pantry_check_items(
        checklist: str,
        item_ids: list[int],
        ctx: Context,
        done: bool = True,
        house: str | None = None,
    ) -> PantryItemsResponse:
        """Check items off a Pantry checklist, or put them back (``done=false``).

        Items already in the requested state are returned unchanged. IDs that
        are not on the checklist come back in ``skipped_ids``.

        Args:
            checklist: Checklist name or ID the items are on.
            item_ids: Item IDs, from nc_pantry_get_items.
            done: True to check off, false to uncheck.
            house: House name or ID. Omit it when the user belongs to a single
                house.
        """
        if not item_ids:
            raise MCPError(code=INVALID_PARAMS, message="No items given")

        client = await get_client(ctx)
        house_id, list_id = await _house_and_list(client, house, checklist)
        with _pantry_errors(f"listing items of checklist {list_id}"):
            current = {
                i["id"]: i for i in await client.pantry.get_items(house_id, list_id)
            }

        result: list[PantryItem] = []
        for item_id in item_ids:
            item = current.get(item_id)
            if item is None:
                continue
            if item["done"] != done:
                # Only items in the other state are toggled, which is also what
                # keeps Pantry < 0.39 (no target state, always flips) correct.
                with _pantry_errors(f"checking item {item_id} on checklist {list_id}"):
                    item = await client.pantry.set_item_done(
                        house_id, list_id, item_id, done
                    )
            result.append(PantryItem(**item))
        return PantryItemsResponse(
            house_id=house_id,
            items=result,
            skipped_ids=[i for i in item_ids if i not in current],
        )

    @mcp.tool(
        title="Remove Pantry Items",
        annotations=ToolAnnotations(
            destructive_hint=True, idempotent_hint=True, open_world_hint=True
        ),
    )
    @require_scopes("pantry.write")
    @require_capability("pantry", feature="batch-operations")
    @instrument_tool
    async def nc_pantry_remove_items(
        item_ids: list[int], ctx: Context, house: str | None = None
    ) -> RemovePantryItemsResponse:
        """Remove items from Pantry by moving them to the house trash.

        They can be restored from the trash in Pantry until the house's
        retention period empties it.

        Args:
            item_ids: Item IDs, from nc_pantry_get_items.
            house: House name or ID. Omit it when the user belongs to a single
                house.
        """
        if not item_ids:
            raise MCPError(code=INVALID_PARAMS, message="No items given")

        client = await get_client(ctx)
        house_id = await _house_id(client, house)
        with _pantry_errors(f"removing items from house {house_id}"):
            data = await client.pantry.delete_items(house_id, item_ids)
        # Batch delete answers `items: []` (it only fills it for move/copy), so
        # what was removed is what was asked for minus what Pantry skipped.
        skipped = data["skipped"]
        return RemovePantryItemsResponse(
            house_id=house_id,
            removed_ids=[i for i in item_ids if i not in skipped],
            skipped_ids=skipped,
        )

    @mcp.tool(
        title="Add Recipe Ingredients to Pantry",
        annotations=ToolAnnotations(idempotent_hint=False, open_world_hint=True),
    )
    @require_scopes("cookbook.read", "pantry.write")
    @instrument_tool
    async def nc_pantry_add_recipe_ingredients(
        recipe_id: int,
        checklist: str,
        ctx: Context,
        servings: int | None = None,
        house: str | None = None,
    ) -> AddPantryItemsResponse:
        """Add a Cookbook recipe's ingredients to a Pantry checklist.

        Each ingredient line is split into a name and a quantity ("200 g de
        harina" becomes "harina", "200 g"), scaled to ``servings``, and noted
        with the recipe's name. Items go through the same rules as
        ``nc_pantry_add_items``, so an ingredient already pending on the list is
        skipped rather than duplicated.

        Args:
            recipe_id: Cookbook recipe ID.
            checklist: Checklist name or ID, e.g. 'Groceries'.
            servings: Servings to shop for. Omit to use the recipe's own yield.
            house: House name or ID. Omit it when the user belongs to a single
                house.
        """
        client = await get_client(ctx)
        try:
            recipe = await client.cookbook.get_recipe(recipe_id)
        except HTTPStatusError as e:
            if e.response.status_code == 404:
                raise MCPError(
                    code=INVALID_PARAMS, message=f"Recipe {recipe_id} not found"
                )
            raise MCPError(
                code=INTERNAL_ERROR,
                message=f"Failed reading recipe {recipe_id}: "
                f"server error ({e.response.status_code})",
            )
        except RequestError as e:
            raise MCPError(
                code=INTERNAL_ERROR, message=f"Network error reading recipe: {e}"
            )

        lines = [t for t in recipe.get("recipeIngredient") or [] if t.strip()]
        if not lines:
            raise MCPError(
                code=INVALID_PARAMS, message=f"Recipe {recipe_id} has no ingredients"
            )
        factor = servings / _servings(recipe.get("recipeYield")) if servings else 1
        note = f"From: {recipe.get('name', f'recipe {recipe_id}')}"
        items = [ingredient_to_item(t, factor, note) for t in lines]

        house_id, list_id = await _house_and_list(client, house, checklist)
        return await _add_items(client, house_id, list_id, items)
