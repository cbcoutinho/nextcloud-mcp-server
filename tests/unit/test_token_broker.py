"""
Unit tests for Token Broker Service (ADR-004 Progressive Consent).

Tests the token management, caching, and refresh logic without
requiring real network calls or database connections.
"""

import asyncio
import gc
import re
from datetime import datetime, timedelta, timezone
from unittest.mock import AsyncMock, MagicMock, patch

import anyio
import httpx2
import pytest
from cryptography.fernet import Fernet

from nextcloud_mcp_server.auth.token_broker import TokenBrokerService, TokenCache

pytestmark = pytest.mark.unit


@pytest.fixture
def encryption_key():
    """Generate test encryption key."""
    return Fernet.generate_key().decode()


@pytest.fixture
def mock_storage():
    """Mock RefreshTokenStorage."""
    storage = AsyncMock()
    storage.get_refresh_token = AsyncMock(return_value=None)
    storage.store_refresh_token = AsyncMock()
    storage.delete_refresh_token = AsyncMock()
    return storage


@pytest.fixture
def mock_oidc_config():
    """Mock OIDC configuration."""
    return {
        "issuer": "https://idp.example.com",
        "token_endpoint": "https://idp.example.com/token",
        "revocation_endpoint": "https://idp.example.com/revoke",
        "jwks_uri": "https://idp.example.com/jwks",
    }


@pytest.fixture
async def token_broker(mock_storage):
    """Create TokenBrokerService instance."""
    broker = TokenBrokerService(
        storage=mock_storage,
        oidc_discovery_url="https://idp.example.com/.well-known/openid-configuration",
        nextcloud_host="https://nextcloud.example.com",
        client_id="test_client_id",
        client_secret="test_client_secret",
        cache_ttl=300,
    )
    yield broker
    await broker.close()


class TestTokenCache:
    """Test the TokenCache component."""

    async def test_cache_stores_and_retrieves_token(self):
        """Test basic cache storage and retrieval."""
        cache = TokenCache(ttl_seconds=60)

        # Store token with sufficient expiry time (more than 30s threshold)
        await cache.set("user1", "test_token", expires_in=120)

        # Retrieve token
        token = await cache.get("user1")
        assert token == "test_token"

    async def test_cache_respects_ttl(self):
        """Test that cache respects TTL."""
        # Create cache with 1 second TTL and 0 second early refresh
        cache = TokenCache(ttl_seconds=1, early_refresh_seconds=0)

        # Store token
        await cache.set("user1", "test_token")

        # Token should be available immediately
        assert await cache.get("user1") == "test_token"

        # Wait for TTL to expire
        await asyncio.sleep(1.1)

        # Token should be expired
        assert await cache.get("user1") is None

    async def test_cache_early_refresh(self):
        """Test that cache returns None for tokens expiring soon."""
        cache = TokenCache(ttl_seconds=60)

        # Store token that expires in 25 seconds (less than 30s threshold)
        await cache.set("user1", "test_token", expires_in=25)

        # Should return None as it's expiring soon (within 30s)
        assert await cache.get("user1") is None

    async def test_cache_invalidation(self):
        """Test cache invalidation."""
        cache = TokenCache(ttl_seconds=60)

        # Store and verify token
        await cache.set("user1", "test_token")
        assert await cache.get("user1") == "test_token"

        # Invalidate
        await cache.invalidate("user1")

        # Should be removed
        assert await cache.get("user1") is None


class TestTokenBrokerService:
    """Test the TokenBrokerService."""

    async def test_has_nextcloud_provisioning(self, token_broker, mock_storage):
        """Test checking if user has provisioned Nextcloud access."""
        # No provisioning
        mock_storage.get_refresh_token.return_value = None
        assert await token_broker.has_nextcloud_provisioning("user1") is False

        # Has provisioning
        mock_storage.get_refresh_token.return_value = {
            "refresh_token": "encrypted_token",
            "expires_at": datetime.now(timezone.utc) + timedelta(days=30),
        }
        assert await token_broker.has_nextcloud_provisioning("user1") is True

    async def test_get_nextcloud_token_from_cache(self, token_broker):
        """Test getting token from cache."""
        # Pre-populate cache
        await token_broker.cache.set("user1", "cached_token", expires_in=300)

        # Should return cached token without calling storage
        token = await token_broker.get_nextcloud_token("user1")
        assert token == "cached_token"
        token_broker.storage.get_refresh_token.assert_not_called()

    async def test_get_nextcloud_token_refresh(
        self, token_broker, mock_storage, mock_oidc_config
    ):
        """Test getting token via refresh when not cached."""
        # Storage returns already-decrypted refresh token (encryption handled by storage layer)
        mock_storage.get_refresh_token.return_value = {
            "refresh_token": "test_refresh_token",
            "expires_at": datetime.now(timezone.utc) + timedelta(days=30),
        }

        # Mock HTTP client for token refresh
        mock_response = MagicMock()
        mock_response.status_code = 200
        mock_response.json.return_value = {
            "access_token": "new_access_token",
            "expires_in": 3600,
            "token_type": "Bearer",
        }

        with patch.object(
            token_broker, "_get_oidc_config", return_value=mock_oidc_config
        ):
            with patch.object(token_broker, "_get_http_client") as mock_client:
                mock_client.return_value.post = AsyncMock(return_value=mock_response)

                # Get token (should refresh)
                token = await token_broker.get_nextcloud_token("user1")

                assert token == "new_access_token"
                # Verify token was cached
                cached = await token_broker.cache.get("user1")
                assert cached == "new_access_token"

    async def test_get_nextcloud_token_no_provisioning(
        self, token_broker, mock_storage
    ):
        """Test getting token when user hasn't provisioned."""
        mock_storage.get_refresh_token.return_value = None

        token = await token_broker.get_nextcloud_token("user1")
        assert token is None

    async def test_refresh_master_token(
        self, token_broker, mock_storage, mock_oidc_config
    ):
        """Test master refresh token rotation."""
        # Storage returns already-decrypted refresh token
        mock_storage.get_refresh_token.return_value = {
            "refresh_token": "current_refresh_token",
            "expires_at": datetime.now(timezone.utc) + timedelta(days=30),
        }

        # Mock successful refresh response
        mock_response = MagicMock()
        mock_response.status_code = 200
        mock_response.json.return_value = {
            "access_token": "new_access",
            "refresh_token": "new_refresh_token",
            "expires_in": 3600,
        }

        with patch.object(
            token_broker, "_get_oidc_config", return_value=mock_oidc_config
        ):
            with patch.object(token_broker, "_get_http_client") as mock_client:
                mock_client.return_value.post = AsyncMock(return_value=mock_response)

                # Rotate token
                success = await token_broker.refresh_master_token("user1")

                assert success is True
                # Verify new token was stored (storage handles encryption)
                mock_storage.store_refresh_token.assert_called_once()
                call_args = mock_storage.store_refresh_token.call_args[1]
                assert call_args["user_id"] == "user1"
                assert call_args["refresh_token"] == "new_refresh_token"

    async def test_refresh_master_token_no_rotation(
        self, token_broker, mock_storage, mock_oidc_config
    ):
        """Test when IdP returns same refresh token (no rotation)."""
        # Storage returns already-decrypted refresh token
        mock_storage.get_refresh_token.return_value = {
            "refresh_token": "same_refresh_token",
            "expires_at": datetime.now(timezone.utc) + timedelta(days=30),
        }

        # Mock response with same refresh token
        mock_response = MagicMock()
        mock_response.status_code = 200
        mock_response.json.return_value = {
            "access_token": "new_access",
            "refresh_token": "same_refresh_token",
            "expires_in": 3600,
        }

        with patch.object(
            token_broker, "_get_oidc_config", return_value=mock_oidc_config
        ):
            with patch.object(token_broker, "_get_http_client") as mock_client:
                mock_client.return_value.post = AsyncMock(return_value=mock_response)

                success = await token_broker.refresh_master_token("user1")

                assert success is True
                # Should not store if token didn't change
                mock_storage.store_refresh_token.assert_not_called()

    async def test_revoke_nextcloud_access(
        self, token_broker, mock_storage, mock_oidc_config
    ):
        """Test revoking Nextcloud access."""
        # Storage returns already-decrypted refresh token
        mock_storage.get_refresh_token.return_value = {
            "refresh_token": "token_to_revoke",
            "expires_at": datetime.now(timezone.utc) + timedelta(days=30),
        }

        # Mock revocation response
        mock_response = MagicMock()
        mock_response.status_code = 200

        with patch.object(
            token_broker, "_get_oidc_config", return_value=mock_oidc_config
        ):
            with patch.object(token_broker, "_get_http_client") as mock_client:
                mock_client.return_value.post = AsyncMock(return_value=mock_response)

                # Pre-populate cache
                await token_broker.cache.set("user1", "cached_token")

                # Revoke access
                success = await token_broker.revoke_nextcloud_access("user1")

                assert success is True
                # Verify token was deleted from storage
                mock_storage.delete_refresh_token.assert_called_once_with("user1")
                # Verify cache was cleared
                assert await token_broker.cache.get("user1") is None

    async def test_token_refresh_with_network_error(self, token_broker, mock_storage):
        """Test handling network errors during token refresh."""
        # Storage returns already-decrypted refresh token
        mock_storage.get_refresh_token.return_value = {
            "refresh_token": "test_refresh_token",
            "expires_at": datetime.now(timezone.utc) + timedelta(days=30),
        }

        # Mock network error
        with patch.object(token_broker, "_get_http_client") as mock_client:
            mock_client.return_value.post = AsyncMock(
                side_effect=httpx2.NetworkError("Connection failed")
            )

            # Should return None on error
            token = await token_broker.get_nextcloud_token("user1")
            assert token is None

            # Cache should be invalidated
            assert await token_broker.cache.get("user1") is None

    async def test_concurrent_cache_access(self, token_broker):
        """Test concurrent access to token cache."""
        # Pre-populate cache
        await token_broker.cache.set("user1", "token1", expires_in=300)
        await token_broker.cache.set("user2", "token2", expires_in=300)

        # Concurrent reads
        results = await asyncio.gather(
            token_broker.cache.get("user1"),
            token_broker.cache.get("user2"),
            token_broker.cache.get("user1"),
            token_broker.cache.get("user2"),
        )

        assert results == ["token1", "token2", "token1", "token2"]


class TestRefreshTokenRotation:
    """Test refresh token rotation handling.

    Nextcloud OIDC rotates refresh tokens on every use (one-time use).
    These tests verify that the token broker stores rotated tokens.
    """

    async def test_refresh_access_token_stores_rotated_token(
        self, mock_storage, mock_oidc_config
    ):
        """Verify that new refresh token is stored after successful refresh."""
        broker = TokenBrokerService(
            storage=mock_storage,
            oidc_discovery_url="http://localhost:8080/.well-known/openid-configuration",
            nextcloud_host="http://localhost:8080",
            client_id="test_client_id",
            client_secret="test_client_secret",
        )

        # Mock HTTP response with rotated refresh token
        mock_response = MagicMock()
        mock_response.status_code = 200
        mock_response.json.return_value = {
            "access_token": "new_access_token_abc",
            "refresh_token": "new_refresh_token_456",  # Rotated token
            "expires_in": 900,
            "token_type": "Bearer",
        }

        mock_http_client = AsyncMock()
        mock_http_client.post.return_value = mock_response

        with patch.object(broker, "_get_oidc_config", return_value=mock_oidc_config):
            with patch.object(
                broker, "_get_http_client", return_value=mock_http_client
            ):
                (
                    access_token,
                    expires_in,
                ) = await broker._refresh_access_token_with_scopes(
                    refresh_token="old_refresh_token_123",
                    required_scopes=["notes.read"],
                    user_id="admin",
                )

        assert access_token == "new_access_token_abc"
        assert expires_in == 900

        # CRITICAL: Verify the new refresh token was stored
        mock_storage.store_refresh_token.assert_called_once()
        call_args = mock_storage.store_refresh_token.call_args
        assert call_args.kwargs["user_id"] == "admin"
        assert call_args.kwargs["refresh_token"] == "new_refresh_token_456"

        await broker.close()

    async def test_no_storage_when_refresh_token_unchanged(
        self, mock_storage, mock_oidc_config
    ):
        """Verify storage is NOT called when refresh token is unchanged."""
        broker = TokenBrokerService(
            storage=mock_storage,
            oidc_discovery_url="http://localhost:8080/.well-known/openid-configuration",
            nextcloud_host="http://localhost:8080",
            client_id="test_client_id",
            client_secret="test_client_secret",
        )

        # Response returns SAME refresh token (no rotation)
        mock_response = MagicMock()
        mock_response.status_code = 200
        mock_response.json.return_value = {
            "access_token": "new_access_token_abc",
            "refresh_token": "same_refresh_token",  # Same as input
            "expires_in": 900,
        }

        mock_http_client = AsyncMock()
        mock_http_client.post.return_value = mock_response

        with patch.object(broker, "_get_oidc_config", return_value=mock_oidc_config):
            with patch.object(
                broker, "_get_http_client", return_value=mock_http_client
            ):
                await broker._refresh_access_token_with_scopes(
                    refresh_token="same_refresh_token",
                    required_scopes=["notes.read"],
                    user_id="admin",
                )

        # Should NOT store since token didn't change
        mock_storage.store_refresh_token.assert_not_called()

        await broker.close()

    async def test_no_storage_without_user_id(self, mock_storage, mock_oidc_config):
        """Verify storage is NOT called when user_id is None."""
        broker = TokenBrokerService(
            storage=mock_storage,
            oidc_discovery_url="http://localhost:8080/.well-known/openid-configuration",
            nextcloud_host="http://localhost:8080",
            client_id="test_client_id",
            client_secret="test_client_secret",
        )

        mock_response = MagicMock()
        mock_response.status_code = 200
        mock_response.json.return_value = {
            "access_token": "new_access_token_abc",
            "refresh_token": "new_refresh_token_456",
            "expires_in": 900,
        }

        mock_http_client = AsyncMock()
        mock_http_client.post.return_value = mock_response

        with patch.object(broker, "_get_oidc_config", return_value=mock_oidc_config):
            with patch.object(
                broker, "_get_http_client", return_value=mock_http_client
            ):
                await broker._refresh_access_token_with_scopes(
                    refresh_token="old_token",
                    required_scopes=["notes.read"],
                    user_id=None,  # No user_id
                )

        # Should NOT store since no user_id
        mock_storage.store_refresh_token.assert_not_called()

        await broker.close()


class TestUserRefreshLocks:
    """Per-user refresh locks are shared while in use and dropped after (GH #408)."""

    async def test_lock_is_shared_while_referenced(self, token_broker):
        """Two lookups for one user return the same lock while it is held."""
        first = await token_broker._get_user_refresh_lock("alice")
        second = await token_broker._get_user_refresh_lock("alice")

        assert first is second
        assert first is not await token_broker._get_user_refresh_lock("bob")

    async def test_unused_lock_is_dropped(self, token_broker):
        """Once no caller holds a user's lock, its entry leaves the dict."""
        lock = await token_broker._get_user_refresh_lock("alice")
        async with lock:
            assert "alice" in token_broker._user_refresh_locks

        del lock
        gc.collect()

        assert "alice" not in token_broker._user_refresh_locks

    async def test_concurrent_background_refreshes_serialise(
        self, token_broker, mock_storage
    ):
        """Concurrent refreshes for one user run one at a time, then the lock goes.

        Only the first caller refreshes; the others wait on the shared lock and
        then find the token in the cache. Separate locks would let every
        caller refresh, and overlap.
        """
        mock_storage.get_refresh_token.return_value = {"refresh_token": "rt"}
        active = 0
        max_active = 0
        refreshes = 0

        async def fake_refresh(refresh_token, scopes, user_id=None):
            nonlocal active, max_active, refreshes
            refreshes += 1
            active += 1
            max_active = max(max_active, active)
            await anyio.sleep(0.01)
            active -= 1
            return "background-token", 300

        tokens: list[str | None] = []

        async def fetch() -> None:
            tokens.append(
                await token_broker.get_background_token("alice", ["notes.read"])
            )

        with patch.object(
            token_broker, "_refresh_access_token_with_scopes", fake_refresh
        ):
            async with anyio.create_task_group() as tg:
                for _ in range(5):
                    tg.start_soon(fetch)

        assert tokens == ["background-token"] * 5
        assert refreshes == 1
        assert max_active == 1

        gc.collect()
        assert "alice" not in token_broker._user_refresh_locks


class TestBackgroundTokenCacheKey:
    """Background tokens are cached under a hash of the sorted scopes (GH #409)."""

    async def test_scope_order_shares_entry_and_scope_sets_do_not(
        self, token_broker, mock_storage
    ):
        """The same scopes in any order hit one cache entry; other scopes miss it."""
        mock_storage.get_refresh_token.return_value = {"refresh_token": "rt"}
        fake_refresh = AsyncMock(
            side_effect=[("token-read-write", 300), ("token-read", 300)]
        )

        with patch.object(
            token_broker, "_refresh_access_token_with_scopes", fake_refresh
        ):
            first = await token_broker.get_background_token(
                "alice", ["notes.read", "notes.write"]
            )
            reordered = await token_broker.get_background_token(
                "alice", ["notes.write", "notes.read"]
            )
            other = await token_broker.get_background_token("alice", ["notes.read"])

        assert first == reordered == "token-read-write"
        assert other == "token-read"
        assert fake_refresh.await_count == 2

        background_keys = [
            key for key in token_broker.cache._cache if ":background:" in key
        ]
        assert len(background_keys) == 2
        for key in background_keys:
            user, _, scope_hash = key.split(":")
            assert user == "alice"
            assert re.fullmatch(r"[0-9a-f]{16}", scope_hash)
