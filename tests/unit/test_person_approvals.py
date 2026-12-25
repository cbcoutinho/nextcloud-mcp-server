"""Person-confirmed approvals: summaries, and Astrolabe's confirmation (ADR-047)."""

import hashlib
import sqlite3
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import httpx2
import pytest
from mcp.server.mcpserver.exceptions import ToolError

from nextcloud_mcp_server.apps import approvals
from nextcloud_mcp_server.auth import storage
from nextcloud_mcp_server.auth.astrolabe_client import AstrolabeClient
from nextcloud_mcp_server.auth.storage import RefreshTokenStorage
from nextcloud_mcp_server.migrations import downgrade_database, upgrade_database

pytestmark = pytest.mark.unit

_CONFIGURED = SimpleNamespace(
    nextcloud_host="http://nc.test", oidc_client_id="mcp", oidc_client_secret="s"
)


class FakeAstrolabe:
    """C3 as Astrolabe answers it: a recorded confirmation is handed over once."""

    def __init__(self, answer_every_call: bool = False) -> None:
        self.recorded: set[tuple[str, str, str]] = set()
        self.calls: list[tuple[str, str, str]] = []
        self.answer_every_call = answer_every_call

    def record(self, user: str, tool: str, token: str) -> None:
        self.recorded.add((user, tool, hashlib.sha256(token.encode()).hexdigest()))

    async def consume_approval_confirmation(
        self, user_id: str, tool: str, token_hash: str
    ) -> int | None:
        self.calls.append((user_id, tool, token_hash))
        if self.answer_every_call:
            return 1_700_000_000
        key = (user_id, tool, token_hash)
        if key in self.recorded:
            self.recorded.remove(key)
            return 1_700_000_000
        return None


@pytest.fixture
async def astrolabe(tmp_path, monkeypatch):
    shared = RefreshTokenStorage(db_path=str(tmp_path / "server.db"))
    await shared.initialize()
    monkeypatch.setattr(storage, "_shared_instance", shared)

    async def get_client(ctx):
        return SimpleNamespace(username="u")

    monkeypatch.setattr(approvals, "get_client", get_client)
    monkeypatch.setattr(approvals, "client_supports_apps", lambda ctx: True)
    monkeypatch.setattr(approvals, "get_settings", lambda: _CONFIGURED)
    fake = FakeAstrolabe()
    monkeypatch.setattr(approvals, "_astrolabe", lambda *args: fake)
    return fake


def _digest(names: list[str]) -> str:
    return hashlib.sha256("\n".join(names).encode()).hexdigest()


def _tool(*, person: bool = True):
    """A plugin's submit tool: it checks that the token approved these names."""
    ran: list[list[str]] = []

    async def rename(ctx, names: list[str], approval: str) -> str:
        if approval != _digest(names):
            raise ToolError("Not changed: the changes are not the ones you reviewed.")
        ran.append(names)
        return "renamed"

    return approvals.require_approval(rename, person=person), ran


_NAMES = ["a.txt", "b.txt"]


async def _mint(user: str = "u", tool: str = "rename", **kwargs) -> str:
    return await approvals.mint(
        user, tool, _digest(_NAMES), **({"summary": "Rename 2 files"} | kwargs)
    )


async def test_a_confirmed_token_with_a_summary_runs(astrolabe):
    tool, ran = _tool()
    token = await _mint()
    astrolabe.record("u", "rename", token)
    assert await tool("ctx", _NAMES, token) == "renamed"
    assert ran == [_NAMES]


async def test_a_missing_confirmation_refuses(astrolabe):
    tool, ran = _tool()
    with pytest.raises(ToolError, match="a person must confirm"):
        await tool("ctx", _NAMES, await _mint())
    assert ran == []


async def test_a_confirmation_works_once(astrolabe):
    tool, ran = _tool()
    first = await _mint()
    astrolabe.record("u", "rename", first)
    await tool("ctx", _NAMES, first)
    # A fresh token for the same change has no confirmation of its own.
    with pytest.raises(ToolError, match="a person must confirm"):
        await tool("ctx", _NAMES, await _mint())
    assert ran == [_NAMES]


async def test_an_expired_token_refuses_even_when_astrolabe_confirms(
    astrolabe, monkeypatch
):
    astrolabe.answer_every_call = True
    monkeypatch.setattr(approvals, "_TTL_SECONDS", -1)
    tool, ran = _tool()
    with pytest.raises(ToolError, match="expired"):
        await tool("ctx", _NAMES, await _mint())
    assert ran == []


@pytest.mark.parametrize(("user", "name"), [("other", "rename"), ("u", "other")])
async def test_a_token_for_another_user_or_tool_refuses(astrolabe, user, name):
    astrolabe.answer_every_call = True
    tool, ran = _tool()
    with pytest.raises(ToolError, match="expired"):
        await tool("ctx", _NAMES, await _mint(user, name))
    assert ran == []


async def test_a_token_for_other_changes_refuses(astrolabe):
    tool, ran = _tool()
    token = await _mint()
    astrolabe.record("u", "rename", token)
    with pytest.raises(ToolError, match="not the ones you reviewed"):
        await tool("ctx", ["c.txt"], token)
    assert ran == []


async def test_a_token_without_a_summary_refuses_even_when_astrolabe_confirms(
    astrolabe,
):
    astrolabe.answer_every_call = True
    tool, ran = _tool()
    token = await approvals.mint("u", "rename", _digest(_NAMES))
    with pytest.raises(ToolError, match="a person must confirm"):
        await tool("ctx", _NAMES, token)
    assert ran == []


async def test_the_consume_names_the_token_hash_user_and_tool(astrolabe):
    tool, _ = _tool()
    token = await _mint()
    with pytest.raises(ToolError):
        await tool("ctx", _NAMES, token)
    assert astrolabe.calls == [
        ("u", "rename", hashlib.sha256(token.encode()).hexdigest())
    ]


async def test_a_refused_confirmation_still_spends_the_token(astrolabe):
    tool, ran = _tool()
    token = await _mint()
    with pytest.raises(ToolError, match="a person must confirm"):
        await tool("ctx", _NAMES, token)
    # Confirmed only now: the token is gone, so the retry is refused.
    astrolabe.record("u", "rename", token)
    with pytest.raises(ToolError, match="expired"):
        await tool("ctx", _NAMES, token)
    assert ran == []


async def test_a_refused_token_still_spends_the_confirmation(astrolabe):
    tool, _ = _tool()
    token = await approvals.mint("u", "rename", _digest(_NAMES))
    astrolabe.record("u", "rename", token)
    with pytest.raises(ToolError):
        await tool("ctx", _NAMES, token)
    assert astrolabe.recorded == set()


async def test_unreachable_astrolabe_refuses(astrolabe, monkeypatch):
    failing = AsyncMock(side_effect=httpx2.ConnectError("down"))
    monkeypatch.setattr(
        approvals,
        "_astrolabe",
        lambda *args: SimpleNamespace(consume_approval_confirmation=failing),
    )
    tool, ran = _tool()
    with pytest.raises(ToolError, match="a person must confirm"):
        await tool("ctx", _NAMES, await _mint())
    assert ran == []
    failing.assert_awaited_once()


async def test_astrolabe_answering_5xx_refuses(astrolabe, monkeypatch, mocker):
    client = AstrolabeClient("http://nc.test", "mcp", "s")
    mocker.patch.object(client, "get_access_token", AsyncMock(return_value="t"))
    response = MagicMock(status_code=503)
    http = AsyncMock()
    http.post = AsyncMock(return_value=response)
    http.__aenter__ = AsyncMock(return_value=http)
    http.__aexit__ = AsyncMock(return_value=False)
    mocker.patch(
        "nextcloud_mcp_server.auth.astrolabe_client.nextcloud_httpx_client",
        MagicMock(return_value=http),
    )
    monkeypatch.setattr(approvals, "_astrolabe", lambda *args: client)
    tool, ran = _tool()
    with pytest.raises(ToolError, match="a person must confirm"):
        await tool("ctx", _NAMES, await _mint())
    assert ran == []
    http.post.assert_awaited_once()


@pytest.mark.parametrize("missing", ["oidc_client_id", "oidc_client_secret"])
async def test_no_client_credentials_refuses(astrolabe, monkeypatch, missing):
    settings = SimpleNamespace(**(vars(_CONFIGURED) | {missing: None}))
    monkeypatch.setattr(approvals, "get_settings", lambda: settings)
    astrolabe.answer_every_call = True
    tool, ran = _tool()
    with pytest.raises(ToolError, match="a person must confirm"):
        await tool("ctx", _NAMES, await _mint())
    assert ran == []
    assert astrolabe.calls == []


async def test_an_ordinary_approval_never_asks_astrolabe(astrolabe):
    tool, ran = _tool(person=False)
    token = await approvals.mint("u", "rename", _digest(_NAMES))
    assert await tool("ctx", _NAMES, token) == "renamed"
    assert ran == [_NAMES]
    assert astrolabe.calls == []


async def test_mint_stores_the_trimmed_summary(astrolabe):
    token = await _mint(summary="  Rename 2 files ")
    key = hashlib.sha256(token.encode()).hexdigest()
    assert await approvals.summary_for(key, "u", "rename") == "Rename 2 files"


async def test_mint_without_a_summary_works_as_before(astrolabe):
    token = await approvals.mint("u", "rename", "changes")
    key = hashlib.sha256(token.encode()).hexdigest()
    assert await approvals.summary_for(key, "u", "rename") is None
    assert await approvals.redeem(token, "u", "rename") == "changes"


@pytest.mark.parametrize(
    "summary",
    ["", "   ", "x" * 201, "Rename\n2 files", "Rename 2 files\n", "a\rb", "a\u2028b"],
)
async def test_mint_refuses_a_summary_out_of_bounds(astrolabe, summary):
    with pytest.raises(ValueError, match="summary"):
        await approvals.mint("u", "rename", "changes", summary)


async def test_a_200_character_summary_is_accepted(astrolabe):
    token = await _mint(summary="x" * 200)
    key = hashlib.sha256(token.encode()).hexdigest()
    assert await approvals.summary_for(key, "u", "rename") == "x" * 200


async def test_a_summary_lookup_leaves_the_token_redeemable(astrolabe):
    token = await _mint()
    key = hashlib.sha256(token.encode()).hexdigest()
    assert await approvals.summary_for(key, "u", "rename") == "Rename 2 files"
    assert await approvals.redeem(token, "u", "rename") == _digest(_NAMES)
    assert await approvals.summary_for(key, "u", "rename") is None


def _columns(db_path) -> set[str]:
    with sqlite3.connect(db_path) as conn:
        rows = conn.execute("PRAGMA table_info(basket_approvals)").fetchall()
    return {row[1] for row in rows}


def test_migration_016_adds_the_summary_column_and_downgrades(tmp_path):
    db_path = tmp_path / "tokens.db"
    db_url = f"sqlite+aiosqlite:///{db_path}"
    upgrade_database(db_url, "016")
    assert "summary" in _columns(db_path)

    downgrade_database(db_url, "015")
    assert "summary" not in _columns(db_path)
    assert "token_hash" in _columns(db_path)
