"""Unit tests for UnifiedSearchClient: the requests it sends and what it returns.

The response shapes are those of Nextcloud's ``UnifiedSearchController`` and
``SearchResult``/``SearchResultEntry`` serialisation.
"""

import httpx2
import pytest
from nextcloud_client.http import nextcloud_httpx_client
from nextcloud_client.unified_search import UnifiedSearchClient

pytestmark = pytest.mark.unit

BASE = "/ocs/v2.php/search/providers"


def _ocs(data, status=200) -> httpx2.Response:
    return httpx2.Response(
        status, json={"ocs": {"meta": {"statuscode": status}, "data": data}}
    )


async def _call(response: httpx2.Response, method: str, **kwargs):
    seen: list[httpx2.Request] = []

    def handler(request: httpx2.Request) -> httpx2.Response:
        seen.append(request)
        return response

    async with nextcloud_httpx_client(
        base_url="https://nc.example.com", transport=httpx2.MockTransport(handler)
    ) as http:
        result = await getattr(UnifiedSearchClient(http, "alice"), method)(**kwargs)
    return result, seen


async def test_list_providers():
    providers = [{"id": "files", "appId": "files", "name": "Files", "order": 5}]
    result, seen = await _call(_ocs(providers), "list_providers")
    assert result == providers
    assert seen[0].url.path == BASE
    assert seen[0].headers["Accept"] == "application/json"
    assert seen[0].headers["OCS-APIRequest"] == "true"


async def test_list_providers_empty_data():
    result, _ = await _call(_ocs(None), "list_providers")
    assert result == []


async def test_search_sends_term_limit_and_cursor():
    data = {"name": "Files", "isPaginated": True, "entries": [], "cursor": 40}
    result, seen = await _call(
        _ocs(data), "search", provider="files", term="invoice", limit=20, cursor=20
    )
    assert result == data
    request = seen[0]
    assert request.url.path == f"{BASE}/files/search"
    assert request.url.params["term"] == "invoice"
    assert request.url.params["limit"] == "20"
    assert request.url.params["cursor"] == "20"


async def test_search_omits_cursor_on_first_page():
    _, seen = await _call(
        _ocs({"entries": []}), "search", provider="talk-message", term="x"
    )
    assert "cursor" not in seen[0].url.params
    assert seen[0].url.path == f"{BASE}/talk-message/search"


@pytest.mark.parametrize(
    "provider", ["", "../cloud/users", "files/search", ".hidden", "a b", "files?x=1"]
)
async def test_invalid_provider_id_is_rejected_before_any_request(provider):
    def handler(request: httpx2.Request) -> httpx2.Response:
        raise AssertionError("no request may be sent")

    async with nextcloud_httpx_client(
        base_url="https://nc.example.com", transport=httpx2.MockTransport(handler)
    ) as http:
        client = UnifiedSearchClient(http, "alice")
        with pytest.raises(ValueError, match="Invalid unified search provider id"):
            await client.search(provider=provider, term="x")


@pytest.mark.parametrize(
    "provider", ["files", "paperless_unified_search", "talk-message", "app.v2"]
)
async def test_valid_provider_ids(provider):
    _, seen = await _call(_ocs({"entries": []}), "search", provider=provider, term="x")
    assert seen[0].url.path == f"{BASE}/{provider}/search"


async def test_bad_request_raises():
    with pytest.raises(httpx2.HTTPStatusError) as exc:
        await _call(
            _ocs("No valid filters provided", status=400),
            "search",
            provider="files",
            term="x",
        )
    assert exc.value.response.status_code == 400
