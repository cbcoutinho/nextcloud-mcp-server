"""Mocked unit tests for the Pantry client: routes, payloads, OCS unwrapping."""

import httpx2
import pytest
from nextcloud_client.pantry import PantryClient

from tests.client.conftest import create_mock_response

pytestmark = pytest.mark.unit

API = "/ocs/v2.php/apps/pantry/api"


def _ocs(data):
    return {"ocs": {"meta": {"status": "ok", "statuscode": 200}, "data": data}}


def _client(mocker, data):
    mock_make_request = mocker.patch.object(
        PantryClient,
        "_make_request",
        return_value=create_mock_response(status_code=200, json_data=_ocs(data)),
    )
    client = PantryClient(mocker.AsyncMock(spec=httpx2.AsyncClient), "testuser")
    return client, mock_make_request


ITEM = {"id": 42, "listId": 3, "name": "milk", "quantity": "2 l", "done": False}


async def test_get_houses_unwraps_ocs_envelope(mocker):
    """Houses, lists and categories cap the page at 500; 1000 is a 500 error."""
    client, make_request = _client(mocker, [{"id": 1, "name": "Home"}])

    assert await client.get_houses() == [{"id": 1, "name": "Home"}]
    assert make_request.call_args.args == ("GET", f"{API}/houses")
    assert make_request.call_args.kwargs["params"] == {"limit": 500}


async def test_get_items_asks_for_the_largest_page(mocker):
    """The default page is 200 items; a long list must not be cut silently."""
    client, make_request = _client(mocker, [ITEM])

    await client.get_items(1, 3)

    assert make_request.call_args.args == ("GET", f"{API}/houses/1/lists/3/items")
    assert make_request.call_args.kwargs["params"] == {"limit": 1000}


async def test_add_item_omits_unset_optional_fields(mocker):
    client, make_request = _client(mocker, ITEM)

    await client.add_item(1, 3, name="milk")

    assert make_request.call_args.args == ("POST", f"{API}/houses/1/lists/3/items")
    assert make_request.call_args.kwargs["json"] == {"name": "milk"}


async def test_add_item_sends_the_fields_it_was_given(mocker):
    client, make_request = _client(mocker, ITEM)

    await client.add_item(
        1, 3, name="milk", quantity="2 l", category_id=5, description="bio"
    )

    assert make_request.call_args.kwargs["json"] == {
        "name": "milk",
        "quantity": "2 l",
        "categoryId": 5,
        "description": "bio",
    }


async def test_update_item_patches_only_the_given_fields(mocker):
    client, make_request = _client(mocker, ITEM)

    await client.update_item(1, 3, 42, {"quantity": "3"})

    assert make_request.call_args.args == (
        "PATCH",
        f"{API}/houses/1/lists/3/items/42",
    )
    assert make_request.call_args.kwargs["json"] == {"quantity": "3"}


async def test_set_item_done_sends_the_target_state(mocker):
    client, make_request = _client(mocker, {**ITEM, "done": True})

    item = await client.set_item_done(1, 3, 42, True)

    assert item["done"] is True
    assert make_request.call_args.args == (
        "POST",
        f"{API}/houses/1/lists/3/items/42/toggle",
    )
    assert make_request.call_args.kwargs["json"] == {"done": True}


async def test_delete_items_moves_them_to_the_trash(mocker):
    client, make_request = _client(
        mocker, {"success": True, "items": [ITEM], "skipped": [7]}
    )

    result = await client.delete_items(1, [42, 7])

    assert result["skipped"] == [7]
    assert make_request.call_args.args == ("POST", f"{API}/houses/1/items/batch/delete")
    assert make_request.call_args.kwargs["json"] == {
        "itemIds": [42, 7],
        "permanent": False,
    }
