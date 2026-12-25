"""``POST /api/v1/approvals/summary`` (ADR-047, contract C6)."""

import hashlib
from unittest.mock import AsyncMock

import pytest
from starlette.applications import Starlette
from starlette.routing import Route
from starlette.testclient import TestClient

from nextcloud_mcp_server.api.approvals import approval_summary
from nextcloud_mcp_server.apps import approvals
from nextcloud_mcp_server.auth import storage
from nextcloud_mcp_server.auth.storage import RefreshTokenStorage

pytestmark = pytest.mark.unit

_PATH = "/api/v1/approvals/summary"


@pytest.fixture
async def shared(tmp_path, monkeypatch):
    db = RefreshTokenStorage(db_path=str(tmp_path / "server.db"))
    await db.initialize()
    monkeypatch.setattr(storage, "_shared_instance", db)


def _as(mocker, user: str | None) -> None:
    validate = (
        AsyncMock(side_effect=ValueError("Missing Authorization header"))
        if user is None
        else AsyncMock(return_value=(user, {"sub": user, "scopes": []}))
    )
    mocker.patch(
        "nextcloud_mcp_server.api.management.validate_token_and_get_user", validate
    )


def _post(body) -> tuple[int, dict]:
    app = Starlette(routes=[Route(_PATH, approval_summary, methods=["POST"])])
    with TestClient(app) as client:
        kwargs = {"content": body} if isinstance(body, str) else {"json": body}
        r = client.post(_PATH, headers={"Authorization": "Bearer t"}, **kwargs)
    return r.status_code, r.json()


def _key(token: str) -> str:
    return hashlib.sha256(token.encode()).hexdigest()


async def test_the_tokens_own_user_gets_its_summary(shared, mocker):
    token = await approvals.mint("alice", "submit", "d", "Answer 3 questions")
    _as(mocker, "alice")
    assert _post({"token_hash": _key(token), "tool": "submit"}) == (
        200,
        {"summary": "Answer 3 questions"},
    )


async def test_a_lookup_leaves_the_token_redeemable(shared, mocker):
    token = await approvals.mint("alice", "submit", "d", "Answer 3 questions")
    _as(mocker, "alice")
    _post({"token_hash": _key(token), "tool": "submit"})
    assert await approvals.redeem(token, "alice", "submit") == "d"


@pytest.mark.parametrize(("user", "tool"), [("bob", "submit"), ("alice", "other")])
async def test_another_user_or_tool_gets_404(shared, mocker, user, tool):
    token = await approvals.mint("alice", "submit", "d", "Answer 3 questions")
    _as(mocker, user)
    status, body = _post({"token_hash": _key(token), "tool": tool})
    assert status == 404
    assert "summary" not in body


async def test_unknown_spent_expired_or_unsummarised_tokens_get_404(
    shared, mocker, monkeypatch
):
    _as(mocker, "alice")
    unknown = "0" * 64
    spent = await approvals.mint("alice", "submit", "d", "Answer 3 questions")
    await approvals.redeem(spent, "alice", "submit")
    bare = await approvals.mint("alice", "submit", "d")
    monkeypatch.setattr(approvals, "_TTL_SECONDS", -1)
    expired = await approvals.mint("alice", "submit", "d", "Answer 3 questions")
    for key in (unknown, _key(spent), _key(bare), _key(expired)):
        status, body = _post({"token_hash": key, "tool": "submit"})
        assert status == 404
        assert set(body) == {"error"}


@pytest.mark.parametrize(
    "body",
    [
        "not json",
        ["a", "list"],
        {"tool": "submit"},
        {"token_hash": "0" * 64},
        {"token_hash": "A" * 64, "tool": "submit"},
        {"token_hash": "0" * 63, "tool": "submit"},
        {"token_hash": "0" * 64, "tool": ""},
        {"token_hash": "0" * 64, "tool": 7},
    ],
)
async def test_a_malformed_body_gets_400(shared, mocker, body):
    _as(mocker, "alice")
    assert _post(body)[0] == 400


async def test_without_a_valid_token_it_is_401(shared, mocker):
    _as(mocker, None)
    assert _post({"token_hash": "0" * 64, "tool": "submit"})[0] == 401
