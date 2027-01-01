"""Small payload changes rewrite whole rows (ADR-047 §11, Deck card #2937).

On pylance 15.0.0 an in-place column patch takes every fragment it touches
out of each index over a patched column; ``rewrite_rows`` moves only the
changed rows into a new fragment, so the indexes miss only those rows.
"""

from __future__ import annotations

import asyncio
from pathlib import Path
from typing import Any

import lance
import pytest
from lance.dataset import MergeInsertBuilder

from nextcloud_mcp_server.vector.store import Eq, PayloadUpdate
from nextcloud_mcp_server.vector.store.lance import store as store_module
from nextcloud_mcp_server.vector.store.lance.store import (
    LanceVectorStore,
    encode_id,
)
from tests.unit.vector.store.test_lance_upkeep import _chunk, _indexed_table

pytestmark = pytest.mark.unit

FRAGMENT_ROWS = 40
FRAGMENTS = 3
ROWS = FRAGMENT_ROWS * FRAGMENTS


def _table(tmp_path, max_rows: int):
    """Three fragments of 40 rows each, every chunk readable by ``user:all``
    and ``user:r<i>``, all scalar and full-text indexes up to date."""
    store = _indexed_table(tmp_path / "t", [])
    chunks = []
    for i in range(ROWS):
        chunk = _chunk(i)
        chunk.payload["acl_principals"] = ["user:all", f"user:r{i}"]
        chunk.payload["folder_ancestors"] = ["/"]
        chunks.append(chunk)
    for start in range(0, ROWS, FRAGMENT_ROWS):
        asyncio.run(store.upsert_chunks(chunks[start : start + FRAGMENT_ROWS]))
    ds = store._ds()
    ds.optimize.optimize_indices()
    store.payload_rewrite_max_rows = max_rows
    assert _missing(store, "acl_principals") == 0
    return store


def _missing(store, column: str) -> int:
    """Live rows the index over ``column`` does not cover."""
    ds = store._ds()
    live = ds.count_rows()
    for index in ds.describe_indices():
        if list(index.field_names) == [column]:
            return live - int(index.num_rows_indexed or 0)
    raise AssertionError(f"no index on {column}")


def _rows(store, ids) -> dict[str, dict[str, Any]]:
    where = "id IN (" + ", ".join(f"'{encode_id(i)}'" for i in ids) + ")"
    table = store._ds().to_table(filter=where)
    return {r["id"]: r for r in table.to_pylist()}


def _share(store, ids, principals) -> None:
    asyncio.run(
        store.update_payloads(
            [PayloadUpdate({"acl_principals": principals}, ids=tuple(ids))]
        )
    )


def _found(store, reader: str, chunk: int) -> bool:
    flt = Eq("acl_principals", reader)
    return any(
        r["id"] == encode_id(chunk)
        for r in store._ds()
        .to_table(columns=["id"], filter=store._where(flt, store._ds()))
        .to_pylist()
    )


# --- AC-1: only the rewritten rows leave the index ---------------------------


def test_small_share_rewrites_rows_and_keeps_fragments_indexed(tmp_path, monkeypatch):
    store = _table(tmp_path, max_rows=1_000)
    # One chunk in each fragment.
    ids = [0, FRAGMENT_ROWS, 2 * FRAGMENT_ROWS]
    before = _rows(store, ids)
    version = store._ds().version
    read: list = []
    sources: list = []
    real_to_table = lance.LanceDataset.to_table
    real_execute = MergeInsertBuilder.execute

    def to_table(self, *args, **kwargs):
        read.append(kwargs.get("columns"))
        return real_to_table(self, *args, **kwargs)

    def execute(self, data, *args, **kwargs):
        sources.append(sorted(data.column_names))
        return real_execute(self, data, *args, **kwargs)

    monkeypatch.setattr(lance.LanceDataset, "to_table", to_table)
    monkeypatch.setattr(MergeInsertBuilder, "execute", execute)
    _share(store, ids, ["user:all", "user:new"])
    monkeypatch.undo()
    # The source stays id, the changed column and payload: no text or
    # vector is read for the rewrite.
    assert sources == [["acl_principals", "id", "payload"]]
    assert read and all(
        not {"excerpt", "dense"} & set(c or ()) and c is not None for c in read
    )

    assert _missing(store, "acl_principals") == len(ids)
    after = _rows(store, ids)
    for key, row in after.items():
        assert row["acl_principals"] == ['"user:all"', '"user:new"']
        for column in ("excerpt", "dense", "file_path", "doc_id", "keyword"):
            assert row[column] == before[key][column], column
    # One commit, no upkeep or index update in between.
    assert store._ds().version == version + 1
    assert store._ds().count_rows() == ROWS


def test_large_share_patches_in_place_and_drops_fragments(tmp_path, monkeypatch):
    store = _table(tmp_path, max_rows=2)
    # 3 rows make 2 pieces of 2: above a bound of 1 piece.
    monkeypatch.setattr(store_module, "PAYLOAD_PIECES_MAX", 1)
    ids = [0, FRAGMENT_ROWS, 2 * FRAGMENT_ROWS]
    _share(store, ids, ["user:all", "user:new"])
    # The in-place patch withdraws every touched fragment (the Lance rule).
    assert _missing(store, "acl_principals") == ROWS


# --- AC-2: access applies at once on both paths -------------------------------


@pytest.mark.parametrize("max_rows", [1_000, 0], ids=["rewrite", "in-place"])
def test_removed_reader_stops_finding_and_added_reader_finds(tmp_path, max_rows):
    store = _table(tmp_path, max_rows=max_rows)
    assert _found(store, "user:r5", 5)
    _share(store, [5], ["user:all"])
    assert not _found(store, "user:r5", 5)
    assert _found(store, "user:all", 5)
    _share(store, [50], ["user:all", "user:r50", "user:r5"])
    assert _found(store, "user:r5", 50)
    assert not _found(store, "user:r5", 5)


# --- AC-7: rename and folder move --------------------------------------------


def test_rename_and_small_move_keep_fragments_indexed(tmp_path):
    store = _table(tmp_path, max_rows=1_000)
    asyncio.run(
        store.update_payloads(
            [
                PayloadUpdate({"file_path": "/renamed.md"}, ids=(3,)),
                PayloadUpdate(
                    {"folder_ancestors": ["/", "/moved"]},
                    filter=Eq("doc_id", "45"),
                ),
            ]
        )
    )
    # Two rewritten rows, each in its own step; no fragment left the index.
    assert _missing(store, "file_path") == 2
    assert _missing(store, "folder_ancestors") == 2
    assert _found_path(store, "/renamed.md") == [encode_id(3)]
    moved = _rows(store, [45])[encode_id(45)]
    assert "/moved" in str(moved["folder_ancestors"])


def _found_path(store, path: str) -> list[str]:
    ds = store._ds()
    where = store._where(Eq("file_path", path), ds)
    return ds.to_table(columns=["id"], filter=where).column("id").to_pylist()


# --- AC-5: the switching point -------------------------------------------------


@pytest.mark.parametrize(
    ("changed", "rows", "max_rows", "mode"),
    [
        ({"acl_principals"}, 11, 10, "auto"),
        ({"acl_principals"}, 10, 10, "rewrite_rows"),
        ({"folder_ancestors", "note"}, 1, 10, "rewrite_rows"),
        ({"file_path"}, 1, 10, "rewrite_rows"),
        ({"note"}, 1, 10, "auto"),
        ({"acl_principals"}, 1, 0, "auto"),
        ({"acl_principals"}, 0, 10, "auto"),
    ],
)
def test_write_mode_switching_point(tmp_path, changed, rows, max_rows, mode):
    store = _indexed_table(tmp_path / "t", [])
    store.payload_rewrite_max_rows = max_rows
    assert store._payload_write_mode(changed, rows) == mode


def test_setting_zero_never_rewrites(tmp_path, monkeypatch):
    store = _table(tmp_path, max_rows=0)
    seen: list[str] = []
    real = store._payload_write_mode

    def spy(changed, rows):
        seen.append(real(changed, rows))
        return seen[-1]

    monkeypatch.setattr(store, "_payload_write_mode", spy)
    _share(store, [1, 2], ["user:x"])
    asyncio.run(
        store.update_payloads(
            [PayloadUpdate({"acl_principals": ["user:y"]}, filter=Eq("doc_id", "7"))]
        )
    )
    assert seen and set(seen) == {"auto"}


# --- AC-4: a second write between the step's read and its commit ------------


def _other_store(store):
    """A second store on the same table: another writer."""
    other = LanceVectorStore(
        str(Path(store.uri).parent),
        "chunks",
        bm25_params=store.bm25_params,
        dense_dimension=4,
    )
    other.payload_rewrite_max_rows = store.payload_rewrite_max_rows
    return other


def _interleave(monkeypatch, second) -> list[int]:
    """Run ``second()`` once, right before the first acl commit lands."""
    real = MergeInsertBuilder.execute
    ran: list[int] = []

    def execute(self, data, *args, **kwargs):
        if not ran and "acl_principals" in data.column_names:
            ran.append(1)
            second()
        return real(self, data, *args, **kwargs)

    monkeypatch.setattr(MergeInsertBuilder, "execute", execute)
    return ran


def _new_text(i: int):
    chunk = _chunk(i)
    chunk.payload["excerpt"] = f"new text {i}"
    chunk.payload["acl_principals"] = ["user:all", f"user:r{i}"]
    chunk.payload["folder_ancestors"] = ["/"]
    return chunk


SECOND_WRITES = {
    "other-field": lambda o: asyncio.run(
        o.update_payloads([PayloadUpdate({"etag": "e2"}, ids=(5, 6))])
    ),
    "same-field": lambda o: asyncio.run(
        o.update_payloads(
            [PayloadUpdate({"acl_principals": ["user:second"]}, ids=(5, 6))]
        )
    ),
    "upsert": lambda o: asyncio.run(o.upsert_chunks([_new_text(5), _new_text(6)])),
    "delete": lambda o: o._ds().delete("id = '" + encode_id(6) + "'"),
}


@pytest.mark.parametrize("kind", list(SECOND_WRITES))
@pytest.mark.parametrize("max_rows", [1_000, 0], ids=["rewrite", "in-place"])
def test_second_write_between_read_and_commit_is_kept(
    tmp_path, monkeypatch, kind, max_rows
):
    store = _table(tmp_path, max_rows=max_rows)
    other = _other_store(store)
    ran = _interleave(monkeypatch, lambda: SECOND_WRITES[kind](other))
    _share(store, [5, 6], ["user:all", "user:mine"])
    monkeypatch.undo()
    assert ran

    def check() -> None:
        rows = _rows(store, [5, 6])
        assert store._ds().count_rows() == ROWS - (kind == "delete")
        if kind == "delete":
            assert encode_id(6) not in rows  # not created again
        for row in rows.values():
            # This step committed last: its list is the row's list.
            assert row["acl_principals"] == ['"user:all"', '"user:mine"']
            if kind == "other-field":
                assert row["etag"] == '"e2"'
            if kind == "upsert":
                assert row["excerpt"].startswith("new text")

    check()
    # A repeat of the same step (a retry after a timeout) writes the same
    # values again and undoes nothing of the second write.
    _share(store, [5, 6], ["user:all", "user:mine"])
    check()


# --- AC-3: an older index segment still holds the old list ------------------


@pytest.mark.parametrize("max_rows", [1_000, 0], ids=["rewrite", "in-place"])
def test_removed_reader_with_older_segment_and_after_merge(tmp_path, max_rows):
    store = _table(tmp_path, max_rows=max_rows)
    # A first share, then a delta segment (append mode): the first segment
    # still holds the old lists of the rows this share touched.
    _share(store, [5], ["user:all", "user:r5", "user:extra"])
    store._ds().optimize.optimize_indices(num_indices_to_merge=0)
    assert _acl_segments(store) >= 2
    # Remove a reader: the older segments both still list them.
    _share(store, [5], ["user:all", "user:extra"])

    def check() -> None:
        assert not _found(store, "user:r5", 5)
        assert _found(store, "user:extra", 5)
        assert _found(store, "user:all", 5)

    check()
    store._ds().optimize.optimize_indices(num_indices_to_merge=1_000_000)
    assert _missing(store, "acl_principals") == 0
    check()


def _acl_segments(store) -> int:
    for index in store._ds().describe_indices():
        if list(index.field_names) == ["acl_principals"]:
            return int(store._ds().stats.index_stats(index.name)["num_indices"])
    raise AssertionError("no acl_principals index")


# --- AC-6: one list-index update after a large in-place change --------------


@pytest.fixture
def db(tmp_path):
    from nextcloud_mcp_server.migrations import upgrade_database  # noqa: PLC0415
    from nextcloud_mcp_server.vector.store.lance import maintenance as m  # noqa: PLC0415
    from tests.unit.vector.store.test_lance_upkeep import Clock  # noqa: PLC0415

    url = f"sqlite+aiosqlite:///{tmp_path / 'server.db'}"
    upgrade_database(url, "head")
    return m.MaintenanceDB(url, Clock())


def _list_runner(tmp_path, db, store, log: list[str], **settings):
    from nextcloud_mcp_server.vector.store.lance import maintenance as m  # noqa: PLC0415
    from tests.unit.vector.store.test_lance_upkeep import (  # noqa: PLC0415
        KEY,
        Clock,
        _settings,
    )

    s = _settings(tmp_path / "t", **settings)

    def run(st, **_kw):
        log.append("upkeep")
        return m.UpkeepResult.DONE

    def refresh(st, **_kw):
        log.append("refresh")
        return m.UpkeepResult.DONE

    runner = m.UpkeepRunner(
        s,
        db,
        KEY,
        open_store=lambda: store,
        clock=Clock(),
        run=run,
        refresh=refresh,
        parse_gate=False,
    )
    real = runner.run_list_update

    def list_update(st, columns, **kw):
        assert runner.running  # never beside an upkeep or a refresh
        log.append("list:" + ",".join(columns))
        return real(st, columns, **kw)

    runner.run_list_update = list_update
    return runner


def _list_updates(result: str) -> float:
    from nextcloud_mcp_server.observability.metrics import (  # noqa: PLC0415
        vector_store_list_index_update_total,
    )
    from nextcloud_mcp_server.vector.store.lance import maintenance as m  # noqa: PLC0415

    return vector_store_list_index_update_total.labels(
        store=m.STORE_LABEL, result=result
    )._value.get()


@pytest.mark.parametrize("interval", ["10m", "0"])
async def test_large_in_place_share_gets_one_list_index_update(
    tmp_path, db, monkeypatch, interval
):
    from nextcloud_mcp_server.vector.store.lance import maintenance as m  # noqa: PLC0415

    store = await asyncio.to_thread(_table, tmp_path, 2)
    monkeypatch.setattr(store_module, "PAYLOAD_PIECES_MAX", 1)
    log: list[str] = []
    runner = _list_runner(
        tmp_path,
        db,
        store,
        log,
        lance_upkeep_min_interval=interval,
        lance_upkeep_unindexed_rows=0,
        lance_upkeep_small_fragments=0,
        lance_key_index_unindexed_rows=0,
    )
    monkeypatch.setattr(m, "_runner", runner)
    ids = [0, FRAGMENT_ROWS, 2 * FRAGMENT_ROWS]
    # Two large changes before the runner steps: one update.
    await store.update_payloads(
        [PayloadUpdate({"acl_principals": ["user:x"]}, ids=tuple(ids))]
    )
    await store.update_payloads(
        [PayloadUpdate({"acl_principals": ["user:y"]}, ids=tuple(ids))]
    )
    assert _missing(store, "acl_principals") == ROWS
    done = _list_updates("done")
    assert await runner.step() is m.UpkeepResult.DONE
    assert log == ["list:acl_principals"]
    assert _list_updates("done") == done + 1
    assert _missing(store, "acl_principals") == 0
    assert await runner.step() is None  # nothing left to do
    assert log == ["list:acl_principals"]


async def test_list_index_update_skips_while_the_claim_is_held(
    tmp_path, db, monkeypatch
):
    from nextcloud_mcp_server.vector.store.lance import maintenance as m  # noqa: PLC0415
    from tests.unit.vector.store.test_lance_upkeep import KEY  # noqa: PLC0415

    store = await asyncio.to_thread(_table, tmp_path, 2)
    monkeypatch.setattr(store_module, "PAYLOAD_PIECES_MAX", 1)
    log: list[str] = []
    runner = _list_runner(tmp_path, db, store, log, lance_key_index_unindexed_rows=0)
    monkeypatch.setattr(m, "_runner", runner)
    await store.update_payloads(
        [PayloadUpdate({"folder_ancestors": ["/x"]}, ids=(0, 50, 100))]
    )
    assert db.take_claim(KEY, "maintainrun")
    skipped = _list_updates("skipped")
    assert await runner.step() is m.UpkeepResult.SKIPPED
    assert _list_updates("skipped") == skipped + 1
    assert log == ["list:folder_ancestors"]
    assert _missing(store, "folder_ancestors") == ROWS


async def test_small_rewrite_and_unindexed_fields_request_no_list_update(
    tmp_path, db, monkeypatch
):
    from nextcloud_mcp_server.vector.store.lance import maintenance as m  # noqa: PLC0415

    store = await asyncio.to_thread(_table, tmp_path, 1_000)
    log: list[str] = []
    runner = _list_runner(tmp_path, db, store, log, lance_key_index_unindexed_rows=0)
    monkeypatch.setattr(m, "_runner", runner)
    await store.update_payloads(
        [
            PayloadUpdate({"acl_principals": ["user:x"]}, ids=(1,)),
            PayloadUpdate({"note": "n"}, ids=tuple(range(20))),
        ]
    )
    assert await runner.step() is None
    assert log == []


async def test_upkeep_first_drops_the_list_request(tmp_path, db, monkeypatch):
    from nextcloud_mcp_server.vector.store.lance import maintenance as m  # noqa: PLC0415

    store = await asyncio.to_thread(_table, tmp_path, 2)
    monkeypatch.setattr(store_module, "PAYLOAD_PIECES_MAX", 1)
    log: list[str] = []
    runner = _list_runner(
        tmp_path,
        db,
        store,
        log,
        lance_upkeep_unindexed_rows=1,
        lance_key_index_unindexed_rows=0,
    )
    monkeypatch.setattr(m, "_runner", runner)
    await store.update_payloads(
        [PayloadUpdate({"acl_principals": ["user:x"]}, ids=(0, 50, 100))]
    )
    runner.request()
    assert await runner.step() is m.UpkeepResult.DONE
    assert log == ["upkeep"]  # its full index update covers the list indexes
    assert await runner.step() is None
    assert log == ["upkeep"]


async def test_build_only_upkeep_keeps_the_list_request(tmp_path, db, monkeypatch):
    from nextcloud_mcp_server.vector.store.lance import maintenance as m  # noqa: PLC0415

    store = await asyncio.to_thread(_table, tmp_path, 2)
    monkeypatch.setattr(store_module, "PAYLOAD_PIECES_MAX", 1)
    log: list[str] = []
    runner = _list_runner(
        tmp_path,
        db,
        store,
        log,
        lance_upkeep_unindexed_rows=10 * ROWS,  # no compaction due
        lance_upkeep_small_fragments=0,
    )
    runs: list[dict[str, Any]] = []

    def run(st, **kw):
        runs.append(kw)
        log.append("upkeep")
        return m.UpkeepResult.DONE

    runner.run_upkeep = run
    # Only the vector build is due.
    monkeypatch.setattr(runner, "build_wanted", lambda state: True)
    monkeypatch.setattr(runner, "_build_not_blocked", lambda st: True)
    monkeypatch.setattr(m, "_runner", runner)
    await store.update_payloads(
        [PayloadUpdate({"acl_principals": ["user:x"]}, ids=(0, 50, 100))]
    )
    runner.request()
    assert runner.key_requested
    assert await runner.step() is m.UpkeepResult.DONE
    assert log == ["upkeep"]
    assert runs[0].get("compact") is False and runs[0].get("build_vector") is True
    # The build-only run covers neither request: both are kept.
    assert runner.list_requested == {"acl_principals"}
    assert runner.key_requested
    assert await runner.step() is m.UpkeepResult.DONE
    assert log == ["upkeep", "list:acl_principals"]
    assert _missing(store, "acl_principals") == 0


async def test_skipped_list_update_is_retried_after_the_wait(tmp_path, db, monkeypatch):
    from nextcloud_mcp_server.vector.store.lance import maintenance as m  # noqa: PLC0415
    from tests.unit.vector.store.test_lance_upkeep import KEY  # noqa: PLC0415

    store = await asyncio.to_thread(_table, tmp_path, 2)
    monkeypatch.setattr(store_module, "PAYLOAD_PIECES_MAX", 1)
    log: list[str] = []
    runner = _list_runner(tmp_path, db, store, log, lance_key_index_unindexed_rows=0)
    monkeypatch.setattr(m, "_runner", runner)
    await store.update_payloads(
        [PayloadUpdate({"folder_ancestors": ["/x"]}, ids=(0, 50, 100))]
    )
    assert db.take_claim(KEY, "maintainrun")
    assert await runner.step() is m.UpkeepResult.SKIPPED
    assert runner.list_requested == {"folder_ancestors"}  # put back
    # Not before the wait, even with the claim free again.
    db.release_claim(KEY, "maintainrun")
    runner.clock.now += m.KEY_INDEX_CHECK_SECONDS - 1
    assert await runner.step() is None
    assert log == ["list:folder_ancestors"]
    runner.clock.now += 1
    assert await runner.step() is m.UpkeepResult.DONE
    assert log == ["list:folder_ancestors", "list:folder_ancestors"]
    assert _missing(store, "folder_ancestors") == 0
    assert not runner.list_requested and runner.last_list_attempt is None


async def test_list_request_is_kept_while_no_store_is_open(tmp_path, db, monkeypatch):
    from nextcloud_mcp_server.vector.store.lance import maintenance as m  # noqa: PLC0415

    store = await asyncio.to_thread(_table, tmp_path, 2)
    monkeypatch.setattr(store_module, "PAYLOAD_PIECES_MAX", 1)
    log: list[str] = []
    runner = _list_runner(tmp_path, db, store, log, lance_key_index_unindexed_rows=0)
    runner.request_list_index(["acl_principals"])
    runner.open_store = lambda: None
    assert await runner.step() is None
    assert runner.list_requested == {"acl_principals"}
    runner.open_store = lambda: store
    runner.clock.now += m.KEY_INDEX_CHECK_SECONDS
    assert await runner.step() is m.UpkeepResult.DONE
    assert log == ["list:acl_principals"]
