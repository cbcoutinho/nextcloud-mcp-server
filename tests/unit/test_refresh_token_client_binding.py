"""Refresh tokens handed out by the AS proxy are bound to their client.

The proxy refreshes against the IdP with the MCP server's own credentials, so
the IdP cannot tell which MCP client a refresh token belongs to. Before the
binding existed, ``grant_type=refresh_token`` accepted a token from any
``client_id``, or from none (RFC 6749 §6). The load-bearing tests here are the
negative ones: a refresh from the wrong client, or from no client, must be
refused *before* the IdP is contacted. Proxying first would rotate the token
and leave its real owner holding a dead one.

Parametrized over both storage backends, like the other storage tests (SQLite
always; Postgres when ``TEST_DATABASE_URL`` is set).
"""

import base64
import hashlib
import json
import tempfile
from contextlib import asynccontextmanager
from pathlib import Path
from types import SimpleNamespace
from urllib.parse import quote

import anyio
import pytest
from cryptography.fernet import Fernet

from nextcloud_mcp_server.auth import client_registry, oauth_routes
from nextcloud_mcp_server.auth.oauth_routes import (
    _REFRESH_GRANT_DEFAULT_TTL,
    ProxyCodeEntry,
    _refresh_grant_ttl,
    _sha256,
)
from nextcloud_mcp_server.auth.storage import (
    _REFRESH_GRANT_RETENTION_SECONDS,
    RefreshTokenStorage,
)

pytestmark = pytest.mark.unit

_CLIENT = "https://claude.ai/oauth/mcp-oauth-client-metadata"
_OTHER_CLIENT = "https://evil.example.com/cimd.json"


@pytest.fixture
async def storage(storage_backend):
    key = Fernet.generate_key().decode()
    if storage_backend["kind"] == "sqlite":
        with tempfile.TemporaryDirectory() as tmpdir:
            s = RefreshTokenStorage(
                db_path=str(Path(tmpdir) / "bindings.db"), encryption_key=key
            )
            await s.initialize()
            yield s
    else:
        s = RefreshTokenStorage(database_url=storage_backend["url"], encryption_key=key)
        await s.initialize()
        try:
            yield s
        finally:
            await storage_backend["reset"]()


# ---------------------------------------------------------------------------
# Storage contract
# ---------------------------------------------------------------------------


async def _client_of(storage, token: str) -> str | None:
    binding = await storage.get_refresh_token_client(_sha256(token))
    return binding.client_id if binding else None


async def test_bind_and_get(storage):
    await storage.bind_refresh_token_client("h1", _CLIENT, ttl_seconds=3600)
    binding = await storage.get_refresh_token_client("h1")
    assert binding.client_id == _CLIENT
    assert binding.client_secret_hash is None
    assert binding.consumed_at is None
    assert binding.revoked_at is None


async def test_unknown_hash_is_unbound(storage):
    assert await storage.get_refresh_token_client("nope") is None


async def test_rebind_opens_a_new_grant(storage):
    """An IdP may return the same refresh token for a new authorization."""
    await storage.bind_refresh_token_client("h1", _CLIENT, ttl_seconds=3600)
    first = await storage.get_refresh_token_client("h1")
    await storage.bind_refresh_token_client("h1", _OTHER_CLIENT, ttl_seconds=3600)
    second = await storage.get_refresh_token_client("h1")
    assert second.client_id == _OTHER_CLIENT
    assert second.grant_id != first.grant_id


async def test_expired_token_stays_recorded(storage):
    """Without its row it would pass for a token issued before the upgrade."""
    await storage.bind_refresh_token_client("h1", _CLIENT, ttl_seconds=-2)
    await storage.bind_refresh_token_client("h2", _CLIENT, ttl_seconds=3600)
    assert (await storage.get_refresh_token_client("h1")).client_id == _CLIENT


async def test_bind_sweeps_rows_past_their_retention(storage):
    long_ago = -2 - _REFRESH_GRANT_RETENTION_SECONDS
    await storage.bind_refresh_token_client("stale", _CLIENT, ttl_seconds=long_ago)
    await storage.bind_refresh_token_client("fresh", _CLIENT, ttl_seconds=3600)

    assert await storage.get_refresh_token_client("stale") is None
    assert await storage.get_refresh_token_client("fresh") is not None


async def test_rotation_moves_the_grant_to_the_new_token(storage):
    await storage.bind_refresh_token_client("h1", _CLIENT, ttl_seconds=60)
    assert await storage.rotate_refresh_token_client(
        "h1", "h2", 3600, client_id=_CLIENT
    )

    old = await storage.get_refresh_token_client("h1")
    new = await storage.get_refresh_token_client("h2")
    assert old.consumed_at is not None
    assert new.consumed_at is None
    assert new.grant_id == old.grant_id


async def test_only_one_rotation_of_a_token_wins(storage):
    await storage.bind_refresh_token_client("h1", _CLIENT, ttl_seconds=3600)
    assert await storage.rotate_refresh_token_client(
        "h1", "h2", 3600, client_id=_CLIENT
    )
    assert not await storage.rotate_refresh_token_client(
        "h1", "h3", 3600, client_id=_CLIENT
    )
    assert await storage.get_refresh_token_client("h3") is None


@pytest.mark.parametrize("claimed_hash", ["h1", "h2"], ids=["same", "rotated"])
@pytest.mark.parametrize(
    ("client_id", "secret_hash"),
    [(_OTHER_CLIENT, "s"), (_CLIENT, None), (_CLIENT, "other")],
    ids=["other-client", "no-secret", "other-secret"],
)
async def test_rotation_refuses_a_grant_of_someone_else(
    storage, client_id, secret_hash, claimed_hash
):
    """The caller found no grant, but another client claimed the token since."""
    await storage.bind_refresh_token_client(
        "h1", _CLIENT, ttl_seconds=3600, client_secret_hash="s"
    )
    before = await storage.get_refresh_token_client("h1")

    assert not await storage.rotate_refresh_token_client(
        "h1", claimed_hash, 7200, client_id=client_id, client_secret_hash=secret_hash
    )

    assert await storage.get_refresh_token_client("h1") == before
    assert await storage.get_refresh_token_client("h2") is None


# ---------------------------------------------------------------------------
# Binding lifetime
# ---------------------------------------------------------------------------


def test_ttl_follows_the_idp():
    assert _refresh_grant_ttl({"refresh_expires_in": 1209600}) == 1209600


@pytest.mark.parametrize("value", [None, 0, -5, "soon", True, 0.5])
def test_ttl_falls_back_when_the_idp_does_not_say(value):
    response = {} if value is None else {"refresh_expires_in": value}
    assert _refresh_grant_ttl(response) == _REFRESH_GRANT_DEFAULT_TTL


def test_hash_does_not_contain_the_token():
    token = "REFRESH-TOKEN-SECRET-4f8a2c1e9b7d6350"
    digest = _sha256(token)
    assert token not in digest
    assert digest == _sha256(token)
    assert digest != _sha256(token + "x")


# ---------------------------------------------------------------------------
# Token endpoint
# ---------------------------------------------------------------------------


class _IdP:
    """Stands in for the Nextcloud token endpoint and records every call."""

    def __init__(self, status_code: int = 200, body: dict | None = None):
        self.status_code = status_code
        self.body = body or {}
        self.calls: list[dict] = []
        self.before_reply = None

    @asynccontextmanager
    async def client(self):
        idp = self

        class _Client:
            async def post(self, url, data):
                idp.calls.append(data)
                if idp.before_reply:
                    await idp.before_reply()
                return SimpleNamespace(
                    status_code=idp.status_code,
                    json=lambda: dict(idp.body),
                    text=json.dumps(idp.body),
                )

        yield _Client()


@pytest.fixture
def idp(mocker):
    idp = _IdP(
        body={
            "access_token": "new-access",
            "refresh_token": "rotated-refresh",
            "refresh_expires_in": 1209600,
            "token_type": "Bearer",
        }
    )
    mocker.patch.object(oauth_routes, "nextcloud_httpx_client", idp.client)
    mocker.patch.object(
        oauth_routes,
        "get_oidc_discovery",
        return_value={"token_endpoint": "http://idp.test/token"},
    )
    return idp


def _request(storage, form: dict[str, str], headers: dict[str, str] | None = None):
    """Minimal Starlette-like request carrying the OAuth context and *form*."""
    from starlette.datastructures import FormData, Headers

    oauth_context = {
        "storage": storage,
        "config": {
            "client_id": "mcp-server-client",
            "client_secret": "mcp-server-secret",
            "mcp_server_url": "http://mcp.test",
            "discovery_url": "http://idp.test/.well-known/openid-configuration",
        },
    }

    class _Req:
        app = SimpleNamespace(state=SimpleNamespace(oauth_context=oauth_context))

        def __init__(self):
            self.headers = Headers(headers or {})

        async def form(self):
            return FormData(form)

    return _Req()


async def _refresh(storage, refresh_token, client_id=None, headers=None):
    form = {"grant_type": "refresh_token", "refresh_token": refresh_token}
    if client_id is not None:
        form["client_id"] = client_id
    return await oauth_routes.oauth_token_endpoint(_request(storage, form, headers))


async def _exchange_code(storage, client_id: str, client_secret: str | None = None):
    """Drive a full authorization_code exchange as *client_id*."""
    verifier = "v" * 43
    challenge = (
        base64.urlsafe_b64encode(hashlib.sha256(verifier.encode("ascii")).digest())
        .decode("ascii")
        .rstrip("=")
    )
    oauth_routes._proxy_codes["code-1"] = ProxyCodeEntry(
        client_id=client_id,
        client_redirect_uri="https://claude.ai/api/mcp/auth_callback",
        client_state="state",
        code_challenge=challenge,
        code_challenge_method="S256",
        nc_token_response={"access_token": "a", "refresh_token": "issued-refresh"},
    )
    form = {
        "grant_type": "authorization_code",
        "code": "code-1",
        "redirect_uri": "https://claude.ai/api/mcp/auth_callback",
        "code_verifier": verifier,
        "client_id": client_id,
    }
    if client_secret is not None:
        form["client_secret"] = client_secret
    return await oauth_routes.oauth_token_endpoint(_request(storage, form))


async def test_authorization_code_grant_binds_the_refresh_token(storage):
    response = await _exchange_code(storage, _CLIENT)

    assert response.status_code == 200
    assert await _client_of(storage, "issued-refresh") == _CLIENT


async def test_refresh_from_another_client_is_refused_before_the_idp(storage, idp):
    await storage.bind_refresh_token_client(_sha256("rt"), _CLIENT, ttl_seconds=3600)

    response = await _refresh(storage, "rt", client_id=_OTHER_CLIENT)

    assert response.status_code == 400
    assert b"invalid_grant" in response.body
    assert idp.calls == [], "the IdP was contacted and the token rotated"
    # The real owner can still use its token.
    assert await _client_of(storage, "rt") == _CLIENT


async def test_refresh_without_client_id_is_refused_before_the_idp(storage, idp):
    await storage.bind_refresh_token_client(_sha256("rt"), _CLIENT, ttl_seconds=3600)

    response = await _refresh(storage, "rt")

    assert response.status_code == 400
    assert b"invalid_request" in response.body
    assert idp.calls == []


async def test_refresh_from_the_owner_rotates_the_binding(storage, idp):
    await storage.bind_refresh_token_client(_sha256("rt"), _CLIENT, ttl_seconds=3600)

    response = await _refresh(storage, "rt", client_id=_CLIENT)

    assert response.status_code == 200
    assert len(idp.calls) == 1
    # The IdP still sees only the MCP server's own client.
    assert idp.calls[0]["client_id"] == "mcp-server-client"
    assert await _client_of(storage, "rotated-refresh") == _CLIENT
    # Kept, as used, so that a second use can be recognised.
    used = await storage.get_refresh_token_client(_sha256("rt"))
    assert used.consumed_at is not None


async def test_client_id_from_basic_auth_is_accepted(storage, idp):
    await storage.bind_refresh_token_client(_sha256("rt"), _CLIENT, ttl_seconds=3600)
    # RFC 6749 §2.3.1: the client_id is form-urlencoded before Basic
    # encoding, which matters for a CIMD client_id, since a URL has colons.
    basic = base64.b64encode(f"{quote(_CLIENT, safe='')}:secret".encode()).decode()

    response = await _refresh(
        storage, "rt", headers={"Authorization": f"Basic {basic}"}
    )

    assert response.status_code == 200


async def test_non_rotating_idp_keeps_the_binding(storage, idp):
    idp.body = {"access_token": "new-access", "token_type": "Bearer"}
    await storage.bind_refresh_token_client(_sha256("rt"), _CLIENT, ttl_seconds=3600)

    response = await _refresh(storage, "rt", client_id=_CLIENT)

    assert response.status_code == 200
    assert await _client_of(storage, "rt") == _CLIENT


async def test_failed_refresh_leaves_the_binding_alone(storage, idp):
    idp.status_code = 400
    idp.body = {"error": "invalid_grant"}
    await storage.bind_refresh_token_client(_sha256("rt"), _CLIENT, ttl_seconds=3600)

    response = await _refresh(storage, "rt", client_id=_CLIENT)

    assert response.status_code == 400
    assert await _client_of(storage, "rt") == _CLIENT
    assert await storage.get_refresh_token_client(_sha256("rotated-refresh")) is None


async def _end_unbound_window(storage) -> None:
    async with storage.acquire() as db:
        await db.execute("UPDATE refresh_grant_policy SET unbound_accepted_until = 1")
        await db.commit()


async def test_unbound_token_is_refused_after_the_window(storage, idp):
    await _end_unbound_window(storage)

    response = await _refresh(storage, "legacy-rt", client_id=_CLIENT)

    assert response.status_code == 400
    assert b"invalid_grant" in response.body
    assert idp.calls == []


async def test_bound_token_still_works_after_the_window(storage, idp):
    await _end_unbound_window(storage)
    await storage.bind_refresh_token_client(_sha256("rt"), _CLIENT, ttl_seconds=3600)

    response = await _refresh(storage, "rt", client_id=_CLIENT)

    assert response.status_code == 200
    assert len(idp.calls) == 1


async def test_unbound_token_the_idp_refuses_is_not_claimed(storage, idp):
    """Otherwise anyone could fill the table with made-up tokens."""
    idp.status_code = 400
    idp.body = {"error": "invalid_grant"}

    response = await _refresh(storage, "made-up", client_id=_CLIENT)

    assert response.status_code == 400
    assert len(idp.calls) == 1
    assert await _client_of(storage, "made-up") is None


async def test_unbound_token_is_claimed_by_its_first_client(storage, idp):
    """Tokens issued before the upgrade have no binding. They keep working,
    and the first refresh binds the rotated token to that client."""
    response = await _refresh(storage, "legacy-rt", client_id=_CLIENT)

    assert response.status_code == 200
    assert await _client_of(storage, "rotated-refresh") == _CLIENT

    response = await _refresh(storage, "rotated-refresh", client_id=_OTHER_CLIENT)
    assert response.status_code == 400
    assert len(idp.calls) == 1


async def test_concurrent_claim_of_an_unbound_token_has_one_winner(storage, idp):
    """With an IdP that does not rotate, both claims are for the same token."""
    del idp.body["refresh_token"]

    async def another_client_claims_first():
        await storage.rotate_refresh_token_client(
            _sha256("legacy-rt"), _sha256("legacy-rt"), 3600, client_id=_OTHER_CLIENT
        )

    idp.before_reply = another_client_claims_first
    response = await _refresh(storage, "legacy-rt", client_id=_CLIENT)

    assert response.status_code == 400
    assert b"invalid_grant" in response.body
    assert await _client_of(storage, "legacy-rt") == _OTHER_CLIENT


@pytest.mark.parametrize(
    ("clients", "winners"),
    [((_CLIENT, _OTHER_CLIENT), 1), ((_CLIENT, _CLIENT), 2)],
    ids=["two-clients", "one-client-twice"],
)
async def test_simultaneous_claims_belong_to_one_client(
    storage, mocker, clients, winners
):
    """Both requests find the token unrecorded before either one records it."""
    insert = RefreshTokenStorage._insert_refresh_grant
    arrived = 0
    both_arrived = anyio.Event()

    async def insert_together(*args, **kwargs):
        nonlocal arrived
        arrived += 1
        if arrived == 2:
            both_arrived.set()
        await both_arrived.wait()
        return await insert(*args, **kwargs)

    mocker.patch.object(
        RefreshTokenStorage, "_insert_refresh_grant", staticmethod(insert_together)
    )
    claimed_by: list[str] = []

    async def claim(client_id: str) -> None:
        if await storage.rotate_refresh_token_client(
            "h1", "h1", 3600, client_id=client_id
        ):
            claimed_by.append(client_id)

    with anyio.fail_after(30):
        async with anyio.create_task_group() as tg:
            for client_id in clients:
                tg.start_soon(claim, client_id)

    assert len(claimed_by) == winners
    owner = await storage.get_refresh_token_client("h1")
    assert set(claimed_by) == {owner.client_id}


async def test_expired_token_is_refused_before_the_idp(storage, idp):
    await storage.bind_refresh_token_client(_sha256("rt"), _CLIENT, ttl_seconds=-2)

    response = await _refresh(storage, "rt", client_id=_CLIENT)

    assert response.status_code == 400
    assert b"invalid_grant" in response.body
    assert idp.calls == []


async def test_concurrent_exchange_of_one_token_has_one_winner(storage, idp):
    """The loser's request reached the IdP before the winner's was recorded."""
    await storage.bind_refresh_token_client(_sha256("rt"), _CLIENT, ttl_seconds=3600)

    async def winner_finishes_first():
        await storage.rotate_refresh_token_client(
            _sha256("rt"), _sha256("winner"), 3600, client_id=_CLIENT
        )

    idp.before_reply = winner_finishes_first
    response = await _refresh(storage, "rt", client_id=_CLIENT)

    assert response.status_code == 400
    assert b"invalid_grant" in response.body
    assert await _client_of(storage, "rotated-refresh") is None
    assert await _client_of(storage, "winner") == _CLIENT


# ---------------------------------------------------------------------------
# Client authentication
# ---------------------------------------------------------------------------

_SECRET = "CLIENT-SECRET-SECRET-9c8b7a6d5e4f3a2b"


@pytest.fixture
def registry(monkeypatch):
    registry = client_registry.ClientRegistry(allow_dynamic_registration=True)
    monkeypatch.setattr(client_registry, "_registry", registry)
    return registry


def _basic(client_id: str, secret: str) -> dict[str, str]:
    credentials = f"{quote(client_id, safe='')}:{quote(secret, safe='')}"
    return {"Authorization": f"Basic {base64.b64encode(credentials.encode()).decode()}"}


async def _bind_confidential(storage) -> None:
    await storage.bind_refresh_token_client(
        _sha256("rt"), "dcr", ttl_seconds=3600, client_secret_hash=_sha256(_SECRET)
    )


@pytest.mark.parametrize(
    ("form", "headers"),
    [
        ({"client_id": "dcr", "client_secret": _SECRET}, None),
        ({}, _basic("dcr", _SECRET)),
        ({"client_id": "dcr"}, _basic("dcr", _SECRET)),
    ],
    ids=["post", "basic", "basic-and-form-id"],
)
async def test_confidential_client_refreshes_with_its_secret(
    storage, idp, registry, form, headers
):
    """The registry is empty, as after a restart: the grant has the hash."""
    await _bind_confidential(storage)
    form = {"grant_type": "refresh_token", "refresh_token": "rt", **form}

    response = await oauth_routes.oauth_token_endpoint(_request(storage, form, headers))

    assert response.status_code == 200
    assert len(idp.calls) == 1
    # The secret is still required for the rotated token.
    rotated = await storage.get_refresh_token_client(_sha256("rotated-refresh"))
    assert rotated.client_secret_hash == _sha256(_SECRET)


@pytest.mark.parametrize(
    ("form", "headers"),
    [
        ({"client_id": "dcr"}, None),
        ({"client_id": "dcr", "client_secret": "wrong"}, None),
        ({}, _basic("dcr", "wrong")),
        ({"client_id": "dcr"}, _basic("someone-else", _SECRET)),
    ],
    ids=["missing", "wrong-post", "wrong-basic", "basic-for-another-client"],
)
async def test_confidential_client_without_its_secret_is_refused_before_the_idp(
    storage, idp, registry, form, headers
):
    await _bind_confidential(storage)
    form = {"grant_type": "refresh_token", "refresh_token": "rt", **form}

    response = await oauth_routes.oauth_token_endpoint(_request(storage, form, headers))

    assert response.status_code == 401
    assert b"invalid_client" in response.body
    assert "WWW-Authenticate" in response.headers
    assert idp.calls == []
    assert (await storage.get_refresh_token_client(_sha256("rt"))).consumed_at is None


@pytest.mark.parametrize(("secret", "status"), [(_SECRET, 200), ("wrong", 401)])
async def test_registered_client_authenticates_to_claim_an_unbound_token(
    storage, idp, registry, secret, status
):
    registry.register_proxy_client("dcr", [], client_secret_hash=_sha256(_SECRET))
    form = {
        "grant_type": "refresh_token",
        "refresh_token": "legacy-rt",
        "client_id": "dcr",
        "client_secret": secret,
    }

    response = await oauth_routes.oauth_token_endpoint(_request(storage, form))

    assert response.status_code == status
    assert len(idp.calls) == (1 if status == 200 else 0)


@pytest.mark.parametrize(
    ("form", "headers"),
    [
        ({"client_id": "dcr", "client_secret": _SECRET}, None),
        ({}, _basic("dcr", _SECRET)),
    ],
    ids=["post", "basic"],
)
async def test_secret_sent_with_a_claim_is_required_from_then_on(
    storage, idp, registry, form, headers
):
    """The registry is empty after the upgrade, so the secret cannot be checked."""
    form = {"grant_type": "refresh_token", "refresh_token": "legacy-rt", **form}

    response = await oauth_routes.oauth_token_endpoint(_request(storage, form, headers))

    assert response.status_code == 200
    claimed = await storage.get_refresh_token_client(_sha256("rotated-refresh"))
    assert claimed.client_secret_hash == _sha256(_SECRET)

    response = await _refresh(storage, "rotated-refresh", client_id="dcr")
    assert response.status_code == 401
    assert len(idp.calls) == 1


async def test_public_client_that_sends_a_secret_claims_as_public(
    storage, idp, registry
):
    """The registry knows it was issued none, so it may stop sending one."""
    registry.register_proxy_client("dcr", [], client_secret_hash=None)
    form = {
        "grant_type": "refresh_token",
        "refresh_token": "legacy-rt",
        "client_id": "dcr",
        "client_secret": "whatever",
    }

    response = await oauth_routes.oauth_token_endpoint(_request(storage, form))

    assert response.status_code == 200
    claimed = await storage.get_refresh_token_client(_sha256("rotated-refresh"))
    assert claimed.client_secret_hash is None


@pytest.mark.parametrize(("secret", "status"), [(_SECRET, 200), (None, 401)])
async def test_code_grant_authenticates_a_confidential_client(
    storage, registry, secret, status
):
    registry.register_proxy_client("dcr", [], client_secret_hash=_sha256(_SECRET))

    response = await _exchange_code(storage, "dcr", client_secret=secret)

    assert response.status_code == status
    binding = await storage.get_refresh_token_client(_sha256("issued-refresh"))
    if status == 200:
        assert binding.client_secret_hash == _sha256(_SECRET)
    else:
        assert binding is None


@pytest.mark.parametrize(
    ("requested", "response", "confidential"),
    [
        ({}, {"client_secret": _SECRET}, True),
        (
            {},
            {
                "client_secret": _SECRET,
                "token_endpoint_auth_method": "client_secret_post",
            },
            True,
        ),
        (
            {"token_endpoint_auth_method": "none"},
            {
                "client_secret": _SECRET,
                "token_endpoint_auth_method": "client_secret_basic",
            },
            False,
        ),
        (
            {},
            {"client_secret": _SECRET, "token_endpoint_auth_method": "none"},
            False,
        ),
        ({"token_endpoint_auth_method": "none"}, {"client_secret": _SECRET}, False),
        ({}, {}, False),
        ({}, {"client_secret": ""}, False),
    ],
)
def test_which_registrations_require_a_secret(requested, response, confidential):
    expected = _sha256(_SECRET) if confidential else None
    assert oauth_routes._issued_secret_hash(requested, response) == expected


# ---------------------------------------------------------------------------
# Reuse of a rotated token
# ---------------------------------------------------------------------------


async def _rotate_long_ago(storage, seconds: int) -> None:
    """Exchange ``rt`` for ``newest``, *seconds* ago."""
    await storage.rotate_refresh_token_client(
        _sha256("rt"), _sha256("newest"), 3600, client_id=_CLIENT
    )
    async with storage.acquire() as db:
        await db.execute(
            "UPDATE refresh_grant_tokens SET consumed_at = consumed_at - ? "
            "WHERE consumed_at IS NOT NULL",
            (seconds,),
        )
        await db.commit()


@pytest.mark.parametrize("bound", [True, False], ids=["bound", "claimed"])
async def test_reuse_of_a_rotated_token_revokes_the_grant(storage, idp, bound):
    if bound:
        await storage.bind_refresh_token_client(
            _sha256("rt"), _CLIENT, ttl_seconds=3600
        )
    await _rotate_long_ago(storage, oauth_routes._REFRESH_REUSE_GRACE_SECONDS + 5)

    replayed = await _refresh(storage, "rt", client_id=_CLIENT)
    newest = await _refresh(storage, "newest", client_id=_CLIENT)

    for response in (replayed, newest):
        assert response.status_code == 400
        assert b"invalid_grant" in response.body
    assert idp.calls == []


async def test_retry_within_the_grace_period_keeps_the_grant(storage, idp):
    await storage.bind_refresh_token_client(_sha256("rt"), _CLIENT, ttl_seconds=3600)
    await _rotate_long_ago(storage, 5)

    retried = await _refresh(storage, "rt", client_id=_CLIENT)
    assert retried.status_code == 400
    assert idp.calls == []

    newest = await _refresh(storage, "newest", client_id=_CLIENT)
    assert newest.status_code == 200


async def test_another_client_cannot_revoke_a_grant_with_a_used_token(storage, idp):
    await storage.bind_refresh_token_client(_sha256("rt"), _CLIENT, ttl_seconds=3600)
    await _rotate_long_ago(storage, oauth_routes._REFRESH_REUSE_GRACE_SECONDS + 5)

    await _refresh(storage, "rt", client_id=_OTHER_CLIENT)

    response = await _refresh(storage, "newest", client_id=_CLIENT)
    assert response.status_code == 200


async def test_unauthenticated_reuse_does_not_revoke(storage, idp, registry):
    """A used token alone must not log a confidential client out."""
    await _bind_confidential(storage)
    assert await storage.rotate_refresh_token_client(
        _sha256("rt"),
        _sha256("newest"),
        3600,
        client_id="dcr",
        client_secret_hash=_sha256(_SECRET),
    )
    async with storage.acquire() as db:
        await db.execute(
            "UPDATE refresh_grant_tokens SET consumed_at = 1 "
            "WHERE consumed_at IS NOT NULL"
        )
        await db.commit()

    response = await _refresh(storage, "rt", client_id="dcr")

    assert response.status_code == 401
    newest = await storage.get_refresh_token_client(_sha256("newest"))
    assert newest.revoked_at is None


async def test_revoked_grant_does_not_affect_another_grant_of_the_client(storage):
    await storage.bind_refresh_token_client("h1", _CLIENT, ttl_seconds=3600)
    await storage.bind_refresh_token_client("h2", _CLIENT, ttl_seconds=3600)
    first = await storage.get_refresh_token_client("h1")

    await storage.revoke_refresh_grant(first.grant_id)

    assert (await storage.get_refresh_token_client("h1")).revoked_at is not None
    assert (await storage.get_refresh_token_client("h2")).revoked_at is None
    assert not await storage.rotate_refresh_token_client(
        "h1", "h3", 3600, client_id=_CLIENT
    )
