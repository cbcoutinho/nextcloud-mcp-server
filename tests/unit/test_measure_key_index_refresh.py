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


def _reject_conditional_puts(app, rejected: list[str]):
    """Answer 501 to a ``PUT`` with ``If-None-Match``, like storage without it."""

    def wrapped(environ, start_response):
        if environ["REQUEST_METHOD"] == "PUT" and environ.get("HTTP_IF_NONE_MATCH"):
            rejected.append(environ.get("PATH_INFO", ""))
            start_response("501 Not Implemented", [("Content-Length", "0")])
            return [b""]
        return app(environ, start_response)

    return wrapped


def test_s3_run_needs_no_conditional_write_and_leaves_the_bucket_as_it_was(
    monkeypatch,
):
    pytest.importorskip("moto.server")
    import threading

    import boto3
    from moto.moto_server.werkzeug_app import (
        DomainDispatcherApplication,
        MotoRequestHandler,
        create_backend_app,
    )
    from werkzeug.serving import make_server

    rejected: list[str] = []
    app = _reject_conditional_puts(
        DomainDispatcherApplication(create_backend_app), rejected
    )
    server = make_server("127.0.0.1", 0, app, True, request_handler=MotoRequestHandler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        endpoint = f"http://127.0.0.1:{server.server_address[1]}"
        monkeypatch.setenv("NO_PROXY", "127.0.0.1,localhost")
        monkeypatch.setenv("AWS_ACCESS_KEY_ID", "test-key")
        monkeypatch.setenv("AWS_SECRET_ACCESS_KEY", "test-secret")
        monkeypatch.setenv("AWS_REGION", "us-east-1")
        monkeypatch.setenv("AWS_ENDPOINT_URL", endpoint)
        monkeypatch.setenv("LANCE_STORAGE_VIRTUAL_HOSTED_STYLE_REQUEST", "false")
        s3 = boto3.client("s3", endpoint_url=endpoint, region_name="us-east-1")
        s3.create_bucket(Bucket="bench")
        s3.put_object(Bucket="bench", Key="runs/kept-object", Body=b"x")
        s3.put_object(Bucket="bench", Key="other/kept-object", Body=b"x")

        def keys() -> set[str]:
            listed = s3.list_objects_v2(Bucket="bench").get("Contents", [])
            return {item["Key"] for item in listed}

        before = keys()
        text = _script().main(
            ["s3://bench/runs", *SMALL, "--sizes", "200", "--ways", "today,refresh"]
        )
        assert "(s3)" in text
        assert len(_rows(text)) == 2 * 2
        assert rejected == []  # no conditional write was sent
        assert keys() == before  # no folder marker, nothing outside the run
    finally:
        server.shutdown()
        thread.join()
