"""The excerpt-index benchmark script against a real Qdrant (Deck card #2915).

Runs ``scripts/bench_excerpt_index.py`` at a tiny size on the compose
``qdrant`` profile: the three cases end to end, its refusals to touch a
collection it did not create, and the fill/search phases.

Skips when no Qdrant server answers at ``QDRANT_TEST_URL``.
"""

from __future__ import annotations

import importlib.util
import os
import sys
import uuid
from pathlib import Path

import anyio
import pytest
from qdrant_client import QdrantClient
from qdrant_client import models as m

pytestmark = pytest.mark.integration

_URL = os.getenv("QDRANT_TEST_URL", "http://localhost:6333")
_API_KEY = os.getenv("QDRANT_API_KEY", "my_secret_api_key")
SCRIPT = Path(__file__).resolve().parents[2] / "scripts" / "bench_excerpt_index.py"
TINY = [
    "--chunks",
    "50",
    "--dim",
    "8",
    "--chunk-chars",
    "512",
    "--settle-seconds",
    "0",
    "--warm-queries",
    "2",
]
REPORT_KEYS = {
    "case",
    "phase",
    "chunks",
    "qdrant_version",
    "commit",
    "qdrant_client",
    "settings",
    "corpus",
    "memory",
    "disk_bytes_per_chunk",
    "exact",
    "shared_server",
}
MEMORY_KEYS = {
    "baseline_resident_bytes",
    "baseline_allocated_bytes",
    "resident_bytes",
    "allocated_bytes",
    "resident_bytes_per_chunk",
    "allocated_bytes_per_chunk",
    "working_set_bytes",
    "working_set_bytes_per_chunk",
}


@pytest.fixture
def client(monkeypatch):
    qdrant = QdrantClient(url=_URL, api_key=_API_KEY, https=False)
    try:
        qdrant.get_collections()
    except Exception as e:  # noqa: BLE001 - no server: skip, not fail
        qdrant.close()
        pytest.skip(f"no Qdrant server at {_URL}: {e}")
    monkeypatch.setenv("QDRANT_API_KEY", _API_KEY)
    yield qdrant
    qdrant.close()


@pytest.fixture
def bench():
    spec = importlib.util.spec_from_file_location("bench_excerpt_index", SCRIPT)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    yield module
    sys.modules.pop(spec.name, None)


async def _main(bench, argv: list[str]):
    """``main`` in a worker thread: it runs its own event loop.

    Returns the reports, or the exit code of a refusal.
    """

    def call():
        try:
            return bench.main(argv)
        except SystemExit as e:
            return e.code

    return await anyio.to_thread.run_sync(call)


def _names(client: QdrantClient) -> set[str]:
    return {c.name for c in client.get_collections().collections}


async def test_all_three_cases_report_and_clean_up(client, bench):
    prefix = f"bench_test_{uuid.uuid4().hex[:6]}_"
    reports = await _main(bench, [*TINY, "--url", _URL, "--collection", prefix])

    assert [r["case"] for r in reports] == ["in-memory", "on-disk", "absent"]
    for report in reports:
        assert REPORT_KEYS <= set(report)
        assert MEMORY_KEYS <= set(report["memory"])
        # Read from /metrics as text (Deck card #2911): numbers, never null.
        for gauge in ("resident_bytes", "allocated_bytes"):
            value = report["memory"][gauge]
            assert isinstance(value, (int, float)), (report["case"], gauge, value)
        assert report["qdrant_version"]
        assert report["shared_server"] is True
        assert report["chunks"] == 50
        exact = report["exact"]
        if "error" not in exact:
            assert exact["matches"] >= 1
            assert exact["cold_seconds"] > 0
            assert exact["cold_after_restart"] is False
    # ``absent`` is a full scan, which every server answers: a refused phrase
    # search there means the search itself is broken, not the index.
    assert "error" not in reports[2]["exact"], reports[2]["exact"]
    by_case = {r["case"]: r["settings"]["excerpt_index"] for r in reports}
    assert by_case["in-memory"]["phrase_matching"] is True
    assert by_case["in-memory"].get("on_disk") is not True
    assert by_case["on-disk"]["phrase_matching"] is True
    # on_disk is deprecated for ``memory`` (cold): a server may report either.
    assert (
        by_case["on-disk"].get("on_disk") is True
        or by_case["on-disk"].get("memory") == "cold"
    )
    assert by_case["absent"] is None
    assert not {n for n in _names(client) if n.startswith(prefix)}


@pytest.fixture
def foreign(client):
    name = f"bench_foreign_{uuid.uuid4().hex[:8]}"
    client.create_collection(
        name,
        vectors_config=m.VectorParams(size=2, distance=m.Distance.COSINE),
        metadata={"owner": "someone else"},
    )
    client.upsert(
        name,
        points=[m.PointStruct(id=i, vector=[1.0, 0.0], payload={}) for i in (1, 2)],
        wait=True,
    )
    yield name
    client.delete_collection(name)


def _unchanged(client: QdrantClient, name: str) -> None:
    info = client.get_collection(name)
    assert client.count(name, exact=True).count == 2
    assert info.config.metadata == {"owner": "someone else"}
    assert not info.payload_schema


@pytest.mark.parametrize("phase", ["all", "fill"])
async def test_an_existing_collection_is_refused(client, bench, foreign, phase):
    code = await _main(
        bench,
        [
            *TINY,
            "--url",
            _URL,
            "--phase",
            phase,
            "--case",
            "absent",
            "--collection",
            foreign,
        ],
    )
    assert isinstance(code, int) and code != 0
    _unchanged(client, foreign)


async def test_search_refuses_a_collection_without_the_marker(client, bench, foreign):
    code = await _main(
        bench, ["--url", _URL, "--phase", "search", "--collection", foreign]
    )
    assert isinstance(code, int) and code != 0
    _unchanged(client, foreign)


async def test_fill_then_search_uses_the_stored_baseline(client, bench):
    name = f"bench_test_{uuid.uuid4().hex[:8]}"
    try:
        (filled,) = await _main(
            bench,
            [
                *TINY,
                "--url",
                _URL,
                "--phase",
                "fill",
                "--case",
                "on-disk",
                "--collection",
                name,
            ],
        )
        assert filled["collection"] == name
        assert filled["exact"] is None
        marker = client.get_collection(name).config.metadata
        assert marker["created_by"] == "bench_excerpt_index"

        (searched,) = await _main(
            bench,
            [
                "--url",
                _URL,
                "--phase",
                "search",
                "--collection",
                name,
                "--warm-queries",
                "2",
            ],
        )
        assert searched["case"] == "on-disk"
        assert searched["phase"] == "search"
        assert searched["exact"]["cold_after_restart"] is True
        for gauge in ("resident_bytes", "allocated_bytes"):
            assert (
                searched["memory"][f"baseline_{gauge}"]
                == marker["baseline"][gauge]
                == filled["memory"][f"baseline_{gauge}"]
            )
        assert name not in _names(client)
    finally:
        if name in _names(client):
            client.delete_collection(name)
