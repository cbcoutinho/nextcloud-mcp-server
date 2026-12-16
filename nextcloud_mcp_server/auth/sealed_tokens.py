"""Sealed tokens for the stateless OAuth facade (ADR-045).

In ``MCP_DEPLOYMENT_MODE=login_flow_stateless`` the server keeps no storage.
Everything it must remember between two requests — the authorization request
while the user is at Nextcloud, the authorization code, the access and refresh
tokens with the Nextcloud credential inside — travels with the client as a
Fernet token sealed with ``TOKEN_ENCRYPTION_KEY``.

Fernet rather than a signed JWT because the payload carries a Nextcloud
credential: it has to stay confidential, not merely tamper-evident.

Every token carries a ``typ`` and is only accepted where that type is expected,
so a refresh token can never be presented as an access token, a ``state`` never
as a ``code``, and so on. Expiry is the ``exp`` claim, checked here with a
small clock-skew allowance. Fernet's own timestamp is not used for it:
``decrypt`` is called without a ``ttl``, so this check is the only one.

Never log a sealed token or a payload: both are credentials.
"""

import json
import secrets
import time
from typing import Any

from cryptography.fernet import Fernet, InvalidToken

PAYLOAD_VERSION = 1

# Token types. ``lf2`` carries a pending Login Flow v2 poll handle.
TYP_ACCESS = "at"
TYP_REFRESH = "rt"
TYP_CODE = "code"
TYP_STATE = "state"
TYP_LOGIN_FLOW = "lf2"
_TYPES = frozenset({TYP_ACCESS, TYP_REFRESH, TYP_CODE, TYP_STATE, TYP_LOGIN_FLOW})

CLOCK_SKEW_SECONDS = 30


class SealError(Exception):
    """A sealed token was rejected.

    The message is safe for logs and clients: it names the reason, never the
    token or its contents.
    """


class TokenSealer:
    """Seal and unseal typed, expiring payloads with one Fernet key."""

    def __init__(self, key: str | bytes):
        try:
            self._fernet = Fernet(key)
        except (ValueError, TypeError) as exc:
            raise ValueError(
                "TOKEN_ENCRYPTION_KEY is not a valid Fernet key "
                "(32 url-safe base64-encoded bytes)"
            ) from exc

    def seal(self, payload: dict[str, Any], ttl: int) -> str:
        """Seal ``payload`` with ``iat``/``exp`` set from ``ttl`` seconds."""
        typ = payload.get("typ")
        if typ not in _TYPES:
            raise ValueError(f"unknown sealed token type: {typ!r}")
        if ttl <= 0:
            raise ValueError("ttl must be positive")
        now = int(time.time())
        body = {**payload, "v": PAYLOAD_VERSION, "iat": now, "exp": now + ttl}
        raw = json.dumps(body, separators=(",", ":"), sort_keys=True).encode()
        return self._fernet.encrypt_at_time(raw, now).decode("ascii")

    def unseal(self, token: str, *, typ: str, aud: str | None = None) -> dict[str, Any]:
        """Return the payload of ``token`` if it is intact, current and of ``typ``.

        Raises:
            SealError: tampered, wrong key, wrong version, wrong type, wrong
                audience (when ``aud`` is given) or expired.
        """
        try:
            # No ttl: expiry is the exp claim below, the only age check.
            raw = self._fernet.decrypt(token.encode("ascii"))
        except (
            InvalidToken,
            ValueError,
            TypeError,
        ):  # ValueError covers UnicodeEncodeError
            raise SealError("invalid token") from None
        try:
            payload = json.loads(raw)
        except ValueError:
            raise SealError("invalid token") from None
        if not isinstance(payload, dict) or payload.get("v") != PAYLOAD_VERSION:
            raise SealError("unsupported token version")
        if payload.get("typ") != typ:
            raise SealError("wrong token type")
        if aud is not None and payload.get("aud") != aud:
            raise SealError("wrong token audience")
        exp = payload.get("exp")
        if not isinstance(exp, int) or exp + CLOCK_SKEW_SECONDS < time.time():
            raise SealError("token expired")
        return payload


def new_jti() -> str:
    """Random identifier for single-use tokens (authorization codes)."""
    return secrets.token_urlsafe(16)


class UsedJtiSet:
    """Remembers consumed single-use identifiers until they expire.

    In-memory and per process: with several replicas a code could in theory be
    redeemed once per replica. PKCE and the 60-second code lifetime bound that
    (ADR-045).
    """

    _PRUNE_AT = 1024

    def __init__(self) -> None:
        self._used: dict[str, float] = {}

    def consume(self, jti: str, expires_at: float) -> bool:
        """Mark ``jti`` used. Returns False if it already was.

        No lock: the check and the update run without an ``await`` between
        them, so no other task can interleave on the event loop.
        """
        now = time.time()
        if len(self._used) >= self._PRUNE_AT:
            self._used = {k: t for k, t in self._used.items() if t > now}
        if self._used.get(jti, 0.0) > now:
            return False
        self._used[jti] = expires_at + CLOCK_SKEW_SECONDS
        return True
