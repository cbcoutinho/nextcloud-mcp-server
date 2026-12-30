"""``POST /internal/vector-store/failed-documents/clear`` (Deck #2826)."""

from __future__ import annotations

import httpx2 as httpx
import pytest
from starlette.applications import Starlette

from nextcloud_mcp_server.api import vector_store_failures as failures_mod
from nextcloud_mcp_server.config import _reload_config, get_settings
from nextcloud_mcp_server.vector import dead_letter as dead_letter_mod
from nextcloud_mcp_server.vector.dead_letter import RedriveError

pytestmark = pytest.mark.unit

TOKEN = "invented-failures-token-0123456789"
STATUS_TOKEN = "invented-status-token-9876543210"
AUTH = {"Authorization": f"Bearer {TOKEN}"}
PATH = failures_mod.PATH


@pytest.fixture
def configure(monkeypatch):
    def _configure(**env: str | None):
        base: dict[str, str | None] = {
            "NEXTCLOUD_HOST": "http://nextcloud.invalid",
            "NEXTCLOUD_USERNAME": "user",
            "NEXTCLOUD_PASSWORD": "pass",
            "VECTOR_SYNC_ENABLED": "true",
            "VECTOR_STORE_FAILURES_TOKEN": TOKEN,
            "VECTOR_STORE_STATUS_TOKEN": STATUS_TOKEN,
        }
        base.update(env)
        for key, value in base.items():
            if value is None:
                monkeypatch.delenv(key, raising=False)
            else:
                monkeypatch.setenv(key, value)
        _reload_config()
        return get_settings()

    yield _configure
    monkeypatch.undo()
    _reload_config()


@pytest.fixture
def clear(mocker):
    return mocker.patch.object(
        # The route imports it on each call, so patch it at its source.
        dead_letter_mod,
        "clear_failed_documents",
        return_value={
            "dry_run": True,
            "matched": 2,
            "cleared": 0,
            "by_reason": {
                "timeout": {"matched": 2, "cleared": 0},
                "error": {"matched": 0, "cleared": 0},
            },
            "sample": [{"doc_type": "file", "doc_id": "1"}],
        },
    )


async def _post(json=None, headers=AUTH, content=None) -> httpx.Response:
    app = Starlette(routes=failures_mod.vector_store_failures_routes(get_settings()))
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://test"
    ) as client:
        if content is not None:
            return await client.post(PATH, headers=headers, content=content)
        return await client.post(PATH, headers=headers, json=json)


async def test_not_mounted_without_token(configure):
    configure(VECTOR_STORE_FAILURES_TOKEN=None)
    assert (await _post({})).status_code == 404


async def test_not_mounted_with_vector_sync_off(configure):
    configure(VECTOR_SYNC_ENABLED="false")
    assert (await _post({})).status_code == 404


@pytest.mark.parametrize(
    "headers",
    [
        {},
        {"Authorization": "Bearer wrong-token"},
        {"Authorization": f"Bearer {STATUS_TOKEN}"},
        {"Authorization": TOKEN},
    ],
    ids=["missing", "wrong", "status-token", "no-bearer-prefix"],
)
async def test_bad_bearer_is_401_with_empty_body(configure, clear, headers):
    configure()
    response = await _post({}, headers=headers)
    assert response.status_code == 401
    assert response.content == b""
    clear.assert_not_called()


@pytest.mark.parametrize(
    "body",
    [
        {"unknown": 1},
        {"reasons": []},
        {"dry_run": "false"},
        {"reasons": [""]},
        {"reasons": [3]},
        {"reasons": "timeout"},
        ["dry_run"],
    ],
)
async def test_invalid_body_is_400(configure, clear, body):
    configure()
    assert (await _post(body)).status_code == 400
    clear.assert_not_called()


async def test_invalid_json_is_400(configure, clear):
    configure()
    assert (await _post(content=b"{")).status_code == 400


async def test_right_token_returns_counts_without_ids(configure, clear):
    configure()
    response = await _post({"reasons": ["timeout"]})

    assert response.status_code == 200
    assert response.json() == {
        "dry_run": True,
        "complete": True,
        "matched": 2,
        "cleared": 0,
        "by_reason": {"timeout": {"matched": 2, "cleared": 0}},
    }
    clear.assert_awaited_once_with(dry_run=True, reasons=["timeout"])


async def test_empty_body_defaults_to_dry_run_every_reason(configure, clear):
    configure()
    assert (await _post({})).status_code == 200
    clear.assert_awaited_once_with(dry_run=True, reasons=None)


async def test_store_error_is_503_with_partial_counts(configure, mocker, caplog):
    """AC-7 (route)."""
    configure()
    mocker.patch.object(
        # The route imports it on each call, so patch it at its source.
        dead_letter_mod,
        "clear_failed_documents",
        side_effect=RedriveError(
            "interrupted",
            matched=3,
            deleted=2,
            by_reason={"error": {"matched": 3, "cleared": 2}},
            dry_run=False,
        ),
    )

    response = await _post({"dry_run": False})

    assert response.status_code == 503
    assert response.json() == {
        "dry_run": False,
        "complete": False,
        "matched": 3,
        "cleared": 2,
        "by_reason": {"error": {"matched": 3, "cleared": 2}},
    }
    # The store error is logged with its traceback, not only its type name.
    (record,) = [r for r in caplog.records if "interrupted" in r.getMessage()]
    assert record.exc_info is not None
