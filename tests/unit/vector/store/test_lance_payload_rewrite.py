"""Small payload changes rewrite whole rows (ADR-047 §11, Deck card #2937).

On pylance 15.0.0 an in-place column patch takes every fragment it touches
out of each index over a patched column; ``rewrite_rows`` moves only the
changed rows into a new fragment, so the indexes miss only those rows.
"""

from __future__ import annotations

import asyncio
from typing import Any

import lance
import pytest
from lance.dataset import MergeInsertBuilder

from nextcloud_mcp_server.vector.store import Eq, PayloadUpdate
from nextcloud_mcp_server.vector.store.lance.store import encode_id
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


def test_large_share_patches_in_place_and_drops_fragments(tmp_path):
    store = _table(tmp_path, max_rows=2)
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
