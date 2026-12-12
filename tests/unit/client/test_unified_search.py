"""Unit tests for UnifiedSearchClient: the two OCS v2 routes and their envelopes."""

import httpx2
import pytest
from nextcloud_client.http import nextcloud_httpx_client
from nextcloud_client.unified_search import UnifiedSearchClient, UnifiedSearchError

pytestmark = pytest.mark.unit

BASE_URL = "https://nc.example.com"


def _ocs(data, status: int = 200) -> httpx2.Response:
    return httpx2.Response(
        status,
        json={"ocs": {"meta": {"statuscode": status, "message": ""}, "data": data}},
    )


async def _run(response: httpx2.Response, call):
    seen: list[httpx2.Request] = []

    def handler(request: httpx2.Request) -> httpx2.Response:
        seen.append(request)
        return response

    async with nextcloud_httpx_client(
        base_url=BASE_URL, transport=httpx2.MockTransport(handler)
    ) as http:
        result = await call(UnifiedSearchClient(http, "alice"))
    return result, seen


async def test_list_providers_calls_the_providers_route():
    providers = [
        {"id": "files", "appId": "files", "name": "Files", "order": 5},
        {"id": "example_app", "appId": "example", "name": "Example", "order": 9},
    ]
    result, seen = await _run(_ocs(providers), lambda c: c.list_providers())
    assert result == providers
    assert len(seen) == 1
    assert seen[0].method == "GET"
    assert seen[0].url.path == "/ocs/v2.php/search/providers"
    assert seen[0].headers["Accept"] == "application/json"


async def test_list_providers_tolerates_non_list_data():
    result, _ = await _run(_ocs({"not": "a list"}), lambda c: c.list_providers())
    assert result == []


async def test_search_sends_only_the_parameters_that_are_set():
    payload = {"name": "Files", "isPaginated": True, "entries": [], "cursor": 25}
    result, seen = await _run(
        _ocs(payload),
        lambda c: c.search(
            "my app/provider",
            "forecast",
            since="2031-01-01T00:00:00Z",
            limit=10,
            cursor="20",
        ),
    )
    assert result == payload
    request = seen[0]
    # The provider id is one path segment: '/' and spaces are encoded.
    assert request.url.raw_path.startswith(
        b"/ocs/v2.php/search/providers/my%20app%2Fprovider/search?"
    )
    assert dict(request.url.params) == {
        "term": "forecast",
        "since": "2031-01-01T00:00:00Z",
        "limit": "10",
        "cursor": "20",
    }


async def test_search_omits_unset_optional_parameters():
    _, seen = await _run(
        _ocs({"name": "Files", "isPaginated": False, "entries": []}),
        lambda c: c.search("files", "x"),
    )
    assert dict(seen[0].url.params) == {"term": "x"}


async def test_search_400_carries_nextclouds_message():
    response = _ocs("Unsupported filter: person", status=400)

    async def call(client: UnifiedSearchClient):
        with pytest.raises(UnifiedSearchError) as excinfo:
            await client.search("files", "x", person="bob")
        return excinfo.value

    error, _ = await _run(response, call)
    assert error.status_code == 400
    assert error.message == "Unsupported filter: person"
    assert "Unsupported filter: person" in str(error)


async def test_search_400_falls_back_to_meta_message():
    response = httpx2.Response(
        400,
        json={
            "ocs": {
                "meta": {"statuscode": 400, "message": "No valid filters provided"},
                "data": [],
            }
        },
    )

    async def call(client: UnifiedSearchClient):
        with pytest.raises(UnifiedSearchError) as excinfo:
            await client.search("files", " ")
        return excinfo.value

    error, _ = await _run(response, call)
    assert error.message == "No valid filters provided"


async def test_search_500_stays_an_http_error():
    async def call(client: UnifiedSearchClient):
        with pytest.raises(httpx2.HTTPStatusError) as excinfo:
            await client.search("files", "x")
        return excinfo.value

    error, _ = await _run(httpx2.Response(500, text="boom"), call)
    assert error.response.status_code == 500
