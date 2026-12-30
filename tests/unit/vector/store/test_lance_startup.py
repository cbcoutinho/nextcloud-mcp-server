"""Lance store start on object storage (ADR-047): probe, missing table,
existing-table checks, shared session and bounded reads."""

from __future__ import annotations

import asyncio
import threading
from typing import Any

import lance
import pytest
from hypothesis import given, settings
from hypothesis import strategies as st

from nextcloud_mcp_server.lance_settings import (
    DEFAULT_INDEX_CACHE_SIZE_BYTES,
    DEFAULT_METADATA_CACHE_SIZE_BYTES,
)
from nextcloud_mcp_server.vector.store import (
    ChunkRecord,
    Eq,
    PayloadUpdate,
    SearchRequest,
    SparseVector,
)
from nextcloud_mcp_server.vector.store.lance import probe as probe_mod
from nextcloud_mcp_server.vector.store.lance.keyword import Bm25Params
from nextcloud_mcp_server.vector.store.lance.store import (
    COMMIT_METHOD_KEY,
    CommitMethodMismatch,
    DimensionMismatch,
    LanceVectorStore,
    is_dataset_not_found,
)

pytestmark = pytest.mark.unit

DIM = 4
PARAMS = Bm25Params(k=1.2, b=0.75, avg_len=256.0)


def _store(path, **kwargs) -> LanceVectorStore:
    kwargs.setdefault("bm25_params", PARAMS)
    kwargs.setdefault("dense_dimension", DIM)
    return LanceVectorStore(str(path), "chunks", **kwargs)


def _chunk(i: int) -> ChunkRecord:
    return ChunkRecord(
        id=i,
        payload={"doc_id": str(i), "excerpt": f"text {i}", "file_path": f"/n{i}.md"},
        dense=(1.0, float(i), 0.0, 0.0),
        sparse=SparseVector((i,), (1.0,)),
    )


# --- probe against a fake storage (AC-2) -----------------------------------------


class _ClientError(Exception):
    def __init__(self, status: int) -> None:
        super().__init__(f"HTTP {status}")
        self.response = {"ResponseMetadata": {"HTTPStatusCode": status}}


class FakeS3:
    """Answers the two creates as scripted; records every call."""

    def __init__(self, first: Any = None, second: Any = None) -> None:
        self.answers = [first, second]
        self.puts: list[str] = []
        self.deletes: list[str] = []
        self.objects = {"index/other-object"}

    def put_object(self, **kwargs: Any) -> None:
        assert kwargs["IfNoneMatch"] == "*"
        self.puts.append(kwargs["Key"])
        answer = self.answers[len(self.puts) - 1]
        if isinstance(answer, BaseException):
            raise answer
        self.objects.add(kwargs["Key"])

    def delete_object(self, **kwargs: Any) -> None:
        self.deletes.append(kwargs["Key"])
        self.objects.discard(kwargs["Key"])


URI = "s3://bucket/index/chunks.lance"


def test_refused_second_create_means_conditional():
    client = FakeS3(second=_ClientError(412))
    assert probe_mod.probe(URI, client) is probe_mod.ProbeOutcome.HONOURS
    assert client.puts[0] == client.puts[1]
    assert client.puts[0].startswith("index/chunks.lance/_probe/")


@pytest.mark.parametrize(
    ("client", "outcome"),
    [
        (FakeS3(), probe_mod.ProbeOutcome.IGNORES),
        (FakeS3(first=_ClientError(501)), probe_mod.ProbeOutcome.NOT_SUPPORTED),
        (FakeS3(second=_ClientError(501)), probe_mod.ProbeOutcome.NOT_SUPPORTED),
    ],
)
def test_ignored_or_unsupported_condition_stops_startup(client, outcome):
    with pytest.raises(probe_mod.ProbeFailed) as exc:
        probe_mod.probe(URI, client)
    assert exc.value.outcome is outcome
    assert "not available yet" not in str(exc.value)
    assert "LANCE_COMMIT=postgres" in str(exc.value)


@pytest.mark.parametrize(
    "error",
    [TimeoutError("timed out"), _ClientError(409), _ClientError(503), OSError("net")],
)
@pytest.mark.parametrize("on_second", [False, True])
def test_unclear_answers_stop_startup(error, on_second):
    client = FakeS3(**{"second" if on_second else "first": error})
    with pytest.raises(probe_mod.ProbeFailed) as exc:
        probe_mod.probe(URI, client)
    assert exc.value.outcome is probe_mod.ProbeOutcome.UNCLEAR


@given(st.sampled_from([None, _ClientError(412), _ClientError(503)]))
@settings(max_examples=10, deadline=None)
def test_probe_deletes_only_its_own_key(second):
    client = FakeS3(second=second)
    try:
        probe_mod.probe(URI, client)
    except probe_mod.ProbeFailed:
        pass
    assert client.deletes == [client.puts[0]]
    assert client.objects == {"index/other-object"}


def test_failed_clean_up_does_not_stop_startup(monkeypatch):
    logged: list[str] = []
    monkeypatch.setattr(
        probe_mod.logger, "warning", lambda msg, *a, **k: logged.append(msg)
    )
    client = FakeS3(second=_ClientError(412))

    def broken(**_kwargs: Any) -> None:
        raise OSError("gone")

    client.delete_object = broken  # type: ignore[method-assign]
    assert probe_mod.probe(URI, client) is probe_mod.ProbeOutcome.HONOURS
    assert any("clean-up" in m for m in logged)


def _failing_probe() -> object:
    raise probe_mod.ProbeFailed(probe_mod.ProbeOutcome.UNCLEAR, "HTTP 503")


@pytest.mark.parametrize("mode", ["auto", "conditional"])
async def test_failed_probe_creates_no_table(tmp_path, mode):
    store = _store(tmp_path, commit_mode=mode, probe=_failing_probe)
    with pytest.raises(probe_mod.ProbeFailed):
        await store.ensure_ready()
    assert not (tmp_path / "chunks.lance").exists()


# --- commit method of an existing table (AC-3) -----------------------------------


async def test_auto_on_existing_conditional_table_runs_no_probe(tmp_path):
    await _store(tmp_path).ensure_ready()
    calls: list[int] = []
    store = _store(tmp_path, commit_mode="auto", probe=lambda: calls.append(1))
    await store.ensure_ready()
    await store.upsert_chunks([_chunk(1)])
    assert calls == []
    assert await store.count() == 1


async def test_conditional_mode_always_probes(tmp_path):
    await _store(tmp_path).ensure_ready()
    calls: list[int] = []
    store = _store(tmp_path, commit_mode="conditional", probe=lambda: calls.append(1))
    await store.ensure_ready()
    assert calls == [1]


async def test_table_with_another_method_still_refuses_writes(tmp_path):
    await _store(tmp_path).ensure_ready()
    ds = lance.dataset(str(tmp_path / "chunks.lance"))
    meta = {k.decode(): v.decode() for k, v in ds.schema.metadata.items()}
    meta[COMMIT_METHOD_KEY] = "external"
    ds.update_schema_metadata(meta, replace=True)
    store = _store(tmp_path, commit_mode="auto", probe=_failing_probe)
    await store.ensure_ready()  # no probe: the table exists
    with pytest.raises(CommitMethodMismatch):
        await store.upsert_chunks([_chunk(1)])


# --- missing table only on a clear "not found" (AC-4) ----------------------------


def test_lance_not_found_is_recognised(tmp_path):
    with pytest.raises(ValueError) as exc:
        lance.dataset(str(tmp_path / "missing.lance"))
    assert is_dataset_not_found(exc.value)


@pytest.mark.parametrize(
    "error",
    [
        PermissionError("access denied"),
        OSError("connection reset by peer"),
        RuntimeError("unexpected manifest"),
        ValueError("Invalid user input: bad manifest"),
    ],
)
async def test_open_errors_propagate_and_create_nothing(tmp_path, monkeypatch, error):
    store = _store(tmp_path)
    created: list[str] = []

    def failing(*_args: Any, **_kwargs: Any) -> None:
        raise error

    monkeypatch.setattr(lance, "dataset", failing)
    monkeypatch.setattr(lance, "write_dataset", lambda *a, **k: created.append("x"))
    with pytest.raises(type(error)):
        await store.ensure_ready()
    assert created == []
    assert not is_dataset_not_found(error)


# --- concurrent creation (AC-5) ---------------------------------------------------


def test_two_stores_creating_the_same_table_share_it(tmp_path):
    stores = [_store(tmp_path), _store(tmp_path)]
    barrier = threading.Barrier(2)
    errors: list[BaseException] = []

    def start(store: LanceVectorStore) -> None:
        barrier.wait()
        try:
            store._ensure_ready()
        except BaseException as exc:  # noqa: BLE001
            errors.append(exc)

    threads = [threading.Thread(target=start, args=(s,)) for s in stores]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    assert errors == []
    ds = lance.dataset(stores[0].uri)
    # Version 1 is the creation; neither creation replaced the other.
    first = lance.dataset(stores[0].uri, version=1)
    assert first.schema.metadata[COMMIT_METHOD_KEY.encode()] == b"conditional"
    assert ds.count_rows() == 0


async def test_concurrent_creation_keeps_both_writes(tmp_path):
    a, b = _store(tmp_path), _store(tmp_path)
    await a.ensure_ready()
    await a.upsert_chunks([_chunk(1)])
    await b.ensure_ready()  # the table exists: opened, never overwritten
    await b.upsert_chunks([_chunk(2)])
    assert await a.count() == 2


# --- width checks (AC-6) ----------------------------------------------------------


async def test_dense_width_mismatch_names_both_sizes(tmp_path):
    await _store(tmp_path).ensure_ready()
    with pytest.raises(DimensionMismatch) as exc:
        await _store(tmp_path, dense_dimension=8).ensure_ready()
    assert "4" in str(exc.value)
    assert "8" in str(exc.value)
    assert "dense" in str(exc.value)


async def test_image_width_mismatch_names_both_sizes(tmp_path):
    await _store(tmp_path, image_dimension=3).ensure_ready()
    with pytest.raises(DimensionMismatch) as exc:
        await _store(tmp_path, image_dimension=5).ensure_ready()
    assert "3" in str(exc.value)
    assert "5" in str(exc.value)
    assert "image" in str(exc.value)


# --- missing indexes created at start (AC-7) -------------------------------------


def _indexed(uri: str) -> dict[str, str]:
    return {
        idx.field_names[0]: str(idx.index_type)
        for idx in lance.dataset(uri).describe_indices()
    }


async def test_missing_indexes_are_created_and_existing_kept(tmp_path):
    store = _store(tmp_path)
    await store.ensure_ready()
    before = _indexed(store.uri)
    ds = lance.dataset(store.uri)
    names = {i.name: i.field_names[0] for i in ds.describe_indices()}
    for name, field in names.items():
        if field in ("excerpt", "doc_id"):
            ds.drop_index(name)
    kept = {
        i.name for i in lance.dataset(store.uri).describe_indices()
    }  # untouched by ensure_ready
    assert "excerpt" not in _indexed(store.uri)

    await _store(tmp_path).ensure_ready()
    after = _indexed(store.uri)
    assert after == before
    assert kept <= {i.name for i in lance.dataset(store.uri).describe_indices()}
    assert "dense" not in after


# --- one shared session (AC-15, AC-29) -------------------------------------------


async def test_reads_share_one_session_and_see_other_writers(tmp_path, monkeypatch):
    reader = _store(tmp_path)
    await reader.ensure_ready()
    sessions: list[Any] = []
    original = lance.dataset

    def spy(*args: Any, **kwargs: Any) -> Any:
        sessions.append(kwargs.get("session"))
        return original(*args, **kwargs)

    monkeypatch.setattr(lance, "dataset", spy)
    assert await reader.count() == 0
    await _store(tmp_path).upsert_chunks([_chunk(1)])  # another instance
    assert await reader.count() == 1
    assert [c.id for c in await reader.get_chunks([1])] == [1]
    mine = [s for s in sessions if s is reader.session]
    assert len(mine) >= 3


def test_session_gets_the_cache_settings(tmp_path, monkeypatch):
    seen: dict[str, Any] = {}

    class FakeSession:
        def __init__(self, **kwargs: Any) -> None:
            seen.update(kwargs)

    monkeypatch.setattr(lance, "Session", FakeSession)
    _store(tmp_path, index_cache_size_bytes=111, metadata_cache_size_bytes=22)
    assert seen == {"index_cache_size_bytes": 111, "metadata_cache_size_bytes": 22}
    _store(tmp_path)
    assert seen["index_cache_size_bytes"] == DEFAULT_INDEX_CACHE_SIZE_BYTES
    assert seen["metadata_cache_size_bytes"] == DEFAULT_METADATA_CACHE_SIZE_BYTES
    assert DEFAULT_INDEX_CACHE_SIZE_BYTES < 6 * 1024**3 // 8
    assert DEFAULT_METADATA_CACHE_SIZE_BYTES < 1024**3 // 8


# --- bounded list_chunks (AC-17) -------------------------------------------------


@given(limit=st.integers(1, 7))
@settings(max_examples=5, deadline=None)
def test_list_asks_lance_for_limit_plus_one_rows(tmp_path_factory, limit):
    import anyio  # noqa: PLC0415

    path = tmp_path_factory.mktemp("list")
    store = _store(path)
    asked: list[dict[str, Any]] = []
    original = lance.LanceDataset.scanner

    def scanner(self, *args: Any, **kwargs: Any) -> Any:
        asked.append(kwargs)
        return original(self, *args, **kwargs)

    async def run() -> list[list[Any]]:
        await store.ensure_ready()
        await store.upsert_chunks([_chunk(i) for i in (5, 3, 9, 1, 7, 2, 8, 4)])
        pages, cursor = [], None
        lance.LanceDataset.scanner = scanner  # type: ignore[method-assign]
        try:
            while True:
                page = await store.list_chunks(
                    filter=None,
                    cursor=cursor,
                    limit=limit,
                )
                pages.append([c.id for c in page.chunks])
                cursor = page.next_cursor
                if cursor is None:
                    return pages
        finally:
            lance.LanceDataset.scanner = original  # type: ignore[method-assign]

    pages = anyio.run(run)
    assert [i for p in pages for i in p] == [1, 2, 3, 4, 5, 7, 8, 9]
    assert all(len(p) <= limit for p in pages)
    listed = [k for k in asked if k.get("order_by") is not None]
    assert listed
    assert all(k["limit"] == limit + 1 for k in listed)
    assert all(k["order_by"] == ["id"] for k in listed)


# --- index preload with a time limit (AC-16, AC-30) ------------------------------


async def test_preload_warms_the_full_text_indexes(tmp_path, monkeypatch):
    store = _store(tmp_path)
    await store.ensure_ready()
    warmed: list[tuple[str, bool]] = []
    original = lance.LanceDataset.prewarm_index

    def spy(self, name, *, with_position=False, **kwargs):
        warmed.append((name, with_position))
        return original(self, name, with_position=with_position, **kwargs)

    monkeypatch.setattr(lance.LanceDataset, "prewarm_index", spy)
    assert store.preload_done is False
    await store.preload(30)
    assert store.preload_state == "done"
    fields = {
        i.name: i.field_names[0] for i in lance.dataset(store.uri).describe_indices()
    }
    warmed_fields = {fields[name]: pos for name, pos in warmed}
    assert warmed_fields == {"excerpt": True, "keyword": False, "file_path": False}


async def test_preload_warms_the_vector_index_when_one_exists(tmp_path, monkeypatch):
    store = _store(tmp_path, vector_index_type="IVF_FLAT", vector_index_partitions=2)
    await store.ensure_ready()
    await store.upsert_chunks([_chunk(i) for i in range(64)])
    await asyncio.to_thread(store.build_vector_index)
    warmed: list[str] = []

    def spy(self, name, **_kwargs):
        warmed.append(name)

    monkeypatch.setattr(lance.LanceDataset, "prewarm_index", spy)
    await store.preload(30)
    assert store.preload_state == "done"
    fields = {
        i.name: i.field_names[0] for i in lance.dataset(store.uri).describe_indices()
    }
    assert "dense" in {fields[name] for name in warmed}


async def test_preload_error_leaves_the_store_ready(tmp_path, monkeypatch):
    store = _store(tmp_path)
    await store.ensure_ready()

    def boom(self, *_a, **_k):
        raise OSError("storage gone")

    monkeypatch.setattr(lance.LanceDataset, "prewarm_index", boom)
    await store.preload(30)
    assert store.preload_state == "failed"
    assert store.preload_done
    await store.upsert_chunks([_chunk(1)])
    assert await store.count() == 1


async def test_hanging_preload_times_out_and_search_answers(tmp_path, monkeypatch):
    store = _store(tmp_path)
    await store.ensure_ready()
    await store.upsert_chunks([_chunk(1)])
    release = threading.Event()
    logged: list[str] = []
    monkeypatch.setattr(
        "nextcloud_mcp_server.vector.store.lance.store.logger.warning",
        lambda msg, *a, **k: logged.append(msg % a if a else msg),
    )
    monkeypatch.setattr(
        lance.LanceDataset, "prewarm_index", lambda self, *a, **k: release.wait(10)
    )
    try:
        await store.preload(0.2)
        assert store.preload_state == "timed_out"
        assert any("LANCE_PRELOAD_TIMEOUT_SECONDS" in m for m in logged)
        hits = await store.search_dense((1.0, 1.0, 0.0, 0.0), SearchRequest(limit=3))
        assert [h.id for h in hits.hits] == [1]
    finally:
        release.set()


# --- store metrics (AC-20) -------------------------------------------------------


def _sample(metric, suffix: str, **labels: str) -> float:
    from prometheus_client import REGISTRY  # noqa: PLC0415

    value = REGISTRY.get_sample_value(metric._name + suffix, labels)
    return value or 0.0


async def test_store_metrics_move_with_exact_labels(tmp_path):
    from nextcloud_mcp_server.observability import metrics  # noqa: PLC0415

    assert metrics.vector_store_commits_total._labelnames == ("store", "result")
    assert metrics.vector_store_commit_duration_seconds._labelnames == ("store",)
    assert metrics.vector_store_search_duration_seconds._labelnames == (
        "store",
        "kind",
    )
    commits = metrics.vector_store_commits_total
    durations = metrics.vector_store_commit_duration_seconds
    searches = metrics.vector_store_search_duration_seconds
    store = _store(tmp_path)
    await store.ensure_ready()

    ok = _sample(commits, "_total", store="lance", result="success")
    timed = _sample(durations, "_count", store="lance")
    await store.upsert_chunks([_chunk(1)])
    assert _sample(commits, "_total", store="lance", result="success") == ok + 1
    assert _sample(durations, "_count", store="lance") == timed + 1

    failed = _sample(commits, "_total", store="lance", result="failed")
    # Checked before it is queued: no commit, so nothing counted.
    with pytest.raises(ValueError):
        await store.update_payloads([PayloadUpdate({"id": "x"}, ids=(1,))])
    assert _sample(commits, "_total", store="lance", result="failed") == failed
    # Fails inside its commit: the dense vector has the wrong size.
    with pytest.raises(Exception):  # noqa: B017
        await store.upsert_chunks(
            [ChunkRecord(id=9, payload={"doc_id": "9"}, dense=(1.0,))]
        )
    assert _sample(commits, "_total", store="lance", result="failed") == failed + 1

    request = SearchRequest(limit=3)
    calls = {
        "dense": store.search_dense((1.0, 1.0, 0.0, 0.0), request),
        "keyword": store.search_keyword(SparseVector((1,), (1.0,)), request),
        "hybrid": store.search_hybrid(
            request, dense=(1.0, 1.0, 0.0, 0.0), sparse=SparseVector((1,), (1.0,))
        ),
        "exact": store.search_exact("text", request),
    }
    for kind, call in calls.items():
        before = _sample(searches, "_count", store="lance", kind=kind)
        await call
        assert _sample(searches, "_count", store="lance", kind=kind) == before + 1


# --- full-text node under the top-level And (AC-31) ------------------------------


async def test_phrase_under_and_runs_as_one_full_text_query(tmp_path, monkeypatch):
    from nextcloud_mcp_server.vector.store import And, Phrase  # noqa: PLC0415

    store = _store(tmp_path)
    await store.ensure_ready()
    await store.upsert_chunks(
        [
            ChunkRecord(
                i,
                {
                    "doc_id": str(i % 3),
                    "excerpt": "red apple pie" if i % 2 else "green pear",
                },
                dense=(1.0, float(i), 0.0, 0.0),
                sparse=SparseVector((i,), (1.0,)),
            )
            for i in range(1, 21)
        ]
    )
    node = And((Eq("doc_id", "1"), Phrase("excerpt", "red apple")))
    scans: list[dict[str, Any]] = []
    original = lance.LanceDataset.scanner

    def spy(self, *args: Any, **kwargs: Any) -> Any:
        scans.append(kwargs)
        return original(self, *args, **kwargs)

    monkeypatch.setattr(lance.LanceDataset, "scanner", spy)
    page = await store.list_chunks(node, limit=50)
    assert len(scans) == 1
    assert scans[0]["full_text_query"] is not None
    assert scans[0]["filter"] == "`doc_id` IN ('\"1\"')"
    # Rows only: no _score column, so Lance logs no deprecation warning.
    assert scans[0]["disable_scoring_autoprojection"] is True
    monkeypatch.setattr(lance.LanceDataset, "scanner", original)

    # The id-list path: the same phrase under an Or that mixes other nodes.
    from nextcloud_mcp_server.vector.store import Or  # noqa: PLC0415

    nested = And(
        (Eq("doc_id", "1"), Or((Phrase("excerpt", "red apple"), Eq("doc_id", "x"))))
    )
    via_ids = await store.list_chunks(nested, limit=50)
    assert [c.id for c in page.chunks] == [c.id for c in via_ids.chunks]
    assert [c.id for c in page.chunks] == [1, 7, 13, 19]


async def test_search_exact_or_runs_as_one_boolean_query(tmp_path, monkeypatch):
    """search_exact's phrase-or-path match builds no id list; same pages."""
    from nextcloud_mcp_server.vector.store import (  # noqa: PLC0415
        And,
        Or,
        Phrase,
        TextMatch,
    )

    store = _store(tmp_path)
    await store.ensure_ready()
    rows = [
        ChunkRecord(
            i,
            {
                "doc_id": str(i % 3),
                "excerpt": "red apple pie" if i % 4 == 1 else "green pear",
                "file_path": "/notes/red apple.md" if i % 5 == 0 else f"/n{i}.md",
            },
            dense=(1.0, float(i), 0.0, 0.0),
            sparse=SparseVector((i,), (1.0,)),
        )
        for i in range(1, 61)
    ]
    await store.upsert_chunks(rows[:40])
    await asyncio.to_thread(
        lambda: lance.dataset(store.uri).optimize.optimize_indices()
    )
    await store.upsert_chunks(rows[40:])  # rows the index has not seen

    async def pages(node, limit=3):
        out, cursor = [], None
        while True:
            page = await store.list_chunks(node, cursor=cursor, limit=limit)
            out.append([c.id for c in page.chunks])
            cursor = page.next_cursor
            if cursor is None:
                return out

    match = Or((Phrase("excerpt", "red apple"), TextMatch("file_path", "red apple")))
    # The id-list path: the same match with a never-true child mixed in.
    mixed = Or((*match.children, Eq("doc_id", "none")))
    for extra in (None, Eq("doc_id", "1")):
        node = match if extra is None else And((extra, match))
        slow = mixed if extra is None else And((extra, mixed))
        expected = await pages(slow)

        def no_ids(*_a, **_k):
            raise AssertionError("id list built")

        monkeypatch.setattr(store, "_fts_ids", no_ids)
        got = await pages(node)
        monkeypatch.undo()
        assert got == expected
        flat = [i for p in got for i in p]
        want = sorted(
            r.id
            for r in rows
            if (extra is None or r.payload["doc_id"] == "1")
            and (
                "red apple" in r.payload["excerpt"]
                or "red apple" in r.payload["file_path"]
            )
        )
        assert flat == want and want

    request = SearchRequest(limit=2)
    first = await store.search_exact("red apple", request)
    assert len(first.chunks) == 2 and first.next_cursor is not None
