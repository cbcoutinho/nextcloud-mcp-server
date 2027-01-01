"""The stall watchdog of the index commands (ADR-047 §8)."""

from __future__ import annotations

import subprocess
import sys
import textwrap
import time
from types import SimpleNamespace

import pytest
from lance.progress import IndexProgress

from nextcloud_mcp_server import build_watchdog
from nextcloud_mcp_server.vector.store.lance.store import LanceVectorStore

pytestmark = pytest.mark.unit

TIMEOUT = 100.0
STEP = 10.0


class Fake:
    """A clock and a CPU time that grows at ``share`` of one core."""

    def __init__(self) -> None:
        self.now = 0.0
        self.cpu = 0.0
        self.share = 0.0
        self.exits: list[int] = []

    def advance(self, seconds: float) -> None:
        self.now += seconds
        self.cpu += seconds * self.share


def _watchdog(fake: Fake, timeout: float = TIMEOUT) -> build_watchdog.StallWatchdog:
    return build_watchdog.StallWatchdog(
        "vector-store build-index",
        timeout,
        clock=lambda: fake.now,
        cpu_time=lambda: fake.cpu,
        interval=STEP,
        exit=fake.exits.append,
    )


def _run(fake, watchdog, seconds, share, note=None) -> float | None:
    """Advance in steps; the time the watchdog fired, or None."""
    fake.share = share
    end = fake.now + seconds
    while fake.now < end:
        fake.advance(STEP)
        if note is not None:
            note(watchdog)
        if watchdog.check():
            return fake.now
    return None


def _errors(caplog) -> list[str]:
    return [r.getMessage() for r in caplog.records if r.levelname == "ERROR"]


def test_slow_cpu_growth_fires_after_a_full_window(caplog):
    fake = Fake()
    watchdog = _watchdog(fake)
    with caplog.at_level("INFO"):
        fired = _run(fake, watchdog, 3 * TIMEOUT, share=0.01)
    assert fired == TIMEOUT  # judged only once a full window has passed
    assert fake.exits == [1]
    errors = _errors(caplog)
    assert len(errors) == 1
    line = errors[0]
    assert "LANCE_INDEX_BUILD_STALL_TIMEOUT" in line
    assert "last stage: before the first stage" in line
    assert "CPU 1.00% of one core" in line
    assert "5%" in line


def test_last_stage_is_named(caplog):
    fake = Fake()
    watchdog = _watchdog(fake)
    watchdog.note("train_ivf")
    with caplog.at_level("ERROR"):
        fired = _run(fake, watchdog, 3 * TIMEOUT, share=0.01)
    assert fired is not None
    assert "last stage: train_ivf" in _errors(caplog)[0]


def test_ten_percent_of_one_core_is_progress():
    fake = Fake()
    watchdog = _watchdog(fake)
    assert _run(fake, watchdog, 10 * TIMEOUT, share=0.10) is None
    assert fake.exits == []


def test_a_progress_event_in_each_window_is_progress():
    fake = Fake()
    watchdog = _watchdog(fake)
    counter = {"steps": 0}

    def note_now_and_then(w):
        counter["steps"] += 1
        if counter["steps"] % 5 == 0:  # every 50 s, within each 100 s window
            build_watchdog.progress_callback(
                IndexProgress(event="progress", stage="train_ivf")
            )

    with build_watchdog.watching("test", 3600):  # makes it the active one
        build_watchdog._active = watchdog
        fired = _run(fake, watchdog, 10 * TIMEOUT, 0.01, note_now_and_then)
    assert fired is None
    assert fake.exits == []
    # Without further events it fires once the last one is a window old.
    assert _run(fake, watchdog, 3 * TIMEOUT, share=0.01) is not None


def test_an_early_burst_cannot_hide_a_later_stall():
    fake = Fake()
    watchdog = _watchdog(fake)
    assert _run(fake, watchdog, TIMEOUT / 10, share=2.0) is None
    burst_end = fake.now
    fired = _run(fake, watchdog, 5 * TIMEOUT, share=0.01)
    assert fired is not None
    assert fired - burst_end >= TIMEOUT  # the burst had left the window
    assert fired - burst_end <= TIMEOUT + 2 * STEP
    assert fake.exits == [1]


def test_zero_turns_the_watchdog_off(caplog):
    with caplog.at_level("INFO"), build_watchdog.watching("test", 0) as watchdog:
        assert watchdog is None
    assert any(
        "LANCE_INDEX_BUILD_STALL_TIMEOUT=0" in r.getMessage() for r in caplog.records
    )


def test_stall_timeout_setting(monkeypatch):
    from nextcloud_mcp_server.config import Settings

    assert Settings().lance_index_build_stall_timeout_seconds() == 900
    off = Settings(lance_index_build_stall_timeout="0")
    assert off.lance_index_build_stall_timeout_seconds() == 0
    with pytest.raises(ValueError, match="LANCE_INDEX_BUILD_STALL_TIMEOUT"):
        Settings(
            lance_index_build_stall_timeout="soon"
        ).lance_index_build_stall_timeout_seconds()


def test_build_vector_index_feeds_the_watchdog():
    fake = Fake()
    seen: dict = {}

    class Dataset:
        def count_rows(self):
            return 1000

        def create_index(self, column, index_type, **kwargs):
            seen.update(kwargs)
            kwargs["progress_callback"](IndexProgress(event="start", stage="shuffle"))

    store = SimpleNamespace(
        _writable=Dataset,
        vector_index_partitions=16,
        vector_index_type="IVF_FLAT",
        vector_index_sample_rate=64,
        dense_dimension=8,
    )
    watchdog = _watchdog(fake)
    build_watchdog._active = watchdog
    try:
        fake.advance(TIMEOUT / 2)
        LanceVectorStore.build_vector_index(store)  # ty: ignore[invalid-argument-type]
    finally:
        build_watchdog._active = None
    assert seen["progress_callback"] is build_watchdog.progress_callback
    assert watchdog._stage == "shuffle"
    assert watchdog._last_event == TIMEOUT / 2


SCRIPT = textwrap.dedent(
    """
    import logging, threading, time
    from nextcloud_mcp_server import build_watchdog

    logging.basicConfig(level=logging.INFO)

    def background():
        while True:
            end = time.perf_counter() + 0.001
            while time.perf_counter() < end:
                pass
            time.sleep(0.1)

    threading.Thread(target=background, daemon=True).start()
    with build_watchdog.watching("vector-store build-index", 2, interval=0.1):
        time.sleep(120)  # the fake blocked build
    """
)


def test_a_blocked_process_ends_with_exit_code_1():
    started = time.monotonic()
    done = subprocess.run(  # noqa: S603 -- our own interpreter and script
        [sys.executable, "-c", SCRIPT],
        capture_output=True,
        text=True,
        timeout=30,
    )
    assert done.returncode == 1, done.stderr
    assert time.monotonic() - started < 15
    assert "stalled" in done.stderr
    assert "LANCE_INDEX_BUILD_STALL_TIMEOUT" in done.stderr
