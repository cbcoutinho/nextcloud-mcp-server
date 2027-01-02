"""A small run of ``scripts/measure_payload_rewrite.py`` (ADR-047 §11)."""

from __future__ import annotations

import importlib.util
import sys
from pathlib import Path

import pytest

pytestmark = pytest.mark.unit

SCRIPT = Path(__file__).parents[2] / "scripts" / "measure_payload_rewrite.py"


def _script():
    spec = importlib.util.spec_from_file_location("measure_payload_rewrite", SCRIPT)
    assert spec and spec.loader
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


def test_small_run_reports_both_ways_and_removes_its_folder(tmp_path):
    text = _script().main(
        [
            str(tmp_path),
            "--fragments",
            "3",
            "--fragment-rows",
            "40",
            "--step-rows",
            "3",
            "--searches",
            "1",
        ]
    )
    rows = [
        line.split("|")
        for line in text.splitlines()
        if line.startswith("| ") and "---" not in line and "way" not in line
    ]
    by_way = {r[1].strip(): r for r in rows}
    assert set(by_way) == {"in_place", "rewrite_rows"}
    # In place: the three touched fragments leave the acl index; rewrite:
    # only the three rows.
    assert by_way["in_place"][3].split("/")[0].strip() == "120"
    assert by_way["rewrite_rows"][3].split("/")[0].strip() == "3"
    assert "storage: local" in text
    assert list(tmp_path.iterdir()) == []


def test_run_reports_pieces_phases_and_plan_analysis(tmp_path):
    """Deck card #2978: each configuration runs in a child process with the
    given read buffer and threads, and the rows report the pieces, the scan
    and merge times and the plan analysis."""
    text = _script().main(
        [
            str(tmp_path),
            "--fragments",
            "3",
            "--fragment-rows",
            "40",
            "--step-rows",
            "12",
            "--piece-rows",
            "4",
            "--ways",
            "rewrite_rows",
            "--searches",
            "1",
            "--io-buffer",
            str(256 * 1024 * 1024),
            "--io-threads",
            "8",
        ]
    )
    header = next(line for line in text.splitlines() if line.startswith("| way"))
    names = [c.strip() for c in header.split("|")[1:-1]]
    row = next(line for line in text.splitlines() if line.startswith("| rewrite_rows"))
    cells = dict(zip(names, (c.strip() for c in row.split("|")[1:-1]), strict=True))
    assert cells["rows/piece"] == "4"
    # 12 chunks of 4-chunk documents spread over the table: whole documents
    # of 1 chunk each here, so 3 pieces of 4.
    assert cells["pieces"] == "3"
    assert float(cells["re-read s"]) > 0
    assert float(cells["scan s"]) >= 0
    assert float(cells["merge s"]) > 0
    # The join reads the target's keys: every piece reads the whole table.
    assert int(cells["target rows read"]) == 3 * 120
    assert cells["index used"] in {"True", "False"}
    assert float(cells["analysed MB written"]) > 0
    assert float(cells["peak RSS MB"]) > 0
    assert "I/O buffer 268435456, read threads 8" in text
    assert list(tmp_path.iterdir()) == []


def test_search_mode_reports_parallel_searches_alone_and_while_sharing(tmp_path):
    """Deck card #2978: 4 parallel filtered searches while the indexes miss
    the given rows, alone and during a sharing step, a child process each."""
    text = _script().main(
        [
            str(tmp_path),
            "--fragments",
            "2",
            "--fragment-rows",
            "40",
            "--step-rows",
            "8",
            "--searches",
            "2",
            "--search-missing",
            "30",
        ]
    )
    rows = [
        [c.strip() for c in line.split("|")[1:-1]]
        for line in text.splitlines()
        if line.startswith("| searches")
    ]
    assert [r[0] for r in rows] == ["searches", "searches + share"]
    for mode, missing, share, searches, median, peak in rows:
        assert int(missing) == 30
        assert int(searches) == 8
        assert float(median) > 0
        assert float(peak) > 0
    assert [r[2] for r in rows] == ["0", "8"]
    assert list(tmp_path.iterdir()) == []


@pytest.mark.parametrize("option", ["--io-buffer", "--io-threads"])
@pytest.mark.parametrize("value", ["8; rm -rf /", "-1", "0", "lots"])
def test_io_settings_accept_only_default_or_a_positive_number(tmp_path, option, value):
    """An I/O setting reaches the child's environment only as a positive
    whole number; anything else stops at argument parsing."""
    with pytest.raises(SystemExit):
        _script().main([str(tmp_path), option, value])
    assert list(tmp_path.iterdir()) == []
