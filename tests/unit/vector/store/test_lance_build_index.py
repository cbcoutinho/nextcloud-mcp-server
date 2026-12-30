"""``vector-store build-index`` and the server-start index rule (ADR-047 §8)."""

from __future__ import annotations

import asyncio
import logging
import math
import random
import threading
from typing import Any

import lance
import pytest
from click.testing import CliRunner
from lance.commit import CommitConflictError

from nextcloud_mcp_server import cli as cli_mod
from nextcloud_mcp_server.config import Settings
from nextcloud_mcp_server.vector.store import ChunkRecord, SearchRequest, SparseVector
from nextcloud_mcp_server.vector.store.lance import build as lance_build
from nextcloud_mcp_server.vector.store.lance.keyword import Bm25Params
from nextcloud_mcp_server.vector.store.lance.store import (
    _SCALAR_INDEXES,
    LanceVectorStore,
    _schema,
)

pytestmark = pytest.mark.unit

DIM = 4
PARAMS = Bm25Params(k=1.2, b=0.75, avg_len=256.0)
SCALAR_COLUMNS = {f for f, _kind, _opts in _SCALAR_INDEXES}


def _settings(path, **kwargs: Any) -> Settings:
    kwargs.setdefault("lance_vector_index_type", "IVF_FLAT")
    kwargs.setdefault("lance_vector_index_partitions", 4)
    return Settings(
        vector_backend=kwargs.pop("vector_backend", "lance"),
        lance_table_uri=str(path),
        qdrant_collection="chunks",
        **kwargs,
    )


def _store(path, **kwargs: Any) -> LanceVectorStore:
    kwargs.setdefault("bm25_params", PARAMS)
    kwargs.setdefault("dense_dimension", DIM)
    return LanceVectorStore(str(path), "chunks", **kwargs)


def _vector(i: int) -> tuple[float, ...]:
    rng = random.Random(i)
    v = [rng.uniform(-1, 1) for _ in range(DIM)]
    norm = math.sqrt(sum(x * x for x in v)) or 1.0
    return tuple(x / norm for x in v)


def _chunk(i: int, *, dense: bool = True) -> ChunkRecord:
    return ChunkRecord(
        id=i,
        payload={"doc_id": str(i), "excerpt": f"text {i}", "file_path": f"/n{i}.md"},
        dense=_vector(i) if dense else None,
        sparse=SparseVector((i,), (1.0,)),
    )


def _bare_table(path, rows: int = 0, *, without_dense: int = 0) -> LanceVectorStore:
    """A table with no index, as a server that stopped before indexing leaves it."""
    store = _store(path)
    schema = _schema(DIM, None)
    lance.write_dataset(schema.empty_table(), store.uri, schema=schema, mode="create")
    chunks = [_chunk(i) for i in range(rows)]
    chunks += [_chunk(rows + i, dense=False) for i in range(without_dense)]
    if chunks:
        asyncio.run(store.upsert_chunks(chunks))
    return store


def _indexes(uri: str) -> dict[str, list[str]]:
    found: dict[str, list[str]] = {}
    for idx in lance.dataset(uri).describe_indices():
        found.setdefault(idx.field_names[0], []).append(str(idx.index_type))
    return found


def _invoke(monkeypatch, settings_fn, *args: str):
    monkeypatch.setattr(cli_mod, "get_settings", settings_fn)
    return CliRunner().invoke(cli_mod.cli, ["vector-store", "build-index", *args])


@pytest.fixture
def root_handlers():
    root = logging.getLogger()
    saved, level = list(root.handlers), root.level
    yield
    root.handlers[:] = saved
    root.setLevel(level)


def test_build_index_logs_in_the_configured_json_format(
    tmp_path, monkeypatch, root_handlers
):
    """Deck card #2823: the command uses setup_logging, not basicConfig."""
    import json  # noqa: PLC0415

    from nextcloud_mcp_server.observability import logging_config  # noqa: PLC0415

    monkeypatch.setattr(cli_mod, "setup_logging", logging_config.setup_logging)
    _bare_table(tmp_path, 64)
    result = _invoke(
        monkeypatch, lambda: _settings(tmp_path, log_format="json"), "--only", "text"
    )
    assert result.exit_code == 0, result.output
    records = []
    for line in result.output.splitlines():
        try:
            records.append(json.loads(line))
        except ValueError:
            continue
    assert any(
        r.get("name") == "root" and "Logging configured" in r.get("message", "")
        for r in records
    ), result.output
    assert all({"level", "name", "message"} <= set(r) for r in records)


# --- AC-1: what each run builds ------------------------------------------------


def test_build_index_builds_text_and_vector_indexes(tmp_path, monkeypatch):
    store = _bare_table(tmp_path, 64)
    result = _invoke(monkeypatch, lambda: _settings(tmp_path))
    assert result.exit_code == 0, result.output
    found = _indexes(store.uri)
    assert SCALAR_COLUMNS <= set(found)
    assert len(found["dense"]) == 1


def test_only_text_builds_only_the_missing_text_indexes(tmp_path, monkeypatch):
    store = _bare_table(tmp_path, 64)
    result = _invoke(monkeypatch, lambda: _settings(tmp_path), "--only", "text")
    assert result.exit_code == 0, result.output
    found = _indexes(store.uri)
    assert set(found) == SCALAR_COLUMNS
    names = {i.name for i in lance.dataset(store.uri).describe_indices()}
    # Nothing missing: a second run leaves the indexes alone.
    assert (
        _invoke(monkeypatch, lambda: _settings(tmp_path), "--only", "text").exit_code
        == 0
    )
    assert {i.name for i in lance.dataset(store.uri).describe_indices()} == names


def test_only_vector_builds_only_the_vector_index(tmp_path, monkeypatch):
    store = _bare_table(tmp_path, 64)
    result = _invoke(monkeypatch, lambda: _settings(tmp_path), "--only", "vector")
    assert result.exit_code == 0, result.output
    assert set(_indexes(store.uri)) == {"dense"}


# --- AC-6: a second vector build replaces the first ----------------------------


def test_second_vector_build_replaces_the_index(tmp_path, monkeypatch):
    store = _bare_table(tmp_path, 64)

    def dense_uuids() -> list[str]:
        return [
            s.uuid
            for i in lance.dataset(store.uri).describe_indices()
            if i.field_names == ["dense"]
            for s in i.segments
        ]

    assert (
        _invoke(monkeypatch, lambda: _settings(tmp_path), "--only", "vector").exit_code
        == 0
    )
    first = dense_uuids()
    assert (
        _invoke(monkeypatch, lambda: _settings(tmp_path), "--only", "vector").exit_code
        == 0
    )
    dense = [
        i
        for i in lance.dataset(store.uri).describe_indices()
        if i.field_names == ["dense"]
    ]
    assert len(dense) == 1
    assert set(dense_uuids()).isdisjoint(first)


# --- AC-3: exit codes ------------------------------------------------------------


def test_unknown_only_value_is_a_usage_error(tmp_path, monkeypatch):
    result = _invoke(monkeypatch, lambda: _settings(tmp_path), "--only", "both")
    assert result.exit_code == 2


def test_invalid_lance_setting_exits_2_naming_it(tmp_path, monkeypatch):
    result = _invoke(
        monkeypatch, lambda: _settings(tmp_path, lance_vector_index_num_bits=0)
    )
    assert result.exit_code == 2
    assert "LANCE_VECTOR_INDEX_NUM_BITS" in result.output


def test_other_backend_exits_2(tmp_path, monkeypatch):
    result = _invoke(
        monkeypatch,
        lambda: Settings(vector_backend="qdrant", qdrant_collection="chunks"),
    )
    assert result.exit_code == 2
    assert "VECTOR_BACKEND" in result.output


def test_missing_table_exits_1_and_creates_nothing(tmp_path, monkeypatch):
    result = _invoke(monkeypatch, lambda: _settings(tmp_path))
    assert result.exit_code == 1
    assert "does not exist" in result.output
    assert list(tmp_path.iterdir()) == []


def test_table_without_conditional_commit_method_exits_1(tmp_path, monkeypatch):
    schema = _schema(DIM, None).with_metadata({})
    lance.write_dataset(
        schema.empty_table(), str(tmp_path / "chunks.lance"), schema=schema
    )
    result = _invoke(monkeypatch, lambda: _settings(tmp_path))
    assert result.exit_code == 1
    assert "CommitMethodMismatch" in result.output


# --- AC-7: no provider, no BM25, no ensure_ready -------------------------------


def test_command_needs_no_provider_bm25_or_ensure_ready(tmp_path, monkeypatch):
    store = _bare_table(tmp_path, 64)

    def refuse(*_a: Any, **_k: Any) -> Any:
        raise AssertionError("must not be called")

    import nextcloud_mcp_server.providers as providers  # noqa: PLC0415
    import nextcloud_mcp_server.providers.bm25 as bm25  # noqa: PLC0415

    monkeypatch.setattr(providers, "get_provider", refuse)
    monkeypatch.setattr(bm25, "get_bm25_service", refuse)
    monkeypatch.setattr(LanceVectorStore, "ensure_ready", refuse)
    monkeypatch.setattr(LanceVectorStore, "_ensure_ready", refuse)
    monkeypatch.setattr(LanceVectorStore, "start_preload", refuse)
    result = _invoke(monkeypatch, lambda: _settings(tmp_path))
    assert result.exit_code == 0, result.output
    assert "image" not in lance.dataset(store.uri).schema.names


# --- AC-2, AC-10: the server-start rule ----------------------------------------


async def test_start_on_table_with_rows_builds_nothing_and_warns(tmp_path, caplog):
    store = _store(tmp_path)
    await store.ensure_ready()
    await store.upsert_chunks([_chunk(i) for i in range(8)])
    ds = lance.dataset(store.uri)
    for idx in ds.describe_indices():
        if idx.field_names == ["excerpt"]:
            ds.drop_index(idx.name)
    before = {i.name for i in lance.dataset(store.uri).describe_indices()}
    with caplog.at_level(logging.WARNING):
        await _store(tmp_path).ensure_ready()
    assert {i.name for i in lance.dataset(store.uri).describe_indices()} == before
    warnings = [r for r in caplog.records if r.levelno == logging.WARNING]
    assert len(warnings) == 1
    assert "vector-store build-index" in warnings[0].getMessage()
    assert "excerpt" in warnings[0].getMessage()


async def test_new_empty_table_gets_every_scalar_index(tmp_path):
    store = _store(tmp_path)
    await store.ensure_ready()
    found = _indexes(store.uri)
    assert set(found) == SCALAR_COLUMNS


async def test_existing_empty_table_gets_its_indexes_at_start(tmp_path, caplog):
    store = _store(tmp_path)
    schema = _schema(DIM, None)
    lance.write_dataset(schema.empty_table(), store.uri, schema=schema, mode="create")
    assert _indexes(store.uri) == {}
    with caplog.at_level(logging.WARNING):
        await store.ensure_ready()
    assert set(_indexes(store.uri)) == SCALAR_COLUMNS
    assert not [r for r in caplog.records if r.levelno >= logging.WARNING]


# --- AC-11: the small-table rule -----------------------------------------------


def _pq(path, **kwargs: Any) -> Settings:
    # 2 partitions, 256 PQ codes (8 bits): 256 rows with a vector are needed.
    return _settings(
        path,
        lance_vector_index_type="IVF_PQ",
        lance_vector_index_partitions=2,
        lance_vector_index_num_bits=8,
        **kwargs,
    )


def test_rows_needed_is_the_larger_of_partitions_and_pq_codes(tmp_path):
    store = _store(tmp_path, vector_index_type="IVF_PQ", vector_index_partitions=2)
    assert lance_build.vector_rows_needed(store, 10) == 256
    store.vector_index_num_bits = 4
    assert lance_build.vector_rows_needed(store, 10) == 16
    store.vector_index_partitions = 32
    assert lance_build.vector_rows_needed(store, 10) == 32
    store.vector_index_type = "IVF_FLAT"
    store.vector_index_partitions = 3
    assert lance_build.vector_rows_needed(store, 10) == 3


def test_small_table_skips_the_vector_index(tmp_path, monkeypatch, caplog):
    store = _bare_table(tmp_path, 255, without_dense=10)
    with caplog.at_level(logging.WARNING):
        result = _invoke(monkeypatch, lambda: _pq(tmp_path))
    assert result.exit_code == 0, result.output
    found = _indexes(store.uri)
    assert set(found) == SCALAR_COLUMNS
    skipped = [r.getMessage() for r in caplog.records if "skipped" in r.getMessage()]
    assert len(skipped) == 1
    assert "255 rows with a dense vector" in skipped[0]
    assert "needs 256" in skipped[0]

    result = _invoke(monkeypatch, lambda: _pq(tmp_path), "--only", "vector")
    assert result.exit_code == 1
    assert "Vector index skipped" in result.output
    assert "dense" not in _indexes(store.uri)


def test_table_at_the_threshold_builds_the_vector_index(tmp_path, monkeypatch):
    store = _bare_table(tmp_path, 256, without_dense=4)
    result = _invoke(monkeypatch, lambda: _pq(tmp_path), "--only", "vector")
    assert result.exit_code == 0, result.output
    assert _indexes(store.uri)["dense"]


# --- AC-5: commit conflicts ----------------------------------------------------


def test_one_conflict_is_retried(tmp_path, monkeypatch):
    store = _bare_table(tmp_path, 64)
    original = LanceVectorStore.build_vector_index
    calls: list[int] = []

    def flaky(self: LanceVectorStore) -> None:
        calls.append(1)
        if len(calls) == 1:
            raise CommitConflictError("conflict with a concurrent commit")
        original(self)

    monkeypatch.setattr(LanceVectorStore, "build_vector_index", flaky)
    result = _invoke(monkeypatch, lambda: _settings(tmp_path), "--only", "vector")
    assert result.exit_code == 0, result.output
    assert len(calls) == 2
    assert "dense" in _indexes(store.uri)


def test_too_many_writers_is_retried(tmp_path, monkeypatch):
    store = _bare_table(tmp_path, 64)
    original = LanceVectorStore.build_vector_index
    calls: list[int] = []

    def flaky(self: LanceVectorStore) -> None:
        calls.append(1)
        if len(calls) == 1:
            raise OSError("Too many concurrent writers. Attempted 5 times.")
        original(self)

    monkeypatch.setattr(LanceVectorStore, "build_vector_index", flaky)
    result = _invoke(monkeypatch, lambda: _settings(tmp_path), "--only", "vector")
    assert result.exit_code == 0, result.output
    assert len(calls) == 2
    assert "dense" in _indexes(store.uri)


def test_non_retryable_conflict_exits_1_without_a_repeat(tmp_path, monkeypatch):
    _bare_table(tmp_path, 64)
    calls: list[int] = []

    def lost(self: LanceVectorStore) -> None:
        calls.append(1)
        raise CommitConflictError("incompatible", retryable=False)

    monkeypatch.setattr(LanceVectorStore, "build_vector_index", lost)
    result = _invoke(monkeypatch, lambda: _settings(tmp_path), "--only", "vector")
    assert result.exit_code == 1
    assert len(calls) == 1
    assert "lost to a concurrent change" in result.output


def test_conflict_on_every_attempt_exits_1_and_keeps_writes(tmp_path, monkeypatch):
    _bare_table(tmp_path, 64)
    writer = _store(tmp_path)
    calls: list[int] = []

    def conflicted(self: LanceVectorStore) -> None:
        calls.append(1)
        # A second store commits a write while the build runs.
        asyncio.run(writer.upsert_chunks([_chunk(1000 + len(calls))]))
        raise OSError("Retryable commit conflict for version 5: a concurrent rewrite")

    monkeypatch.setattr(LanceVectorStore, "build_vector_index", conflicted)
    result = _invoke(monkeypatch, lambda: _settings(tmp_path), "--only", "vector")
    assert result.exit_code == 1
    assert len(calls) == lance_build.VECTOR_ATTEMPTS == 3
    assert "lost to a concurrent change" in result.output
    ds = lance.dataset(writer.uri)
    assert ds.count_rows() == 64 + 3
    ids = set(ds.to_table(columns=["id"]).column("id").to_pylist())
    assert len(ids) == 67


# --- AC-4: a build beside a running store --------------------------------------


async def test_build_beside_a_searching_and_writing_store(tmp_path, monkeypatch):
    await asyncio.to_thread(_bare_table, tmp_path, 64)
    builder = lance_build.open_table(_settings(tmp_path))
    server = _store(tmp_path, exact_scan_max_rows=10)
    started, wrote = threading.Event(), threading.Event()
    start_version: list[int] = []
    original_create = lance.LanceDataset.create_index

    def slow_create(self, column, *args, **kwargs):
        if column == "dense":
            start_version.append(self.version)
            started.set()
            assert wrote.wait(30), "no upsert reached the table during the build"
        return original_create(self, column, *args, **kwargs)

    monkeypatch.setattr(lance.LanceDataset, "create_index", slow_create)
    seen: list[dict] = []
    original_to_table = lance.LanceDataset.to_table

    def to_table(self, *args, **kwargs):
        if kwargs.get("nearest") is not None:
            seen.append(dict(kwargs["nearest"]))
        return original_to_table(self, *args, **kwargs)

    monkeypatch.setattr(lance.LanceDataset, "to_table", to_table)

    errors: list[BaseException] = []
    thread = threading.Thread(
        target=lambda: _capture(errors, lance_build.build_vector, builder)
    )
    thread.start()
    written = list(range(64))
    next_id = 100
    search_errors: list[BaseException] = []
    while thread.is_alive():
        # Read the flag before the upsert: only an upsert that began after the
        # build read its start version may release it, so that write commits
        # after ``start_version``.
        build_had_started = started.is_set()
        await server.upsert_chunks([_chunk(next_id)])
        written.append(next_id)
        next_id += 1
        if build_had_started:
            wrote.set()
        try:
            await server.search_dense(_vector(next_id), SearchRequest(limit=3))
        except Exception as exc:  # noqa: BLE001 -- asserted below
            search_errors.append(exc)
        await asyncio.sleep(0)
    thread.join()
    assert not errors
    assert not search_errors

    ds = lance.dataset(server.uri)
    index_version = next(
        v["version"]
        for v in ds.versions()
        if any(
            i.field_names == ["dense"]
            for i in lance.dataset(server.uri, version=v["version"]).describe_indices()
        )
    )
    # At least one upsert committed between the build's start and its commit.
    assert index_version - start_version[0] >= 2
    assert any(i.field_names == ["dense"] for i in ds.describe_indices())

    for i in written:
        hits = await server.search_dense(_vector(i), SearchRequest(limit=3))
        assert i in [h.id for h in hits.hits]
    # The next search of the same store uses the new index, unopened again.
    seen.clear()
    await server.search_dense(_vector(1), SearchRequest(limit=3))
    assert seen[-1]["use_index"] is True


def _capture(errors: list[BaseException], fn, *args: Any) -> None:
    try:
        fn(*args)
    except BaseException as exc:  # noqa: BLE001 -- asserted by the test
        errors.append(exc)
