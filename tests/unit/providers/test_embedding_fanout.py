"""Indexing fan-out of a document's embedding batches (providers/fanout.py)."""

import os
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import anyio
import pytest
from mistralai.client.errors import SDKError

from nextcloud_mcp_server import config as config_module
from nextcloud_mcp_server.providers import fanout
from nextcloud_mcp_server.providers.gateway import GatewayProvider
from nextcloud_mcp_server.providers.mistral import MistralProvider
from nextcloud_mcp_server.providers.ollama import OllamaProvider
from nextcloud_mcp_server.providers.openai import OpenAIProvider

pytestmark = pytest.mark.unit


@pytest.fixture(autouse=True)
def _reset_limiter():
    fanout.reset_extra_limiter()
    yield
    fanout.reset_extra_limiter()


def _set_extra(monkeypatch, value):
    monkeypatch.setattr(
        config_module,
        "get_settings",
        lambda: SimpleNamespace(embedding_extra_concurrent_requests=value),
    )


def _limiter(provider):
    limiter = fanout.get_extra_limiter(provider)
    assert limiter is not None
    return limiter


def _openai():
    return OpenAIProvider(api_key="k", embedding_model="text-embedding-3-small")


def _mistral(mocker):
    mocker.patch("nextcloud_mcp_server.providers.mistral.Mistral")
    return MistralProvider(api_key="k", embedding_model="mistral-embed")


def _ollama():
    # No model at construction skips the model check (no network call).
    provider = OllamaProvider(base_url="https://ollama:11434")
    provider.embedding_model = "nomic-embed-text"
    return provider


def _texts(n):
    return [f"t{i}" for i in range(n)]


class _Gate:
    """Fake request layer: counts requests in flight, can hold them open."""

    def __init__(self):
        self.in_flight = 0
        self.peak = 0
        self.started = 0
        self.release = anyio.Event()

    async def hold(self):
        self.in_flight += 1
        self.started += 1
        self.peak = max(self.peak, self.in_flight)
        try:
            await self.release.wait()
        finally:
            self.in_flight -= 1


@pytest.mark.parametrize(
    ("make", "size"),
    [
        (lambda m: _openai(), 100),
        (_mistral, 64),
        (lambda m: _ollama(), 32),
    ],
    ids=["openai", "mistral", "ollama"],
)
async def test_vectors_come_back_in_input_order(monkeypatch, mocker, make, size):
    _set_extra(monkeypatch, 3)
    provider = make(mocker)
    provider._dimension = None
    n = size * 4
    finished = []

    async def request(batch):
        first = int(batch[0][1:])
        # Batch k sleeps (4 - k) ticks: the last batch finishes first.
        await anyio.sleep(0.02 * (4 - first // size))
        finished.append(first)
        vectors = [[float(int(t[1:]))] for t in batch]
        if isinstance(provider, OllamaProvider):
            return {"embeddings": vectors, "prompt_eval_count": len(batch)}
        return vectors, len(batch)

    provider._embed_batch_request = request
    provider._requested_dimensions = None

    vectors, tokens = await provider.embed_batch_for_indexing(_texts(n))

    assert finished == sorted(finished, reverse=True)
    assert vectors == [[float(i)] for i in range(n)]
    assert tokens == n


async def test_token_total_counts_a_retried_batch_once(monkeypatch, mocker):
    from nextcloud_mcp_server import retry as _retry

    monkeypatch.setattr(_retry.anyio, "sleep", AsyncMock(return_value=None))
    _set_extra(monkeypatch, 2)
    provider = _mistral(mocker)
    rate_limited = SDKError.__new__(SDKError)
    rate_limited.status_code = 429
    calls = []

    async def create_async(model, inputs):
        calls.append(inputs[0])
        if inputs[0] == "t64" and calls.count("t64") == 1:
            raise rate_limited
        response = MagicMock()
        response.data = [
            MagicMock(embedding=[0.1] * 1024, index=i) for i in range(len(inputs))
        ]
        response.usage = MagicMock(total_tokens=10 * (int(inputs[0][1:]) // 64 + 1))
        return response

    provider.client.embeddings.create_async = create_async

    vectors, tokens = await provider.embed_batch_for_indexing(_texts(64 * 3))

    assert len(vectors) == 64 * 3
    assert calls.count("t64") == 2  # retried once
    assert tokens == 10 + 20 + 30  # the retried batch counted once


async def test_two_documents_never_exceed_own_requests_plus_slots(monkeypatch):
    _set_extra(monkeypatch, 2)
    provider = _openai()
    gate = _Gate()

    async def request(batch):
        await gate.hold()
        return [[0.0] * 1536 for _ in batch], 1

    provider._embed_batch_request = request

    async with anyio.create_task_group() as tg:
        tg.start_soon(provider.embed_batch_for_indexing, _texts(500))
        tg.start_soon(provider.embed_batch_for_indexing, _texts(500))
        await anyio.wait_all_tasks_blocked()
        assert gate.in_flight == 4
        gate.release.set()

    assert gate.peak == 4
    assert gate.started == 10
    assert _limiter(provider).borrowed_tokens == 0


async def test_failed_batch_raises_its_own_exception_and_frees_slots(monkeypatch):
    _set_extra(monkeypatch, 3)
    provider = _openai()
    cancelled = []
    started = []

    async def request(batch):
        first = int(batch[0][1:])
        started.append(first)
        if first == 100:
            await anyio.sleep(0)
            raise ValueError("bad request")
        try:
            await anyio.sleep(10)
        except anyio.get_cancelled_exc_class():
            cancelled.append(first)
            raise
        return [[0.0]] * len(batch), 1

    provider._embed_batch_request = request
    result = None

    with pytest.raises(ValueError, match="bad request"):
        result = await provider.embed_batch_for_indexing(_texts(800))

    assert result is None
    # Every batch that started (other than the failed one) was cancelled;
    # the rest never started.
    assert sorted(cancelled) == sorted(i for i in started if i != 100)
    assert len(started) < 8
    assert _limiter(provider).borrowed_tokens == 0


async def _fill_slots(provider, gate, tg):
    """Start a document that holds its own request and every extra slot."""

    async def request(batch):
        if batch[0].startswith("blk"):
            await gate.hold()
        return [[0.0] * 1536 for _ in batch], 1

    provider._embed_batch_request = request
    tg.start_soon(provider.embed_batch_for_indexing, [f"blk{i}" for i in range(1000)])
    await anyio.wait_all_tasks_blocked()
    limiter = _limiter(provider)
    assert limiter.available_tokens == 0


async def test_queries_never_wait_for_the_slots(monkeypatch):
    _set_extra(monkeypatch, 2)
    provider = _openai()
    gate = _Gate()
    response = MagicMock()
    response.data = [MagicMock(embedding=[0.5] * 1536, index=0)]
    response.usage = MagicMock(total_tokens=3)
    provider.client.embeddings.create = AsyncMock(return_value=response)

    async with anyio.create_task_group() as tg:
        await _fill_slots(provider, gate, tg)
        with anyio.fail_after(1):
            assert await provider.embed("query") == [0.5] * 1536
            vector, _ = await provider.embed_with_usage("query")
            assert len(vector) == 1536
        assert gate.in_flight == 3
        gate.release.set()


async def test_documents_go_on_with_their_own_request_when_slots_are_full(
    monkeypatch,
):
    _set_extra(monkeypatch, 2)
    provider = _openai()
    gate = _Gate()

    async with anyio.create_task_group() as tg:
        await _fill_slots(provider, gate, tg)
        with anyio.fail_after(1):
            vectors, _ = await provider.embed_batch_for_indexing(_texts(50))
            assert len(vectors) == 50
            vectors, _ = await provider.embed_batch_for_indexing(_texts(450))
            assert len(vectors) == 450
        gate.release.set()


async def test_zero_extra_requests_keeps_one_request_in_flight(monkeypatch):
    _set_extra(monkeypatch, 0)
    provider = _openai()
    in_flight = 0
    peak = 0

    async def request(batch):
        nonlocal in_flight, peak
        in_flight += 1
        peak = max(peak, in_flight)
        await anyio.sleep(0.001)
        in_flight -= 1
        return [[0.0] * 1536 for _ in batch], 1

    provider._embed_batch_request = request

    vectors, tokens = await provider.embed_batch_for_indexing(_texts(600))

    assert len(vectors) == 600 and tokens == 6
    assert peak == 1
    assert fanout.get_extra_limiter(provider) is None


def test_defaults_per_provider_when_unset(monkeypatch, mocker):
    _set_extra(monkeypatch, None)
    gateway = GatewayProvider.__new__(GatewayProvider)
    assert fanout.resolve_extra_concurrent_requests(_openai()) == 4
    assert fanout.resolve_extra_concurrent_requests(gateway) == 4
    assert fanout.resolve_extra_concurrent_requests(_mistral(mocker)) == 4
    assert fanout.resolve_extra_concurrent_requests(_ollama()) == 0


def test_explicit_value_applies_to_every_provider(monkeypatch, mocker):
    _set_extra(monkeypatch, 7)
    for provider in (_openai(), _mistral(mocker), _ollama()):
        assert fanout.resolve_extra_concurrent_requests(provider) == 7


def test_setting_is_unset_by_default():
    with patch.dict(os.environ, {}, clear=True):
        config_module._reload_config()
        assert config_module.get_settings().embedding_extra_concurrent_requests is None
    config_module._reload_config()


def test_negative_setting_is_rejected():
    from dynaconf import ValidationError

    try:
        with patch.dict(
            os.environ, {"EMBEDDING_EXTRA_CONCURRENT_REQUESTS": "-1"}, clear=True
        ):
            with pytest.raises(
                ValidationError, match="EMBEDDING_EXTRA_CONCURRENT_REQUESTS"
            ):
                config_module._reload_config()
    finally:
        config_module._reload_config()
