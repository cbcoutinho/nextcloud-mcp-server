"""Short-lived memory of credentials Nextcloud has recently judged.

Shared by the two request paths that forward a caller's own credential to
Nextcloud: ``BasicAuthMiddleware`` (``multi_user_basic``) and
``SealedTokenVerifier`` (``login_flow_stateless``). Both check the credential
against Nextcloud before any handler runs, and both remember a success for
``ttl`` seconds so each request does not cost an extra round-trip. That window
is the revocation latency: a credential revoked in Nextcloud keeps working here
for at most ``ttl`` seconds.

``ValidatedCredentialCache.reject`` additionally remembers a *rejection* for
``rejected_ttl`` seconds. Every rejected check is a failed login at Nextcloud
from this server's IP, which feeds Nextcloud's brute-force throttle for every
user behind it; a client retrying with a revoked credential must not turn into
one failed login per request. Only callers that opt in use it.

Entries are keyed by a SHA-256 of the credential material, never the
credential itself.
"""

import hashlib
import time

DEFAULT_TTL_SECONDS = 60.0
DEFAULT_REJECTED_TTL_SECONDS = 30.0


class ValidatedCredentialCache:
    """Remember accepted credentials for ``ttl`` seconds, rejected ones for
    ``rejected_ttl`` seconds."""

    def __init__(
        self,
        ttl: float = DEFAULT_TTL_SECONDS,
        prune_at: int = 256,
        rejected_ttl: float = DEFAULT_REJECTED_TTL_SECONDS,
    ):
        self.ttl = ttl
        self.rejected_ttl = rejected_ttl
        self.prune_at = prune_at
        self.entries: dict[bytes, float] = {}
        self.rejected: dict[bytes, float] = {}

    @staticmethod
    def key(material: bytes) -> bytes:
        return hashlib.sha256(material).digest()

    @staticmethod
    def _put(
        entries: dict[bytes, float], key: bytes, until: float, prune_at: int
    ) -> None:
        now = time.monotonic()
        # Drop expired entries so the map is bounded by recently-active users.
        if len(entries) >= prune_at:
            for stale in [k for k, t in entries.items() if t <= now]:
                del entries[stale]
        entries[key] = until

    def is_fresh(self, material: bytes) -> bool:
        """Whether ``material`` was accepted less than ``ttl`` seconds ago."""
        return self.entries.get(self.key(material), 0.0) > time.monotonic()

    def is_rejected(self, material: bytes) -> bool:
        """Whether ``material`` was rejected less than ``rejected_ttl`` ago."""
        return self.rejected.get(self.key(material), 0.0) > time.monotonic()

    def remember(self, material: bytes) -> None:
        """Record that Nextcloud accepted ``material`` just now."""
        key = self.key(material)
        self.rejected.pop(key, None)
        self._put(self.entries, key, time.monotonic() + self.ttl, self.prune_at)

    def reject(self, material: bytes) -> None:
        """Record that Nextcloud rejected ``material`` just now."""
        key = self.key(material)
        self.entries.pop(key, None)
        self._put(
            self.rejected, key, time.monotonic() + self.rejected_ttl, self.prune_at
        )

    def forget(self, material: bytes) -> None:
        """Stop accepting ``material`` from the cache, e.g. after this server
        revoked it itself."""
        self.entries.pop(self.key(material), None)

    def forget_all(self) -> None:
        """Stop accepting any credential from the cache: every next check
        asks Nextcloud again."""
        self.entries.clear()
