"""Unit tests for the Pantry tools: name resolution, de-duplication, toggling."""

from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from hypothesis import assume, given
from hypothesis import strategies as st
from mcp.server.mcpserver import MCPServer
from mcp.shared.exceptions import MCPError

from nextcloud_mcp_server.models.pantry import PantryItemInput
from nextcloud_mcp_server.server.pantry import (
    configure_pantry_tools,
    ingredient_to_item,
    pick,
)

pytestmark = pytest.mark.unit

MODULE = "nextcloud_mcp_server.server.pantry"
CTX = SimpleNamespace()

HOME = {"id": 1, "name": "Home"}
GROCERIES = {"id": 3, "houseId": 1, "name": "Groceries"}


def _item(item_id: int, name: str, done: bool = False, **fields) -> dict:
    return {"id": item_id, "listId": 3, "name": name, "done": done, **fields}


@pytest.fixture
def pantry(mocker):
    fake = SimpleNamespace(pantry=AsyncMock())
    fake.pantry.get_houses.return_value = [HOME]
    fake.pantry.get_lists.return_value = [GROCERIES]
    fake.pantry.get_items.return_value = []
    mocker.patch(
        "nextcloud_mcp_server.auth.scope_authorization.get_settings",
        return_value=SimpleNamespace(enable_login_flow=False),
    )
    mocker.patch(f"{MODULE}.get_client", AsyncMock(return_value=fake))
    return fake.pantry


@pytest.fixture
def tools() -> SimpleNamespace:
    mcp = MCPServer(name="test-pantry-tools")
    configure_pantry_tools(mcp)
    return SimpleNamespace(**{t.name: t.fn for t in mcp._tool_manager.list_tools()})


# --- pick ---

OPTIONS = [{"id": 1, "name": "Casa"}, {"id": 2, "name": "Casa playa"}]


def test_pick_prefers_an_exact_name_over_a_partial_one():
    assert pick("house", "casa", OPTIONS)["id"] == 1


def test_pick_takes_an_id():
    assert pick("house", "2", OPTIONS)["id"] == 2


def test_pick_takes_a_unique_partial_name():
    assert pick("house", "playa", OPTIONS)["id"] == 2


def test_pick_refuses_an_ambiguous_name_and_lists_the_candidates():
    options = [{"id": 1, "name": "Casa norte"}, {"id": 2, "name": "Casa sur"}]
    with pytest.raises(MCPError, match="'Casa norte' \\(id 1\\).*'Casa sur'"):
        pick("house", "casa", options)


def test_pick_refuses_an_unknown_name_and_lists_what_exists():
    with pytest.raises(MCPError, match="No house matches 'piso'.*'Casa'"):
        pick("house", "piso", OPTIONS)


@given(
    names=st.lists(
        st.text(st.characters(codec="utf-8", categories=["L"]), min_size=1),
        min_size=1,
        max_size=6,
        unique_by=str.casefold,
    ),
    data=st.data(),
)
def test_pick_finds_every_option_by_its_own_name_in_any_case(names, data):
    options = [{"id": i + 10, "name": n} for i, n in enumerate(names)]
    target = data.draw(st.sampled_from(options))
    query = target["name"].upper()
    # Upper-casing is not always reversible under casefold ("ı" -> "I").
    assume(query.casefold() == target["name"].casefold())

    assert pick("list", query, options) is target


# --- house resolution ---


async def test_single_house_is_used_when_none_is_named(pantry, tools):
    await tools.nc_pantry_list_lists(ctx=CTX)

    pantry.get_lists.assert_awaited_once_with(1)


async def test_several_houses_and_none_named_asks_which(pantry, tools):
    pantry.get_houses.return_value = [HOME, {"id": 2, "name": "Beach"}]

    with pytest.raises(MCPError, match="Say which house"):
        await tools.nc_pantry_list_lists(ctx=CTX)


# --- get_items ---


async def test_get_items_hides_done_items_unless_asked(pantry, tools):
    pantry.get_items.return_value = [_item(1, "milk"), _item(2, "eggs", done=True)]

    pending = await tools.nc_pantry_get_items("groceries", ctx=CTX)
    everything = await tools.nc_pantry_get_items(
        "groceries", include_done=True, ctx=CTX
    )

    assert [i.name for i in pending.items] == ["milk"]
    assert everything.total_count == 2


# --- add_items ---


async def test_add_items_skips_pending_reopens_done_and_adds_new(pantry, tools):
    pantry.get_items.return_value = [_item(1, "Milk"), _item(2, "eggs", done=True)]
    pantry.set_item_done.return_value = _item(2, "eggs", quantity="12")
    pantry.add_item.return_value = _item(9, "bread")

    result = await tools.nc_pantry_add_items(
        "Groceries",
        [
            PantryItemInput(name="milk"),
            PantryItemInput(name="Eggs", quantity="12"),
            PantryItemInput(name="bread"),
            PantryItemInput(name="BREAD"),
        ],
        ctx=CTX,
    )

    assert [i.id for i in result.skipped] == [1, 9]
    assert [i.id for i in result.reopened] == [2]
    assert [i.id for i in result.added] == [9]
    pantry.update_item.assert_awaited_once_with(1, 3, 2, {"quantity": "12"})
    pantry.set_item_done.assert_awaited_once_with(1, 3, 2, False)
    pantry.add_item.assert_awaited_once()


async def test_add_items_resolves_a_category_name_once(pantry, tools):
    pantry.get_categories.return_value = [{"id": 5, "name": "Dairy"}]
    pantry.add_item.side_effect = [_item(9, "milk"), _item(10, "cheese")]

    await tools.nc_pantry_add_items(
        "Groceries",
        [
            PantryItemInput(name="milk", category="dairy"),
            PantryItemInput(name="cheese", category="Dairy"),
        ],
        ctx=CTX,
    )

    pantry.get_categories.assert_awaited_once_with(1)
    assert [c.kwargs["category_id"] for c in pantry.add_item.await_args_list] == [5, 5]


# --- update_item ---


async def test_update_item_clears_the_category_with_an_empty_string(pantry, tools):
    pantry.update_item.return_value = _item(2, "eggs")

    await tools.nc_pantry_update_item("Groceries", 2, category="", ctx=CTX)

    pantry.update_item.assert_awaited_once_with(1, 3, 2, {"categoryId": 0})


async def test_update_item_without_fields_is_refused(pantry, tools):
    with pytest.raises(MCPError, match="No fields"):
        await tools.nc_pantry_update_item("Groceries", 2, ctx=CTX)


# --- check_items ---


async def test_check_items_toggles_only_items_in_the_other_state(pantry, tools):
    """Pantry < 0.39 flips on every toggle, so an item already done is left be."""
    pantry.get_items.return_value = [_item(1, "milk"), _item(2, "eggs", done=True)]
    pantry.set_item_done.return_value = _item(1, "milk", done=True)

    result = await tools.nc_pantry_check_items("Groceries", [1, 2, 99], ctx=CTX)

    pantry.set_item_done.assert_awaited_once_with(1, 3, 1, True)
    assert [(i.id, i.done) for i in result.items] == [(1, True), (2, True)]
    assert result.skipped_ids == [99]


# --- remove_items ---


async def test_remove_items_reports_what_pantry_skipped(pantry, tools):
    pantry.delete_items.return_value = {
        "success": True,
        # What Pantry really sends: batch delete never fills `items`.
        "items": [],
        "skipped": [99],
    }

    result = await tools.nc_pantry_remove_items([1, 99], ctx=CTX)

    pantry.delete_items.assert_awaited_once_with(1, [1, 99])
    assert (result.removed_ids, result.skipped_ids) == ([1], [99])


# --- recipe ingredients ---


@pytest.mark.parametrize(
    ("line", "factor", "name", "quantity"),
    [
        ("200 g de harina", 1, "harina", "200 g"),
        ("200g flour", 2, "flour", "400 g"),
        ("1 1/2 cups milk", 2, "milk", "3 cups"),
        ("½ cucharadita de sal", 2, "sal", "1 cucharadita"),
        ("1,5 l leche", 0.5, "leche", "0.75 l"),
        ("3 huevos", 1, "huevos", "3"),
        ("2 sprigs thyme", 1, "sprigs thyme", "2"),
        ("sal al gusto", 3, "sal al gusto", None),
    ],
)
def test_ingredient_lines_split_and_scale(line, factor, name, quantity):
    item = ingredient_to_item(line, factor, "From: Crêpes")

    assert (item.name, item.quantity, item.description) == (
        name,
        quantity,
        "From: Crêpes",
    )


@given(
    amount=st.integers(min_value=1, max_value=999),
    unit=st.sampled_from(["g", "kg", "ml", "cups", "tazas"]),
    name=st.from_regex(r"[a-zñ]+( [a-zñ]+)?", fullmatch=True),
    factor=st.sampled_from([0.5, 1, 2, 3]),
)
def test_scaled_ingredient_keeps_name_and_unit(amount, unit, name, factor):
    assume(name.split()[0] not in {"de", "of"})

    item = ingredient_to_item(f"{amount} {unit} {name}", factor, "")

    assert item.name == name
    assert item.quantity == f"{round(amount * factor, 2):g} {unit}"


async def test_recipe_ingredients_are_scaled_to_the_servings_asked(
    pantry, tools, mocker
):
    cookbook = AsyncMock()
    cookbook.get_recipe.return_value = {
        "name": "Crêpes",
        "recipeYield": "4 servings",
        "recipeIngredient": ["250 g flour", "4 eggs", ""],
    }
    mocker.patch(
        f"{MODULE}.get_client",
        AsyncMock(return_value=SimpleNamespace(pantry=pantry, cookbook=cookbook)),
    )
    pantry.add_item.side_effect = [_item(9, "flour"), _item(10, "eggs")]

    await tools.nc_pantry_add_recipe_ingredients(7, "Groceries", servings=2, ctx=CTX)

    sent = [
        (c.kwargs["name"], c.kwargs["quantity"])
        for c in pantry.add_item.await_args_list
    ]
    assert sent == [("flour", "125 g"), ("eggs", "2")]
    assert pantry.add_item.await_args_list[0].kwargs["description"] == "From: Crêpes"
