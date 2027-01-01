"""The stall watchdog of the ``vector-store`` index commands (ADR-047 §8).

A Lance index build can hang inside Rust: every thread waits on a lock, the
call never returns and raises nothing. Such a process is not at zero CPU
(background threads used 0.3 to 1% of one core in the hung build measured),
so "any CPU growth" is no sign of progress. The watchdog judges progress over
the whole trailing window of ``LANCE_INDEX_BUILD_STALL_TIMEOUT``:

- the CPU time of the process (all threads, Rust's included) used over the
  window, divided by the window's length, is at least ``MIN_CPU_SHARE`` of
  one core; or
- an ``IndexProgress`` event of Lance arrived within the window.

Without either for a full window it logs one ERROR line, flushes the log
handlers and ends the process with exit code 1 through ``os._exit``: the main
thread is blocked in Rust, so an exception would never reach it.

This module imports no Lance: a test drives it in a plain subprocess.
"""

from __future__ import annotations

import logging
import os
import sys
import threading
import time
from collections import deque
from collections.abc import Callable, Generator
from contextlib import contextmanager
from typing import Any

logger = logging.getLogger(__name__)

STALL_TIMEOUT_ENV = "LANCE_INDEX_BUILD_STALL_TIMEOUT"
# Share of one core (CPU seconds per second) that counts as progress: between
# the hung build (0.003 to 0.01) and a working one (several cores).
MIN_CPU_SHARE = 0.05
MAX_SAMPLE_INTERVAL_SECONDS = 30.0
BEFORE_FIRST_STAGE = "before the first stage"
STALL_EXIT_CODE = 1


class StallWatchdog:
    """Ends the process when a build makes no progress for ``timeout`` seconds.

    ``clock``, ``cpu_time``, ``interval`` and ``exit`` are injectable so that
    tests run without waiting; ``check`` takes one sample and judges it.
    """

    def __init__(
        self,
        command: str,
        timeout: float,
        *,
        clock: Callable[[], float] = time.monotonic,
        cpu_time: Callable[[], float] = time.process_time,
        interval: float | None = None,
        exit: Callable[[int], Any] = os._exit,  # noqa: A002
    ) -> None:
        if timeout <= 0:
            raise ValueError("the stall timeout must be positive")
        self.command = command
        self.timeout = float(timeout)
        self.interval = (
            interval
            if interval is not None
            else min(self.timeout / 10, MAX_SAMPLE_INTERVAL_SECONDS)
        )
        self._clock = clock
        self._cpu_time = cpu_time
        self._exit = exit
        self._lock = threading.Lock()
        self._samples: deque[tuple[float, float]] = deque()
        self._started = clock()
        self._samples.append((self._started, cpu_time()))
        self._last_event: float | None = None
        self._stage = BEFORE_FIRST_STAGE
        self._stop = threading.Event()
        self._thread: threading.Thread | None = None
        self.fired = False

    def note(self, stage: str) -> None:
        """A progress event of the build arrived, in ``stage``."""
        with self._lock:
            self._last_event = self._clock()
            self._stage = stage

    def check(self) -> bool:
        """Take one sample; fire (and return True) when the window had no progress."""
        now = self._clock()
        cpu = self._cpu_time()
        with self._lock:
            self._samples.append((now, cpu))
            if now - self._started < self.timeout:
                return False  # judged only once a full window has passed
            window_start = now - self.timeout
            # Keep the latest sample at or before the window's start.
            while len(self._samples) > 1 and self._samples[1][0] <= window_start:
                self._samples.popleft()
            start, start_cpu = self._samples[0]
            span = now - start
            share = (cpu - start_cpu) / span if span > 0 else 0.0
            if share >= MIN_CPU_SHARE:
                return False
            if self._last_event is not None and now - self._last_event <= self.timeout:
                return False
            stage = self._stage
        self._fire(stage, span, share)
        return True

    def _fire(self, stage: str, span: float, share: float) -> None:
        self.fired = True
        logger.error(
            "%s stalled: no progress for %.0f s (last stage: %s; CPU %.2f%% of "
            "one core over the window, below the %.0f%% threshold); ending the "
            "process. Raise %s if a healthy build was stopped",
            self.command,
            span,
            stage,
            share * 100,
            MIN_CPU_SHARE * 100,
            STALL_TIMEOUT_ENV,
        )
        _flush_logs()
        self._exit(STALL_EXIT_CODE)

    def _run(self) -> None:
        while not self._stop.wait(self.interval):
            if self.check():
                return

    def start(self) -> None:
        self._thread = threading.Thread(
            target=self._run, name="lance-build-watchdog", daemon=True
        )
        self._thread.start()

    def stop(self) -> None:
        self._stop.set()
        if self._thread is not None:
            self._thread.join(timeout=5)


def _flush_logs() -> None:
    seen: set[int] = set()
    loggers = [logging.getLogger(), logger]
    for each in loggers:
        current: logging.Logger | None = each
        while current is not None:
            for handler in current.handlers:
                if id(handler) not in seen:
                    seen.add(id(handler))
                    try:
                        handler.flush()
                    except Exception:  # noqa: BLE001,S110 -- exiting anyway
                        pass
            current = current.parent
    for stream in (sys.stdout, sys.stderr):
        try:
            stream.flush()
        except Exception:  # noqa: BLE001,S110 -- exiting anyway
            pass


_active: StallWatchdog | None = None


def progress_callback(event: Any) -> None:
    """The ``progress_callback`` of ``create_index``: feeds the active watchdog.

    Without a running watchdog (the server's upkeep) it does nothing.
    """
    watchdog = _active
    if watchdog is None:
        return
    stage = getattr(event, "stage", None)
    watchdog.note(str(stage) if stage else type(event).__name__)


@contextmanager
def watching(
    command: str, timeout_seconds: float, **kwargs: Any
) -> Generator[StallWatchdog | None]:
    """Run the watchdog for the block; ``timeout_seconds`` 0 turns it off."""
    global _active  # noqa: PLW0603 -- one watchdog per command process
    if timeout_seconds <= 0:
        logger.info("%s: stall watchdog off (%s=0)", command, STALL_TIMEOUT_ENV)
        yield None
        return
    watchdog = StallWatchdog(command, timeout_seconds, **kwargs)
    watchdog.start()
    _active = watchdog
    try:
        yield watchdog
    finally:
        _active = None
        watchdog.stop()
