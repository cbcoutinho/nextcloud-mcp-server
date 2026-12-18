"""``_validate_nextcloud_credentials(auth=...)``: a caller-supplied scheme."""

import httpx2
import pytest

from nextcloud_mcp_server.api import passwords

pytestmark = pytest.mark.unit


class _Bearer(httpx2.Auth):
    def auth_flow(self, request):
        request.headers["Authorization"] = "Bearer tok"
        yield request


@pytest.fixture
def seen(monkeypatch):
    headers: list[str] = []

    def handler(request: httpx2.Request) -> httpx2.Response:
        headers.append(request.headers.get("authorization", ""))
        return httpx2.Response(
            200, json={"ocs": {"meta": {"status": "ok"}, "data": {"id": "alice"}}}
        )

    def client(**kwargs):
        return httpx2.AsyncClient(transport=httpx2.MockTransport(handler))

    monkeypatch.setattr(passwords, "nextcloud_httpx_client", client)
    return headers


async def test_default_is_basic_login_and_password(seen):
    uid, error = await passwords._validate_nextcloud_credentials(
        "http://nc.test", "alice@example.org", "pw"
    )

    assert (uid, error) == ("alice", None)
    assert seen[0].startswith("Basic ")


async def test_auth_replaces_basic(seen):
    uid, error = await passwords._validate_nextcloud_credentials(
        "http://nc.test", "alice", "unused", auth=_Bearer()
    )

    assert (uid, error) == ("alice", None)
    assert seen == ["Bearer tok"]
