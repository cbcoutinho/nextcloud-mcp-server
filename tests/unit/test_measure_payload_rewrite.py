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
