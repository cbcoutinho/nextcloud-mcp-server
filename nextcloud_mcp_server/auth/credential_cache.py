"""Short-lived memory of credentials Nextcloud has recently accepted.

Shared by the two request paths that forward a caller's own credential to
Nextcloud: ``BasicAuthMiddleware`` (``multi_user_basic``) and
``SealedTokenVerifier`` (``login_flow_stateless``). Both check the credential
against Nextcloud before any handler runs, and both remember a success for
``ttl`` seconds so each request does not cost an extra round-trip. That window
is the revocation latency: a credential revoked in Nextcloud keeps working here
for at most ``ttl`` seconds.

Only successes are remembered. Entries are keyed by a SHA-256 of the
credential material, never the credential itself.
"""

import hashlib
import time

DEFAULT_TTL_SECONDS = 60.0


class ValidatedCredentialCache:
    """Remember accepted credentials for ``ttl`` seconds."""

    def __init__(self, ttl: float = DEFAULT_TTL_SECONDS, prune_at: int = 256):
        self.ttl = ttl
        self.prune_at = prune_at
        self.entries: dict[bytes, float] = {}

    @staticmethod
    def key(material: bytes) -> bytes:
        return hashlib.sha256(material).digest()

    def is_fresh(self, material: bytes) -> bool:
        """Whether ``material`` was accepted less than ``ttl`` seconds ago."""
        return self.entries.get(self.key(material), 0.0) > time.monotonic()

    def remember(self, material: bytes) -> None:
        """Record that Nextcloud accepted ``material`` just now."""
        now = time.monotonic()
        # Drop expired entries so the map is bounded by recently-active users.
        if len(self.entries) >= self.prune_at:
            self.entries = {k: t for k, t in self.entries.items() if t > now}
        self.entries[self.key(material)] = now + self.ttl

    def forget(self, material: bytes) -> None:
        """Drop ``material``, e.g. after this server revoked it itself."""
        self.entries.pop(self.key(material), None)
