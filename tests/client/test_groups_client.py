"""Unit tests for GroupsClient -- wire format, parsing and transport policy.

GroupsClient used to call ``self._client.get/post/...`` directly with its own
``@retry_on_429`` on every method. It now routes through
``BaseNextcloudClient._make_request`` like every other app client, so these
tests pin three things: the requests sent are unchanged, the calls are now
metered, and the retry budgets are neither lost nor multiplied.
"""

import pytest
from httpx2 import AsyncClient, HTTPStatusError, Request
from nextcloud_client.base import LOCK_MAX_RETRIES, MAX_RETRIES
from nextcloud_client.groups import GroupsClient

from tests._request_mock import route_send_to_request

pytestmark = pytest.mark.unit

GROUPS_PATH = "/ocs/v2.php/cloud/groups"


@pytest.fixture
def groups_client(mocker):
    """GroupsClient with a mocked underlying httpx2 client."""
    mock_http = route_send_to_request(mocker.AsyncMock(spec=AsyncClient))
    return GroupsClient(mock_http, "testuser")


@pytest.fixture
def no_sleep(mocker):
    """Keep the retry backoffs from actually elapsing."""
    return mocker.patch("nextcloud_client.base.anyio.sleep")


def _ok_response(mocker, data):
    """Build a fake OCS success response carrying ``data``."""
    response = mocker.Mock()
    response.status_code = 200
    response.raise_for_status = mocker.Mock()
    response.json.return_value = {
        "ocs": {"meta": {"statuscode": 200, "message": "OK"}, "data": data}
    }
    return response


def _error_response(mocker, status: int):
    """Build a fake response whose ``raise_for_status`` raises ``status``."""
    response = mocker.Mock()
    response.status_code = status
    response.raise_for_status.side_effect = HTTPStatusError(
        str(status),
        request=Request("GET", "http://nc.example.com"),
        response=response,
    )
    return response


@pytest.mark.parametrize(
    ("call", "method", "path", "extra"),
    [
        (
            lambda c: c.search_groups(search="example", limit=10, offset=5),
            "GET",
            GROUPS_PATH,
            {"params": {"search": "example", "limit": 10, "offset": 5}},
        ),
        (
            lambda c: c.create_group("example-team"),
            "POST",
            GROUPS_PATH,
            {"data": {"groupid": "example-team"}},
        ),
        (
            lambda c: c.delete_group("example-team"),
            "DELETE",
            f"{GROUPS_PATH}/example-team",
            {},
        ),
        (
            lambda c: c.get_group_members("example-team"),
            "GET",
            f"{GROUPS_PATH}/example-team",
            {},
        ),
        (
            lambda c: c.get_group_subadmins("example-team"),
            "GET",
            f"{GROUPS_PATH}/example-team/subadmins",
            {},
        ),
        (
            lambda c: c.update_group_displayname("example-team", "Example Team"),
            "PUT",
            f"{GROUPS_PATH}/example-team",
            {"data": {"key": "displayname", "value": "Example Team"}},
        ),
    ],
    ids=[
        "search_groups",
        "create_group",
        "delete_group",
        "get_group_members",
        "get_group_subadmins",
        "update_group_displayname",
    ],
)
async def test_each_method_sends_one_request_through_make_request(
    groups_client, mocker, call, method, path, extra
):
    """Every method issues exactly one transport request with the same shape
    it sent before the migration, OCS headers included."""
    groups_client._client.request.return_value = _ok_response(mocker, {})

    await call(groups_client)

    groups_client._client.request.assert_called_once()
    request = groups_client._client.request.call_args
    assert request.args == (method, path)
    for key in ("params", "data"):
        assert request.kwargs.get(key) == extra.get(key)
    assert request.kwargs["headers"] == GroupsClient._OCS_HEADERS


async def test_search_groups_sends_empty_params_by_default(groups_client, mocker):
    """Without filters, search_groups sends no query parameters."""
    groups_client._client.request.return_value = _ok_response(mocker, {"groups": []})

    await groups_client.search_groups()

    assert groups_client._client.request.call_args.kwargs["params"] == {}


async def test_search_groups_reads_groups_from_ocs_data(groups_client, mocker):
    groups_client._client.request.return_value = _ok_response(
        mocker, {"groups": ["example-team", "other-team"]}
    )

    assert await groups_client.search_groups() == ["example-team", "other-team"]


async def test_search_groups_defaults_to_empty_list(groups_client, mocker):
    groups_client._client.request.return_value = _ok_response(mocker, {})

    assert await groups_client.search_groups() == []


async def test_get_group_members_reads_users_from_ocs_data(groups_client, mocker):
    groups_client._client.request.return_value = _ok_response(
        mocker, {"users": ["user-a", "user-b"]}
    )

    assert await groups_client.get_group_members("example-team") == [
        "user-a",
        "user-b",
    ]


async def test_get_group_subadmins_returns_list_data(groups_client, mocker):
    groups_client._client.request.return_value = _ok_response(mocker, ["user-a"])

    assert await groups_client.get_group_subadmins("example-team") == ["user-a"]


async def test_get_group_subadmins_returns_empty_for_non_list_data(
    groups_client, mocker
):
    """Nextcloud answers with an object rather than a list when there are no
    subadmins; that must come back as an empty list."""
    groups_client._client.request.return_value = _ok_response(mocker, {})

    assert await groups_client.get_group_subadmins("example-team") == []


async def test_groups_calls_are_metered_like_every_other_client(groups_client, mocker):
    """A groups call must reach the shared API-call metric.

    The direct ``self._client.get(...)`` calls produced no metric sample and no
    span; routing through ``_make_request`` is what fixes that.
    """
    record = mocker.patch("nextcloud_client.instrumentation.hooks.on_api_call")
    groups_client._client.request.return_value = _ok_response(mocker, {"groups": []})

    await groups_client.search_groups()

    record.assert_called_once()
    assert record.call_args.kwargs["app"] == "groups"
    assert record.call_args.kwargs["method"] == "GET"


async def test_persistent_rate_limit_costs_max_retries_attempts(
    groups_client, mocker, no_sleep
):
    """A persistent 429 still costs exactly MAX_RETRIES attempts, now that the
    only retry loop is the one on ``_make_request``."""
    groups_client._client.request.return_value = _error_response(mocker, 429)

    with pytest.raises(RuntimeError, match="Maximum number of retries"):
        await groups_client.search_groups()

    assert groups_client._client.request.call_count == MAX_RETRIES == 5


async def test_persistent_lock_is_not_retried_twice_over(
    groups_client, mocker, no_sleep
):
    """A persistent 423 costs LOCK_MAX_RETRIES + 1 attempts, then surfaces the
    original 423.

    This is the guard against per-method ``@retry_on_429`` coming back: the
    inner loop re-raises the 423 after its lock retries, so an outer copy
    would catch it and retry again, giving (LOCK_MAX_RETRIES + 1) ** 2
    attempts.
    """
    groups_client._client.request.return_value = _error_response(mocker, 423)

    with pytest.raises(HTTPStatusError) as excinfo:
        await groups_client.delete_group("example-team")

    assert excinfo.value.response.status_code == 423
    assert groups_client._client.request.call_count == LOCK_MAX_RETRIES + 1 == 4


@pytest.mark.parametrize("status", [400, 404])
async def test_non_retried_error_raises_after_one_attempt(
    groups_client, mocker, no_sleep, status
):
    groups_client._client.request.return_value = _error_response(mocker, status)

    with pytest.raises(HTTPStatusError) as excinfo:
        await groups_client.create_group("example-team")

    assert excinfo.value.response.status_code == status
    groups_client._client.request.assert_called_once()
    no_sleep.assert_not_called()
