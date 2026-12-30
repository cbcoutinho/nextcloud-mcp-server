"""Lance's own log lines through Python logging (Deck card #2823).

pylance installs a Rust ``env_logger`` when ``lance`` is imported. Its format
cannot be set, only its target: ``LANCE_LOG_FILE``, read once during the
import. :func:`install` points that file at a pipe, imports ``lance`` and
restores the environment. A reader thread moves the pipe's lines into a
bounded queue (dropping the oldest when full, never calling ``logging``), and
a second thread logs them through the root logger's handlers, so they take
the process's ``LOG_FORMAT``.

An operator who sets ``LANCE_LOG_FILE`` keeps Lance's own file: nothing is
installed then. ``LANCE_LOG`` (the level filter, default ``warn``) works as
before.
"""

from __future__ import annotations

import atexit
import collections
import logging
import os
import re
import sys
import threading
import time

logger = logging.getLogger(__name__)

PROC_FD = "/proc/self/fd"
QUEUE_LINES = 10_000
PIPE_BYTES = 1 << 20
DROP_REPORT_SECONDS = 5.0

_LEVELS = {
    "ERROR": logging.ERROR,
    "WARN": logging.WARNING,
    "INFO": logging.INFO,
    "DEBUG": logging.DEBUG,
    "TRACE": logging.DEBUG,
}
# env_logger's default: "[<timestamp> <LEVEL padded to 5> <target>] <message>".
_HEADER = re.compile(
    r"^\[(?:\S+\s+)?(?P<level>ERROR|WARN|INFO|DEBUG|TRACE)\s+"
    r"(?P<target>[^\s\]]+)\]\s?(?P<message>.*)$",
    re.DOTALL,
)

_installed = False


def parse(raw: bytes) -> tuple[str, int, str]:
    """One line of Lance's -> ``(logger name, level, message)``."""
    line = raw.decode("utf-8", errors="replace").rstrip("\r\n")
    match = _HEADER.match(line)
    if match is None:
        return "lance", logging.WARNING, line
    target = match.group("target").replace("::", ".")
    return f"lance.{target}", _LEVELS[match.group("level")], match.group("message")


class _Relay:
    """The pipe's read end, its line queue and the two threads."""

    def __init__(self, read_fd: int, max_lines: int) -> None:
        self.fd = read_fd
        self.lines: collections.deque[bytes] = collections.deque(maxlen=max_lines)
        self.cond = threading.Condition()
        self.dropped = 0
        self.reported = 0
        self.last_report = 0.0
        self.partial = b""
        self.emit_lock = threading.Lock()
        self.closing = False

    def start(self) -> None:
        threading.Thread(
            target=self._read, name="lance-log-reader", daemon=True
        ).start()
        threading.Thread(
            target=self._emit, name="lance-log-emitter", daemon=True
        ).start()

    # --- reader: no logging here ---------------------------------------------

    def _take(self, data: bytes) -> None:
        with self.cond:
            *complete, self.partial = (self.partial + data).split(b"\n")
            for line in complete:
                if len(self.lines) == self.lines.maxlen:
                    self.dropped += 1
                self.lines.append(line)
            if complete:
                self.cond.notify()

    def _read(self) -> None:
        while True:
            try:
                data = os.read(self.fd, 65536)
            except BlockingIOError:
                if self.closing:
                    return
                continue
            except OSError:
                return
            if not data:
                return
            self._take(data)

    # --- emitter ----------------------------------------------------------------

    def _emit(self) -> None:
        while True:
            with self.cond:
                while not self.lines and not self._drops_due():
                    self.cond.wait(timeout=DROP_REPORT_SECONDS)
            self.flush()

    def _drops_due(self) -> bool:
        return (
            self.dropped > self.reported
            and time.monotonic() - self.last_report >= DROP_REPORT_SECONDS
        )

    def _pop(self) -> bytes | None:
        with self.cond:
            return self.lines.popleft() if self.lines else None

    def flush(self, *, final: bool = False) -> None:
        """Log every queued line, then the dropped-lines count when due."""
        with self.emit_lock:
            while (raw := self._pop()) is not None:
                name, level, message = parse(raw)
                logging.getLogger(name).log(level, "%s", message)
            with self.cond:
                missed = self.dropped - self.reported
                due = missed > 0 and (final or self._drops_due())
                if due:
                    self.reported = self.dropped
                    self.last_report = time.monotonic()
            if due:
                logger.warning(
                    "Dropped %d Lance log lines: the log handler fell behind",
                    missed,
                )

    # --- exit -------------------------------------------------------------------

    def drain(self) -> None:
        """At exit: read what is left in the pipe and log every line."""
        self.closing = True
        try:
            os.set_blocking(self.fd, False)
            while True:
                try:
                    data = os.read(self.fd, 65536)
                except BlockingIOError:
                    break
                if not data:
                    break
                self._take(data)
        except OSError:
            pass  # the pipe is gone: log what was queued
        with self.cond:
            if self.partial:
                self.lines.append(self.partial)
                self.partial = b""
        self.flush(final=True)


def install(max_lines: int = QUEUE_LINES) -> None:
    """Import ``lance`` with its log lines sent through Python logging.

    Once per process. Does nothing when ``lance`` is already imported, when
    the operator set ``LANCE_LOG_FILE``, or without ``/proc/self/fd``.
    """
    global _installed
    if _installed:
        return
    _installed = True
    if "lance" in sys.modules:
        logger.debug("lance is already imported: its log lines stay on stderr")
        return
    if "LANCE_LOG_FILE" in os.environ or not os.path.isdir(PROC_FD):
        return
    read_fd, write_fd = os.pipe()
    try:
        import fcntl  # noqa: PLC0415 -- POSIX only

        fcntl.fcntl(write_fd, fcntl.F_SETPIPE_SZ, PIPE_BYTES)
    except (ImportError, AttributeError, OSError):
        pass  # the default pipe size
    relay = _Relay(read_fd, max_lines)
    relay.start()
    saved = {k: os.environ.get(k) for k in ("LANCE_LOG_FILE", "LANCE_LOG_STYLE")}
    os.environ["LANCE_LOG_FILE"] = f"{PROC_FD}/{write_fd}"
    os.environ["LANCE_LOG_STYLE"] = "never"
    try:
        import lance  # noqa: F401, PLC0415 -- installs Lance's logger
    except ImportError:
        pass  # the store's own import reports the missing extra
    finally:
        for key, value in saved.items():
            if value is None:
                os.environ.pop(key, None)
            else:
                os.environ[key] = value
    # write_fd stays open for the process's life. Registered after logging's
    # own atexit hook, so it runs before logging.shutdown.
    atexit.register(relay.drain)
