"""Unit tests for the nc_share_create_public_link helpers.

The side-effect-free logic is extracted into module-level helpers so it can be
tested without exercising the full MCP tool path (which needs a Context + an
authenticated client):

- ``_compute_link_expiry`` — the deprecated minutes form. It sends the day
  after the target's UTC date. Nextcloud keeps a link working through the whole
  of ``expireDate`` (stored as 23:59:59 that day in the owner's time zone), so
  the link outlives the window by up to about two days.
- ``_resolve_link_expiry`` — picks ``expire_date``, the minutes form or the
  default, and refuses anything that could make a link permanent.
- ``_build_link_response`` — maps a raw OCS ``shareType=3`` payload into the
  ``PublicDownloadLinkResponse`` (field mapping, ``download_url`` construction,
  empty-url failure).
"""

from datetime import datetime, timezone
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

import httpx2
import pytest
from hypothesis import example, given
from hypothesis import strategies as st
from mcp.server.mcpserver import MCPServer
from mcp.server.mcpserver.exceptions import ToolError

from nextcloud_mcp_server.server.sharing import (
    _build_link_response,
    _compute_link_expiry,
    _resolve_link_expiry,
    configure_sharing_tools,
)

pytestmark = pytest.mark.unit


def test_compute_link_expiry_rounds_date_up_a_day():
    """expireDate is the day *after* the target instant's date, and expires_at
    is the precise requested instant rendered as RFC3339 'Z'."""
    now = datetime(2026, 6, 2, 12, 0, 0, tzinfo=timezone.utc)

    expire_date, expires_at = _compute_link_expiry(30, now)

    # target = 12:30 on 2026-06-02 → expireDate rounds up to 2026-06-03, i.e. the
    # link works through the whole of 2026-06-03 (stored as 23:59:59 that day).
    assert expire_date == "2026-06-03"
    assert expires_at == "2026-06-02T12:30:00Z"


def test_compute_link_expiry_crosses_midnight():
    """A window that pushes past midnight rounds to the day after the target."""
    now = datetime(2026, 6, 2, 23, 50, 0, tzinfo=timezone.utc)

    expire_date, expires_at = _compute_link_expiry(30, now)

    # target = 00:20 on 2026-06-03 → expireDate = 2026-06-04.
    assert expire_date == "2026-06-04"
    assert expires_at == "2026-06-03T00:20:00Z"


_nows = st.datetimes(timezones=st.just(timezone.utc))


@given(st.integers(max_value=0), _nows)
@example(0, datetime(2026, 6, 2, 12, 0, 0, tzinfo=timezone.utc))
def test_compute_link_expiry_rejects_non_positive(minutes, now):
    """Non-positive durations are rejected — this tool never mints a permanent
    (non-expiring) public link."""
    with pytest.raises(ToolError, match="positive"):
        _compute_link_expiry(minutes, now)


@given(st.integers(), _nows)
@example(
    10**10, datetime(2026, 6, 2, 12, 0, 0, tzinfo=timezone.utc)
)  # once OverflowError
def test_compute_link_expiry_raises_only_tool_error(minutes, now):
    try:
        _compute_link_expiry(minutes, now)
    except ToolError:
        return


def test_build_link_response_maps_fields():
    """Raw OCS payload fields map onto the response, download_url = url +
    '/download', and the advisory expires_at is passed through verbatim."""
    share_data = {
        "id": "42",  # OCS may serialize the id as a string
        "url": "https://nc.example.com/s/abc123",
        "token": "abc123",
        "permissions": 1,
    }

    resp = _build_link_response(
        "/Receipts/receipt.jpg", share_data, "2026-06-02T12:30:00Z"
    )

    assert resp.path == "/Receipts/receipt.jpg"
    assert resp.share_id == 42
    assert resp.url == "https://nc.example.com/s/abc123"
    assert resp.download_url == "https://nc.example.com/s/abc123/download"
    assert resp.token == "abc123"
    assert resp.permissions == 1
    assert resp.expires_at == "2026-06-02T12:30:00Z"


def test_build_link_response_strips_trailing_slash():
    """A trailing slash on the share url does not produce a double slash."""
    share_data = {"id": 1, "url": "https://nc.example.com/s/tok/", "token": "tok"}

    resp = _build_link_response("/f.png", share_data, "2026-06-02T12:30:00Z")

    assert resp.download_url == "https://nc.example.com/s/tok/download"


@pytest.mark.parametrize("share_data", [{"id": 1, "url": ""}, {"id": 1}])
def test_build_link_response_raises_on_missing_url(share_data):
    """A payload without a usable url is a hard error, not a silent empty
    response — OCS always returns one for shareType=3.

    ToolError specifically, not a bare exception: mcp 2.x replaces an
    unanticipated exception's message with "Error executing tool <name>", so a
    RuntimeError here would tell the model the call failed and nothing else.
    """
    with pytest.raises(ToolError, match="no url"):
        _build_link_response("/f.png", share_data, "2026-06-02T12:30:00Z")


NOON = datetime(2026, 6, 2, 12, 0, 0, tzinfo=timezone.utc)


def test_resolve_passes_an_explicit_date_through():
    assert _resolve_link_expiry("2026-06-20", None, NOON) == ("2026-06-20", None)


def test_resolve_default_is_tomorrow_never_permanent():
    assert _resolve_link_expiry(None, None, NOON) == ("2026-06-03", None)


def test_resolve_deprecated_minutes_keeps_its_old_behaviour():
    assert _resolve_link_expiry(None, 30, NOON) == (
        "2026-06-03",
        "2026-06-02T12:30:00Z",
    )


@pytest.mark.parametrize(
    "bad",
    ["", "20260620", "2026-W25-1", "2026-06-31", "tomorrow", "2026-06-20T00:00"],
    ids=["empty-means-permanent", "basic", "week", "no-such-day", "word", "time"],
)
def test_resolve_refuses_malformed_dates(bad):
    with pytest.raises(ToolError, match="YYYY-MM-DD"):
        _resolve_link_expiry(bad, None, NOON)


def test_resolve_refuses_both_forms():
    with pytest.raises(ToolError, match="not both"):
        _resolve_link_expiry("2026-06-20", 30, NOON)


# --- the tool: what it sends, and what it reports back ----------------------

STORED = "2026-06-20 23:59:59"


@pytest.fixture(autouse=True)
def basicauth_mode():
    """Pin ``require_scopes`` to the BasicAuth pass-through path (see
    ``test_webdav_tools_exclusion.py`` for why this must be explicit)."""
    with patch(
        "nextcloud_mcp_server.auth.scope_authorization.get_settings",
        return_value=SimpleNamespace(enable_login_flow=False),
    ):
        yield


@pytest.fixture
def sharing(mocker):
    sharing = AsyncMock()
    sharing.create_public_link.return_value = {
        "id": 9,
        "url": "https://nc.example.com/s/tok",
        "token": "tok",
        "permissions": 17,
        "expiration": STORED,
    }
    client = SimpleNamespace(sharing=sharing)

    async def fake_get_client(_ctx):
        return client

    mocker.patch(
        "nextcloud_mcp_server.server.sharing.get_client", side_effect=fake_get_client
    )
    return sharing


@pytest.fixture
def create_link():
    mcp = MCPServer(name="test-sharing-link")
    configure_sharing_tools(mcp)
    return {t.name: t for t in mcp._tool_manager.list_tools()}[
        "nc_share_create_public_link"
    ].fn


CTX = SimpleNamespace(request_context=SimpleNamespace())


async def test_tool_sends_the_date_and_reports_the_stored_expiry(create_link, sharing):
    result = await create_link("/f.png", CTX, expire_date="2026-06-20")

    sharing.create_public_link.assert_awaited_once_with(
        path="/f.png", permissions=1, expire_date="2026-06-20"
    )
    assert result.expiration == STORED
    assert result.expires_at is None
    # Nextcloud's own permission value, share bit included, not a hardcoded 1.
    assert result.permissions == 17


async def test_tool_rereads_a_share_whose_create_answer_lacks_expiry(
    create_link, sharing
):
    sharing.create_public_link.return_value = {
        **sharing.create_public_link.return_value,
        "expiration": None,
    }
    sharing.get_share.return_value = {"id": 9, "expiration": STORED}

    result = await create_link("/f.png", CTX, expire_date="2026-06-20")

    sharing.get_share.assert_awaited_once_with(9)
    assert result.expiration == STORED
    sharing.delete_share.assert_not_awaited()


async def test_tool_deletes_a_link_stored_without_expiry(create_link, sharing):
    sharing.create_public_link.return_value = {
        **sharing.create_public_link.return_value,
        "expiration": None,
    }
    sharing.get_share.return_value = {"id": 9, "expiration": None}

    with pytest.raises(ToolError, match="without an expiry"):
        await create_link("/f.png", CTX, expire_date="2026-06-20")

    sharing.delete_share.assert_awaited_once_with(9)


async def test_tool_reports_why_nextcloud_refused_the_date(create_link, sharing):
    request = httpx2.Request("POST", "https://nc.example.com/ocs/v2.php/apps")
    body = {
        "ocs": {
            "meta": {"statuscode": 404, "message": "Expiration date is in the past"}
        }
    }
    response = httpx2.Response(404, json=body, request=request)
    sharing.create_public_link.side_effect = httpx2.HTTPStatusError(
        "404", request=request, response=response
    )

    with pytest.raises(ToolError, match="Expiration date is in the past"):
        await create_link("/f.png", CTX, expire_date="2020-01-01")


async def test_tool_refuses_bad_input_before_any_request(create_link, sharing):
    with pytest.raises(ToolError, match="YYYY-MM-DD"):
        await create_link("/f.png", CTX, expire_date="")

    sharing.create_public_link.assert_not_awaited()
