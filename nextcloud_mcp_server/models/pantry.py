"""Pydantic models for Pantry app responses.

Pantry's item payload carries much more than a shopping list needs (prices,
restock links, custom fields, images). The models below declare the fields a
caller acts on and drop the rest, so a 200-item list stays readable.
"""

from pydantic import BaseModel, ConfigDict, Field, field_validator

from .base import BaseResponse


class PantryHouse(BaseModel):
    """A Pantry house: the household that owns lists, categories and items."""

    id: int = Field(description="House ID")
    name: str = Field(description="House name")
    description: str | None = Field(None, description="House description")
    role: str | None = Field(None, description="The user's role in the house")
    isAdmin: bool | None = Field(None, description="Whether the user is a house admin")


class PantryList(BaseModel):
    """A Pantry checklist."""

    id: int = Field(description="List ID")
    houseId: int = Field(description="ID of the house the list belongs to")
    name: str = Field(description="List name")
    description: str | None = Field(None, description="List description")
    canEdit: bool | None = Field(None, description="Whether the user may edit it")


class PantryCategory(BaseModel):
    """An item category of a house."""

    id: int = Field(description="Category ID")
    name: str = Field(description="Category name")
    listId: int | None = Field(
        None, description="List the category is limited to, or null for the whole house"
    )


class PantryItem(BaseModel):
    """An item on a Pantry checklist."""

    id: int = Field(description="Item ID")
    listId: int = Field(description="ID of the list the item is on")
    name: str = Field(description="Item name")
    quantity: str | None = Field(None, description="Free-text quantity, e.g. '200 g'")
    description: str | None = Field(None, description="Free-text description")
    categoryId: int | None = Field(None, description="Category ID, if any")
    done: bool = Field(default=False, description="Whether the item is checked off")
    doneBy: str | None = Field(None, description="UID of who checked it off")
    addedBy: str | None = Field(None, description="UID of who added it")


class PantryItemInput(BaseModel):
    """One item as an MCP caller supplies it to ``nc_pantry_add_items``."""

    # Pantry's own column limits, so a long value fails here with its field name.
    name: str = Field(
        min_length=1, max_length=255, description="Item name, e.g. 'milk'"
    )
    quantity: str | None = Field(
        None,
        max_length=64,
        description="Free-text quantity, unit included, e.g. '2' or '200 g'",
    )
    category: str | None = Field(
        None,
        description=(
            "Category name or ID from nc_pantry_list_categories. Leave it unset "
            "when unsure"
        ),
    )
    description: str | None = Field(None, description="Optional note on the item")

    # A misspelled key fails validation instead of silently dropping a field.
    model_config = ConfigDict(extra="forbid")

    @field_validator("quantity", "category", mode="before")
    @classmethod
    def coerce_to_str(cls, v: object) -> object:
        """Accept ``3`` where Pantry stores the free-text string ``"3"``."""
        if isinstance(v, bool):
            msg = "boolean values are not valid here"
            raise ValueError(msg)
        if isinstance(v, (int, float)):
            return str(v)
        return v


# Response models for MCP tools


class ListPantryHousesResponse(BaseResponse):
    """Response model for listing houses."""

    houses: list[PantryHouse] = Field(description="Houses the user belongs to")
    total_count: int = Field(description="Number of houses returned")


class ListPantryListsResponse(BaseResponse):
    """Response model for listing the checklists of a house."""

    house_id: int = Field(description="ID of the house")
    lists: list[PantryList] = Field(description="Active checklists of the house")
    total_count: int = Field(description="Number of lists returned")


class ListPantryCategoriesResponse(BaseResponse):
    """Response model for listing the categories of a house."""

    house_id: int = Field(description="ID of the house")
    categories: list[PantryCategory] = Field(description="Categories of the house")
    total_count: int = Field(description="Number of categories returned")


class ListPantryItemsResponse(BaseResponse):
    """Response model for listing the items on a checklist."""

    house_id: int = Field(description="ID of the house")
    list_id: int = Field(description="ID of the list")
    items: list[PantryItem] = Field(description="Items on the list")
    total_count: int = Field(description="Number of items returned")


class AddPantryItemsResponse(BaseResponse):
    """Response model for adding several items to a checklist."""

    house_id: int = Field(description="ID of the house")
    list_id: int = Field(description="ID of the list")
    added: list[PantryItem] = Field(description="Items created")
    reopened: list[PantryItem] = Field(
        description="Items that were already on the list as done and were unchecked"
    )
    skipped: list[PantryItem] = Field(
        description="Items already pending on the list, left untouched"
    )


class PantryItemResponse(BaseResponse):
    """Response model for a single item."""

    item: PantryItem = Field(description="The item")


class PantryItemsResponse(BaseResponse):
    """Response model for an action on several items."""

    house_id: int = Field(description="ID of the house")
    items: list[PantryItem] = Field(description="The items after the action")
    skipped_ids: list[int] = Field(
        default_factory=list, description="IDs Pantry did not act on"
    )


class RemovePantryItemsResponse(BaseResponse):
    """Response model for moving items to the trash."""

    house_id: int = Field(description="ID of the house")
    removed_ids: list[int] = Field(description="IDs moved to the house trash")
    skipped_ids: list[int] = Field(description="IDs Pantry did not remove")
