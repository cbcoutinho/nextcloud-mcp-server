"""The excerpt-index benchmark script (Deck card #2915), without a server.

The script must create its collection the way the server does, so its figures
stand for a production collection: these tests compare its Qdrant calls with
``QdrantVectorStore.ensure_ready``'s on a mock client. They also pin the
generated text (seeded, chunk lengths, Heaps' law vocabulary) and the help.
"""

from __future__ import annotations

import argparse
import importlib.util
import math
import sys
from pathlib import Path
from unittest.mock import AsyncMock

import pytest

from nextcloud_mcp_server.vector.store.qdrant import store as store_module
from nextcloud_mcp_server.vector.store.qdrant.client import _EXCERPT_INDEX
from nextcloud_mcp_server.vector.store.qdrant.store import QdrantVectorStore

pytestmark = pytest.mark.unit

SCRIPT = Path(__file__).resolve().parents[2] / "scripts" / "bench_excerpt_index.py"


@pytest.fixture(scope="module")
def bench():
    spec = importlib.util.spec_from_file_location("bench_excerpt_index", SCRIPT)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    # Its dataclasses look their module up in sys.modules.
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    yield module
    sys.modules.pop(spec.name, None)


def _calls(client: AsyncMock):
    (create,) = client.create_collection.await_args_list
    indexes = {
        c.kwargs["field_name"]: c.kwargs["field_schema"]
        for c in client.create_payload_index.await_args_list
    }
    return dict(create.kwargs), indexes


async def _server_calls(mocker, *, image_dim, exact_match_index):
    mocker.patch.object(store_module, "get_collection_or_none", return_value=None)
    client = AsyncMock()
    store = QdrantVectorStore(
        client,
        "c",
        dense_dimension=1024,
        image_dimension=image_dim,
        exact_match_index=exact_match_index,
    )
    await store.ensure_ready()
    return _calls(client)


async def _script_calls(bench, case, *, image_dim):
    client = AsyncMock()
    args = argparse.Namespace(
        dim=1024, image_dim=image_dim, quantization="none", hnsw_on_disk=False
    )
    marker = {"created_by": bench.MARKER, "case": case}
    await bench.create_bench_collection(client, "c", args, marker)
    await bench.configure_bench_collection(client, "c", args)
    await bench.create_excerpt_index(client, "c", case)
    client.update_collection.assert_not_awaited()
    return _calls(client), marker


@pytest.mark.parametrize("image_dim", [None, 512])
@pytest.mark.parametrize(
    ("case", "excerpt"),
    [
        ("in-memory", _EXCERPT_INDEX.model_copy(update={"on_disk": None})),
        ("on-disk", _EXCERPT_INDEX),
        ("absent", None),
    ],
)
async def test_script_creates_the_collection_the_server_creates(
    bench, mocker, case, excerpt, image_dim
):
    server_create, server_indexes = await _server_calls(
        mocker, image_dim=image_dim, exact_match_index=False
    )
    (script_create, script_indexes), marker = await _script_calls(
        bench, case, image_dim=image_dim
    )
    # The same create_collection call, but for the script's marker.
    assert script_create.pop("metadata") == marker
    assert script_create == server_create

    expected = dict(server_indexes)
    if excerpt is not None:
        expected["excerpt"] = excerpt
    assert script_indexes == expected
    if case == "on-disk":
        # The server's own index (on disk since Deck card #2911).
        _, with_excerpt = await _server_calls(
            mocker, image_dim=image_dim, exact_match_index=True
        )
        assert script_indexes == with_excerpt
        assert script_indexes["excerpt"].on_disk is True
    if case == "in-memory":
        assert script_indexes["excerpt"].on_disk is None


async def test_deployed_settings_are_applied_on_top(bench):
    client = AsyncMock()
    args = argparse.Namespace(
        dim=8, image_dim=None, quantization="int8", hnsw_on_disk=True
    )
    await bench.create_bench_collection(client, "c", args, {})
    await bench.configure_bench_collection(client, "c", args)
    updates = [c.kwargs for c in client.update_collection.await_args_list]
    assert updates[0]["quantization_config"].scalar.always_ram is True
    assert updates[0]["quantization_config"].scalar.type.value == "int8"
    assert updates[1]["hnsw_config"].on_disk is True


def _chunks(bench, seed, chunks=300, chunk_chars=600, overlap=60):
    corpus = bench.Corpus(seed, chunk_chars, overlap, 44.0, 0.49)
    return corpus, list(corpus.documents(chunks))


def test_corpus_is_deterministic_for_a_seed(bench):
    _, first = _chunks(bench, 7)
    _, again = _chunks(bench, 7)
    _, other = _chunks(bench, 8)
    assert [c.text for c in first] == [c.text for c in again]
    assert [c.text for c in first] != [c.text for c in other]


def test_chunks_but_the_last_fill_the_size_within_one_word(bench):
    corpus, chunks = _chunks(bench, 3)
    longest = max(len(w) for c in chunks for w in c.text.split(" "))
    assert len(chunks) == 300
    assert {c.total for c in chunks} <= set(range(1, 21))
    full = [c for c in chunks if c.index < c.total - 1]
    assert full
    for c in full:
        assert 600 - longest - 1 <= len(c.text) <= 600
    for c in chunks:
        assert len(c.text) <= 600
    # Consecutive chunks of a document overlap like the chunker's.
    for a, b in zip(chunks, chunks[1:], strict=False):
        if a.doc == b.doc:
            assert b.text.startswith(a.text[-60:])
    assert corpus.characters > 0
    # About 5% codes.
    tokens = corpus.tokens
    assert 0.03 < corpus.words.code_tokens / tokens < 0.07


@pytest.mark.parametrize(
    ("k", "beta", "n"), [(44.0, 0.49, 200_000), (20.0, 0.6, 100_000)]
)
def test_vocabulary_follows_heaps_law(bench, k, beta, n):
    words = bench.WordStream(5, k, beta)
    drawn = [words.next_word() for _ in range(n)]
    expected = k * n**beta
    distinct = len(set(drawn))
    assert distinct == len(words.vocab)
    assert abs(distinct - expected) <= 0.1 * expected
    # Zipf-like: the most frequent word is far more common than the median.
    counts = sorted((drawn.count(w) for w in words.vocab[:50]), reverse=True)
    assert counts[0] > 10 * counts[25]


def test_pseudo_words_are_distinct_and_alphabetic(bench):
    words = bench.WordStream(1, 44.0, 0.49)
    made = [words._word(i) for i in range(30_000)]
    assert len(set(made)) == len(made)
    assert all(w.isalpha() and w.islower() for w in made)


def test_phrase_is_three_words_of_the_chunk(bench):
    _, chunks = _chunks(bench, 2, chunks=1)
    phrase = bench.phrase_of(chunks[0].text)
    assert len(phrase.split(" ")) == 3
    assert phrase in chunks[0].text


def test_payload_carries_every_indexed_key(bench):
    from nextcloud_mcp_server.vector.store.qdrant.client import (
        _PAYLOAD_INDEX_FIELDS,
    )

    _, chunks = _chunks(bench, 2, chunks=3)
    payload = bench.payload_for(chunks[0], ["Plan", "Draft"])
    assert set(_PAYLOAD_INDEX_FIELDS) | {"excerpt", "title", "total_chunks"} == set(
        payload
    )
    assert payload["acl_principals"][0].startswith("user:")
    assert payload["index_mode"] == "hybrid"
    assert 2 <= len(payload["folder_ancestors"]) <= 3


def test_vectors_have_the_shape_asked_for(bench):
    import random

    vectors = bench.vectors_for(random.Random(1), 32)
    assert len(vectors["dense"]) == 32
    assert math.isclose(sum(x * x for x in vectors["dense"]), 1.0)
    assert len(vectors["sparse"].indices) == bench.SPARSE_TERMS


def test_gauges_are_parsed_from_metrics(bench):
    text = (
        "# HELP memory_resident_bytes x\n"
        "memory_resident_bytes 1234\n"
        'memory_allocated_bytes{a="b"} 99.5\n'
        "other 1\n"
    )
    assert bench.parse_gauges(text) == {
        "memory_resident_bytes": 1234.0,
        "memory_allocated_bytes": 99.5,
    }
    assert bench.parse_gauges("")["memory_resident_bytes"] is None


def test_working_set_is_current_minus_inactive_file(bench, tmp_path):
    (tmp_path / "memory.current").write_text("1000\n")
    (tmp_path / "memory.stat").write_text("active_file 5\ninactive_file 300\n")
    assert bench.working_set(str(tmp_path)) == 700
    assert bench.working_set(None) is None


def test_disk_bytes_sums_the_collection_directory(bench, tmp_path):
    part = tmp_path / "collections" / "c" / "0"
    part.mkdir(parents=True)
    (part / "a").write_bytes(b"x" * 10)
    (part / "b").write_bytes(b"x" * 5)
    assert bench.disk_bytes(str(tmp_path), "c") == 15
    assert bench.disk_bytes(None, "c") is None


def test_a_missing_collection_directory_is_an_error_not_zero(bench, tmp_path):
    (tmp_path / "collections").mkdir()
    with pytest.raises(bench.BenchError, match="collections/c"):
        bench.disk_bytes(str(tmp_path), "c")


def test_a_bad_gauge_value_warns_and_is_null(bench, capsys):
    gauges = bench.parse_gauges("memory_resident_bytes NaNx\n")
    assert gauges["memory_resident_bytes"] is None
    assert "memory_resident_bytes" in capsys.readouterr().err


async def test_search_refuses_the_marker_of_an_unfinished_fill(bench, mocker):
    info = mocker.Mock()
    info.config.metadata = {
        "created_by": bench.MARKER,
        "case": "absent",
        "chunks": 3,
        "seed": 1,
        "baseline": {},
    }
    mocker.patch(
        "nextcloud_mcp_server.vector.store.qdrant.client.get_collection_or_none",
        return_value=info,
    )
    client = AsyncMock()
    args = bench.parse_args(["--phase", "search", "--collection", "bench_excerpt_x"])
    with pytest.raises(bench.BenchError, match="phrase"):
        await bench.search_phase(client, args, {"version": "v", "commit": None})
    client.delete_collection.assert_not_awaited()
    client.scroll.assert_not_awaited()


def test_help_covers_the_run_at_scale_and_the_rule(bench, capsys):
    with pytest.raises(SystemExit):
        bench.main(["--help"])
    text = capsys.readouterr().out
    for needle in (
        "--phase",
        "--cgroup-dir",
        "--storage-dir",
        "--quantization int8 --hnsw-on-disk",
        "minus",
        "2 kB per chunk",
        "close to",
        "page cache",
        "500,000",
        "working_set_bytes_per_chunk",
    ):
        assert needle in text, needle


def test_fill_refuses_more_than_one_case(bench, capsys, mocker):
    mocker.patch.object(bench, "server_info", side_effect=AssertionError)
    with pytest.raises(SystemExit) as raised:
        bench.main(["--phase", "fill"])
    assert raised.value.code != 0
    assert "exactly one --case" in capsys.readouterr().err


def test_paths_outside_the_given_directory_are_refused(bench, tmp_path):
    (tmp_path / "collections").mkdir()
    with pytest.raises(bench.BenchError):
        bench.disk_bytes(str(tmp_path), "../..")
    cgroup = tmp_path / "cg"
    cgroup.mkdir()
    (cgroup / "memory.current").symlink_to(tmp_path / "elsewhere")
    with pytest.raises(bench.BenchError):
        bench.working_set(str(cgroup))


def _fill_args(bench, *extra: str) -> argparse.Namespace:
    args = bench.parse_args(
        ["--case", "absent", "--chunks", "3", "--settle-seconds", "0", *extra]
    )
    args.chunk_chars = 200
    return args


async def test_a_setup_failure_in_all_drops_the_new_collection(bench, mocker):
    mocker.patch(
        "nextcloud_mcp_server.vector.store.qdrant.client.get_collection_or_none",
        return_value=None,
    )
    client = AsyncMock()
    client.update_collection.side_effect = RuntimeError("quantization refused")
    args = _fill_args(bench, "--quantization", "int8")
    with pytest.raises(RuntimeError):
        await bench.fill_case(client, args, "absent", "bench_excerpt_x", 20)
    client.create_collection.assert_awaited_once()
    client.delete_collection.assert_awaited_once_with(collection_name="bench_excerpt_x")


async def test_a_refused_create_deletes_nothing(bench, mocker):
    from qdrant_client.http.exceptions import UnexpectedResponse

    mocker.patch(
        "nextcloud_mcp_server.vector.store.qdrant.client.get_collection_or_none",
        return_value=None,
    )
    client = AsyncMock()
    client.create_collection.side_effect = UnexpectedResponse(
        409, "Conflict", b"exists", {}
    )
    with pytest.raises(bench.BenchError):
        await bench.fill_case(client, _fill_args(bench), "absent", "taken", 20)
    client.delete_collection.assert_not_awaited()


async def test_wait_green_gives_up_after_its_timeout(bench):
    from qdrant_client import models

    client = AsyncMock()
    client.get_collection.return_value.status = models.CollectionStatus.YELLOW
    with pytest.raises(bench.BenchError, match="still"):
        await bench.wait_green(client, "c", 0)


_METRICS_TEXT = (
    '# HELP x\nmemory_resident_bytes 1234\nmemory_allocated_bytes{a="b"} 56\n'
)


def _metrics_transport(requests: list, status: int = 200, fail: bool = False):
    """A mock ``/metrics`` endpoint that records each request it answers."""
    import httpx2

    def handler(request: httpx2.Request) -> httpx2.Response:
        requests.append(request)
        if fail:
            raise httpx2.ConnectError("refused", request=request)
        return httpx2.Response(status, text=_METRICS_TEXT)

    return httpx2.MockTransport(handler)


@pytest.fixture
def metrics_requests(mocker):
    """Route the script's HTTP client to a mock transport, per test."""
    from nextcloud_mcp_server import user_agent

    real = user_agent.service_httpx_client
    requests: list = []
    state: dict = {"status": 200, "fail": False}

    def client(**kwargs):
        return real(transport=_metrics_transport(requests, **state), **kwargs)

    mocker.patch.object(user_agent, "service_httpx_client", side_effect=client)
    return requests, state


def _url_args(bench) -> argparse.Namespace:
    return bench.parse_args(["--url", "http://qdrant.invalid:6333/"])


@pytest.mark.parametrize(
    ("state", "why"), [({"fail": True}, "ConnectError"), ({"status": 503}, "503")]
)
async def test_unreadable_metrics_warn_once_and_report_null(
    bench, metrics_requests, capsys, state, why
):
    metrics_requests[1].update(state)
    assert await bench.read_gauges(_url_args(bench)) == dict.fromkeys(bench.GAUGES)
    err = capsys.readouterr().err
    assert err.count("/metrics could not be read") == 1
    assert why in err


async def test_metrics_gauges_are_parsed_from_the_text_body(
    bench, metrics_requests, monkeypatch
):
    monkeypatch.delenv("QDRANT_API_KEY", raising=False)
    assert await bench.read_gauges(_url_args(bench)) == {
        "memory_resident_bytes": 1234.0,
        "memory_allocated_bytes": 56.0,
    }
    [request] = metrics_requests[0]
    assert str(request.url) == "http://qdrant.invalid:6333/metrics"
    assert "api-key" not in request.headers


async def test_metrics_request_sends_the_api_key_when_set(
    bench, metrics_requests, monkeypatch
):
    monkeypatch.setenv("QDRANT_API_KEY", "invented-key")
    await bench.read_gauges(_url_args(bench))
    [request] = metrics_requests[0]
    assert request.headers["api-key"] == "invented-key"


async def test_a_failed_search_keeps_its_message(bench, mocker, capsys):
    mocker.patch(
        "nextcloud_mcp_server.vector.store.qdrant.QdrantVectorStore.search_exact",
        side_effect=ValueError("strict mode: no index for excerpt"),
    )
    exact = await bench.exact_search(AsyncMock(), "c", "a b c", 1)
    assert exact == {
        "error": "ValueError",
        "message": "strict mode: no index for excerpt",
    }
    assert "exact search failed" in capsys.readouterr().err
