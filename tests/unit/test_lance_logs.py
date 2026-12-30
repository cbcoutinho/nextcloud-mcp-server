"""Lance's own log lines through Python logging (Deck card #2823)."""

from __future__ import annotations

import json
import logging
import os
import subprocess
import sys
import textwrap
from pathlib import Path

import pytest

from nextcloud_mcp_server.observability import lance_logs

ROOT = Path(__file__).resolve().parents[2]
needs_proc = pytest.mark.skipif(
    not os.path.isdir("/proc/self/fd"), reason="no /proc/self/fd"
)

# A child that makes Lance warn: a writer dies between claim and copy, and a
# reader whose namespace answers the stored staging path (the read path
# before Deck card #2823) opens the table, so Lance finalizes the manifest
# itself and warns that the external manifest index could not be updated.
_CHILD = """
import asyncio, logging, os, sys, threading, time
from pathlib import Path

from nextcloud_mcp_server.observability.logging_config import setup_logging

setup_logging(os.environ.get("LOG_FORMAT", "json"), "INFO")
mode = sys.argv[2]
if mode == "block":
    from nextcloud_mcp_server.observability import lance_logs
    lance_logs.install(max_lines=20)
    release = threading.Event()

    class Blocking(logging.Handler):
        def emit(self, record):
            if record.name.startswith("lance."):
                release.wait()

    logging.getLogger().addHandler(Blocking())

import nextcloud_mcp_server.vector.store.lance  # install() + import lance
from nextcloud_mcp_server.vector.store.lance import commit_store as cs
from tests.unit.vector.store import test_lance_commit_store as t


class Legacy(cs.PostgresNamespace):
    def _published(self, table_id, row):
        return row


tmp = Path(sys.argv[1])
db = t._sqlite_db(tmp)
folder = tmp / "t"
folder.mkdir()
if mode == "block":
    store = t._ready(t._store(folder, t._ns(db, folder)))
    started = time.monotonic()
    for i in range(5):
        asyncio.run(store.upsert_chunks([t._chunk(i)]))
    print(f"LANCE-DONE {time.monotonic() - started:.1f}", file=sys.stderr, flush=True)
    release.set()
    time.sleep(0.5)
    sys.exit(0)
ns = t._ns(db, folder, t.CrashBeforeCopy)
store = t._ready(t._store(folder, ns))
ns.crash = True
try:
    asyncio.run(store.upsert_chunks([t._chunk(1)]))
except Exception:
    pass
other = t._ready(t._store(folder, t._ns(db, folder, Legacy)))
other._ds()
if mode == "exit":
    sys.exit(1)
"""


def _run_child(tmp_path: Path, mode: str, **env: str) -> subprocess.CompletedProcess:
    script = tmp_path / "child.py"
    script.write_text(textwrap.dedent(_CHILD))
    child_env = {k: v for k, v in os.environ.items() if not k.startswith("LANCE_")}
    child_env.update(LOG_FORMAT="json", PYTHONPATH=str(ROOT), **env)
    return subprocess.run(
        [sys.executable, str(script), str(tmp_path), mode],
        cwd=ROOT,
        env=child_env,
        capture_output=True,
        text=True,
        timeout=150,
    )


def _json_lines(out: str) -> list[dict]:
    found = []
    for line in out.splitlines():
        try:
            found.append(json.loads(line))
        except ValueError:
            continue
    return found


def _lance_warnings(out: str) -> list[dict]:
    return [
        r
        for r in _json_lines(out)
        if r.get("name", "").startswith("lance.") and r.get("level") == "WARNING"
    ]


# --- parser ---------------------------------------------------------------------


@pytest.mark.unit
@pytest.mark.parametrize(
    ("level", "expected"),
    [
        ("ERROR", logging.ERROR),
        ("WARN ", logging.WARNING),
        ("WARN", logging.WARNING),
        ("INFO ", logging.INFO),
        ("DEBUG", logging.DEBUG),
        ("TRACE", logging.DEBUG),
    ],
)
@pytest.mark.parametrize(
    "ts",
    [
        "2026-01-02T03:04:05Z",
        "2026-01-02T03:04:05.123Z",
        "2026-01-02T03:04:05.123456789Z",
    ],
)
def test_a_header_becomes_the_mapped_level_and_logger(level, expected, ts):
    raw = f"[{ts} {level} lance_table::io::commit::external_manifest] a b ]c\n"
    name, got, message = lance_logs.parse(raw.encode())
    assert name == "lance.lance_table.io.commit.external_manifest"
    assert got == expected
    assert message == "a b ]c"


@pytest.mark.unit
def test_a_line_that_does_not_parse_is_a_warning_on_lance():
    assert lance_logs.parse(b"thread panicked at src/x.rs\n") == (
        "lance",
        logging.WARNING,
        "thread panicked at src/x.rs",
    )


@pytest.mark.unit
def test_invalid_utf8_does_not_raise():
    name, level, message = lance_logs.parse(b"[t WARN lance::io] bad \xff\xfe")
    assert (name, level) == ("lance.lance.io", logging.WARNING)
    assert "\ufffd" in message


# --- install() does nothing -----------------------------------------------------


@pytest.fixture
def fresh(monkeypatch):
    monkeypatch.setattr(lance_logs, "_installed", False)
    monkeypatch.delenv("LANCE_LOG_FILE", raising=False)
    monkeypatch.delenv("LANCE_LOG_STYLE", raising=False)
    calls: list[int] = []
    real_pipe = os.pipe
    monkeypatch.setattr(lance_logs.os, "pipe", lambda: calls.append(1) or real_pipe())
    return calls


@pytest.mark.unit
def test_install_keeps_the_operators_log_file(fresh, monkeypatch):
    monkeypatch.setenv("LANCE_LOG_FILE", "/var/log/lance.log")
    monkeypatch.delitem(sys.modules, "lance", raising=False)
    lance_logs.install()
    assert fresh == []
    assert os.environ["LANCE_LOG_FILE"] == "/var/log/lance.log"
    assert "LANCE_LOG_STYLE" not in os.environ


@pytest.mark.unit
def test_install_does_nothing_without_proc(fresh, monkeypatch, tmp_path):
    monkeypatch.setattr(lance_logs, "PROC_FD", str(tmp_path / "missing"))
    monkeypatch.delitem(sys.modules, "lance", raising=False)
    monkeypatch.setenv("LANCE_LOG_STYLE", "always")
    lance_logs.install()
    assert fresh == []
    assert "LANCE_LOG_FILE" not in os.environ
    assert os.environ["LANCE_LOG_STYLE"] == "always"


@pytest.mark.unit
def test_install_does_nothing_once_lance_is_imported(fresh, monkeypatch, caplog):
    monkeypatch.setitem(sys.modules, "lance", object())
    with caplog.at_level(logging.DEBUG, logger=lance_logs.__name__):
        lance_logs.install()
    assert fresh == []
    assert "already imported" in caplog.text
    assert "LANCE_LOG_FILE" not in os.environ
    assert "LANCE_LOG_STYLE" not in os.environ


# --- in a child process ------------------------------------------------------------


@pytest.mark.unit
@needs_proc
def test_a_lance_warning_is_one_json_line(tmp_path):
    proc = _run_child(tmp_path, "warn")
    assert proc.returncode == 0, proc.stderr[-2000:]
    warnings = _lance_warnings(proc.stdout)
    assert warnings, proc.stdout[-2000:] + proc.stderr[-2000:]
    assert all({"level", "name", "message"} <= set(w) for w in warnings)
    assert " WARN " not in proc.stderr


@pytest.mark.unit
@needs_proc
def test_the_last_lance_line_before_exit_is_kept(tmp_path):
    proc = _run_child(tmp_path, "exit")
    assert proc.returncode == 1, proc.stderr[-2000:]
    assert _lance_warnings(proc.stdout), proc.stdout[-2000:]


@pytest.mark.unit
@needs_proc
def test_a_blocked_handler_does_not_block_lance(tmp_path):
    proc = _run_child(tmp_path, "block", LANCE_LOG="debug")
    assert proc.returncode == 0, proc.stderr[-2000:]
    done = [ln for ln in proc.stderr.splitlines() if ln.startswith("LANCE-DONE")]
    assert done and float(done[0].split()[1]) < 120
    dropped = [
        r
        for r in _json_lines(proc.stdout)
        if r.get("level") == "WARNING" and "Dropped" in r.get("message", "")
    ]
    assert dropped, proc.stdout[-2000:]
