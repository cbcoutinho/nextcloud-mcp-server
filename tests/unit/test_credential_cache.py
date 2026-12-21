"""``ValidatedCredentialCache``: what ``BasicAuthMiddleware`` remembers."""

import pytest

from nextcloud_mcp_server.auth.credential_cache import ValidatedCredentialCache

pytestmark = pytest.mark.unit


def test_remembered_material_is_fresh_until_the_ttl():
    cache = ValidatedCredentialCache()

    assert not cache.is_fresh(b"alice:pw")
    cache.remember(b"alice:pw")
    assert cache.is_fresh(b"alice:pw")
    assert not cache.is_fresh(b"alice:other")

    cache.entries = dict.fromkeys(cache.entries, 0.0)
    assert not cache.is_fresh(b"alice:pw")


def test_keys_are_hashes_not_the_credential():
    cache = ValidatedCredentialCache()

    cache.remember(b"alice:secret")

    assert all(b"secret" not in key for key in cache.entries)


def test_expired_entries_are_pruned():
    cache = ValidatedCredentialCache(prune_at=2)
    cache.remember(b"a")
    cache.remember(b"b")
    cache.entries = dict.fromkeys(cache.entries, 0.0)

    cache.remember(b"c")

    assert list(cache.entries) == [cache.key(b"c")]
