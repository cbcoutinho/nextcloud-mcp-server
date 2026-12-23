"""Unit tests for the MCP elicitation helpers."""

from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from nextcloud_mcp_server.auth.elicitation import (
    ASTROLABE_SETTINGS_PATH,
    _astrolabe_settings_url,
    present_provisioning_required,
)

pytestmark = pytest.mark.unit


def _fake_settings(
    public_issuer_url: str | None = None,
    host: str | None = None,
    public_url: str | None = None,
) -> SimpleNamespace:
    """Build a Settings-shaped object exposing only the fields elicitation reads.

    ``nextcloud_browser_url`` mirrors the real ``Settings`` property's fallback
    chain (public_url → public_issuer_url → host).
    """
    return SimpleNamespace(
        nextcloud_public_url=public_url,
        nextcloud_public_issuer_url=public_issuer_url,
        nextcloud_host=host,
        nextcloud_browser_url=public_url or public_issuer_url or host,
    )


def test_astrolabe_settings_url_prefers_public_url():
    """nextcloud_public_url wins over the OAuth issuer URL (external-IdP mode)."""
    fake = _fake_settings(
        public_url="https://nc.example.com",
        public_issuer_url="https://keycloak.example.com/realms/x",
        host="https://internal.example",
    )
    with patch("nextcloud_mcp_server.astrolabe_links.get_settings", return_value=fake):
        assert (
            _astrolabe_settings_url()
            == f"https://nc.example.com{ASTROLABE_SETTINGS_PATH}"
        )


def test_astrolabe_settings_url_prefers_public_issuer():
    """Public issuer wins over host so the link is browser-reachable in Docker."""
    fake = _fake_settings(
        public_issuer_url="https://nc.example.com", host="http://internal:8080"
    )
    with patch("nextcloud_mcp_server.astrolabe_links.get_settings", return_value=fake):
        assert (
            _astrolabe_settings_url()
            == f"https://nc.example.com{ASTROLABE_SETTINGS_PATH}"
        )


def test_astrolabe_settings_url_strips_trailing_slash_from_public_issuer():
    """Trailing slash on nextcloud_public_issuer_url is normalized."""
    fake = _fake_settings(public_issuer_url="https://nc.example.com/")
    with patch("nextcloud_mcp_server.astrolabe_links.get_settings", return_value=fake):
        assert (
            _astrolabe_settings_url()
            == f"https://nc.example.com{ASTROLABE_SETTINGS_PATH}"
        )


def test_astrolabe_settings_url_falls_back_to_host():
    """When only nextcloud_host is set, use it (and strip a trailing slash)."""
    fake = _fake_settings(host="https://only-host.example.com/")
    with patch("nextcloud_mcp_server.astrolabe_links.get_settings", return_value=fake):
        assert (
            _astrolabe_settings_url()
            == f"https://only-host.example.com{ASTROLABE_SETTINGS_PATH}"
        )


def test_astrolabe_settings_url_returns_none_when_unset():
    """No NC URL configured → None (caller renders the tool-only message)."""
    fake = _fake_settings()
    with patch("nextcloud_mcp_server.astrolabe_links.get_settings", return_value=fake):
        assert _astrolabe_settings_url() is None


def test_astrolabe_settings_url_returns_none_when_scheme_missing(caplog):
    """Bare hostname (no http:// or https://) → None + a warning so the operator
    sees the misconfiguration instead of getting a silently-broken URL."""
    fake = _fake_settings(host="internal-host:8080")
    with patch("nextcloud_mcp_server.astrolabe_links.get_settings", return_value=fake):
        with caplog.at_level("WARNING", logger="nextcloud_mcp_server.astrolabe_links"):
            assert _astrolabe_settings_url() is None
    assert any(
        "missing an http:// or https://" in rec.message for rec in caplog.records
    ), (
        f"expected scheme-missing warning, got records={[r.message for r in caplog.records]}"
    )


async def test_present_provisioning_required_elicits_with_url():
    """When NC URL is set and the client supports elicitation, send the URL."""
    fake = _fake_settings(public_issuer_url="https://nc.example.com")
    ctx = MagicMock()
    ctx.elicit = AsyncMock(return_value=SimpleNamespace(action="accept", data=None))

    with patch("nextcloud_mcp_server.astrolabe_links.get_settings", return_value=fake):
        result = await present_provisioning_required(ctx)

    assert result == "accepted"
    ctx.elicit.assert_awaited_once()
    sent_message = ctx.elicit.await_args.kwargs["message"]
    assert "https://nc.example.com/index.php/settings/user/astrolabe" in sent_message
    assert "nc_auth_provision_access" in sent_message


async def test_present_provisioning_required_without_url():
    """When neither NC URL is set, fall back to the tool-only message."""
    fake = _fake_settings()
    ctx = MagicMock()
    ctx.elicit = AsyncMock(return_value=SimpleNamespace(action="accept", data=None))

    with patch("nextcloud_mcp_server.astrolabe_links.get_settings", return_value=fake):
        result = await present_provisioning_required(ctx)

    assert result == "accepted"
    sent_message = ctx.elicit.await_args.kwargs["message"]
    assert "astrolabe" not in sent_message.lower()
    assert "nc_auth_provision_access" in sent_message


async def test_present_provisioning_required_no_elicit_method():
    """Contexts that don't expose ctx.elicit fall back to message_only."""

    class _NoElicit:
        pass

    ctx = _NoElicit()

    fake = _fake_settings()
    with patch("nextcloud_mcp_server.astrolabe_links.get_settings", return_value=fake):
        result = await present_provisioning_required(ctx)  # type: ignore[arg-type]

    assert result == "message_only"


async def test_present_provisioning_required_handles_not_implemented():
    """SDK clients that don't support elicitation raise NotImplementedError."""
    fake = _fake_settings()
    ctx = MagicMock()
    ctx.elicit = AsyncMock(side_effect=NotImplementedError("client lacks elicit"))

    with patch("nextcloud_mcp_server.astrolabe_links.get_settings", return_value=fake):
        result = await present_provisioning_required(ctx)

    assert result == "message_only"


async def test_present_provisioning_required_handles_unexpected_error():
    """Any other elicit failure (e.g. transport) is fail-open to message_only."""
    fake = _fake_settings()
    ctx = MagicMock()
    ctx.elicit = AsyncMock(side_effect=RuntimeError("transport boom"))

    with patch("nextcloud_mcp_server.astrolabe_links.get_settings", return_value=fake):
        result = await present_provisioning_required(ctx)

    assert result == "message_only"


async def test_present_provisioning_required_decline_returns_declined():
    """User chose 'decline' on the prompt → propagate that to the caller."""
    fake = _fake_settings()
    ctx = MagicMock()
    ctx.elicit = AsyncMock(return_value=SimpleNamespace(action="decline", data=None))

    with patch("nextcloud_mcp_server.astrolabe_links.get_settings", return_value=fake):
        result = await present_provisioning_required(ctx)

    assert result == "declined"


async def test_present_provisioning_required_cancel_returns_cancelled():
    """User chose 'cancel' on the prompt → propagate that to the caller."""
    fake = _fake_settings()
    ctx = MagicMock()
    ctx.elicit = AsyncMock(return_value=SimpleNamespace(action="cancel", data=None))

    with patch("nextcloud_mcp_server.astrolabe_links.get_settings", return_value=fake):
        result = await present_provisioning_required(ctx)

    assert result == "cancelled"


# ---------------------------------------------------------------------------
# Elicitation outcome metrics
#
# The three message_only fallbacks are silent by design — the caller gets a
# degraded-but-working flow and nothing raises. That is exactly why they are
# counted separately: when the MCP SDK moves to protocol 2026-07-28 the
# server-initiated back-channel disappears and elicitation starts failing into
# the generic `error` branch. Without a per-reason baseline, that transition
# looks like nothing at all.
# ---------------------------------------------------------------------------

_ELICITATION = "mcp_elicitation_total"
_PROVISIONING = "provisioning_required"


async def _run_provisioning(ctx) -> str:
    fake = _fake_settings()
    with patch("nextcloud_mcp_server.astrolabe_links.get_settings", return_value=fake):
        return await present_provisioning_required(ctx)


@pytest.mark.parametrize(
    ("elicit", "expected_reason"),
    [
        (None, "no_elicit_attr"),
        (AsyncMock(side_effect=NotImplementedError()), "not_implemented"),
        (AsyncMock(side_effect=RuntimeError("no back-channel")), "error"),
    ],
    ids=["no_elicit_attr", "not_implemented", "error"],
)
async def test_message_only_reasons_are_distinguishable(
    metric_sample, elicit, expected_reason
):
    """Each message_only cause lands on its own `reason`, and only its own."""
    all_reasons = ("no_elicit_attr", "not_implemented", "error")
    labels = {
        "prompt": _PROVISIONING,
        "outcome": "message_only",
        "reason": expected_reason,
    }
    before = {
        r: metric_sample(_ELICITATION, {**labels, "reason": r}) for r in all_reasons
    }

    if elicit is None:
        # A context that exposes no elicit() at all.
        ctx = SimpleNamespace()
    else:
        ctx = MagicMock()
        ctx.elicit = elicit

    assert await _run_provisioning(ctx) == "message_only"

    for reason in all_reasons:
        delta = (
            metric_sample(_ELICITATION, {**labels, "reason": reason}) - before[reason]
        )
        assert delta == (1 if reason == expected_reason else 0), (
            f"reason={reason} moved by {delta}"
        )


@pytest.mark.parametrize(
    ("action", "outcome"),
    [("accept", "accepted"), ("decline", "declined"), ("cancel", "cancelled")],
)
async def test_real_outcomes_record_reason_none(metric_sample, action, outcome):
    """Outcomes where elicitation actually ran carry reason="none"."""
    labels = {"prompt": _PROVISIONING, "outcome": outcome, "reason": "none"}
    before = metric_sample(_ELICITATION, labels)

    ctx = MagicMock()
    ctx.elicit = AsyncMock(
        return_value=SimpleNamespace(
            action=action, data=SimpleNamespace(acknowledged=True)
        )
    )

    assert await _run_provisioning(ctx) == outcome

    assert metric_sample(_ELICITATION, labels) - before == 1


def test_astrolabe_settings_path_is_the_personal_settings_section():
    """The link targets core's personal-settings route for the Astrolabe section.

    /index.php/apps/astrolabe/settings is not a page and 404s; the core settings
    route opens whether pretty URLs are on or off.
    """
    assert ASTROLABE_SETTINGS_PATH == "/index.php/settings/user/astrolabe"


async def test_a_client_without_elicitation_is_not_asked():
    """Such a client may never answer, and the call would hang until it times out."""
    ctx = MagicMock()
    ctx.client_capabilities = SimpleNamespace(elicitation=None)
    ctx.elicit = AsyncMock()
    assert await present_provisioning_required(ctx) == "message_only"
    ctx.elicit.assert_not_awaited()
