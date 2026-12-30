"""The upkeep measurement script (ADR-047 §11) still runs, at a tiny size."""

from __future__ import annotations

import importlib.util
from pathlib import Path

import pytest

pytestmark = pytest.mark.unit

SCRIPT = Path(__file__).resolve().parents[2] / "scripts" / "measure_upkeep_memory.py"


def test_measurement_script_runs_at_a_tiny_row_count(tmp_path):
    spec = importlib.util.spec_from_file_location("measure_upkeep_memory", SCRIPT)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    report = module.main(
        ["--rows", "60", "--fragment-rows", "10", "--dir", str(tmp_path)]
    )
    assert report["rows"] == 60
    assert report["fragments_before"] == 6
    assert report["fragments_after"] < 6
    assert report["unindexed_after"] == 0
    assert report["peak_rss_mb"] > 0
    assert report["seconds"] > 0
    # The held last attempt alone, at its bound: every small fragment here.
    assert report["held_seconds"] > 0
    assert report["held_rows"] == 60
    assert report["held_max_source_rows"] == 200_000


def test_vector_build_mode_reports_the_build(tmp_path):
    spec = importlib.util.spec_from_file_location("measure_upkeep_memory", SCRIPT)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    report = module.main(
        [
            "--vector-build",
            "--rows",
            "300",
            "--fragment-rows",
            "300",
            "--dim",
            "16",
            "--dir",
            str(tmp_path),
        ]
    )
    assert report["mode"] == "vector-build"
    assert report["vector_index"] is True
    assert report["index_type"] == "IVF_PQ"
    assert report["partitions"] == 16
    assert report["dim"] == 16
    assert report["build_seconds"] > 0
    assert report["peak_rss_mb"] > 0
