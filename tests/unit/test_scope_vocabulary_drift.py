"""Guards against drift between the places that list scopes.

``supported_scopes()`` (core plus plugin scopes) is the vocabulary; several other lists must cover it.
Each has drifted at least once, and every time the symptom was the same: a tool
that works under BasicAuth and is permanently uncallable in OAuth / Login Flow
v2, because the scope it requires can never be granted. ``mail.send`` went that
way, then ``semantic.read`` (GH #1277).

These are cheap set comparisons — the point is that they fail here rather than
in a deployment.
"""

import re
from pathlib import Path

import pytest
from nextcloud_mcp_sar import plugin as sar

from nextcloud_mcp_server.app import build_dcr_scopes
from nextcloud_mcp_server.cli import DEFAULT_OIDC_SCOPES
from nextcloud_mcp_server.plugins import load_plugins, supported_scopes
from tests.conftest import DEFAULT_FULL_SCOPES

pytestmark = pytest.mark.unit

REPO_ROOT = Path(__file__).resolve().parents[2]
ASTROLABE_OAUTH_HOOK = (
    REPO_ROOT / "app-hooks" / "before-starting" / "26-configure-astrolabe-oauth.sh"
)


def _hook_allowed_scopes() -> set[str]:
    """Parse ALLOWED_SCOPES out of the Astrolabe OIDC client setup hook."""
    match = re.search(
        r'^ALLOWED_SCOPES="([^"]+)"', ASTROLABE_OAUTH_HOOK.read_text(), re.MULTILINE
    )
    assert match, f"ALLOWED_SCOPES not found in {ASTROLABE_OAUTH_HOOK}"
    return set(match.group(1).split())


def test_dcr_advertises_every_supported_scope():
    """The DCR registration must cover the whole vocabulary."""
    advertised = set(
        build_dcr_scopes(
            vector_sync_enabled=True,
            offline_access_enabled=True,
            plugin_scopes=[(p.scopes, True) for p in load_plugins()],
        ).split()
    )
    assert supported_scopes() <= advertised, (
        f"not advertised via DCR: {sorted(supported_scopes() - advertised)}"
    )


def test_dcr_emits_semantic_read_once_when_enabled():
    """semantic.read is a vocabulary member *and* conditionally appended.

    It must not be emitted twice — the subtraction in build_dcr_scopes is what
    prevents that, and nothing else would notice if it were dropped.
    """
    scopes = build_dcr_scopes(
        vector_sync_enabled=True, offline_access_enabled=False
    ).split()
    assert scopes.count("semantic.read") == 1


def test_dcr_omits_semantic_read_when_vector_sync_disabled():
    """Advertising a scope for tools that are not registered would be a lie."""
    scopes = build_dcr_scopes(
        vector_sync_enabled=False, offline_access_enabled=False
    ).split()
    assert "semantic.read" not in scopes


def test_dcr_advertises_sar_scopes_only_when_sar_is_available():
    """Like semantic.read: no SAR scopes for tools that are not registered."""
    off = build_dcr_scopes(
        vector_sync_enabled=True,
        offline_access_enabled=False,
        plugin_scopes=[(sar.scopes, False)],
    ).split()
    on = build_dcr_scopes(
        vector_sync_enabled=True,
        offline_access_enabled=False,
        plugin_scopes=[(sar.scopes, True)],
    ).split()
    assert "sar.read" not in off and "sar.write" not in off
    assert on.count("sar.read") == 1 and on.count("sar.write") == 1


def test_astrolabe_oidc_client_allows_every_supported_scope():
    """The Astrolabe OIDC client is a hard ceiling on the tokens it issues.

    A scope missing from its allowed list cannot reach a token, and since the
    token gates every tool call, those tools silently vanish for Astrolabe
    users. mail.* and talk.* were missing exactly this way.
    """
    missing = supported_scopes() - _hook_allowed_scopes()
    assert not missing, f"Astrolabe OIDC client cannot grant: {sorted(missing)}"


def test_full_access_test_token_carries_every_supported_scope():
    """The "full access" OAuth fixture must not be quietly narrower than the
    vocabulary, or e2e tests pass while real deployments lose those tools."""
    missing = supported_scopes() - set(DEFAULT_FULL_SCOPES.split())
    assert not missing, f"DEFAULT_FULL_SCOPES is missing: {sorted(missing)}"


def test_dcr_advertises_each_plugins_scopes_independently():
    """A plugin's scopes are advertised only while that plugin is available --
    independently per plugin."""
    on, off = frozenset({"sar.read"}), frozenset({"sar.write"})
    scopes = build_dcr_scopes(
        vector_sync_enabled=False,
        offline_access_enabled=False,
        plugin_scopes=[(on, True), (off, False)],
    ).split()
    assert scopes.count("sar.read") == 1
    assert "sar.write" not in scopes


def test_cli_default_upstream_scopes_cover_every_supported_scope():
    """The AS proxy requests these from Nextcloud on top of the MCP client's
    own request when NEXTCLOUD_OIDC_SCOPES is unset.

    A client that cached an older scopes_supported never asks for a scope added
    since, so this default is the only way that scope reaches its token. The
    list predated semantic.read, mail.*, talk.* and sar.*, so SAR stayed
    unreachable from Mistral after it was enabled.
    """
    default = set(DEFAULT_OIDC_SCOPES.split())
    missing = supported_scopes() - default
    assert not missing, f"DEFAULT_OIDC_SCOPES is missing: {sorted(missing)}"
    # And nothing stale or misspelt: a typo would pass the check above while
    # leaving the real scope out.
    unknown = default - supported_scopes() - {"openid", "profile", "email"}
    assert not unknown, f"DEFAULT_OIDC_SCOPES has unknown scopes: {sorted(unknown)}"


# The Nextcloud OIDC app rejects a longer scope string with invalid_scope, which
# breaks client registration and sign-in. The limit was 512 characters from
# 2.5.1 to 2.6.4 and is 4096 from 2.6.5 (H2CK/oidc#783).
OIDC_APP_SCOPE_LIMIT = 4096


@pytest.mark.parametrize(
    "scopes",
    [
        build_dcr_scopes(vector_sync_enabled=True, offline_access_enabled=True),
        # What the AS proxy sends when a client asks for everything.
        " ".join(
            sorted(
                set(DEFAULT_OIDC_SCOPES.split())
                | supported_scopes()
                | {"offline_access"}
            )
        ),
    ],
    ids=["dcr", "as_proxy"],
)
def test_scope_string_fits_the_nextcloud_oidc_limit(scopes):
    assert len(scopes) <= OIDC_APP_SCOPE_LIMIT, (
        f"{len(scopes)} characters, over the OIDC app limit of {OIDC_APP_SCOPE_LIMIT}"
    )
