"""Small payload changes rewrite whole rows (ADR-047 §11, Deck card #2937).

On pylance 15.0.0 an in-place column patch takes every fragment it touches
out of each index over a patched column; ``rewrite_rows`` moves only the
changed rows into a new fragment, so the indexes miss only those rows.
"""

from __future__ import annotations

import asyncio
import json
from pathlib import Path
from typing import Any

import lance
import pytest
from lance.dataset import MergeInsertBuilder

from nextcloud_mcp_server.vector import payload_buffer
from nextcloud_mcp_server.vector.payload_buffer import PayloadBuffer
from nextcloud_mcp_server.vector.sharing_state import _document_filter
from nextcloud_mcp_server.vector.store import ChunkRecord, Eq, PayloadUpdate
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


# --- Deck card #2978: indexed steps are written in pieces of rows -------------

PIECE_LIMIT = 100
SPLIT_FRAGMENT_ROWS = 2_000
SPLIT_DOCS = 256
SPLIT_CHUNKS = 3


def _doc_chunk(i: int, doc_id: str, doc_type: str = "file") -> ChunkRecord:
    chunk = _chunk(i)
    chunk.payload.update(
        {
            "doc_id": doc_id,
            "doc_type": doc_type,
            "acl_principals": ["user:owner"],
            "folder_ancestors": ["/"],
            "is_placeholder": False,
        }
    )
    return chunk


def _split_table(tmp_path, docs: dict[str, int]) -> LanceVectorStore:
    """3 fragments of 2,000 rows, all indexes up to date; the chunks of
    ``docs`` (doc id -> chunk count) spread over the fragments, the rest
    filler documents of type ``note``."""
    store = _indexed_table(tmp_path / "t", [])
    wanted = [(d, c) for d, n in docs.items() for c in range(n)]
    fragments: list[list[ChunkRecord]] = [[] for _ in range(3)]
    for n, (doc, _) in enumerate(wanted):
        fragments[n % 3].append(_doc_chunk(n, doc))
    next_id = len(wanted)
    for chunks in fragments:
        while len(chunks) < SPLIT_FRAGMENT_ROWS:
            chunks.append(_doc_chunk(next_id, f"filler-{next_id}", "note"))
            next_id += 1
        asyncio.run(store.upsert_chunks(chunks))
    store._ds().optimize.optimize_indices()
    store.payload_rewrite_max_rows = PIECE_LIMIT
    assert _missing(store, "acl_principals") == 0
    return store


def _record_pieces(store, monkeypatch) -> list[tuple[list[str], str]]:
    """Each piece the store writes: its row ids and write mode."""
    pieces: list[tuple[list[str], str]] = []
    real = store._write_piece

    def spy(ds, table, mode, planned):
        pieces.append((table.column("id").to_pylist(), mode))
        return real(ds, table, mode, planned)

    monkeypatch.setattr(store, "_write_piece", spy)
    return pieces


def _doc_updates(docs, principals) -> list[PayloadUpdate]:
    """One filter update per document, as ``PayloadBuffer._write`` sends."""
    return [
        PayloadUpdate(
            {"acl_principals": principals},
            filter=_document_filter(doc, "file", real_only=True),
        )
        for doc in docs
    ]


def _docs_of(store) -> dict[str, str]:
    table = store._ds().to_table(columns=["id", "payload"])
    return {
        i: json.loads(p)["doc_id"]
        for i, p in zip(
            table.column("id").to_pylist(),
            table.column("payload").to_pylist(),
            strict=True,
        )
    }


def _readers(store, doc: str) -> list[list[str]]:
    table = store._ds().to_table(columns=["payload"], filter=f"doc_id = '\"{doc}\"'")
    return [
        json.loads(p)["acl_principals"] for p in table.column("payload").to_pylist()
    ]


def _shared_docs() -> list[str]:
    return [f"doc-{n:03d}" for n in range(SPLIT_DOCS)]


def test_many_documents_are_rewritten_in_whole_document_pieces(tmp_path, monkeypatch):
    """AC-1: 256 documents of 3 chunks in one call give 8 pieces of at most
    99 rows, no document split, all ``rewrite_rows``."""
    docs = _shared_docs()
    store = _split_table(tmp_path, dict.fromkeys(docs, SPLIT_CHUNKS))
    owner = _docs_of(store)
    version = store._ds().version
    pieces = _record_pieces(store, monkeypatch)
    asyncio.run(
        store.update_payloads(_doc_updates(docs, ["user:owner", "user:reader-a"]))
    )
    monkeypatch.undo()
    assert len(pieces) == 8
    assert all(mode == "rewrite_rows" for _, mode in pieces)
    assert max(len(ids) for ids, _ in pieces) == 99
    seen: dict[str, int] = {}
    for n, (ids, _) in enumerate(pieces):
        for doc in {owner[i] for i in ids}:
            assert seen.setdefault(doc, n) == n, f"{doc} split"
    assert sum(len(ids) for ids, _ in pieces) == SPLIT_DOCS * SPLIT_CHUNKS
    assert store._ds().version == version + len(pieces)
    for doc in docs:
        assert _readers(store, doc) == [["user:owner", "user:reader-a"]] * 3
    assert _missing(store, "acl_principals") == SPLIT_DOCS * SPLIT_CHUNKS


def test_document_above_the_limit_gets_pieces_of_its_own(tmp_path, monkeypatch):
    """AC-2: a document of 250 chunks gives pieces of 100, 100 and 50 rows,
    in ``id`` order; the indexes miss only its rows."""
    store = _split_table(tmp_path, {"doc-big": 250})
    pieces = _record_pieces(store, monkeypatch)
    asyncio.run(store.update_payloads(_doc_updates(["doc-big"], ["user:reader-a"])))
    monkeypatch.undo()
    assert [len(ids) for ids, _ in pieces] == [100, 100, 50]
    assert all(mode == "rewrite_rows" for _, mode in pieces)
    flat = [i for ids, _ in pieces for i in ids]
    assert flat == sorted(flat)
    assert _readers(store, "doc-big") == [["user:reader-a"]] * 250
    for column in ("acl_principals", "doc_id", "file_path"):
        assert _missing(store, column) == 250, column


def test_pieces_with_no_other_writer_report_no_race(tmp_path, monkeypatch):
    """AC-5: one version per piece, one round, no race."""
    store = _split_table(tmp_path, {"doc-big": 250})
    version = store._ds().version
    rounds: list[Any] = []
    real = store._commit

    def spy(*args, **kwargs):
        rounds.append(kwargs.get("round"))
        return real(*args, **kwargs)

    monkeypatch.setattr(store, "_commit", spy)
    asyncio.run(store.update_payloads(_doc_updates(["doc-big"], ["user:reader-a"])))
    assert rounds == [1, 1, 1]
    assert store._ds().version == version + 3


def test_removed_reader_is_gone_from_a_split_document(tmp_path):
    """AC-6: after a step of several pieces, a search filtered on the
    removed reader finds none of the document's chunks."""
    store = _split_table(tmp_path, {"doc-big": 250})
    _share_doc = _doc_updates(["doc-big"], ["user:owner", "user:gone"])
    asyncio.run(store.update_payloads(_share_doc))
    asyncio.run(store.update_payloads(_doc_updates(["doc-big"], ["user:owner"])))
    flt = Eq("acl_principals", "user:gone")
    ds = store._ds()
    assert ds.to_table(columns=["id"], filter=store._where(flt, ds)).num_rows == 0
    flt = Eq("acl_principals", "user:owner")
    hits = ds.to_table(columns=["id"], filter=store._where(flt, ds)).num_rows
    assert hits == store._ds().count_rows()


def test_setting_zero_patches_a_large_step_in_place_once(tmp_path, monkeypatch):
    """AC-7: with 0, a large step is one in-place commit that asks for the
    list-index update."""
    store = _split_table(tmp_path, {"doc-big": 250})
    store.payload_rewrite_max_rows = 0
    asked: list[list[str]] = []
    from nextcloud_mcp_server.vector.store.lance import maintenance  # noqa: PLC0415

    monkeypatch.setattr(maintenance, "request_list_index_update", asked.append)
    pieces = _record_pieces(store, monkeypatch)
    version = store._ds().version
    asyncio.run(store.update_payloads(_doc_updates(["doc-big"], ["user:reader-a"])))
    assert [(len(ids), mode) for ids, mode in pieces] == [(250, "auto")]
    assert store._ds().version == version + 1
    assert asked == [["acl_principals"]]


@pytest.mark.parametrize(
    ("limit", "pieces", "mode"), [(25, 10, "rewrite_rows"), (24, 1, "auto")]
)
def test_step_of_ten_pieces_is_rewritten_and_above_is_patched(
    tmp_path, monkeypatch, limit, pieces, mode
):
    """AC-18: 250 rows at 25 per piece are 10 pieces (rewritten); at 24 they
    are 11, above the bound: one in-place commit and a list-index update."""
    from nextcloud_mcp_server.vector.store.lance import maintenance  # noqa: PLC0415

    store = _split_table(tmp_path, {"doc-big": 250})
    store.payload_rewrite_max_rows = limit
    asked: list[list[str]] = []
    monkeypatch.setattr(maintenance, "request_list_index_update", asked.append)
    written = _record_pieces(store, monkeypatch)
    version = store._ds().version
    asyncio.run(store.update_payloads(_doc_updates(["doc-big"], ["user:reader-a"])))
    assert len(written) == pieces
    assert {m for _, m in written} == {mode}
    assert store._ds().version == version + pieces
    assert asked == ([] if mode == "rewrite_rows" else [["acl_principals"]])
    assert _readers(store, "doc-big") == [["user:reader-a"]] * 250


def test_each_piece_is_one_commit_with_its_span(tmp_path, monkeypatch):
    """AC-8: one ``mcp_vector_store_commits_total`` success and one
    ``vector_store.lance.commit`` span (with rows and piece) per piece."""
    from nextcloud_mcp_server.observability.metrics import (  # noqa: PLC0415
        vector_store_commits_total,
    )

    store = _split_table(tmp_path, {"doc-big": 250})
    spans: list[tuple[Any, Any]] = []
    real = store_module._commit_span

    def spy(kind, operations, rows, split, round, piece=None):
        spans.append((rows, piece))
        return real(kind, operations, rows, split, round, piece)

    monkeypatch.setattr(store_module, "_commit_span", spy)
    counter = vector_store_commits_total.labels(store=store.name, result="success")
    before = counter._value.get()
    asyncio.run(store.update_payloads(_doc_updates(["doc-big"], ["user:reader-a"])))
    assert spans == [(100, 1), (100, 2), (50, 3)]
    assert counter._value.get() - before == 3


def test_failed_piece_keeps_earlier_pieces_and_next_scan_finishes(
    tmp_path, monkeypatch
):
    """AC-3: the second piece fails; the first stays, the flush logs and
    returns 0, and the next scan's flush writes only the rest."""
    docs = _shared_docs()
    store = _split_table(tmp_path, dict.fromkeys(docs, SPLIT_CHUNKS))
    calls = [0]

    def fail_second(kind, operations):
        calls[0] += 1
        if calls[0] == 2:
            raise RuntimeError("piece failed")

    monkeypatch.setattr(store, "_before_commit", fail_second)

    def buffered() -> PayloadBuffer:
        buffer = PayloadBuffer(store=store)
        for doc in docs:
            buffer.add_reader(doc, "file", "user:reader-a")
        return buffer

    warned: list[str] = []
    monkeypatch.setattr(
        payload_buffer.logger, "warning", lambda msg, *a: warned.append(msg % a)
    )
    pieces = _record_pieces(store, monkeypatch)
    assert asyncio.run(buffered().flush()) == 0
    assert warned and "Payload flush of 256 document(s) failed" in warned[0]
    first = set(pieces[0][0])
    done = [d for d in docs if _readers(store, d)[0] == ["user:owner", "user:reader-a"]]
    assert len(done) == 33
    pieces.clear()
    assert asyncio.run(buffered().flush()) == SPLIT_DOCS - 33
    assert not first & {i for ids, _ in pieces for i in ids}
    for doc in docs:
        assert _readers(store, doc) == [["user:owner", "user:reader-a"]] * 3


def test_other_writer_between_pieces_is_kept(tmp_path, monkeypatch):
    """AC-4: another writer updates another field, the same field and
    deletes a row of a later piece between two pieces; the step reads
    again, keeps both changes, and the deleted row stays deleted."""
    store = _split_table(tmp_path, {"doc-big": 250})
    other = _other_store(store)
    ids = sorted(_docs_of(store))
    big = sorted(i for i, d in _docs_of(store).items() if d == "doc-big")
    late, gone = big[-1], big[-2]
    calls = [0]

    def between(kind, operations):
        calls[0] += 1
        if calls[0] != 2:
            return
        asyncio.run(
            other.update_payloads(
                [
                    PayloadUpdate(
                        {"file_path": "/moved.md"},
                        ids=(
                            {encode_id(i): i for i in range(3 * SPLIT_FRAGMENT_ROWS)}[
                                late
                            ],
                        ),
                    ),
                    PayloadUpdate(
                        {"acl_principals": ["user:other"]},
                        filter=Eq("doc_id", "filler-300"),
                    ),
                ]
            )
        )
        other._ds().delete(f"id = '{gone}'")

    monkeypatch.setattr(store, "_before_commit", between)
    asyncio.run(store.update_payloads(_doc_updates(["doc-big"], ["user:reader-a"])))
    assert ids
    rows = store._ds().to_table(filter=f"id = '{late}'").to_pylist()
    assert json.loads(rows[0]["payload"])["file_path"] == "/moved.md"
    assert json.loads(rows[0]["payload"])["acl_principals"] == ["user:reader-a"]
    assert store._ds().to_table(filter=f"id = '{gone}'").num_rows == 0
    assert _readers(store, "doc-big") == [["user:reader-a"]] * 249
    assert _readers(store, "filler-300") == [["user:other"]]
