"""Key-index refresh during imports (ADR-047 §11): the write-path BTREEs."""

from __future__ import annotations

import asyncio
from typing import Any

import pytest
from lance.commit import CommitConflictError

from nextcloud_mcp_server.migrations import upgrade_database
from nextcloud_mcp_server.observability.metrics import (
    vector_store_key_index_refresh_seconds,
    vector_store_key_index_refresh_total,
)
from nextcloud_mcp_server.vector import payload_keys
from nextcloud_mcp_server.vector.dead_letter import dead_letter_selection
from nextcloud_mcp_server.vector.placeholder import _placeholder_selection
from nextcloud_mcp_server.vector.processor import cleanup_selection
from nextcloud_mcp_server.vector.store import AnyOf
from nextcloud_mcp_server.vector.store.lance import maintenance as m
from nextcloud_mcp_server.vector.store.lance.store import filter_fields
from tests.unit.vector.store.test_lance_upkeep import (
    KEY,
    Clock,
    _chunk,
    _indexed_table,
    _settings,
)

pytestmark = pytest.mark.unit


@pytest.fixture
def clock() -> Clock:
    return Clock()


@pytest.fixture
def db(tmp_path, clock) -> m.MaintenanceDB:
    url = f"sqlite+aiosqlite:///{tmp_path / 'server.db'}"
    upgrade_database(url, "head")
    return m.MaintenanceDB(url, clock)


def _refreshes(result: str) -> float:
    return vector_store_key_index_refresh_total.labels(
        store=m.STORE_LABEL, result=result
    )._value.get()


def _observed() -> float:
    for metric in vector_store_key_index_refresh_seconds.collect():
        for sample in metric.samples:
            if (
                sample.name.endswith("_count")
                and sample.labels.get("store") == m.STORE_LABEL
            ):
                return sample.value
    return 0.0


def _no_sleep(_seconds: float) -> None:
    return None


class _Doc:
    doc_id = "d1"
    doc_type = "file"
    user_id = "u1"


# --- which indexes (Requirement 1, AC-4) -----------------------------------


def test_write_path_columns_cover_every_delete_predicate():
    doc = _Doc()
    predicates = [
        cleanup_selection(doc, kept_chunks=3, drop_image=True, clear_marker=True),
        _placeholder_selection(doc.doc_id, doc.doc_type, doc.user_id),
        dead_letter_selection(doc.doc_id, doc.doc_type),
        AnyOf("doc_id", ("d1", "d2")),  # ``delete_documents``
    ]
    columns = {"id"}
    for predicate in predicates:
        assert predicate is not None
        columns |= filter_fields(predicate)
    assert payload_keys.VECTOR_KIND in columns
    assert columns <= set(m.WRITE_PATH_INDEX_COLUMNS)


def test_write_path_indexes_found_by_column_without_text_or_list(tmp_path):
    store = _indexed_table(tmp_path / "t", [2])
    names = m.write_path_index_names(store._ds())
    by_name = {i.name: i for i in store._ds().describe_indices()}
    assert names
    for name in names:
        assert by_name[name].index_type == "BTree"
        assert by_name[name].field_names[0] in m.WRITE_PATH_INDEX_COLUMNS
    assert "keyword_idx" not in names


def test_column_without_an_index_is_skipped(monkeypatch, caplog):
    class _Index:
        def __init__(self, name: str, column: str, kind: str) -> None:
            self.name = name
            self.field_names = [column]
            self.index_type = kind

    class _Ds:
        def describe_indices(self) -> list[Any]:
            return [
                _Index("by_id", "id", "BTree"),
                _Index("text", "doc_id", "Inverted"),
            ]

    with caplog.at_level("DEBUG", logger=m.logger.name):
        assert m.write_path_index_names(_Ds()) == ["by_id"]
    assert any("doc_type" in r.getMessage() for r in caplog.records)


# --- what runs (Requirement 2, AC-7) ----------------------------------------


def test_refresh_updates_only_the_write_path_btrees(tmp_path, db):
    store = _indexed_table(tmp_path / "t", [3] * 6)
    before = {i.name: i for i in store._ds().describe_indices()}
    assert m.key_index_unindexed_rows(store._ds()) == 18
    assert m.key_index_refresh(store, db, KEY, sleep=_no_sleep) is m.UpkeepResult.DONE
    names = set(m.write_path_index_names(store._ds()))
    after = {i.name: i for i in store._ds().describe_indices()}
    assert m.key_index_unindexed_rows(store._ds()) == 0
    for name, index in after.items():
        if name in names:
            assert index.num_rows_indexed == 18
            assert len(index.segments) == 1
        else:
            # Full-text, LABEL_LIST, other BTREEs and vector indexes keep
            # their coverage.
            assert index.num_rows_indexed == before[name].num_rows_indexed
    # A second refresh keeps one segment per refreshed BTREE.
    asyncio.run(store.upsert_chunks([_chunk(100 + i) for i in range(3)]))
    assert m.key_index_refresh(store, db, KEY, sleep=_no_sleep) is m.UpkeepResult.DONE
    for index in store._ds().describe_indices():
        if index.name in names:
            assert len(index.segments) == 1
            assert index.num_rows_indexed == 21
    assert store._ds().count_rows() == 21
    assert db.last_success(KEY) is None  # no maintenance success recorded


# --- the claim (Requirement 5, AC-6) ----------------------------------------


def test_refresh_holds_an_upkeep_claim_that_maintain_waits_for(
    tmp_path, db, monkeypatch
):
    store = _indexed_table(tmp_path / "t", [2])
    seen: list[str | None] = []
    waits: list[float] = []

    def refresh(s: Any) -> int:
        seen.append(db.claim_owner(KEY))
        # ``maintain()``'s claim step polls (waits) instead of skipping.
        assert not m._take_claim_after_upkeep(db, KEY, "maintain", waits.append)
        return 0

    monkeypatch.setattr(m, "refresh_key_indexes", refresh)
    assert m.key_index_refresh(store, db, KEY) is m.UpkeepResult.DONE
    assert seen[0] is not None and seen[0].startswith(m.UPKEEP_OWNER_PREFIX)
    assert waits and waits[0] == m.CLAIM_POLL_SECONDS
    assert db.claim_owner(KEY) is None  # released


def test_refresh_skips_while_maintain_holds_the_claim(tmp_path, db, monkeypatch):
    store = _indexed_table(tmp_path / "t", [2])
    monkeypatch.setattr(m, "refresh_key_indexes", lambda s: pytest.fail("ran"))
    assert db.take_claim(KEY, "maintainrun")
    skipped = _refreshes("skipped")
    assert m.key_index_refresh(store, db, KEY) is m.UpkeepResult.SKIPPED
    assert _refreshes("skipped") == skipped + 1
    assert db.claim_owner(KEY) == "maintainrun"


# --- conflicts and metrics (Requirements 5 and 8, AC-8) ---------------------


def test_conflict_is_tried_once_more_then_counted(tmp_path, db, monkeypatch):
    store = _indexed_table(tmp_path / "t", [2])
    calls: list[int] = []

    def conflict(s: Any) -> int:
        calls.append(1)
        raise CommitConflictError("preempted by Rewrite")

    monkeypatch.setattr(m, "refresh_key_indexes", conflict)
    before, observed = _refreshes("conflict"), _observed()
    assert m.key_index_refresh(store, db, KEY, sleep=_no_sleep) is (
        m.UpkeepResult.CONFLICT
    )
    assert len(calls) == m.KEY_INDEX_ATTEMPTS == 2
    assert _refreshes("conflict") == before + 1
    assert _observed() == observed + 1
    assert db.claim_owner(KEY) is None


def test_conflict_then_success_is_done(tmp_path, db, monkeypatch):
    store = _indexed_table(tmp_path / "t", [2])
    calls: list[int] = []

    def once(s: Any) -> int:
        calls.append(1)
        if len(calls) == 1:
            raise CommitConflictError("preempted")
        return 2

    monkeypatch.setattr(m, "refresh_key_indexes", once)
    done, observed = _refreshes("done"), _observed()
    assert m.key_index_refresh(store, db, KEY, sleep=_no_sleep) is m.UpkeepResult.DONE
    assert _refreshes("done") == done + 1
    assert _observed() == observed + 1


def test_other_error_is_failed_and_never_raises(tmp_path, db, monkeypatch):
    store = _indexed_table(tmp_path / "t", [2])

    def boom(s: Any) -> int:
        raise OSError("disk")

    monkeypatch.setattr(m, "refresh_key_indexes", boom)
    failed = _refreshes("failed")
    assert m.key_index_refresh(store, db, KEY) is m.UpkeepResult.FAILED
    assert _refreshes("failed") == failed + 1


def test_refresh_log_line_has_rows_and_seconds_only(tmp_path, db, caplog):
    store = _indexed_table(tmp_path / "t", [4])
    with caplog.at_level("INFO", logger=m.logger.name):
        m.key_index_refresh(store, db, KEY)
    lines = [r.getMessage() for r in caplog.records if "key-index" in r.getMessage()]
    assert lines == [lines[0]]
    assert "rows_indexed=4" in lines[0] and "seconds=" in lines[0]
    assert str(tmp_path) not in lines[0]


# --- the runner (Requirements 3 and 4, AC-3, AC-5) --------------------------


class _Store:
    def __init__(self, unindexed: int) -> None:
        self.unindexed = unindexed

    def _ds(self) -> Any:
        return self


def _runner(
    tmp_path, db, clock, log: list[str], upkeep_due: bool = False, **settings: Any
) -> tuple[m.UpkeepRunner, _Store]:
    store = _Store(0)
    defaults: dict[str, Any] = {
        "lance_upkeep_small_fragments": 4,
        "lance_upkeep_unindexed_rows": 0,
        "lance_upkeep_min_interval": "10m",
    }
    s = _settings(tmp_path / "t", **{**defaults, **settings})

    def run(st: Any, **_kw: Any) -> m.UpkeepResult:
        log.append("upkeep")
        return m.UpkeepResult.DONE

    def refresh(st: Any, **kw: Any) -> m.UpkeepResult:
        assert kw["owner"].startswith(m.UPKEEP_OWNER_PREFIX)
        log.append("refresh")
        return m.UpkeepResult.DONE

    runner = m.UpkeepRunner(
        s,
        db,
        KEY,
        open_store=lambda: store,
        clock=clock,
        run=run,
        refresh=refresh,
        parse_gate=False,
    )
    return runner, store


@pytest.fixture
def fake_state(monkeypatch):
    due = {"small": 0}
    monkeypatch.setattr(
        m,
        "table_state",
        lambda ds, small_rows=None: m.TableState(
            fragments=due["small"],
            small_fragments=due["small"],
            live_rows=100,
            unindexed_rows=0,
            large_fragment_ids=(),
        ),
    )
    monkeypatch.setattr(m, "export_table_state", lambda state: None)
    monkeypatch.setattr(m, "key_index_unindexed_rows", lambda ds: ds.unindexed)
    return due


async def test_refresh_starts_at_the_threshold_checked_every_ten_seconds(
    tmp_path, db, clock, fake_state
):
    log: list[str] = []
    runner, store = _runner(tmp_path, db, clock, log)
    assert runner.key_index_rows == 2_000  # the default
    store.unindexed = 1_999
    runner.request()
    assert await runner.step() is None
    assert log == []
    store.unindexed = 2_000
    runner.request()
    assert await runner.step() is None  # under 10 s since the last check
    clock.now += m.KEY_INDEX_CHECK_SECONDS - 1
    assert await runner.step() is None
    clock.now += 1
    assert await runner.step() is m.UpkeepResult.DONE
    assert log == ["refresh"]
    assert await runner.step() is None  # no new request: no new check


async def test_zero_turns_the_refresh_off(tmp_path, db, clock, fake_state):
    log: list[str] = []
    runner, store = _runner(tmp_path, db, clock, log, lance_key_index_unindexed_rows=0)
    store.unindexed = 10**6
    for _ in range(3):
        runner.request()
        clock.now += m.CHECK_SECONDS
        await runner.step()
    assert log == []


async def test_upkeep_goes_first_when_both_are_due(tmp_path, db, clock, fake_state):
    log: list[str] = []
    runner, store = _runner(tmp_path, db, clock, log)
    store.unindexed = 5_000
    fake_state["small"] = 9  # upkeep due too
    runner.request()
    assert await runner.step() is m.UpkeepResult.DONE
    assert log == ["upkeep"]  # the refresh request was dropped
    assert await runner.step() is None
    fake_state["small"] = 0
    clock.now += m.KEY_INDEX_CHECK_SECONDS
    runner.request()
    assert await runner.step() is m.UpkeepResult.DONE
    assert log == ["upkeep", "refresh"]


async def test_requests_during_a_run_are_dropped(tmp_path, db, clock, fake_state):
    log: list[str] = []
    runner, store = _runner(tmp_path, db, clock, log)
    store.unindexed = 5_000

    def refresh(st: Any, **_kw: Any) -> m.UpkeepResult:
        assert runner.running  # never at the same time as an upkeep
        runner.request()
        log.append("refresh")
        return m.UpkeepResult.DONE

    runner.run_refresh = refresh
    runner.request()
    assert await runner.step() is m.UpkeepResult.DONE
    assert not runner.key_requested and not runner.requested


# --- reads stay bounded once the refresh has run (Requirement 7, AC-1) ------


async def _write_reads(store, doc: str) -> tuple[int, int]:
    """The reads of an upsert of existing ids and of a ``cleanup_selection``
    delete of ``doc``, each on the dataset the writer commits to."""
    from tests.unit.vector.store.test_lance_store import (  # noqa: PLC0415
        _doc_chunks,
        _task,
    )

    used: list[Any] = []
    real = store._writable

    def recording():
        ds = real()
        ds.io_stats_incremental()  # reset: count this operation only
        used.append(ds)
        return ds

    store._writable = recording
    try:
        await store.upsert_chunks(_doc_chunks(doc, 4, etag="again"))
        upsert = sum(ds.io_stats_incremental().read_iops for ds in used)
        used.clear()
        await store.delete_where(
            cleanup_selection(_task(doc), kept_chunks=2, drop_image=True)
        )
        delete = sum(ds.io_stats_incremental().read_iops for ds in used)
    finally:
        store._writable = real
    return upsert, delete


async def _grown_store(path, files: int):
    """An indexed base of 50 documents, then ``files`` small commits of new
    documents through the store's writer, which no index covers yet."""
    from tests.unit.vector.store.test_lance_store import (  # noqa: PLC0415
        _doc_chunks,
        _store,
    )

    store = _store(path)
    await store.ensure_ready()
    base = [c for d in range(50) for c in _doc_chunks(f"b{d}", 4)]
    await store.upsert_chunks(base)
    store._ds().optimize.optimize_indices()
    for f in range(files):
        await store.upsert_chunks(_doc_chunks(f"n{f}", 4))
    return store


READ_BOUND = 25  # measured: 8-17 with the refresh; 50-95 at 40 files without


async def test_reads_stay_bounded_once_the_refresh_has_run(tmp_path, db):
    seen = []
    for files in (5, 20, 40):
        store = await _grown_store(tmp_path / f"t{files}", files)
        stale = await _write_reads(store, "b1")
        assert (
            m.key_index_refresh(store, db, KEY, sleep=_no_sleep) is m.UpkeepResult.DONE
        )
        fresh = await _write_reads(store, "b2")
        seen.append((files, stale, fresh))
        assert max(fresh) <= READ_BOUND, seen
    # Without the refresh the reads grow with the unindexed files, past the
    # bound: the same assertion on the stale numbers fails.
    stale_at_40 = seen[-1][1]
    assert min(stale_at_40) > READ_BOUND, seen
    assert seen[-1][1][1] > seen[0][1][1], seen


# --- no write lost under concurrent refreshes (Requirement 6, AC-2) ---------


def _writes():
    """Operations on disjoint documents, so their result does not depend on
    their order: upserts (new and existing ids), a ``cleanup_selection``
    delete, ``delete_chunks`` and payload updates by id and by filter."""
    from nextcloud_mcp_server.vector.store import Eq, PayloadUpdate  # noqa: PLC0415
    from tests.unit.vector.store.test_lance_store import (  # noqa: PLC0415
        _doc_chunks,
        _task,
    )

    return [
        *(lambda s, d=d: s.upsert_chunks(_doc_chunks(f"n{d}", 4)) for d in range(8)),
        *(
            lambda s, d=d: s.upsert_chunks(_doc_chunks(f"b{d}", 4, etag="new"))
            for d in range(4)
        ),
        lambda s: s.delete_where(
            cleanup_selection(_task("b5"), kept_chunks=2, drop_image=True)
        ),
        lambda s: s.delete_chunks([c.id for c in _doc_chunks("b6", 2)]),
        lambda s: s.update_payloads(
            [
                PayloadUpdate(
                    {"etag": "patched"}, ids=tuple(c.id for c in _doc_chunks("b7", 4))
                )
            ]
        ),
        lambda s: s.update_payloads(
            [PayloadUpdate({"etag": "filtered"}, filter=Eq("doc_id", "b8"))]
        ),
        lambda s: s.delete_where(Eq("doc_id", "b9")),
    ]


def _final_rows(store) -> list[tuple]:
    from tests.unit.vector.store.test_lance_store import _rows  # noqa: PLC0415

    return [(r["id"], r["doc_id"], r["chunk_index"], r["etag"]) for r in _rows(store)]


async def test_concurrent_refreshes_lose_no_write(tmp_path, db):
    import threading  # noqa: PLC0415

    expected_store = await _grown_store(tmp_path / "one_by_one", 6)
    for write in _writes():
        await write(expected_store)

    store = await _grown_store(tmp_path / "concurrent", 6)
    stop = threading.Event()
    refreshes: list[m.UpkeepResult] = []
    upkeep_errors: list[BaseException] = []

    def refresh_loop() -> None:
        while not stop.is_set() or not refreshes:
            refreshes.append(m.key_index_refresh(store, db, KEY, sleep=_no_sleep))

    def upkeep_loop() -> None:
        for _ in range(3):
            try:
                m.upkeep_steps(store, sleep=_no_sleep, small_rows=1_000)
            except Exception as exc:  # noqa: BLE001 -- only conflicts may end it
                if not m.is_commit_conflict(exc):
                    upkeep_errors.append(exc)

    threads = [
        threading.Thread(target=refresh_loop),
        threading.Thread(target=upkeep_loop),
    ]
    for t in threads:
        t.start()
    try:
        # No write raises: gather re-raises the first error.
        await asyncio.gather(*(write(store) for write in _writes()))
    finally:
        stop.set()
        for t in threads:
            t.join(timeout=120)

    assert not upkeep_errors
    assert refreshes
    assert set(refreshes) <= {
        m.UpkeepResult.DONE,
        m.UpkeepResult.CONFLICT,
        m.UpkeepResult.SKIPPED,
    }
    assert _final_rows(store) == _final_rows(expected_store)
