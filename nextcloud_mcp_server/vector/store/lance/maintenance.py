"""Lance table maintenance (ADR-047 §10): compaction, index updates, cleanup.

``vector-store maintain`` and the in-process schedule both call ``maintain``.
The steps, in this order:

0. open the table (a ``postgres`` table completes a claimed version whose
   manifest was not copied yet; a failure stops the run before any removal);
1. ``compact_files(materialize_deletions_threshold=0)``, so a fragment with a
   single deleted row is rewritten and the deleted text leaves the data files;
2. ``optimize_indices()`` without retraining, so new rows join the indexes,
   and each index's segments become one;
3. on a ``postgres`` table, removal of the version rows older than
   ``LANCE_VERSION_RETENTION`` (never the latest), and of rows left over
   below the oldest version storage still lists;
4. ``cleanup_old_versions`` for the versions older than the same cut-off,
   never with ``delete_unverified``: files of a write that never committed
   go only by Lance's own 7-day rule.

The cut-off (now minus the retention) is taken once per run, before step 3,
and every cleanup call's ``older_than`` is computed from it.

Rows go before files: a crash in between leaves every listed version
openable. The daily run never holds the batching writer: writes keep
committing, and a conflict with compaction is Lance's retryable conflict on
either side.

The upkeep during imports (``upkeep``, ADR-047 §11) holds it once: its
compaction's first ``STEP_ATTEMPTS - 1`` attempts run beside the writes, and
its last attempt (given a ``hold``) runs inside this store's
``Writer.exclusive``, bounded to ``UPKEEP_HOLD_MAX_SOURCE_ROWS`` source rows,
so no batch of this process commits while it reads, rewrites and commits.
Writes that arrive meanwhile wait in the queue and commit after it. The index
update is never held: on the pinned Lance it does not conflict with deletes,
updates or appends, and it runs even after a lost compaction.

One run per table at a time: a claim row in the server's database
(``DATABASE_URL``), 15 minutes long and renewed every minute, taken and
released in short transactions without session state (PgBouncer in
transaction mode).
"""

from __future__ import annotations

import enum
import hashlib
import logging
import threading
import time
import uuid
from collections.abc import AsyncGenerator, Callable, Iterable
from contextlib import asynccontextmanager, nullcontext
from dataclasses import dataclass
from datetime import timedelta
from typing import Any

import sqlalchemy as sa
import sqlalchemy.exc
import sqlalchemy.pool

from nextcloud_mcp_server.config import Settings, get_database_url

logger = logging.getLogger(__name__)

STORE_LABEL = "lance"
CLAIM_SECONDS = 15 * 60
RENEW_SECONDS = 60
FAILED_RUN_WAIT_SECONDS = 60 * 60
STEP_ATTEMPTS = 3
CLEANUP_CALLS = 3
BACKOFF_SECONDS = 1.0
# More than any index has: an index update merges all segments into one. By
# default Lance mostly adds a vector index segment per update, and never compacts
# fragments of different segments together.
# shortcut: rewrites the whole vector index per update, bound it with
# max_rows_to_consolidate when that takes minutes (tables of many million rows).
MERGE_ALL_SEGMENTS = 1_000_000

CLAIMS = "lance_maintenance_claims"
RUNS = "lance_maintenance_runs"
BUILDS = "lance_vector_builds"
# A build start with no recorded end (a process killed during the build, for
# example for memory), or a failed build, blocks another upkeep build this
# long. A conflict or a cancellation is tried again at the next check.
VECTOR_BUILD_RETRY_SECONDS = 60 * 60


class Outcome(enum.Enum):
    DONE = "done"
    SKIPPED = "skipped"


class MaintenanceError(RuntimeError):
    """A run that failed; no success is recorded."""


def table_key(location: str) -> str:
    """A key for the table that carries no tenant or user data."""
    return hashlib.sha256(location.encode()).hexdigest()[:32]


def _now() -> float:
    return time.time()


def sync_url(url: str) -> str:
    """A synchronous SQLAlchemy URL for ``DATABASE_URL``."""
    lowered = url.lower()
    if lowered.startswith("sqlite"):
        return "sqlite://" + url.split("://", 1)[1]
    if lowered.startswith(("postgres://", "postgresql")):
        return "postgresql+psycopg://" + url.split("://", 1)[1]
    return url


class MaintenanceDB:
    """Claim and last-success rows. Every call is one short transaction."""

    def __init__(self, url: str, clock: Callable[[], float] = _now) -> None:
        self.engine = sa.create_engine(sync_url(url), poolclass=sa.pool.NullPool)
        self.clock = clock

    def _ms(self) -> int:
        return int(self.clock() * 1000)

    def take_claim(self, key: str, owner: str) -> bool:
        now = self._ms()
        try:
            with self.engine.begin() as conn:
                conn.execute(
                    sa.text(
                        f"DELETE FROM {CLAIMS} WHERE table_key = :k "
                        "AND expires_at <= :now"
                    ),
                    {"k": key, "now": now},
                )
                conn.execute(
                    sa.text(
                        f"INSERT INTO {CLAIMS} (table_key, owner, expires_at) "
                        "VALUES (:k, :o, :e)"
                    ),
                    {"k": key, "o": owner, "e": now + CLAIM_SECONDS * 1000},
                )
        except sa.exc.IntegrityError:
            return False
        return True

    def renew_claim(self, key: str, owner: str) -> bool:
        with self.engine.begin() as conn:
            result = conn.execute(
                sa.text(
                    f"UPDATE {CLAIMS} SET expires_at = :e "
                    "WHERE table_key = :k AND owner = :o"
                ),
                {"k": key, "o": owner, "e": self._ms() + CLAIM_SECONDS * 1000},
            )
        return result.rowcount > 0

    def release_claim(self, key: str, owner: str) -> None:
        with self.engine.begin() as conn:
            conn.execute(
                sa.text(f"DELETE FROM {CLAIMS} WHERE table_key = :k AND owner = :o"),
                {"k": key, "o": owner},
            )

    def claim_owner(self, key: str) -> str | None:
        """The owner of the table's unexpired claim, or None."""
        with self.engine.begin() as conn:
            row = conn.execute(
                sa.text(
                    f"SELECT owner FROM {CLAIMS} WHERE table_key = :k "
                    "AND expires_at > :now"
                ),
                {"k": key, "now": self._ms()},
            ).first()
        return None if row is None else str(row[0])

    def last_success(self, key: str) -> float | None:
        with self.engine.begin() as conn:
            row = conn.execute(
                sa.text(f"SELECT last_success_at FROM {RUNS} WHERE table_key = :k"),
                {"k": key},
            ).first()
        return None if row is None else row[0] / 1000

    def record_success(self, key: str) -> None:
        at = self._ms()
        with self.engine.begin() as conn:
            updated = conn.execute(
                sa.text(f"UPDATE {RUNS} SET last_success_at = :t WHERE table_key = :k"),
                {"k": key, "t": at},
            ).rowcount
            if not updated:
                conn.execute(
                    sa.text(
                        f"INSERT INTO {RUNS} (table_key, last_success_at) "
                        "VALUES (:k, :t)"
                    ),
                    {"k": key, "t": at},
                )

    def record_build_start(self, key: str, owner: str) -> None:
        """The upkeep run ``owner`` starts the vector build: a start, no end."""
        at = self._ms()
        with self.engine.begin() as conn:
            updated = conn.execute(
                sa.text(
                    f"UPDATE {BUILDS} SET started_at = :t, owner = :o, "
                    "ended_at = NULL, result = NULL WHERE table_key = :k"
                ),
                {"k": key, "o": owner, "t": at},
            ).rowcount
            if not updated:
                conn.execute(
                    sa.text(
                        f"INSERT INTO {BUILDS} "
                        "(table_key, started_at, owner, ended_at, result) "
                        "VALUES (:k, :t, :o, NULL, NULL)"
                    ),
                    {"k": key, "o": owner, "t": at},
                )

    def record_build_end(self, key: str, owner: str, result: str) -> None:
        """The build that ``owner`` started ended with ``result`` (``done``,
        ``conflict``, ``failed`` or ``cancelled``); another owner's start is
        left as it is."""
        with self.engine.begin() as conn:
            conn.execute(
                sa.text(
                    f"UPDATE {BUILDS} SET ended_at = :t, result = :r "
                    "WHERE table_key = :k AND owner = :o AND ended_at IS NULL"
                ),
                {"k": key, "o": owner, "r": result, "t": self._ms()},
            )

    def last_build(self, key: str) -> BuildRecord | None:
        """The table's last recorded upkeep build, or None."""
        with self.engine.begin() as conn:
            row = conn.execute(
                sa.text(
                    f"SELECT started_at, owner, ended_at, result FROM {BUILDS} "
                    "WHERE table_key = :k"
                ),
                {"k": key},
            ).first()
        if row is None:
            return None
        return BuildRecord(
            started=row[0] / 1000,
            owner=str(row[1]),
            ended=None if row[2] is None else row[2] / 1000,
            result=None if row[3] is None else str(row[3]),
        )

    def unended_build_start(self, key: str) -> float | None:
        """The start of a build with no recorded end, or None."""
        last = self.last_build(key)
        return None if last is None or last.ended is not None else last.started


@dataclass(frozen=True)
class BuildRecord:
    """A row of ``lance_vector_builds`` (times in unix seconds)."""

    started: float
    owner: str
    ended: float | None
    result: str | None

    def backoff_seconds(self, now: float) -> float | None:
        """How long ago the start (no end) or the failure (``failed``) was,
        while that is under ``VECTOR_BUILD_RETRY_SECONDS``; else None.

        A ``done``, ``conflict`` or ``cancelled`` end never backs off."""
        if self.ended is None:
            age = now - self.started
        elif self.result == "failed":
            age = now - self.ended
        else:
            return None
        return age if age < VECTOR_BUILD_RETRY_SECONDS else None


def is_commit_conflict(exc: BaseException) -> bool:
    """The store's check (``store.is_commit_conflict``), imported lazily."""
    from nextcloud_mcp_server.vector.store.lance.store import (  # noqa: PLC0415
        is_commit_conflict as conflict,
    )

    return conflict(exc)


def _repeat_on_conflict(
    name: str, fn: Callable[[], Any], sleep: Callable[[float], None]
) -> Any:
    for attempt in range(1, STEP_ATTEMPTS + 1):
        try:
            return fn()
        except Exception as exc:
            if not is_commit_conflict(exc) or attempt == STEP_ATTEMPTS:
                raise
            logger.warning(
                "Lance maintenance: %s conflicted with a concurrent change "
                "(attempt %d of %d); repeating",
                name,
                attempt,
                STEP_ATTEMPTS,
            )
            sleep(BACKOFF_SECONDS * attempt)
    raise AssertionError("unreachable")  # pragma: no cover


def remove_version_rows(store: Any, cutoff: float) -> int:
    """Step 3: drop the version rows older than ``cutoff``, never the latest.

    Also drops rows left over from earlier runs: rows whose version is lower
    than the oldest version storage still lists (their manifest is gone, so
    they are no longer in ``ds.versions()``).
    """
    ds = store._ds()
    latest = ds.latest_version
    listed = [(int(v["version"]), v["timestamp"].timestamp()) for v in ds.versions()]
    old = [v for v, ts in listed if v != latest and ts < cutoff]
    ranges = [{"start_version": v, "end_version": v + 1} for v in sorted(old)]
    oldest = min((v for v, _ts in listed), default=None)
    if oldest is not None and oldest > 1:
        # ``oldest`` <= ``latest`` and the end is exclusive: never the latest.
        ranges.insert(0, {"start_version": 0, "end_version": min(oldest, latest)})
    if not ranges:
        return 0
    response = store._namespace().batch_delete_table_versions(
        {"id": [store._table_id()], "ranges": ranges}
    )
    return int(getattr(response, "deleted_count", 0) or 0)


def cleanup(
    store: Any,
    cutoff: float,
    sleep: Callable[[float], None],
    clock: Callable[[], float] = _now,
) -> Any:
    """Step 4, called again while deletes fail, up to ``CLEANUP_CALLS`` calls.

    Every call removes only versions older than the run's one ``cutoff`` (the
    one step 3 used): ``older_than`` is computed from it at each call, since
    Lance counts it back from the moment of the call.
    """

    def call() -> Any:
        ds = store._ds()
        older_than = timedelta(seconds=max(0.0, clock() - cutoff))
        return ds.cleanup_old_versions(older_than=older_than)

    stats = None
    for attempt in range(1, CLEANUP_CALLS + 1):
        stats = _repeat_on_conflict("cleanup", call, sleep)
        failed = int(getattr(stats, "failed_deletes", 0) or 0)
        if failed == 0:
            return stats
        logger.warning(
            "Lance maintenance: cleanup could not delete %d files (call %d of %d)",
            failed,
            attempt,
            CLEANUP_CALLS,
        )
        if attempt < CLEANUP_CALLS:
            sleep(BACKOFF_SECONDS * attempt)
    raise MaintenanceError(
        f"Lance cleanup could not delete {failed} files after {CLEANUP_CALLS} calls"
    )


def run_steps(
    store: Any,
    retention: timedelta,
    *,
    sleep: Callable[[float], None] = time.sleep,
    clock: Callable[[], float] = _now,
) -> None:
    """Steps 1 to 4 on an opened store (step 0 is ``open_table``)."""
    from nextcloud_mcp_server.vector.store.lance.store import (  # noqa: PLC0415
        COMMIT_METHOD_POSTGRES,
    )

    _repeat_on_conflict(
        "compaction",
        lambda: store._ds().optimize.compact_files(materialize_deletions_threshold=0),
        sleep,
    )
    if store._ds().describe_indices():
        _repeat_on_conflict(
            "index update",
            lambda: store._ds().optimize.optimize_indices(
                num_indices_to_merge=MERGE_ALL_SEGMENTS
            ),
            sleep,
        )
    # One cut-off for steps 3 and 4, taken once: no step removes a version
    # newer than it, so a version never loses its files while its row stays.
    cutoff = clock() - retention.total_seconds()
    if store.method == COMMIT_METHOD_POSTGRES:
        removed = remove_version_rows(store, cutoff)
        logger.info("Lance maintenance: removed %d version rows", removed)
    stats = cleanup(store, cutoff, sleep, clock)
    logger.info(
        "Lance maintenance: removed %d old versions (%d bytes)",
        int(getattr(stats, "old_versions", 0) or 0),
        int(getattr(stats, "bytes_removed", 0) or 0),
    )
    try:
        state = table_state(store._ds())
        export_table_state(state)
        export_vector_index_missing(
            state.vector_index_missing(int(store.exact_scan_max_rows))
        )
    except Exception:  # noqa: BLE001 -- a gauge never fails the run
        logger.warning("Lance maintenance: table state unreadable", exc_info=True)


class BuildPhaseError(RuntimeError):
    """Maintenance succeeded (and is recorded), but an index build failed."""


GROWTH_FACTOR = 2
MISSING = "missing"
GROWTH = "growth"


def _first_line(exc: BaseException) -> str:
    return (str(exc).splitlines() or [""])[0]


def vector_build_reason(store: Any, ds: Any, rows: int) -> str | None:
    """``missing``, ``growth`` (auto partitions at 2x the built ones) or None."""
    from nextcloud_mcp_server import lance_settings  # noqa: PLC0415

    index = store._vector_index(ds, "dense")
    if index is None:
        return MISSING
    if not lance_settings.is_auto(store.vector_index_partitions):
        return None
    built = store._index_partitions(ds, index)
    if lance_settings.auto_partitions(rows) >= GROWTH_FACTOR * built:
        return GROWTH
    return None


def _partitions_for(store: Any, rows: int) -> int:
    from nextcloud_mcp_server import lance_settings  # noqa: PLC0415

    partitions = store.vector_index_partitions
    if lance_settings.is_auto(partitions):
        return lance_settings.auto_partitions(rows)
    return int(partitions)


def build_phase(
    store: Any, max_rows: int, *, timer: Callable[[], float] = time.monotonic
) -> list[str]:
    """The command's index builds, after the recorded success; failed kinds.

    The vector index is built when it is missing or the table outgrew it;
    then the missing scalar and full-text indexes. A table above
    ``max_rows`` gets no build, only one warning; 0 turns the phase off.
    """
    from nextcloud_mcp_server.vector.store.lance import build  # noqa: PLC0415

    if max_rows == 0:
        logger.debug("Lance index build off (LANCE_INDEX_BUILD_MAX_ROWS=0)")
        return []
    ds = store._ds()
    rows = ds.count_rows()
    vector_reason = None
    if rows > store.exact_scan_max_rows:
        vector_reason = vector_build_reason(store, ds, rows)
    else:
        logger.debug(
            "Lance index build: %d rows, at most LANCE_EXACT_SCAN_MAX_ROWS; "
            "no vector index needed",
            rows,
        )
    missing = store.missing_indexes(ds)
    if vector_reason is None and not missing:
        logger.debug("Lance index build: nothing to build")
        return []
    if rows > max_rows:
        wanted = []
        if vector_reason is not None:
            wanted.append(f"vector index ({vector_reason})")
        if missing:
            wanted.append(f"indexes on {', '.join(missing)} ({MISSING})")
        logger.warning(
            "Lance index build skipped: the table has %d rows, above "
            "LANCE_INDEX_BUILD_MAX_ROWS=%d; wanted: %s. This job's memory may "
            "not hold the build: run `nextcloud-mcp-server vector-store "
            "build-index` as a job with more memory, or raise "
            "LANCE_INDEX_BUILD_MAX_ROWS",
            rows,
            max_rows,
            "; ".join(wanted),
        )
        return []
    failed: list[str] = []
    if vector_reason is not None:
        shortfall = build.vector_shortfall(store)
        if shortfall is not None:
            logger.info(shortfall)
        else:
            partitions = _partitions_for(store, rows)
            started = timer()
            try:
                build.build_vector(store)
            except Exception as exc:  # noqa: BLE001 -- logged; the text step goes on
                failed.append(build.VECTOR)
                logger.error(
                    "Lance index build failed: kind=vector reason=%s source=command "
                    "%s: %s seconds=%.1f",
                    vector_reason,
                    type(exc).__name__,
                    _first_line(exc),
                    timer() - started,
                    exc_info=True,
                )
            else:
                logger.info(
                    "Lance index build done: kind=vector reason=%s source=command "
                    "rows=%d partitions=%d seconds=%.1f",
                    vector_reason,
                    rows,
                    partitions,
                    timer() - started,
                )
    if missing:
        started = timer()
        try:
            build.build_text(store)
        except Exception as exc:  # noqa: BLE001 -- logged; reported by the caller
            failed.append(build.TEXT)
            logger.error(
                "Lance index build failed: kind=text reason=%s source=command %s: %s "
                "seconds=%.1f",
                MISSING,
                type(exc).__name__,
                _first_line(exc),
                timer() - started,
                exc_info=True,
            )
        else:
            logger.info(
                "Lance index build done: kind=text reason=%s source=command rows=%d "
                "columns=%s seconds=%.1f",
                MISSING,
                rows,
                ",".join(missing),
                timer() - started,
            )
    return failed


def open_table(settings: Settings) -> Any:
    """Step 0: the existing table, opened as ``build-index`` opens it."""
    from nextcloud_mcp_server.vector.store.lance import build  # noqa: PLC0415

    return build.open_table(settings)


def location_of(settings: Settings) -> str:
    from nextcloud_mcp_server.vector.store.lance.store import (  # noqa: PLC0415
        table_location,
    )

    return table_location(
        settings.lance_table_uri or "", settings.get_collection_name()
    )


class _Renewer:
    """Renews the claim every ``RENEW_SECONDS`` until stopped."""

    def __init__(self, db: MaintenanceDB, key: str, owner: str, every: float) -> None:
        self._stop = threading.Event()
        self._thread = threading.Thread(
            target=self._loop, args=(db, key, owner, every), daemon=True
        )

    def _loop(self, db: MaintenanceDB, key: str, owner: str, every: float) -> None:
        while not self._stop.wait(every):
            try:
                if not db.renew_claim(key, owner):
                    logger.warning(
                        "Lance maintenance: the claim was taken by another run; "
                        "this run goes on"
                    )
            except Exception:  # noqa: BLE001 -- the run goes on
                logger.warning("Lance maintenance: claim renewal failed", exc_info=True)

    def __enter__(self) -> _Renewer:
        self._thread.start()
        return self

    def __exit__(self, *exc: object) -> None:
        self._stop.set()
        self._thread.join()


def _take_claim_after_upkeep(
    db: MaintenanceDB, key: str, owner: str, sleep: Callable[[float], None]
) -> bool:
    """Take the claim; wait (up to one claim length) while an upkeep holds it.

    A claim held by another ``maintain()`` run still skips at once.
    """
    waited = 0.0
    while True:
        if db.take_claim(key, owner):
            return True
        try:
            holder = db.claim_owner(key)
        except Exception:  # noqa: BLE001 -- treated as another run's claim
            logger.warning("Lance maintenance: claim owner unreadable", exc_info=True)
            return False
        if holder is None:
            continue  # released or expired meanwhile: try again at once
        if not holder.startswith(UPKEEP_OWNER_PREFIX) or waited >= CLAIM_SECONDS:
            return False
        if waited == 0:
            logger.info("Lance maintenance: an upkeep holds the claim; waiting")
        sleep(CLAIM_POLL_SECONDS)
        waited += CLAIM_POLL_SECONDS


# --- upkeep during imports (ADR-047 §11) ------------------------------------

SMALL_FRAGMENT_ROWS = 50_000
UPKEEP_MAX_SOURCE_ROWS = 200_000
UPKEEP_INDEX_ROWS_PER_TASK = 200_000
UPKEEP_OWNER_PREFIX = "upkeep:"
# The held last compaction attempt's source-row bound (Q-1: as unheld), and
# the hold length above which it logs a WARNING.
UPKEEP_HOLD_MAX_SOURCE_ROWS = UPKEEP_MAX_SOURCE_ROWS
UPKEEP_HOLD_WARN_SECONDS = 60.0

# ``hold(fn)`` runs ``fn`` with no batch of this process's writer committing
# and returns ``(fn's result, writes that waited)``.
Hold = Callable[[Callable[[], Any]], tuple[Any, int]]
CLAIM_POLL_SECONDS = 5.0


class UpkeepResult(enum.Enum):
    DONE = "done"
    SKIPPED = "skipped"
    BUSY = "busy"
    CONFLICT = "conflict"
    FAILED = "failed"


@dataclass(frozen=True)
class TableState:
    """What the trigger reads: one manifest, no data or index files."""

    fragments: int
    small_fragments: int
    live_rows: int
    unindexed_rows: int
    large_fragment_ids: tuple[int, ...]
    rows_by_fragment: tuple[tuple[int, int], ...] = ()
    vector_index: bool = False

    def vector_index_missing(self, exact_scan_max_rows: int) -> bool:
        """More live rows than an exact scan serves, and no vector index."""
        return self.live_rows > exact_scan_max_rows and not self.vector_index

    def rows_gone_since(self, before: TableState) -> int:
        """Live rows of ``before``'s fragments that are no longer listed."""
        now = {fid for fid, _rows in self.rows_by_fragment}
        return sum(rows for fid, rows in before.rows_by_fragment if fid not in now)


def _live_rows(fragment: Any) -> int:
    md = fragment.metadata
    deletion = getattr(md, "deletion_file", None)
    deleted = int(getattr(deletion, "num_deleted_rows", 0) or 0) if deletion else 0
    return int(md.physical_rows or 0) - deleted


def _is_text_index(index: Any) -> bool:
    """A scalar or full-text index (not a vector index)."""
    return "vector" not in str(getattr(index, "type_url", "")).lower()


def table_state(ds: Any, small_rows: int | None = None) -> TableState:
    """Fragment and index counts from the manifest of the opened ``ds``.

    Unindexed rows: live rows minus the lowest ``num_rows_indexed`` over the
    scalar and full-text indexes (0 when the table has none).
    """
    if small_rows is None:
        small_rows = SMALL_FRAGMENT_ROWS
    small = 0
    large: list[int] = []
    live = 0
    by_id: list[tuple[int, int]] = []
    fragments = ds.get_fragments()
    for fragment in fragments:
        rows = _live_rows(fragment)
        fid = int(fragment.metadata.id)
        by_id.append((fid, rows))
        live += rows
        if rows < small_rows:
            small += 1
        else:
            large.append(fid)
    indices = list(ds.describe_indices())
    indexed = [int(i.num_rows_indexed or 0) for i in indices if _is_text_index(i)]
    unindexed = max(0, live - min(indexed)) if indexed else 0
    return TableState(
        len(fragments),
        small,
        live,
        unindexed,
        tuple(large),
        tuple(by_id),
        any(_is_dense_vector_index(i) for i in indices),
    )


def _is_dense_vector_index(index: Any) -> bool:
    """An IVF index on ``dense`` (the test of ``LanceVectorStore._vector_index``)."""
    return (
        "dense" in list(getattr(index, "field_names", []) or [])
        and "IVF" in str(getattr(index, "index_type", "")).upper()
    )


def export_vector_index_missing(missing: bool) -> None:
    from nextcloud_mcp_server.observability.metrics import (  # noqa: PLC0415
        vector_store_vector_index_missing,
    )

    vector_store_vector_index_missing.labels(store=STORE_LABEL).set(int(missing))


def count_vector_build(result: str) -> None:
    from nextcloud_mcp_server.observability.metrics import (  # noqa: PLC0415
        vector_store_vector_builds_total,
    )

    vector_store_vector_builds_total.labels(store=STORE_LABEL, result=result).inc()


def export_table_state(state: TableState) -> None:
    """Set the fragment and unindexed-row gauges."""
    from nextcloud_mcp_server.observability.metrics import (  # noqa: PLC0415
        vector_store_fragments,
        vector_store_unindexed_rows,
    )

    vector_store_fragments.labels(store=STORE_LABEL).set(state.fragments)
    vector_store_unindexed_rows.labels(store=STORE_LABEL).set(state.unindexed_rows)


def count_upkeep(result: UpkeepResult) -> None:
    from nextcloud_mcp_server.observability.metrics import (  # noqa: PLC0415
        vector_store_upkeep_runs_total,
    )

    vector_store_upkeep_runs_total.labels(store=STORE_LABEL, result=result.value).inc()


@dataclass
class HoldStats:
    """What the held compaction attempt did (``seconds`` None: no hold)."""

    seconds: float | None = None
    rows: int = 0
    waited: int = 0


def _compact(store: Any, max_source_rows: int, small_rows: int | None) -> Any:
    """One bounded compaction of the small fragments, on a fresh handle."""
    ds = store._ds()
    large = list(table_state(ds, small_rows).large_fragment_ids)
    # The target is the bound too: with a hard budget, Lance drops a
    # whole task whose rows exceed it, so a task may hold no more.
    return ds.optimize.compact_files(
        target_rows_per_fragment=max_source_rows,
        max_source_rows=max_source_rows,
        source_budget_mode="hard",
        excluded_fragment_ids=large or None,
    )


def held_compaction(
    store: Any,
    *,
    max_source_rows: int | None = None,
    small_rows: int | None = None,
    stats: HoldStats | None = None,
    timer: Callable[[], float] = time.monotonic,
) -> Any:
    """The held attempt's work: a compaction at ``UPKEEP_HOLD_MAX_SOURCE_ROWS``.

    Fills ``stats`` (seconds and rows compacted) also when it conflicts.
    """
    if max_source_rows is None:
        max_source_rows = UPKEEP_HOLD_MAX_SOURCE_ROWS
    stats = stats if stats is not None else HoldStats()
    started = timer()
    before = table_state(store._ds(), small_rows)
    try:
        return _compact(store, max_source_rows, small_rows)
    finally:
        stats.seconds = timer() - started
        stats.rows = table_state(store._ds(), small_rows).rows_gone_since(before)


def observe_hold(stats: HoldStats) -> None:
    from nextcloud_mcp_server.observability.metrics import (  # noqa: PLC0415
        vector_store_upkeep_write_hold_seconds,
    )

    seconds = stats.seconds or 0.0
    vector_store_upkeep_write_hold_seconds.labels(store=STORE_LABEL).observe(seconds)
    logger.info(
        "Lance upkeep held writes: hold_seconds=%.1f rows_compacted=%d "
        "writes_waited=%d",
        seconds,
        stats.rows,
        stats.waited,
    )
    if seconds > UPKEEP_HOLD_WARN_SECONDS:
        logger.warning(
            "Lance upkeep held this process's writes for %.0f seconds "
            "(warning above %.0f)",
            seconds,
            UPKEEP_HOLD_WARN_SECONDS,
        )


def _compaction_step(
    store: Any,
    *,
    sleep: Callable[[float], None],
    max_source_rows: int,
    small_rows: int | None,
    hold: Hold | None,
    stats: HoldStats,
) -> None:
    """The compaction's attempts; with ``hold``, the last one is held."""
    name = "upkeep compaction"
    if hold is None:
        _repeat_on_conflict(
            name, lambda: _compact(store, max_source_rows, small_rows), sleep
        )
        return
    for attempt in range(1, STEP_ATTEMPTS):
        try:
            _compact(store, max_source_rows, small_rows)
            return
        except Exception as exc:
            if not is_commit_conflict(exc):
                raise
            logger.warning(
                "Lance maintenance: %s conflicted with a concurrent change "
                "(attempt %d of %d); repeating%s",
                name,
                attempt,
                STEP_ATTEMPTS,
                " with this process's writes held"
                if attempt == STEP_ATTEMPTS - 1
                else "",
            )
            sleep(BACKOFF_SECONDS * attempt)
    waited: list[int] = []

    def held() -> Any:
        return held_compaction(store, small_rows=small_rows, stats=stats)

    try:
        _result, count = hold(held)
        waited.append(count)
    finally:
        stats.waited = waited[0] if waited else 0
        # Only a hold whose compaction started is measured: ``hold`` can
        # raise before it runs ``held`` (another loop drives the writer).
        if stats.seconds is not None:
            observe_hold(stats)


def upkeep_steps(
    store: Any,
    *,
    sleep: Callable[[float], None] = time.sleep,
    max_source_rows: int = UPKEEP_MAX_SOURCE_ROWS,
    small_rows: int | None = None,
    stop: threading.Event | None = None,
    hold: Hold | None = None,
    stats: HoldStats | None = None,
) -> None:
    """A bounded compaction of the small fragments, then an index update.

    Fragments of ``small_rows`` live rows or more are excluded; at most
    ``max_source_rows`` rows are read (a hard budget); Lance's default
    deletion threshold. No version is removed, no index is built.

    With ``hold``, the compaction's last attempt runs inside it (bounded to
    ``UPKEEP_HOLD_MAX_SOURCE_ROWS``) and ``stats`` records it. A compaction
    that still conflicts does not skip the index update: the conflict is
    raised after it.
    """
    stats = stats if stats is not None else HoldStats()
    lost: BaseException | None = None
    try:
        _compaction_step(
            store,
            sleep=sleep,
            max_source_rows=max_source_rows,
            small_rows=small_rows,
            hold=hold,
            stats=stats,
        )
    except Exception as exc:
        if not is_commit_conflict(exc):
            raise
        lost = exc
    if stop is not None and stop.is_set():
        logger.info("Lance upkeep stopped before the index update")
    elif store._ds().describe_indices():
        _repeat_on_conflict(
            "upkeep index update",
            lambda: store._ds().optimize.optimize_indices(
                num_indices_to_merge=MERGE_ALL_SEGMENTS,
                max_rows_per_task=UPKEEP_INDEX_ROWS_PER_TASK,
            ),
            sleep,
        )
    if lost is not None:
        raise lost


# --- key-index refresh during imports (ADR-047 §11) -------------------------

# The write-path indexes: the BTREE on ``id`` (``merge_insert("id")``) and the
# BTREEs of every column the write path's delete predicates name
# (``cleanup_selection``, the placeholder and dead-letter selections,
# ``delete_documents``). Lance scans the unindexed rows for every predicate
# column whose index is behind, so all of them are kept current together.
WRITE_PATH_INDEX_COLUMNS: tuple[str, ...] = (
    "id",
    "doc_id",
    "doc_type",
    "user_id",
    "is_placeholder",
    "vector_kind",
    "chunk_index",
    "dead_letter",
)
KEY_INDEX_COLUMN = "id"
KEY_INDEX_CHECK_SECONDS = 10.0
KEY_INDEX_ATTEMPTS = 2


def _is_btree(index: Any) -> bool:
    return "btree" in str(getattr(index, "index_type", "")).lower()


def _btree_by_column(indices: Any) -> dict[str, Any]:
    """Single-column BTREE indexes by their column."""
    found: dict[str, Any] = {}
    for index in indices:
        fields = list(getattr(index, "field_names", []) or [])
        if len(fields) == 1 and _is_btree(index):
            found[fields[0]] = index
    return found


def write_path_index_names(ds: Any) -> list[str]:
    """The names of the write-path indexes, found by column; a column of
    ``WRITE_PATH_INDEX_COLUMNS`` with no BTREE is skipped (one DEBUG line)."""
    by_column = _btree_by_column(ds.describe_indices())
    names: list[str] = []
    for column in WRITE_PATH_INDEX_COLUMNS:
        index = by_column.get(column)
        if index is None:
            logger.debug("Lance key-index refresh: no BTREE on %s; skipped", column)
            continue
        names.append(str(index.name))
    return names


def key_index_unindexed_rows(ds: Any) -> int:
    """Live rows minus the ``id`` index's ``num_rows_indexed`` (one manifest
    read); 0 when the table has no ``id`` index."""
    index = _btree_by_column(ds.describe_indices()).get(KEY_INDEX_COLUMN)
    if index is None:
        return 0
    live = sum(_live_rows(f) for f in ds.get_fragments())
    return max(0, live - int(index.num_rows_indexed or 0))


def count_key_index_refresh(result: UpkeepResult, seconds: float | None) -> None:
    from nextcloud_mcp_server.observability.metrics import (  # noqa: PLC0415
        vector_store_key_index_refresh_seconds,
        vector_store_key_index_refresh_total,
    )

    vector_store_key_index_refresh_total.labels(
        store=STORE_LABEL, result=result.value
    ).inc()
    if seconds is not None:
        vector_store_key_index_refresh_seconds.labels(store=STORE_LABEL).observe(
            seconds
        )


def refresh_key_indexes(store: Any) -> int:
    """One ``optimize_indices`` over the write-path indexes; no compaction,
    no version cleanup, no index build. Returns the ``id`` index's indexed
    rows afterwards (0 when there is nothing to refresh)."""
    ds = store._ds()
    names = write_path_index_names(ds)
    if not names:
        return 0
    ds.optimize.optimize_indices(
        index_names=names, num_indices_to_merge=MERGE_ALL_SEGMENTS
    )
    index = _btree_by_column(store._ds().describe_indices()).get(KEY_INDEX_COLUMN)
    return int(index.num_rows_indexed or 0) if index is not None else 0


def key_index_refresh(
    store: Any,
    db: MaintenanceDB,
    key: str,
    *,
    owner: str | None = None,
    sleep: Callable[[float], None] = time.sleep,
    timer: Callable[[], float] = time.monotonic,
) -> UpkeepResult:
    """The key-index refresh under the table's claim (owner ``upkeep:…``, so
    ``maintain()`` waits for it); never raises, never fails a write.

    A held claim gives ``SKIPPED`` at once (no wait). A commit conflict is
    tried once more, then gives ``CONFLICT``; any other error ``FAILED``.
    Records no maintenance success.
    """
    return _claimed_index_update(
        "key-index refresh",
        lambda: refresh_key_indexes(store),
        count_key_index_refresh,
        db,
        key,
        owner=owner,
        sleep=sleep,
        timer=timer,
    )


def _claimed_index_update(
    what: str,
    update: Callable[[], int],
    count: Callable[[UpkeepResult, float | None], None],
    db: MaintenanceDB,
    key: str,
    *,
    owner: str | None,
    sleep: Callable[[float], None],
    timer: Callable[[], float],
) -> UpkeepResult:
    """``update()`` under the table's claim, with the rules of the key-index
    refresh (ADR-047 §11): skip when the claim is held, one retry after a
    commit conflict, never raise. ``update`` returns the rows indexed."""
    owner = owner or UPKEEP_OWNER_PREFIX + uuid.uuid4().hex
    started = timer()
    try:
        taken = db.take_claim(key, owner)
    except Exception:  # noqa: BLE001 -- counted as failed
        logger.warning("Lance %s: claim not taken", what, exc_info=True)
        count(UpkeepResult.FAILED, None)
        return UpkeepResult.FAILED
    if not taken:
        logger.info("Lance %s skipped: another run holds the claim", what)
        count(UpkeepResult.SKIPPED, None)
        return UpkeepResult.SKIPPED
    indexed = 0
    result = UpkeepResult.FAILED
    try:
        for attempt in range(1, KEY_INDEX_ATTEMPTS + 1):
            try:
                indexed = update()
                result = UpkeepResult.DONE
                break
            except Exception as exc:  # noqa: BLE001 -- the next trigger tries again
                if not is_commit_conflict(exc):
                    logger.warning("Lance %s failed", what, exc_info=True)
                    result = UpkeepResult.FAILED
                    break
                if attempt == KEY_INDEX_ATTEMPTS:
                    logger.info(
                        "Lance %s: still conflicted after %d "
                        "attempts; the next trigger tries again",
                        what,
                        KEY_INDEX_ATTEMPTS,
                    )
                    result = UpkeepResult.CONFLICT
                    break
                sleep(BACKOFF_SECONDS)
    finally:
        try:
            db.release_claim(key, owner)
        except Exception:  # noqa: BLE001 -- the claim lapses on its own
            logger.warning("Lance %s: claim release failed", what, exc_info=True)
    seconds = timer() - started
    count(result, seconds)
    logger.info(
        "Lance %s %s: rows_indexed=%d seconds=%.1f",
        what,
        result.value,
        indexed,
        seconds,
    )
    return result


# --- list-index update after a large in-place payload update (ADR-047 §11) --

# An in-place payload patch of one of these columns takes every fragment it
# touched out of its LABEL_LIST index (Deck card #2937); small steps rewrite
# rows instead (LANCE_PAYLOAD_REWRITE_MAX_ROWS). ``file_path`` stays with the
# upkeep (Q-6 A).
LIST_INDEX_COLUMNS: tuple[str, ...] = ("acl_principals", "folder_ancestors")


def count_list_index_update(result: UpkeepResult, seconds: float | None) -> None:
    from nextcloud_mcp_server.observability.metrics import (  # noqa: PLC0415
        vector_store_list_index_update_seconds,
        vector_store_list_index_update_total,
    )

    vector_store_list_index_update_total.labels(
        store=STORE_LABEL, result=result.value
    ).inc()
    if seconds is not None:
        vector_store_list_index_update_seconds.labels(store=STORE_LABEL).observe(
            seconds
        )


def list_index_names(ds: Any, columns: Iterable[str]) -> list[str]:
    """The names of the single-column indexes on ``columns``, by column."""
    wanted = set(columns)
    return [
        str(index.name)
        for index in ds.describe_indices()
        if len(list(index.field_names or [])) == 1
        and list(index.field_names)[0] in wanted
    ]


def update_list_indexes(store: Any, columns: Iterable[str]) -> int:
    """One named ``optimize_indices(num_indices_to_merge=MERGE_ALL_SEGMENTS)``
    over the list indexes of ``columns``; returns the rows the least current
    of them indexes afterwards (0 when there is none)."""
    names = list_index_names(store._ds(), columns)
    if not names:
        return 0
    store._ds().optimize.optimize_indices(
        index_names=names, num_indices_to_merge=MERGE_ALL_SEGMENTS
    )
    after = [
        int(i.num_rows_indexed or 0)
        for i in store._ds().describe_indices()
        if str(i.name) in names
    ]
    return min(after) if after else 0


def list_index_update(
    store: Any,
    db: MaintenanceDB,
    key: str,
    columns: Iterable[str],
    *,
    owner: str | None = None,
    sleep: Callable[[float], None] = time.sleep,
    timer: Callable[[], float] = time.monotonic,
) -> UpkeepResult:
    """The list-index update under the table's claim, with the rules of the
    key-index refresh; never raises, never fails a write."""
    cols = tuple(columns)
    return _claimed_index_update(
        "list-index update",
        lambda: update_list_indexes(store, cols),
        count_list_index_update,
        db,
        key,
        owner=owner,
        sleep=sleep,
        timer=timer,
    )


def request_list_index_update(columns: Iterable[str]) -> None:
    """The store's hook after an in-place payload update of a list column:
    asks the runner, if any, for one list-index update."""
    runner = _runner
    if runner is not None:
        runner.request_list_index(columns)


class _BuildLost(Exception):
    """The upkeep's vector build lost every attempt to a concurrent change."""


class _BuildFailed(Exception):
    """The upkeep's vector build failed otherwise (already logged)."""


def vector_build_blocked(store: Any, db: MaintenanceDB, key: str) -> str | None:
    """Why the upkeep builds no vector index now (counted and logged), or None.

    ``backoff``: a start with no end, or a failure, under
    ``VECTOR_BUILD_RETRY_SECONDS`` ago. ``shortfall``: too few rows to train.
    The runner asks before the parse gate and the claim; the build asks again
    under the claim, for the race with another process.
    """
    from nextcloud_mcp_server.vector.store.lance import build  # noqa: PLC0415

    last = db.last_build(key)
    age = None if last is None else last.backoff_seconds(db.clock())
    if last is not None and age is not None:
        logger.info(
            "Lance index build backed off: kind=vector reason=%s source=upkeep; "
            "a build %s %.0f seconds ago",
            MISSING,
            "started with no recorded end" if last.ended is None else "failed",
            age,
        )
        count_vector_build("backoff")
        return "backoff"
    shortfall = build.vector_shortfall(store)
    if shortfall is not None:
        if not _logged_once("shortfall"):
            logger.info(shortfall)
        count_vector_build("shortfall")
        return "shortfall"
    return None


def upkeep_vector_build(
    store: Any,
    db: MaintenanceDB,
    key: str,
    *,
    owner: str,
    timer: Callable[[], float] = time.monotonic,
) -> str:
    """The upkeep's build of a missing vector index; the counted result.

    Runs under the upkeep's claim (``owner``) and never inside the writer's
    hold: a vector index commits on top of a concurrent delete, append or
    update, and only a compaction can make it lose. Results: ``done``,
    ``backoff`` and ``shortfall`` (``vector_build_blocked``), ``conflict``
    (raises ``_BuildLost``) and ``failed`` (``_BuildFailed``). Each end is
    recorded under ``owner``; a failure backs off, a conflict does not.
    """
    from nextcloud_mcp_server.vector.store.lance import build  # noqa: PLC0415

    blocked = vector_build_blocked(store, db, key)
    if blocked is not None:
        return blocked
    rows = store._ds().count_rows()
    partitions = _partitions_for(store, rows)
    started = timer()
    db.record_build_start(key, owner)
    result = "failed"
    try:
        build.build_vector(store)
        result = "done"
    except Exception as exc:
        conflict = is_commit_conflict(exc) or isinstance(exc, build.BuildError)
        result = "conflict" if conflict else "failed"
        log = logger.warning if conflict else logger.error
        log(
            "Lance index build %s: kind=vector reason=%s source=upkeep %s: %s "
            "seconds=%.1f",
            "conflicted" if conflict else "failed",
            MISSING,
            type(exc).__name__,
            _first_line(exc),
            timer() - started,
            exc_info=not conflict,
        )
        count_vector_build(result)
        if conflict:
            raise _BuildLost(str(exc)) from exc
        raise _BuildFailed(str(exc)) from exc
    finally:
        _end_build(db, key, owner, result)
    logger.info(
        "Lance index build done: kind=vector reason=%s source=upkeep rows=%d "
        "partitions=%d seconds=%.1f",
        MISSING,
        rows,
        partitions,
        timer() - started,
    )
    count_vector_build("done")
    return "done"


def _end_build(db: MaintenanceDB, key: str, owner: str, result: str) -> None:
    try:
        db.record_build_end(key, owner, result)
    except Exception:  # noqa: BLE001 -- the back-off lapses on its own
        logger.warning("Lance index build: end not recorded", exc_info=True)


_once: set[str] = set()


def _logged_once(what: str) -> bool:
    """True when ``what`` was already logged in this process (then marks it)."""
    if what in _once:
        return True
    _once.add(what)
    return False


def upkeep(
    store: Any,
    db: MaintenanceDB,
    key: str,
    *,
    sleep: Callable[[float], None] = time.sleep,
    renew_every: float = RENEW_SECONDS,
    gate_seconds: float = 0.0,
    timer: Callable[[], float] = time.monotonic,
    max_source_rows: int = UPKEEP_MAX_SOURCE_ROWS,
    owner: str | None = None,
    stop: threading.Event | None = None,
    hold: Hold | None = None,
    compact: bool = True,
    build_vector: bool = False,
    trigger: str | None = None,
) -> UpkeepResult:
    """One upkeep under the table's claim (owner ``upkeep:…``); never raises.

    ``compact`` runs the compaction and index update; ``build_vector`` then
    builds the missing vector index (``upkeep_vector_build``), never held.
    ``trigger`` names what started it in the result line (``threshold``,
    ``settled`` or ``build``); by default ``threshold``, or ``build``
    without ``compact``.

    A held claim gives ``SKIPPED``; a step that still conflicts after its
    repeats gives ``CONFLICT``; any other error ``FAILED``. Records no
    maintenance success. ``hold`` (the runner's) holds this process's writes
    for the compaction's last attempt (see ``upkeep_steps``).
    """
    owner = owner or UPKEEP_OWNER_PREFIX + uuid.uuid4().hex
    started = timer()
    try:
        taken = db.take_claim(key, owner)
    except Exception:  # noqa: BLE001 -- counted as failed
        logger.warning("Lance upkeep: claim not taken", exc_info=True)
        count_upkeep(UpkeepResult.FAILED)
        return UpkeepResult.FAILED
    if not taken:
        logger.info("Lance upkeep skipped: another run holds the table's claim")
        count_upkeep(UpkeepResult.SKIPPED)
        return UpkeepResult.SKIPPED
    before: TableState | None = None
    after: TableState | None = None
    compacted = 0
    stats = HoldStats()
    try:
        with _Renewer(db, key, owner, renew_every):
            before = table_state(store._ds())
            try:
                if compact:
                    upkeep_steps(
                        store,
                        sleep=sleep,
                        max_source_rows=max_source_rows,
                        stop=stop,
                        hold=hold,
                        stats=stats,
                    )
                if build_vector and not (stop is not None and stop.is_set()):
                    upkeep_vector_build(store, db, key, owner=owner, timer=timer)
            finally:
                after = table_state(store._ds())
                compacted = after.rows_gone_since(before)
                export_table_state(after)
                exact = getattr(store, "exact_scan_max_rows", None)
                if build_vector and exact is not None:
                    export_vector_index_missing(after.vector_index_missing(exact))
        result = UpkeepResult.DONE
    except Exception as exc:  # noqa: BLE001 -- the next request tries again
        if isinstance(exc, _BuildLost):
            result = UpkeepResult.CONFLICT
        elif isinstance(exc, _BuildFailed):
            result = UpkeepResult.FAILED  # its one ERROR line is logged
        elif is_commit_conflict(exc):
            logger.warning(
                "Lance upkeep: a step still conflicted after %d attempts "
                "(another process's write won); the next request tries again",
                STEP_ATTEMPTS,
            )
            result = UpkeepResult.CONFLICT
        else:
            logger.exception("Lance upkeep failed")
            result = UpkeepResult.FAILED
    finally:
        try:
            db.release_claim(key, owner)
        except Exception:  # noqa: BLE001 -- the claim lapses on its own
            logger.warning("Lance upkeep: claim release failed", exc_info=True)
    count_upkeep(result)
    logger.info(
        "Lance upkeep %s: fragments=%s->%s rows_compacted=%d "
        "unindexed_rows=%s->%s gate_wait_seconds=%.1f hold_seconds=%s seconds=%.1f "
        "trigger=%s",
        result.value,
        before.fragments if before else "?",
        after.fragments if after else "?",
        compacted,
        before.unindexed_rows if before else "?",
        after.unindexed_rows if after else "?",
        gate_seconds,
        "-" if stats.seconds is None else f"{stats.seconds:.1f}",
        timer() - started,
        trigger or ("threshold" if compact else "build"),
    )
    return result


CHECK_SECONDS = 60.0
GATE_WAIT_SECONDS = 60.0
GATE_WARN_SECONDS = 10 * 60.0
BUSY_STREAK = 3
POLL_SECONDS = 1.0

_runner: UpkeepRunner | None = None


def notify_commit() -> None:
    """The writer's hook after a batch committed: wakes the runner, if any."""
    runner = _runner
    if runner is not None:
        runner.request()


def should_start(
    state: TableState,
    *,
    small_fragments: int,
    unindexed_rows: int,
    interval: float,
    last_start: float | None,
    now: float,
) -> bool:
    """A threshold is reached (0 turns that one off) and the interval passed."""
    if interval <= 0:
        return False
    reached = (small_fragments > 0 and state.small_fragments >= small_fragments) or (
        unindexed_rows > 0 and state.unindexed_rows >= unindexed_rows
    )
    if not reached:
        return False
    return last_start is None or now - last_start >= interval


def _opened_lance_store() -> Any:
    from nextcloud_mcp_server.vector.store.factory import (  # noqa: PLC0415
        opened_vector_store,
    )
    from nextcloud_mcp_server.vector.store.lance.store import (  # noqa: PLC0415
        LanceVectorStore,
    )

    store = opened_vector_store()
    return store if isinstance(store, LanceVectorStore) else None


class UpkeepRunner:
    """Waits for commit requests and starts at most one upkeep at a time.

    ``request`` (the writer's hook) only sets a flag. The runner reads the
    table state at most once per ``CHECK_SECONDS`` and starts an upkeep when
    ``should_start``, or when the table needs its vector index built
    (``build_wanted``, at once); a request while an upkeep runs is dropped.
    Each request also records its commit time for the settled trigger
    (``_settled_step``), which needs no pending request.

    ``parse_gate``: this process parses PDFs, so the upkeep runs under the
    parse gate (and can give ``busy``). Off, the gate is never touched.
    """

    def __init__(
        self,
        settings: Settings,
        db: MaintenanceDB,
        key: str,
        *,
        open_store: Callable[[], Any] = _opened_lance_store,
        clock: Callable[[], float] = time.monotonic,
        run: Callable[..., UpkeepResult] | None = None,
        refresh: Callable[..., UpkeepResult] | None = None,
        list_update: Callable[..., UpkeepResult] | None = None,
        parse_gate: bool = True,
    ) -> None:
        self.parse_gate = parse_gate
        self.exact_scan_max_rows = int(settings.lance_exact_scan_max_rows)
        self.vector_build_max_rows = settings.lance_upkeep_vector_build_max_rows_value()
        self.small_fragments = settings.lance_upkeep_small_fragments_value()
        self.unindexed_rows = settings.lance_upkeep_unindexed_rows_value()
        self.interval = settings.lance_upkeep_min_interval_seconds()
        self.db = db
        self.key = key
        self.open_store = open_store
        self.clock = clock
        self.run_upkeep = run or (lambda store, **kw: upkeep(store, db, key, **kw))
        self.key_index_rows = settings.lance_key_index_unindexed_rows_value()
        self.run_refresh = refresh or (
            lambda store, **kw: key_index_refresh(store, db, key, **kw)
        )
        self.key_requested = False
        self.last_key_check: float | None = None
        self.run_list_update = list_update or (
            lambda store, columns, **kw: list_index_update(
                store, db, key, columns, **kw
            )
        )
        # Columns whose list index an in-place payload update invalidated;
        # several requests before the update starts lead to one update.
        self.list_requested: set[str] = set()
        # Set after an update that did not finish (or found no store): the
        # next attempt waits ``KEY_INDEX_CHECK_SECONDS``.
        self.last_list_attempt: float | None = None
        # The store's writer thread adds to it; the runner reads it.
        self.list_lock = threading.Lock()
        self.parse_slots = int(settings.document_parse_process_slots)
        self.busy_streak = 0
        self.requested = False
        self.running = False
        self.last_check: float | None = None
        self.last_start: float | None = None
        # Whether the last upkeep step's run did the full index update (a
        # compaction run that finished), not only a vector build.
        self.upkeep_indexed = False
        # The settled trigger (ADR-047 §11): armed by a commit since the last
        # compaction start, it starts one upkeep once this process's commits
        # have been quiet for ``settle`` seconds and the table still misses
        # ``settled_rows`` rows in its indexes. Off when either is 0 or the
        # interval is 0.
        self.settle = settings.lance_upkeep_settle_seconds()
        self.settled_rows = settings.lance_upkeep_settled_unindexed_rows_value()
        self.settle_armed = False
        self.last_commit: float | None = None
        self.last_settled: float | None = None

    def request(self) -> None:
        # Recorded also while a run is in progress: a commit during a run
        # arms the next settled check, counted from that commit.
        if self.interval > 0 and self.settle > 0 and self.settled_rows > 0:
            self.last_commit = self.clock()
            self.settle_armed = True
        if self.running:
            return  # requests while an upkeep or a refresh runs are dropped
        if self.interval > 0:
            self.requested = True
        if self.key_index_rows > 0:
            self.key_requested = True

    def request_list_index(self, columns: Iterable[str]) -> None:
        """An in-place payload update invalidated these list indexes. Kept
        while a run is in progress: that run may have read the index before
        this change committed."""
        wanted = {c for c in columns if c in LIST_INDEX_COLUMNS}
        if wanted:
            with self.list_lock:
                self.list_requested |= wanted

    async def step(self) -> UpkeepResult | None:
        """The upkeep's check, then the key-index refresh's check, then the
        list-index update; the result of what ran, or None. One at a time.
        The upkeep goes first: when its run did the full index update, that
        also covers the write-path and list indexes, so those requests are
        then dropped. A build-only run or one that did not finish keeps them."""
        with self.list_lock:
            pending = set(self.list_requested)
        result = await self._upkeep_step()
        if result is not None:
            if self.upkeep_indexed:
                self.key_requested = False
                with self.list_lock:
                    self.list_requested -= pending
            return result
        result = await self._key_index_step()
        if result is not None:
            return result
        return await self._list_index_step()

    async def _list_index_step(self) -> UpkeepResult | None:
        """One named update of the list indexes a large in-place payload
        update invalidated (ADR-047 §11). Independent of the upkeep's
        interval, as the key-index refresh."""
        import anyio  # noqa: PLC0415
        import anyio.to_thread  # noqa: PLC0415

        if self.running:
            return None
        now = self.clock()
        if (
            self.last_list_attempt is not None
            and now - self.last_list_attempt < KEY_INDEX_CHECK_SECONDS
        ):
            return None  # the last attempt did not finish: wait before a retry
        with self.list_lock:
            columns = tuple(sorted(self.list_requested))
            self.list_requested.clear()
        if not columns:
            return None
        store = self.open_store()
        if store is None:
            self._list_retry(columns, now)
            return None
        owner = UPKEEP_OWNER_PREFIX + uuid.uuid4().hex
        self.running = True
        try:
            result = await anyio.to_thread.run_sync(
                lambda: self.run_list_update(store, columns, owner=owner),
                abandon_on_cancel=True,
            )
        except anyio.get_cancelled_exc_class():
            with anyio.CancelScope(shield=True):
                await anyio.to_thread.run_sync(
                    self._release, owner, abandon_on_cancel=True
                )
            raise
        finally:
            self.running = False
        if result is UpkeepResult.DONE:
            self.last_list_attempt = None
        else:
            # Skipped, conflicted or failed: the columns go back and the
            # update is tried again after ``KEY_INDEX_CHECK_SECONDS``, unless
            # an upkeep's full index update covers them first.
            self._list_retry(columns, now)
        return result

    def _list_retry(self, columns: Iterable[str], now: float) -> None:
        with self.list_lock:
            self.list_requested |= set(columns)
        self.last_list_attempt = now

    async def _key_index_step(self) -> UpkeepResult | None:
        """At most every ``KEY_INDEX_CHECK_SECONDS``: a refresh once the ``id``
        index misses ``LANCE_KEY_INDEX_UNINDEXED_ROWS`` rows. Never held
        inside the writer: it does not conflict with this process's writes."""
        import anyio  # noqa: PLC0415
        import anyio.to_thread  # noqa: PLC0415

        if not self.key_requested or self.key_index_rows <= 0:
            return None
        now = self.clock()
        if (
            self.last_key_check is not None
            and now - self.last_key_check < KEY_INDEX_CHECK_SECONDS
        ):
            return None
        self.key_requested = False
        self.last_key_check = now
        store = self.open_store()
        if store is None:
            return None
        rows = await anyio.to_thread.run_sync(
            lambda: key_index_unindexed_rows(store._ds())
        )
        if rows < self.key_index_rows:
            return None
        owner = UPKEEP_OWNER_PREFIX + uuid.uuid4().hex
        self.running = True
        try:
            return await anyio.to_thread.run_sync(
                lambda: self.run_refresh(store, owner=owner),
                abandon_on_cancel=True,
            )
        except anyio.get_cancelled_exc_class():
            with anyio.CancelScope(shield=True):
                await anyio.to_thread.run_sync(
                    self._release, owner, abandon_on_cancel=True
                )
            raise
        finally:
            self.running = False
            self.key_requested = False  # requests during the run are dropped

    async def _upkeep_step(self) -> UpkeepResult | None:
        """The threshold check, then the settled check; the upkeep's result
        or None. Sets ``upkeep_indexed`` when the run did the full index
        update."""
        self.upkeep_indexed = False
        result = await self._threshold_step()
        if result is None:
            result = await self._settled_step()
        return result

    async def _settled_step(self) -> UpkeepResult | None:
        """Once this process's commits have been quiet for ``settle``: one
        table-state read, and an upkeep when it still misses ``settled_rows``
        rows in its indexes. Not held by a threshold upkeep's interval, but
        two settled upkeeps are at least the interval apart: a held-back run
        stays armed and reads the state again once the interval has passed."""
        import anyio.to_thread  # noqa: PLC0415

        # No need to check the settings here: ``request()`` arms the trigger
        # only when the interval, ``settle`` and ``settled_rows`` are all > 0.
        if not self.settle_armed or self.running or self.last_commit is None:
            return None
        now = self.clock()
        if now - self.last_commit < self.settle:
            return None  # not quiet yet: one clock comparison
        if self.last_settled is not None and now - self.last_settled < self.interval:
            return None  # held back by the interval: stays armed
        store = self.open_store()
        if store is None:
            return None
        state = await anyio.to_thread.run_sync(lambda: table_state(store._ds()))
        export_table_state(state)
        if state.unindexed_rows < self.settled_rows:
            self.settle_armed = False  # not worth it: until the next commit
            return None
        build = self.build_wanted(state)
        if build:
            build = await anyio.to_thread.run_sync(self._build_not_blocked, store)
        self.last_settled = now
        return await self._start(
            store, now, compact=True, build=build, trigger="settled"
        )

    async def _threshold_step(self) -> UpkeepResult | None:
        """One check, when requested and due; the upkeep's result or None."""
        import anyio.to_thread  # noqa: PLC0415

        if not self.requested:
            return None
        now = self.clock()
        if self.last_check is not None and now - self.last_check < CHECK_SECONDS:
            return None  # the request waits for the next check
        self.requested = False
        self.last_check = now
        store = self.open_store()
        if store is None:
            return None
        state = await anyio.to_thread.run_sync(lambda: table_state(store._ds()))
        export_table_state(state)
        build = self.build_wanted(state)
        if build:
            # Decided before the gate and the claim: a back-off or a
            # shortfall stops neither PDF parses nor another process.
            build = await anyio.to_thread.run_sync(self._build_not_blocked, store)
        due = should_start(
            state,
            small_fragments=self.small_fragments,
            unindexed_rows=self.unindexed_rows,
            interval=self.interval,
            last_start=self.last_start,
            now=now,
        )
        if not due and not build:
            return None
        return await self._start(store, now, compact=due, build=build)

    async def _start(
        self,
        store: Any,
        now: float,
        *,
        compact: bool,
        build: bool,
        trigger: str | None = None,
    ) -> UpkeepResult:
        """Runs one upkeep through ``_gated``. A compaction start sets
        ``last_start`` and disarms the settled trigger: only a commit after
        this start, or a compaction run that does not finish, arms it again."""
        if compact:
            self.last_start = now
            self.settle_armed = False
        self.running = True
        try:
            result = await self._gated(
                store, compact=compact, build_vector=build, trigger=trigger
            )
        finally:
            self.running = False
            self.requested = False  # requests during the run are dropped
        # A build-only run (``compact=False``) calls no ``optimize_indices``.
        self.upkeep_indexed = compact and result is UpkeepResult.DONE
        if compact and result is not UpkeepResult.DONE and self._settled_on():
            # Gated, claimed elsewhere, conflicted or failed, threshold or
            # settled: at the end of an import no commit follows to arm it
            # again, so it stays armed (a settled retry waits for the
            # interval since the last settled start).
            self.settle_armed = True
        if result is UpkeepResult.BUSY:
            self.busy_streak += 1
        elif result is not UpkeepResult.FAILED:
            self.busy_streak = 0
        return result

    def _settled_on(self) -> bool:
        """The settled trigger is on: the interval, ``settle`` and
        ``settled_rows`` are all > 0, and a commit has been recorded."""
        return (
            self.interval > 0
            and self.settle > 0
            and self.settled_rows > 0
            and self.last_commit is not None
        )

    def build_wanted(self, state: TableState) -> bool:
        """The vector index is missing above the threshold and the upkeep may
        build it (``LANCE_UPKEEP_VECTOR_BUILD_MAX_ROWS``). Sets the gauge."""
        missing = state.vector_index_missing(self.exact_scan_max_rows)
        export_vector_index_missing(missing)
        if not missing:
            return False
        if not _logged_once("wanted"):
            logger.info(
                "Lance vector index build wanted: rows=%d above "
                "LANCE_EXACT_SCAN_MAX_ROWS=%d and no vector index",
                state.live_rows,
                self.exact_scan_max_rows,
            )
        if self.vector_build_max_rows == 0:
            return False
        if state.live_rows > self.vector_build_max_rows:
            count_vector_build("too_large")
            if not _logged_once("too_large"):
                logger.warning(
                    "Lance upkeep builds no vector index: the table has %d rows, "
                    "above LANCE_UPKEEP_VECTOR_BUILD_MAX_ROWS=%d. The daily "
                    "`vector-store maintain` builds it up to "
                    "LANCE_INDEX_BUILD_MAX_ROWS, and `vector-store build-index` "
                    "beyond that",
                    state.live_rows,
                    self.vector_build_max_rows,
                )
            return False
        return True

    def _build_not_blocked(self, store: Any) -> bool:
        try:
            return vector_build_blocked(store, self.db, self.key) is None
        except Exception:  # noqa: BLE001 -- the next check tries again
            logger.warning(
                "Lance index build: check before the gate failed", exc_info=True
            )
            return False

    async def _gated(
        self,
        store: Any,
        *,
        compact: bool = True,
        build_vector: bool = False,
        trigger: str | None = None,
    ) -> UpkeepResult:
        """The upkeep under the parse gate (with ``parse_gate``); the claim is
        taken inside it.

        On cancellation (``in_background`` exits) the runner does not wait
        for a step still running in its thread: it stops further steps,
        releases its own claim (marking its own build ended) and reopens the gate.
        """
        import anyio  # noqa: PLC0415
        import anyio.to_thread  # noqa: PLC0415

        owner = UPKEEP_OWNER_PREFIX + uuid.uuid4().hex
        stop = threading.Event()

        async def call(gate_seconds: float) -> UpkeepResult:
            kwargs: dict[str, Any] = {
                "owner": owner,
                "stop": stop,
                "gate_seconds": gate_seconds,
                "hold": getattr(store, "hold_writes", None),
            }
            if not compact:
                kwargs["compact"] = False
            if build_vector:
                kwargs["build_vector"] = True
            if trigger is not None:
                kwargs["trigger"] = trigger
            try:
                return await anyio.to_thread.run_sync(
                    lambda: self.run_upkeep(store, **kwargs),
                    abandon_on_cancel=True,
                )
            except anyio.get_cancelled_exc_class():
                stop.set()
                with anyio.CancelScope(shield=True):
                    await anyio.to_thread.run_sync(
                        self._release, owner, build_vector, abandon_on_cancel=True
                    )
                raise

        if not self.parse_gate:
            return await call(0.0)

        from nextcloud_mcp_server.document_processors import (  # noqa: PLC0415
            _isolation,
        )

        bound = None if self.busy_streak >= BUSY_STREAK else GATE_WAIT_SECONDS
        gate = _isolation.parse_gate()
        limiter = _isolation.parse_process_limiter(self.parse_slots)
        waited_from = self.clock()
        try:
            async with gate.hold(limiter, bound):
                gate_seconds = self.clock() - waited_from
                held_from = self.clock()
                result = await call(gate_seconds)
                held = self.clock() - held_from
                if held > GATE_WARN_SECONDS:
                    logger.warning(
                        "Lance upkeep held PDF parses back for %.0f seconds", held
                    )
                return result
        except _isolation.GateBusy:
            logger.info(
                "Lance upkeep busy: PDF parses still running after %.0f seconds",
                GATE_WAIT_SECONDS,
            )
            count_upkeep(UpkeepResult.BUSY)
            return UpkeepResult.BUSY

    def _release(self, owner: str, build_vector: bool = False) -> None:
        if build_vector:
            # Ends only a build this run started (owner); another process's
            # start is left as it is.
            _end_build(self.db, self.key, owner, "cancelled")
        try:
            self.db.release_claim(self.key, owner)
        except Exception:  # noqa: BLE001 -- the claim lapses on its own
            logger.warning("Lance upkeep: claim release failed", exc_info=True)

    async def run(self, sleep: Callable[[float], Any] | None = None) -> None:
        import anyio  # noqa: PLC0415

        sleep = sleep or anyio.sleep
        # One check at start: a restarted process repeats a cut-off build.
        self.requested = self.interval > 0
        while True:
            try:
                await self.step()
            except Exception:  # noqa: BLE001 -- the next request tries again
                logger.warning("Lance upkeep check failed", exc_info=True)
            await sleep(POLL_SECONDS)


async def run_upkeep_runner(settings: Settings) -> None:
    """This process's upkeep runner, registered for the writer's hook."""
    global _runner
    if settings.lance_upkeep_min_interval_seconds() == 0:
        logger.info("Lance upkeep off (LANCE_UPKEEP_MIN_INTERVAL=0)")
        return
    db = MaintenanceDB(get_database_url())
    runner = UpkeepRunner(settings, db, table_key(location_of(settings)))
    _runner = runner
    try:
        await runner.run()
    finally:
        if _runner is runner:
            _runner = None


def is_due(last: float | None, interval: float, now: float) -> bool:
    return last is None or now - last >= interval


def maintain(
    settings: Settings,
    db: MaintenanceDB,
    *,
    scheduled: bool = False,
    open_store: Callable[[Settings], Any] = open_table,
    sleep: Callable[[float], None] = time.sleep,
    renew_every: float = RENEW_SECONDS,
    build_indexes: bool = False,
) -> Outcome:
    """One run: claim, (scheduled: due again?), steps, success, builds, release.

    Returns ``SKIPPED`` when another run holds the claim, or (scheduled only)
    when the table is no longer due after the claim was taken. Raises
    ``MaintenanceError`` or the step's error on a failure.

    ``build_indexes`` (only the ``vector-store maintain`` command) adds the
    build phase after the recorded success, still under the claim: a build
    that fails or is stopped leaves the maintenance done. A failed build
    raises ``BuildPhaseError`` after the claim is released.
    """
    max_rows = settings.lance_index_build_max_rows_value() if build_indexes else 0
    key = table_key(location_of(settings))
    owner = uuid.uuid4().hex
    if not _take_claim_after_upkeep(db, key, owner, sleep):
        logger.info("Lance maintenance skipped: another run holds the table's claim")
        return Outcome.SKIPPED
    try:
        if scheduled:
            interval = settings.lance_maintenance_interval_seconds()
            if not is_due(db.last_success(key), interval, db.clock()):
                logger.info("Lance maintenance skipped: another run finished meanwhile")
                return Outcome.SKIPPED
        retention = timedelta(seconds=settings.lance_version_retention_seconds())
        with _Renewer(db, key, owner, renew_every):
            store = open_store(settings)
            run_steps(store, retention, sleep=sleep, clock=db.clock)
            db.record_success(key)
            logger.info("Lance maintenance finished")
            failed: list[str] = []
            if build_indexes:
                try:
                    failed = [
                        f"{kind} index build" for kind in build_phase(store, max_rows)
                    ]
                except Exception as exc:  # noqa: BLE001 -- maintenance is recorded
                    logger.error(
                        "Lance index build failed: kind=check %s: %s",
                        type(exc).__name__,
                        _first_line(exc),
                        exc_info=True,
                    )
                    failed = ["check before the index build"]
        if failed:
            raise BuildPhaseError(
                f"Lance maintenance succeeded, but the {' and '.join(failed)} "
                "failed; repeat it with `nextcloud-mcp-server "
                "vector-store build-index`"
            )
        return Outcome.DONE
    finally:
        try:
            db.release_claim(key, owner)
        except Exception:  # noqa: BLE001 -- the claim lapses on its own
            logger.warning("Lance maintenance: claim release failed", exc_info=True)


def refresh_metric(db: MaintenanceDB, key: str) -> None:
    from nextcloud_mcp_server.observability.metrics import (  # noqa: PLC0415
        vector_store_maintenance_last_success,
    )

    last = db.last_success(key)
    if last is not None:
        vector_store_maintenance_last_success.labels(store=STORE_LABEL).set(last)


async def run_schedule(
    settings: Settings,
    db: MaintenanceDB | None = None,
    *,
    run: Callable[[], Outcome] | None = None,
    sleep: Callable[[float], Any] | None = None,
) -> None:
    """The in-process schedule: run when due, wait an hour after a failure.

    Due is read from the database (the last success plus the interval, or
    now when no success is recorded), never counted from process start.
    """
    import anyio  # noqa: PLC0415

    interval = settings.lance_maintenance_interval_seconds()
    if interval == 0:
        logger.info("Lance maintenance schedule off (LANCE_MAINTENANCE_INTERVAL=0)")
        return
    db = db or MaintenanceDB(get_database_url())
    key = table_key(location_of(settings))
    sleep = sleep or anyio.sleep
    if run is None:

        def run() -> Outcome:
            return maintain(settings, db, scheduled=True)

    while True:
        try:
            last = await anyio.to_thread.run_sync(db.last_success, key)
        except Exception:  # noqa: BLE001 -- try again later
            logger.warning("Lance maintenance: last success unreadable", exc_info=True)
            await sleep(FAILED_RUN_WAIT_SECONDS)
            continue
        now = db.clock()
        if last is not None and not is_due(last, interval, now):
            await sleep(last + interval - now)
            continue
        try:
            outcome = await anyio.to_thread.run_sync(run)
        except Exception as exc:  # noqa: BLE001 -- the schedule goes on
            logger.error(
                "Lance maintenance failed: %s: %s; next try in 1 hour",
                type(exc).__name__,
                (str(exc).splitlines() or [""])[0],
            )
            outcome = None
        try:
            await anyio.to_thread.run_sync(refresh_metric, db, key)
        except Exception:  # noqa: BLE001
            logger.debug("Lance maintenance metric refresh failed", exc_info=True)
        if outcome is not Outcome.DONE:
            await sleep(FAILED_RUN_WAIT_SECONDS)


async def export_metric(
    settings: Settings, every: float = 60.0, timeout: float = 10.0
) -> None:
    """Refresh the last-success gauge from the database in the background."""
    import anyio  # noqa: PLC0415

    db = MaintenanceDB(get_database_url())
    key = table_key(location_of(settings))
    # An abandoned read keeps its slot until its thread ends, so hung reads must
    # not use up anyio's shared thread limiter. Two slots: one stuck thread does
    # not stop the export.
    limiter = anyio.CapacityLimiter(2)
    while True:
        try:
            with anyio.fail_after(timeout):
                # abandon_on_cancel: the timeout (and shutdown) do not wait
                # for a database read that hangs in its thread.
                await anyio.to_thread.run_sync(
                    refresh_metric, db, key, abandon_on_cancel=True, limiter=limiter
                )
        except Exception:  # noqa: BLE001 -- a slow database never blocks
            logger.debug("Lance maintenance metric refresh failed", exc_info=True)
        await anyio.sleep(every)


def schedules_here(settings: Settings, *, worker: bool) -> bool:
    """The worker schedules with INGEST_QUEUE=postgres, the API server otherwise."""
    if settings.vector_backend != "lance":
        return False
    postgres_queue = (settings.ingest_queue or "").strip().lower() == "postgres"
    return postgres_queue if worker else not postgres_queue


def default_io_buffer_here(settings: Settings, *, worker: bool) -> None:
    """The 256 MiB I/O buffer default in the process that runs the upkeep,
    and in the API server when it runs the vector sync scans (their payload
    steps, ADR-047 §11), also with ``INGEST_QUEUE=postgres``.

    Called at process start, before anything opens a Lance table. Elsewhere
    (ingest workers that run no scan, and a Qdrant backend) the variable is
    left alone. ``LANCE_IO_THREADS`` is never set here: Lance reads it on
    every call, so it would also slow this process's searches.
    """
    scans_here = (
        not worker
        and settings.vector_backend == "lance"
        and bool(getattr(settings, "vector_sync_enabled", False))
    )
    if not (scans_here or schedules_here(settings, worker=worker)):
        return
    import os  # noqa: PLC0415

    from nextcloud_mcp_server.vector.store.lance import build  # noqa: PLC0415

    build.default_io_buffer()
    logger.info(
        "Lance I/O buffer: %s=%s bytes",
        build.IO_BUFFER_ENV,
        os.environ.get(build.IO_BUFFER_ENV),
    )


async def run_in_process(settings: Settings, *, worker: bool) -> None:
    """Start the schedule (when this process schedules) and the gauge export."""
    import anyio  # noqa: PLC0415

    if settings.vector_backend != "lance":
        return
    async with anyio.create_task_group() as tg:
        tg.start_soon(export_metric, settings)
        if schedules_here(settings, worker=worker):
            tg.start_soon(run_schedule, settings)
            tg.start_soon(run_upkeep_runner, settings)


async def _guarded(settings: Settings, worker: bool) -> None:
    try:
        await run_in_process(settings, worker=worker)
    except Exception:  # noqa: BLE001 -- maintenance never stops the server
        logger.exception("Lance maintenance schedule stopped")


@asynccontextmanager
async def in_background(settings: Settings, *, worker: bool) -> AsyncGenerator[None]:
    """Run the schedule and the gauge export beside the body; stop on exit."""
    import anyio  # noqa: PLC0415

    async with anyio.create_task_group() as tg:
        tg.start_soon(_guarded, settings, worker)
        try:
            yield
        finally:
            tg.cancel_scope.cancel()


def background(settings: Settings, *, worker: bool) -> Any:
    """``in_background`` on a Lance store, else a context that does nothing."""
    if settings.vector_backend != "lance":
        return nullcontext()
    return in_background(settings, worker=worker)
