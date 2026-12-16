"""Sealed tokens for the stateless OAuth facade (ADR-045)."""

import json
import time

import pytest
from cryptography.fernet import Fernet
from hypothesis import given
from hypothesis import strategies as st

from nextcloud_mcp_server.auth.sealed_tokens import (
    CLOCK_SKEW_SECONDS,
    TYP_ACCESS,
    TYP_CODE,
    TYP_LOGIN_FLOW,
    TYP_REFRESH,
    TYP_STATE,
    SealError,
    TokenSealer,
    UsedJtiSet,
)

pytestmark = pytest.mark.unit

KEY = Fernet.generate_key()
AUD = "https://mcp.example.test/mcp"


@pytest.fixture
def sealer() -> TokenSealer:
    return TokenSealer(KEY)


# Every scope the server declares is about 520 characters; leave headroom.
ALL_SCOPES = " ".join(f"app{i:02d}.write" for i in range(55))


def _access_payload() -> dict:
    return {
        "typ": TYP_ACCESS,
        "up": "nc_oauth2",
        "sub": "alice",
        "login": "alice@example.org",
        "cred": "x" * 72,
        "scheme": "bearer",
        "cid": "claude-desktop",
        "scope": "notes.read",
        "aud": AUD,
    }


def test_roundtrip(sealer):
    token = sealer.seal(_access_payload(), ttl=60)

    payload = sealer.unseal(token, typ=TYP_ACCESS, aud=AUD)

    assert payload["sub"] == "alice"
    assert payload["cred"] == "x" * 72
    assert payload["v"] == 1
    assert payload["exp"] - payload["iat"] == 60


def test_payload_is_not_readable_without_the_key(sealer):
    token = sealer.seal(_access_payload(), ttl=60)

    assert "alice" not in token
    assert "x" * 20 not in token


def test_tampered_token_is_rejected(sealer):
    token = sealer.seal(_access_payload(), ttl=60)
    flipped = token[:-6] + ("A" if token[-6] != "A" else "B") + token[-5:]

    with pytest.raises(SealError):
        sealer.unseal(flipped, typ=TYP_ACCESS, aud=AUD)


def test_wrong_key_is_rejected(sealer):
    token = sealer.seal(_access_payload(), ttl=60)
    other = TokenSealer(Fernet.generate_key())

    with pytest.raises(SealError):
        other.unseal(token, typ=TYP_ACCESS, aud=AUD)


@pytest.mark.parametrize("typ", [TYP_REFRESH, TYP_CODE, TYP_STATE, TYP_LOGIN_FLOW])
def test_wrong_type_is_rejected(sealer, typ):
    """An access token is never accepted as anything else, and vice versa."""
    token = sealer.seal(_access_payload(), ttl=60)

    with pytest.raises(SealError, match="type"):
        sealer.unseal(token, typ=typ)


def test_refresh_token_is_not_an_access_token(sealer):
    token = sealer.seal({**_access_payload(), "typ": TYP_REFRESH}, ttl=60)

    with pytest.raises(SealError, match="type"):
        sealer.unseal(token, typ=TYP_ACCESS, aud=AUD)


def test_wrong_audience_is_rejected(sealer):
    token = sealer.seal(_access_payload(), ttl=60)

    with pytest.raises(SealError, match="audience"):
        sealer.unseal(token, typ=TYP_ACCESS, aud="https://other.example.test/mcp")


def test_expired_token_is_rejected(sealer, mocker):
    token = sealer.seal(_access_payload(), ttl=60)
    later = time.time() + 60 + CLOCK_SKEW_SECONDS + 1
    mocker.patch(
        "nextcloud_mcp_server.auth.sealed_tokens.time.time", return_value=later
    )

    with pytest.raises(SealError, match="expired"):
        sealer.unseal(token, typ=TYP_ACCESS, aud=AUD)


def test_clock_skew_is_tolerated(sealer, mocker):
    token = sealer.seal(_access_payload(), ttl=60)
    later = time.time() + 60 + CLOCK_SKEW_SECONDS - 5
    mocker.patch(
        "nextcloud_mcp_server.auth.sealed_tokens.time.time", return_value=later
    )

    assert sealer.unseal(token, typ=TYP_ACCESS, aud=AUD)["sub"] == "alice"


def test_unknown_version_is_rejected():
    fernet = Fernet(KEY)
    body = {**_access_payload(), "v": 2, "exp": int(time.time()) + 60}
    token = fernet.encrypt(json.dumps(body).encode()).decode()

    with pytest.raises(SealError, match="version"):
        TokenSealer(KEY).unseal(token, typ=TYP_ACCESS, aud=AUD)


def test_unknown_type_cannot_be_sealed(sealer):
    with pytest.raises(ValueError):
        sealer.seal({"typ": "id_token"}, ttl=60)


def test_invalid_key_is_refused():
    with pytest.raises(ValueError, match="TOKEN_ENCRYPTION_KEY"):
        TokenSealer("not-a-fernet-key")


def test_tokens_fit_in_a_header(sealer):
    """A refresh token with a 128-char Nextcloud refresh token, an access token
    with a long login name, both carrying every scope: below 2 KB."""
    access = {
        **_access_payload(),
        "login": "a.very.long.login.name@" + "x" * 80,
        "scope": ALL_SCOPES,
    }
    refresh = {
        **_access_payload(),
        "typ": TYP_REFRESH,
        "scope": ALL_SCOPES,
        "nrt": "r" * 128,
        "cid": "https://client.example.test/oauth/client-metadata.json",
    }
    refresh.pop("cred")

    assert len(sealer.seal(access, ttl=3600)) < 2048
    assert len(sealer.seal(refresh, ttl=2592000)) < 2048


@given(st.text(max_size=300))
def test_unseal_never_raises_anything_but_seal_error(token):
    """Garbage from a client is always a SealError, never a crash.

    Random text never decrypts, so this only reaches the Fernet check; the
    property below covers everything after decryption.
    """
    try:
        TokenSealer(KEY).unseal(token, typ=TYP_ACCESS, aud=AUD)
    except SealError:
        return
    pytest.fail("garbage was accepted")


_json = st.recursive(
    st.none()
    | st.booleans()
    | st.integers()
    | st.floats()  # json.dumps writes NaN/Infinity, json.loads reads them
    | st.text(max_size=20),
    lambda inner: (
        st.lists(inner, max_size=4)
        | st.dictionaries(st.text(max_size=8), inner, max_size=4)
    ),
    max_leaves=12,
)

# Validly encrypted bodies: arbitrary JSON, non-JSON bytes, and payloads close
# to a real one with single fields replaced, so the version/type/audience/
# expiry checks each get exercised.
_payloads = st.one_of(
    _json.map(lambda v: json.dumps(v).encode()),
    st.binary(max_size=64),
    st.fixed_dictionaries(
        {
            "v": st.sampled_from([1, 1, 1, 2, "1", None]),
            "typ": st.sampled_from([TYP_ACCESS, TYP_ACCESS, TYP_REFRESH, "x", None]),
            "aud": st.sampled_from([AUD, AUD, "https://other/mcp", None, 1]),
            "exp": st.one_of(
                # Mostly near now, so the accepting branch is reached too.
                st.integers(-120, 3600).map(lambda d: int(time.time()) + d),
                st.integers(),
                st.floats(),
                st.text(max_size=5),
                st.none(),
            ),
        }
    ).map(lambda d: json.dumps(d).encode()),
)


@given(_payloads)
def test_unseal_of_any_decryptable_body_raises_only_seal_error(raw):
    """Behind a valid Fernet layer (a leaked key, an older release), the
    payload checks still only ever raise SealError or return a dict whose
    type, audience and expiry are the expected ones."""
    token = Fernet(KEY).encrypt(raw).decode()
    try:
        payload = TokenSealer(KEY).unseal(token, typ=TYP_ACCESS, aud=AUD)
    except SealError:
        return
    assert payload["typ"] == TYP_ACCESS
    assert payload["aud"] == AUD
    assert isinstance(payload["exp"], int)
    assert payload["exp"] + CLOCK_SKEW_SECONDS >= time.time()


def test_used_jti_set_is_single_use():
    used = UsedJtiSet()
    exp = time.time() + 60

    assert used.consume("a", exp) is True
    assert used.consume("a", exp) is False
    assert used.consume("b", exp) is True
