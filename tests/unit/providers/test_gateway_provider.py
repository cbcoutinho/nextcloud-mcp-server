"""Gateway provider registration + M2M OIDC auth (design §10.2).

The gateway is manual-only: selected by EMBEDDING_PROVIDER=gateway and never by
the autodetect chain. Auth is the gateway's own M2M OIDC realm (parallel to the
tenant realm); creds are all-or-nothing.
"""

import time
from unittest.mock import AsyncMock, MagicMock

import httpx2
import pytest

from nextcloud_mcp_server.config import Settings
from nextcloud_mcp_server.providers.gateway import (
    EmbeddingUpstreamUnavailable,
    FileTokenProvider,
    GatewayProvider,
    GatewayTokenProvider,
    build_gateway_token_provider,
)
from nextcloud_mcp_server.providers.registry import create_provider, reset_provider
from nextcloud_mcp_server.providers.simple import SimpleProvider


def _patch_settings(monkeypatch, settings):
    monkeypatch.setattr(
        "nextcloud_mcp_server.providers.registry.get_settings", lambda: settings
    )
    reset_provider()


def test_gateway_selected_unauthenticated(monkeypatch):
    settings = Settings(
        embedding_provider="gateway",
        embedding_gateway_url="https://gateway:8083",
        embedding_gateway_model="mistral/mistral-embed",
    )
    _patch_settings(monkeypatch, settings)
    provider = create_provider()
    assert isinstance(provider, GatewayProvider)
    assert provider.embedding_model == "mistral/mistral-embed"
    assert provider.supports_embeddings is True
    assert provider._token_provider is None  # unauthenticated


def test_gateway_selected_with_m2m_oidc(monkeypatch):
    settings = Settings(
        embedding_provider="gateway",
        embedding_gateway_url="https://gateway:8083",
        embedding_gateway_token_url="https://idp.example/oauth2/token",
        embedding_gateway_client_id="mcp-server",
        embedding_gateway_client_secret="shh",
        embedding_gateway_scope="astrolabe-embedding-gateway/embed",
    )
    _patch_settings(monkeypatch, settings)
    provider = create_provider()
    assert isinstance(provider, GatewayProvider)
    assert isinstance(provider._token_provider, GatewayTokenProvider)


def test_partial_m2m_creds_rejected():
    with pytest.raises(ValueError, match="must be set together"):
        Settings(
            embedding_provider="gateway",
            embedding_gateway_url="https://gateway:8083",
            embedding_gateway_client_id="mcp-server",  # missing token_url/secret
        )


def test_token_file_and_m2m_creds_mutually_exclusive():
    with pytest.raises(ValueError, match="mutually exclusive"):
        Settings(
            embedding_provider="gateway",
            embedding_gateway_url="https://gateway:8083",
            embedding_gateway_token_file="/var/run/secrets/astrolabe-gateway/token",
            embedding_gateway_token_url="https://idp.example/oauth2/token",
            embedding_gateway_client_id="mcp-server",
            embedding_gateway_client_secret="shh",
        )


def test_gateway_selected_with_token_file(monkeypatch, tmp_path):
    """Embeddings take the token-file path too (registry used to build its own
    M2M provider and bypass build_gateway_token_provider)."""
    token = tmp_path / "token"
    settings = Settings(
        embedding_provider="gateway",
        embedding_gateway_url="https://gateway:8083",
        embedding_gateway_token_file=str(token),
    )
    _patch_settings(monkeypatch, settings)
    provider = create_provider()
    assert isinstance(provider._token_provider, FileTokenProvider)
    assert provider._token_provider.path == str(token)
    # Every other gateway sub-client (OCR, batch OCR, rerank, NER) builds its
    # bearer source through the same function.
    assert isinstance(build_gateway_token_provider(settings), FileTokenProvider)


async def test_file_token_provider_rereads_rotated_file(tmp_path):
    token = tmp_path / "token"
    token.write_text("first-token\n")
    provider = FileTokenProvider(str(token))
    assert await provider.get_token() == "first-token"
    token.write_text("rotated-token\n")  # kubelet rotation
    assert await provider.get_token() == "rotated-token"


def test_token_file_with_partial_m2m_creds_rejected():
    """Even a partial M2M set next to the token file is a startup error."""
    with pytest.raises(ValueError, match="EMBEDDING_GATEWAY_TOKEN_FILE"):
        Settings(
            embedding_provider="gateway",
            embedding_gateway_url="https://gateway:8083",
            embedding_gateway_token_file="/var/run/secrets/astrolabe-gateway/token",
            embedding_gateway_client_id="mcp-server",
        )


async def test_file_token_provider_empty_file_raises(tmp_path):
    """An empty file must not become a bare ``Bearer `` header."""
    token = tmp_path / "token"
    token.write_text("  \n")
    with pytest.raises(RuntimeError, match="is empty"):
        await FileTokenProvider(str(token)).get_token()


async def test_file_token_provider_missing_file_raises(tmp_path, caplog):
    """A missing file fails loudly (no unauthenticated fallback) and logs the path."""
    path = str(tmp_path / "absent")
    with pytest.raises(FileNotFoundError):
        await FileTokenProvider(path).get_token()
    assert path in caplog.text


async def test_gateway_bearer_comes_from_token_file(tmp_path):
    token = tmp_path / "token"
    token.write_text("sa-jwt\n")
    provider = GatewayProvider(
        base_url="https://gateway:8083",
        embedding_model="mistral/mistral-embed",
        token_provider=FileTokenProvider(str(token)),
    )
    await provider._ensure_bearer()
    assert provider.client.api_key == "sa-jwt"


def test_autodetect_default_does_not_pick_gateway(monkeypatch):
    settings = Settings()
    _patch_settings(monkeypatch, settings)
    assert isinstance(create_provider(), SimpleProvider)


def test_openai_creds_do_not_trigger_gateway(monkeypatch):
    settings = Settings(openai_api_key="sk-test")
    _patch_settings(monkeypatch, settings)
    assert not isinstance(create_provider(), GatewayProvider)


async def test_token_provider_caches_and_refreshes(monkeypatch):
    calls = {"n": 0}

    def handler(request: httpx2.Request) -> httpx2.Response:
        calls["n"] += 1
        assert request.headers["Authorization"].startswith("Basic ")
        body = dict(httpx2.QueryParams(request.content.decode()))
        assert body["grant_type"] == "client_credentials"
        assert body["scope"] == "embed"
        return httpx2.Response(
            200, json={"access_token": f"tok{calls['n']}", "expires_in": 3600}
        )

    transport = httpx2.MockTransport(handler)
    orig_async_client = httpx2.AsyncClient

    def _client(*args, **kwargs):
        kwargs["transport"] = transport
        return orig_async_client(*args, **kwargs)

    monkeypatch.setattr(httpx2, "AsyncClient", _client)

    tp = GatewayTokenProvider(
        token_url="https://idp.example/oauth2/token",
        client_id="cid",
        client_secret="sec",
        scope="embed",
    )
    t1 = await tp.get_token()
    t2 = await tp.get_token()  # cached → no new HTTP call
    assert t1 == t2 == "tok1"
    assert calls["n"] == 1

    # Expire the cache → next call refreshes.
    assert tp._cache is not None
    tp._cache = (tp._cache[0], time.time() - 1)
    t3 = await tp.get_token()
    assert t3 == "tok2"
    assert calls["n"] == 2


async def test_token_provider_concurrent_callers_issue_single_request(monkeypatch):
    """Two concurrent get_token() calls must share one token request, not race."""
    import anyio

    calls = {"n": 0}

    async def handler(request: httpx2.Request) -> httpx2.Response:
        calls["n"] += 1
        # Hold the "network" open so a second caller arrives mid-flight.
        await anyio.sleep(0.05)
        return httpx2.Response(
            200, json={"access_token": f"tok{calls['n']}", "expires_in": 3600}
        )

    transport = httpx2.MockTransport(handler)
    orig_async_client = httpx2.AsyncClient

    def _client(*args, **kwargs):
        kwargs["transport"] = transport
        return orig_async_client(*args, **kwargs)

    monkeypatch.setattr(httpx2, "AsyncClient", _client)

    tp = GatewayTokenProvider(
        token_url="https://idp.example/oauth2/token",
        client_id="cid",
        client_secret="sec",
    )

    results: list[str] = []

    async def _fetch():
        results.append(await tp.get_token())

    async with anyio.create_task_group() as tg:
        tg.start_soon(_fetch)
        tg.start_soon(_fetch)

    # The lock serialises the check-then-fetch cycle: only one HTTP request,
    # and both callers observe the same cached token.
    assert calls["n"] == 1
    assert results == ["tok1", "tok1"]


# --- Dimension discovery via gateway GET /v1/models -------------------------


def _mock_async_client(monkeypatch, handler):
    """Route every httpx2.AsyncClient through a MockTransport (mirrors the
    token-provider tests above)."""
    transport = httpx2.MockTransport(handler)
    orig = httpx2.AsyncClient

    def _client(*args, **kwargs):
        kwargs["transport"] = transport
        return orig(*args, **kwargs)

    monkeypatch.setattr(httpx2, "AsyncClient", _client)


async def test_detect_dimension_from_models_endpoint(monkeypatch):
    """_detect_dimension() resolves the dimension from /v1/models with no embed
    call — the regression that crashed external-mode startup."""
    seen = {}

    def handler(request: httpx2.Request) -> httpx2.Response:
        seen["url"] = str(request.url)
        seen["auth"] = request.headers.get("Authorization")
        return httpx2.Response(
            200,
            json={
                "object": "list",
                "data": [
                    {
                        "id": "mistral/mistral-embed",
                        "object": "model",
                        "dimension": 1024,
                    },
                    {
                        "id": "text-embedding-3-large",
                        "object": "model",
                        "dimension": 3072,
                    },
                ],
            },
        )

    _mock_async_client(monkeypatch, handler)
    provider = GatewayProvider(
        base_url="http://gw:8083/v1", embedding_model="mistral/mistral-embed"
    )
    create = _stub_embed(monkeypatch, provider, _VECTOR_8)
    await provider._detect_dimension()
    assert provider.get_dimension() == 1024
    assert seen["url"].endswith("/v1/models")
    assert seen["auth"] is None  # unauthenticated gateway
    create.assert_not_called()  # the catalogue answered: no probe embed


async def test_detect_dimension_sends_bearer(monkeypatch):
    """When a token provider is configured, discovery presents the M2M bearer."""
    captured = {}

    def handler(request: httpx2.Request) -> httpx2.Response:
        if request.url.path.endswith("/token"):
            return httpx2.Response(
                200, json={"access_token": "tok", "expires_in": 3600}
            )
        captured["auth"] = request.headers.get("Authorization")
        return httpx2.Response(
            200, json={"data": [{"id": "mistral/mistral-embed", "dimension": 1024}]}
        )

    _mock_async_client(monkeypatch, handler)
    tp = GatewayTokenProvider(
        token_url="http://idp.example/token", client_id="c", client_secret="s"
    )
    provider = GatewayProvider(
        base_url="http://gw:8083/v1",
        embedding_model="mistral/mistral-embed",
        token_provider=tp,
    )
    await provider._detect_dimension()
    assert provider.get_dimension() == 1024
    assert captured["auth"] == "Bearer tok"


def _stub_embed(monkeypatch, provider, *results):
    """Stub the OpenAI SDK's embeddings.create on ``provider``.

    Each positional result is either a vector (returned as a one-item embedding
    response) or an exception (raised). Patching the wire rather than
    ``embed()`` keeps the provider's own width recording and retries in play.
    """
    side_effect = []
    for result in results:
        if isinstance(result, BaseException):
            side_effect.append(result)
        else:
            item = MagicMock()
            item.embedding = result
            item.index = 0
            response = MagicMock()
            response.data = [item]
            side_effect.append(response)
    create = AsyncMock(side_effect=side_effect)
    monkeypatch.setattr(provider.client.embeddings, "create", create)
    return create


_VECTOR_8 = [0.125 * i for i in range(8)]


def _new_provider(**kwargs) -> GatewayProvider:
    return GatewayProvider(
        base_url="http://gw:8083/v1", embedding_model="acme/embed-small", **kwargs
    )


@pytest.mark.unit
async def test_detect_dimension_http_error_falls_back_to_embed(monkeypatch):
    """An old gateway without /v1/models (404) must not crash startup — one
    probe embed measures the dimension instead."""

    def handler(request: httpx2.Request) -> httpx2.Response:
        return httpx2.Response(404, json={"detail": "not found"})

    _mock_async_client(monkeypatch, handler)
    provider = _new_provider()
    create = _stub_embed(monkeypatch, provider, _VECTOR_8)
    await provider._detect_dimension()
    assert provider.get_dimension() == 8
    assert create.await_count == 1


@pytest.mark.unit
async def test_detect_dimension_503_falls_back_to_one_embed(monkeypatch):
    """A failing catalogue (503) → exactly one embed; its width is the
    dimension."""

    def handler(request: httpx2.Request) -> httpx2.Response:
        return httpx2.Response(503, json={"detail": "upstream wedged"})

    _mock_async_client(monkeypatch, handler)
    provider = _new_provider()
    create = _stub_embed(monkeypatch, provider, _VECTOR_8)
    await provider._detect_dimension()
    assert provider.get_dimension() == 8
    create.assert_awaited_once()


@pytest.mark.unit
async def test_detect_dimension_timeout_falls_back_to_embed(monkeypatch):
    """A catalogue that times out → the probe embed sets the dimension."""

    def handler(request: httpx2.Request) -> httpx2.Response:
        raise httpx2.ReadTimeout("catalogue too slow", request=request)

    _mock_async_client(monkeypatch, handler)
    provider = _new_provider()
    create = _stub_embed(monkeypatch, provider, _VECTOR_8)
    await provider._detect_dimension()
    assert provider.get_dimension() == 8
    create.assert_awaited_once()


@pytest.mark.unit
async def test_detect_dimension_unparseable_body_falls_back_to_embed(monkeypatch):
    """A 200 whose body is not a usable model list counts as a failure."""

    def handler(request: httpx2.Request) -> httpx2.Response:
        return httpx2.Response(200, json={"data": None})

    _mock_async_client(monkeypatch, handler)
    provider = _new_provider()
    create = _stub_embed(monkeypatch, provider, _VECTOR_8)
    await provider._detect_dimension()
    assert provider.get_dimension() == 8
    create.assert_awaited_once()


@pytest.mark.unit
async def test_detect_dimension_model_absent_falls_back_to_embed(monkeypatch):
    """Gateway reachable but doesn't list our model → one probe embed; the
    other model's dimension is not borrowed."""

    def handler(request: httpx2.Request) -> httpx2.Response:
        return httpx2.Response(200, json={"data": [{"id": "other", "dimension": 99}]})

    _mock_async_client(monkeypatch, handler)
    provider = _new_provider()
    create = _stub_embed(monkeypatch, provider, _VECTOR_8)
    await provider._detect_dimension()
    assert provider.get_dimension() == 8
    create.assert_awaited_once()


@pytest.mark.unit
@pytest.mark.parametrize(
    "entry",
    [
        {"id": "acme/embed-small", "object": "model"},  # dimension omitted
        {"id": "acme/embed-small", "object": "model", "dimension": None},
        {"id": "acme/embed-small", "object": "model", "dimension": "1024"},
        {"id": "acme/embed-small", "object": "model", "dimension": True},
    ],
    ids=["omitted", "null", "string", "bool"],
)
async def test_detect_dimension_listed_without_int_dimension_falls_back(
    monkeypatch, entry
):
    """Listed without an integer ``dimension`` (the gateway's answer when its
    own probe of the model is slow) → the probe embed sets the dimension."""

    def handler(request: httpx2.Request) -> httpx2.Response:
        return httpx2.Response(200, json={"object": "list", "data": [entry]})

    _mock_async_client(monkeypatch, handler)
    provider = _new_provider()
    create = _stub_embed(monkeypatch, provider, _VECTOR_8)
    await provider._detect_dimension()
    assert provider.get_dimension() == 8
    create.assert_awaited_once()


@pytest.mark.unit
async def test_detect_dimension_raises_when_catalogue_and_embed_fail(monkeypatch):
    """Both sources fail → a RuntimeError subclass naming the upstream and the
    model, chained to the embed's error; the dimension stays unknown."""
    from nextcloud_mcp_server import retry as _retry

    monkeypatch.setattr(_retry.anyio, "sleep", AsyncMock(return_value=None))

    def handler(request: httpx2.Request) -> httpx2.Response:
        return httpx2.Response(503, json={"detail": "upstream wedged"})

    _mock_async_client(monkeypatch, handler)
    provider = _new_provider()
    boom = ValueError("embed exploded")
    _stub_embed(monkeypatch, provider, boom)

    with pytest.raises(EmbeddingUpstreamUnavailable) as excinfo:
        await provider._detect_dimension()

    err = excinfo.value
    assert isinstance(err, RuntimeError)
    assert "http://gw:8083/v1" in str(err)
    assert "acme/embed-small" in str(err)
    assert err.__cause__ is boom
    assert provider._dimension is None


@pytest.mark.unit
async def test_detect_dimension_failure_message_has_no_bearer(monkeypatch):
    """The error names the upstream, never the credential it presented."""

    class _Tokens:
        auth_label = "test"

        async def get_token(self, *, force_refresh: bool = False) -> str:
            return "sekrit-bearer-value"

    def handler(request: httpx2.Request) -> httpx2.Response:
        return httpx2.Response(503)

    _mock_async_client(monkeypatch, handler)
    provider = _new_provider(token_provider=_Tokens())
    _stub_embed(monkeypatch, provider, ValueError("embed exploded"))

    with pytest.raises(EmbeddingUpstreamUnavailable) as excinfo:
        await provider._detect_dimension()
    assert "sekrit-bearer-value" not in str(excinfo.value)


@pytest.mark.unit
async def test_detect_dimension_never_guesses(monkeypatch):
    """With both sources failing, nothing invents a width: get_dimension()
    still raises RuntimeError afterwards."""

    def handler(request: httpx2.Request) -> httpx2.Response:
        raise httpx2.ConnectError("gateway down", request=request)

    _mock_async_client(monkeypatch, handler)
    provider = _new_provider()
    _stub_embed(monkeypatch, provider, ValueError("embed exploded"))

    with pytest.raises(EmbeddingUpstreamUnavailable):
        await provider._detect_dimension()
    with pytest.raises(RuntimeError, match="not detected yet"):
        provider.get_dimension()


@pytest.mark.unit
async def test_detect_dimension_truncated_probe_failure_is_wrapped(monkeypatch):
    """With a configured truncation the catalogue is skipped; a failing probe
    raises the same class, message shape and cause as the default path."""
    called = {"n": 0}

    def handler(request: httpx2.Request) -> httpx2.Response:
        called["n"] += 1
        return httpx2.Response(200, json={"data": []})

    _mock_async_client(monkeypatch, handler)
    provider = _new_provider(embedding_dimensions=4)
    boom = ValueError("embed exploded")
    _stub_embed(monkeypatch, provider, boom)

    with pytest.raises(EmbeddingUpstreamUnavailable) as excinfo:
        await provider._detect_dimension()

    err = excinfo.value
    assert isinstance(err, RuntimeError)
    assert "http://gw:8083/v1" in str(err)
    assert "acme/embed-small" in str(err)
    assert err.__cause__ is boom
    assert called["n"] == 0  # catalogue not consulted for a truncated width
    assert provider._dimension is None


@pytest.mark.unit
async def test_detect_dimension_paths_share_one_probe_helper(monkeypatch):
    """Both paths measure through the single wrapping helper."""
    calls: list[str] = []

    async def _probe(self):
        calls.append(self.embedding_model)
        self._dimension = 8

    monkeypatch.setattr(GatewayProvider, "_probe_dimension", _probe)
    _mock_async_client(monkeypatch, lambda request: httpx2.Response(503))

    await _new_provider()._detect_dimension()
    await _new_provider(embedding_dimensions=4)._detect_dimension()
    assert calls == ["acme/embed-small", "acme/embed-small"]


@pytest.mark.unit
async def test_detect_dimension_probe_uses_transient_retry(monkeypatch):
    """The probe goes through embed()'s _retry_transient: one connection error
    followed by a success still sets the dimension."""
    from openai import APIConnectionError

    from nextcloud_mcp_server import retry as _retry

    monkeypatch.setattr(_retry.anyio, "sleep", AsyncMock(return_value=None))

    def handler(request: httpx2.Request) -> httpx2.Response:
        return httpx2.Response(503)

    _mock_async_client(monkeypatch, handler)
    provider = _new_provider()
    create = _stub_embed(
        monkeypatch,
        provider,
        APIConnectionError(request=httpx2.Request("POST", "http://gw:8083/v1")),
        _VECTOR_8,
    )
    await provider._detect_dimension()
    assert provider.get_dimension() == 8
    assert create.await_count == 2


async def test_detect_dimension_skips_when_already_known(monkeypatch):
    """If the dimension is already known, discovery makes no HTTP call."""
    called = {"n": 0}

    def handler(request: httpx2.Request) -> httpx2.Response:
        called["n"] += 1
        return httpx2.Response(200, json={"data": []})

    _mock_async_client(monkeypatch, handler)
    provider = GatewayProvider(
        base_url="http://gw:8083/v1", embedding_model="mistral/mistral-embed"
    )
    provider._dimension = 1024  # pre-set (e.g. explicit override / OpenAI model)
    await provider._detect_dimension()
    assert called["n"] == 0
    assert provider.get_dimension() == 1024


# --- /v1 base-path normalization --------------------------------------------
# EMBEDDING_GATEWAY_URL is configured as a bare origin (scheme://host:port);
# the provider appends the gateway's /v1 base path so both the OpenAI SDK's
# embed posts ({base}/embeddings) and discovery ({base}/models) land under /v1.


def _client_base(provider: GatewayProvider) -> str:
    return str(provider.client.base_url).rstrip("/")


def test_bare_base_url_gets_v1_base_path():
    provider = GatewayProvider(
        base_url="http://gw:8083", embedding_model="mistral/mistral-embed"
    )
    assert _client_base(provider).endswith("/v1")


def test_v1_base_url_is_idempotent():
    # A URL that already carries /v1 (e.g. legacy config) is not doubled.
    provider = GatewayProvider(
        base_url="http://gw:8083/v1", embedding_model="mistral/mistral-embed"
    )
    base = _client_base(provider)
    assert base.endswith("/v1")
    assert not base.endswith("/v1/v1")


def test_trailing_slash_base_url_normalized():
    provider = GatewayProvider(
        base_url="http://gw:8083/", embedding_model="mistral/mistral-embed"
    )
    base = _client_base(provider)
    assert base.endswith("/v1")
    assert not base.endswith("/v1/v1")


@pytest.mark.unit
async def test_gateway_embed_with_usage_forwards_after_bearer(monkeypatch):
    """embed_with_usage refreshes the bearer, then returns the (embedding,
    token_count) from the inherited OpenAI implementation."""
    # https mock host (never contacted — the OpenAI client is patched below).
    provider = GatewayProvider(
        base_url="https://gw:8083/v1", embedding_model="mistral/mistral-embed"
    )

    order: list[str] = []

    async def _ensure_bearer():
        order.append("bearer")

    monkeypatch.setattr(provider, "_ensure_bearer", _ensure_bearer)

    item = MagicMock()
    item.embedding = [0.1, 0.2]
    item.index = 0
    response = MagicMock()
    response.data = [item]
    response.usage = MagicMock(total_tokens=8)

    async def _create(**_kwargs):
        order.append("embed")
        return response

    monkeypatch.setattr(provider.client.embeddings, "create", _create)

    embedding, tokens = await provider.embed_with_usage("hello")

    assert embedding == [0.1, 0.2]
    assert tokens == 8
    assert order == ["bearer", "embed"]  # bearer refreshed before the embed call


@pytest.mark.unit
async def test_gateway_embed_batch_with_usage_forwards_after_bearer(monkeypatch):
    """embed_batch_with_usage also refreshes the bearer before delegating."""
    # https mock host (never contacted — the OpenAI client is patched below).
    provider = GatewayProvider(
        base_url="https://gw:8083/v1", embedding_model="mistral/mistral-embed"
    )
    ensured = {"n": 0}

    async def _ensure_bearer():
        ensured["n"] += 1

    monkeypatch.setattr(provider, "_ensure_bearer", _ensure_bearer)

    item = MagicMock()
    item.embedding = [0.3, 0.4]
    item.index = 0
    response = MagicMock()
    response.data = [item]
    response.usage = MagicMock(total_tokens=5)
    monkeypatch.setattr(
        provider.client.embeddings, "create", AsyncMock(return_value=response)
    )

    embeddings, tokens = await provider.embed_batch_with_usage(["x"])

    assert embeddings == [[0.3, 0.4]]
    assert tokens == 5
    assert ensured["n"] == 1


@pytest.mark.unit
async def test_gateway_embed_batch_ensures_bearer_once(monkeypatch):
    """embed_batch() has no override: it routes through the inherited OpenAI
    embed_batch() → embed_batch_with_usage() (overridden), so the bearer is
    refreshed exactly once — not twice."""
    # https mock host (never contacted — the OpenAI client is patched below).
    provider = GatewayProvider(
        base_url="https://gw:8083/v1", embedding_model="mistral/mistral-embed"
    )
    ensured = {"n": 0}

    async def _ensure_bearer():
        ensured["n"] += 1

    monkeypatch.setattr(provider, "_ensure_bearer", _ensure_bearer)

    item = MagicMock()
    item.embedding = [0.1, 0.2]
    item.index = 0
    response = MagicMock()
    response.data = [item]
    response.usage = MagicMock(total_tokens=4)
    monkeypatch.setattr(
        provider.client.embeddings, "create", AsyncMock(return_value=response)
    )

    embeddings = await provider.embed_batch(["x"])

    assert embeddings == [[0.1, 0.2]]
    assert ensured["n"] == 1  # not 2 — embed_batch() must not double-refresh


async def test_detect_dimension_with_bare_base_url_hits_v1_models(monkeypatch):
    """End-to-end of the fix: a bare-origin base_url still resolves the
    dimension because discovery lands on /v1/models."""
    seen = {}

    def handler(request: httpx2.Request) -> httpx2.Response:
        seen["url"] = str(request.url)
        return httpx2.Response(
            200, json={"data": [{"id": "mistral/mistral-embed", "dimension": 1024}]}
        )

    _mock_async_client(monkeypatch, handler)
    provider = GatewayProvider(
        base_url="http://gw:8083", embedding_model="mistral/mistral-embed"
    )
    await provider._detect_dimension()
    assert provider.get_dimension() == 1024
    assert seen["url"].endswith("/v1/models")
