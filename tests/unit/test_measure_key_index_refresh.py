"""A small run of ``scripts/measure_key_index_refresh.py`` (ADR-047 §11)."""

from __future__ import annotations

import importlib.util
import sys
from pathlib import Path

import pytest

pytestmark = pytest.mark.unit

SCRIPT = Path(__file__).parents[2] / "scripts" / "measure_key_index_refresh.py"
SMALL = ["--sizes", "200,400", "--steps", "2,4", "--rows-per-file", "8"]


def _script():
    spec = importlib.util.spec_from_file_location("measure_key_index_refresh", SCRIPT)
    assert spec and spec.loader
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


def _rows(text: str) -> list[str]:
    return [
        line
        for line in text.splitlines()
        if line.startswith("| ") and "---" not in line
    ][1:]


def test_local_run_reports_every_way_and_removes_its_folder(tmp_path):
    script = _script()
    text = script.main([str(tmp_path), *SMALL, "--threshold", "10"])
    assert "(local)" in text
    rows = _rows(text)
    assert len(rows) == 2 * len(script.WAYS) * 2
    assert {r.split("|")[3].strip() for r in rows} == set(script.WAYS)
    assert list(tmp_path.iterdir()) == []  # only its own run folder, removed


def test_moto_run_names_no_host_or_credential(monkeypatch):
    pytest.importorskip("moto.server")
    for name in (
        "AWS_ACCESS_KEY_ID",
        "AWS_SECRET_ACCESS_KEY",
        "AWS_ENDPOINT_URL",
        "AWS_REGION",
    ):
        monkeypatch.setenv(name, "unset")  # restored after the test
    script = _script()
    text = script.main(["--moto", *SMALL, "--ways", "today,refresh"])
    assert "(moto)" in text
    assert len(_rows(text)) == 2 * 2 * 2
    for secret in ("127.0.0.1", "test-key", "test-secret", "bench"):
        assert secret not in text.replace("benchmark", "")


def test_storage_options_come_from_the_environment(monkeypatch):
    monkeypatch.setenv("AWS_ENDPOINT_URL", "http://s3.invalid")
    monkeypatch.setenv("LANCE_STORAGE_VIRTUAL_HOSTED_STYLE_REQUEST", "false")
    options = _script().storage_options_from_env()
    assert options["aws_endpoint"] == "http://s3.invalid"
    assert options["allow_http"] == "true"
    assert options["virtual_hosted_style_request"] == "false"
