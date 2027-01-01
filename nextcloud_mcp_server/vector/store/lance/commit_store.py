"""The Postgres commit store of a Lance table (``LANCE_COMMIT=postgres``, ADR-047).

Lance commits to storage without conditional writes through a namespace
with ``managed_versioning=True``: the writer stages its manifest at
``<final manifest path>-<uuid>`` and calls ``create_table_version``. This
class claims ``(table id, version)`` with a unique row, then copies only the
recorded staging manifest to the final path. A writer whose claim lost never
copies its own.

PgBouncer in transaction mode: connections run in autocommit. A read of one
statement is one round trip (no ``BEGIN``/``COMMIT``); a write of one
statement is atomic on its own; work of several statements runs in an
explicit ``BEGIN`` ... ``COMMIT``. There is no session state (no advisory
lock, no ``LISTEN``, no ``SET`` outside a transaction) and no server-side
prepared statements (``prepare_threshold=None``).
"""

from __future__ import annotations

import logging
import os
import queue
import shutil
import threading
import time
import uuid
from collections.abc import Callable, Generator
from contextlib import contextmanager
from pathlib import Path
from typing import Any, TypeVar

from lance_namespace import LanceNamespace
from lance_namespace_urllib3_client.models import (
    BatchDeleteTableVersionsResponse,
    CreateTableVersionResponse,
    DeclareTableResponse,
    DescribeTableResponse,
    DescribeTableVersionResponse,
    ListTableVersionsResponse,
    TableVersion,
)

from nextcloud_mcp_server import lance_settings as lance_options

logger = logging.getLogger(__name__)

TABLES = "lance_tables"
VERSIONS = "lance_table_versions"

# Tries of the claim and of the lookup after an unknown claim outcome.
CLAIM_TRIES = 3
_STAGING_SUFFIX_LEN = 37  # "-" + a 36-character uuid


class VersionStoreError(RuntimeError):
    """The commit store cannot be used (missing driver, tables or id)."""


class ClaimLost(RuntimeError):
    """Another writer holds the version: Lance retries at a later one."""


class StorageListingInconclusive(RuntimeError):
    """The check whether a table's manifests still exist could not finish.

    Raised instead of a guess: nothing is retired, registered or created,
    and the caller's startup fails, so a restart retries the check. The
    message names no object key.
    """


# The most pages one listing of a ``_versions/`` folder may take before it
# counts as inconclusive. Not measured: at the ~1 s per default-size page seen
# on a folder full of hidden versions, 50 pages bound the check near a minute,
# below a pod's startup budget, while a purged prefix whose hidden versions
# make a few empty pages before the last one still ends within the limit.
LISTING_PAGE_LIMIT = 50


def _inconclusive(reason: str) -> StorageListingInconclusive:
    return StorageListingInconclusive(
        "The check whether the Lance table's manifests still exist could not "
        f"finish ({reason}); nothing was changed, and a restart retries it"
    )


def _f(obj: Any, name: str) -> Any:
    """A request field: Lance passes dicts, tests may pass models."""
    if isinstance(obj, dict):
        return obj.get(name)
    return getattr(obj, name, None)


def _now_ms() -> int:
    return int(time.time() * 1000)


def final_path(staging: str) -> str:
    """``<final>-<uuid>`` -> ``<final>``; a final path is returned as is."""
    if staging.endswith(".manifest"):
        return staging
    return staging[:-_STAGING_SUFFIX_LEN]


# --- database -------------------------------------------------------------


Connect = Callable[[], Any]
T = TypeVar("T")


def psycopg_connect(dsn: str) -> Connect:
    """A connection factory for PgBouncer in transaction mode."""
    try:
        import psycopg  # noqa: PLC0415 -- the postgres extra only
    except ImportError as exc:
        raise VersionStoreError(
            "LANCE_COMMIT=postgres needs psycopg: install the 'postgres' extra"
        ) from exc

    def connect() -> Any:
        # Autocommit: a single-statement read is one round trip. No
        # server-side prepared statements, no session settings.
        return psycopg.connect(
            dsn, autocommit=True, prepare_threshold=None, connect_timeout=10
        )

    return connect


class _Pool:
    """A small connection pool; a broken connection is dropped, not reused.

    Connections are in autocommit (psycopg) or open no transaction for a
    ``SELECT`` (sqlite3): :meth:`read` sends its statement alone,
    :meth:`write` one statement that is atomic on its own, and
    :meth:`transaction` wraps several in an explicit ``BEGIN``.
    """

    def __init__(self, connect: Connect, size: int = 2, paramstyle: str = "%s"):
        self._connect = connect
        self._idle: queue.LifoQueue[Any] = queue.LifoQueue(maxsize=size)
        self.paramstyle = paramstyle

    @contextmanager
    def transaction(self) -> Generator[Any]:
        """One short explicit transaction: commit on success, roll back and
        drop the connection on any error."""
        with self._conn(begin=True) as cur:
            yield cur

    def write(self, fn: Callable[[_Cursor], T]) -> T:
        """One statement that is atomic on its own: no ``BEGIN``. The
        ``commit`` is a no-op on an autocommit connection and ends sqlite3's
        implicit transaction."""
        with self._conn(begin=False) as cur:
            return fn(cur)

    @contextmanager
    def _conn(self, *, begin: bool) -> Generator[Any]:
        try:
            conn = self._idle.get_nowait()
        except queue.Empty:
            conn = self._connect()
        try:
            cur = _Cursor(conn.cursor(), self.paramstyle)
            if begin:
                cur.execute("BEGIN")
            yield cur
            conn.commit()
        except BaseException:
            try:
                conn.rollback()
            except Exception:  # noqa: BLE001 -- the connection is dropped
                pass
            try:
                conn.close()
            except Exception:  # noqa: BLE001
                pass
            raise
        try:
            self._idle.put_nowait(conn)
        except queue.Full:
            conn.close()

    def read(self, fn: Callable[[_Cursor], T]) -> T:
        """Run a read of one statement, with no transaction around it: one
        round trip on an autocommit connection. When a pooled connection fails with
        a connection error (it died while idle: a database or PgBouncer
        restart, an idle timeout), the read is repeated once on a new one."""
        try:
            conn, pooled = self._idle.get_nowait(), True
        except queue.Empty:
            conn, pooled = self._connect(), False
        try:
            return self._once(conn, fn)
        except Exception as exc:
            if not (pooled and is_connection_error(exc)):
                raise
            logger.info(
                "Lance commit store: a pooled connection failed (%s); "
                "repeating the read on a new one",
                type(exc).__name__,
            )
        return self._once(self._connect(), fn)

    def _once(self, conn: Any, fn: Callable[[_Cursor], T]) -> T:
        try:
            result = fn(_Cursor(conn.cursor(), self.paramstyle))
        except BaseException:
            try:
                conn.close()
            except Exception:  # noqa: BLE001 -- the connection is dropped
                pass
            raise
        try:
            self._idle.put_nowait(conn)
        except queue.Full:
            conn.close()
        return result


def is_connection_error(exc: BaseException) -> bool:
    """A connection that is closed or broken, not an error of the SQL."""
    if type(exc).__name__ in ("OperationalError", "InterfaceError"):
        return True
    return "closed" in str(exc).lower()


def is_undefined_table(exc: BaseException) -> bool:
    if getattr(exc, "sqlstate", None) == "42P01":
        return True
    text = str(exc).lower()
    return "no such table" in text or ("relation" in text and "does not exist" in text)


class _Cursor:
    def __init__(self, cur: Any, paramstyle: str) -> None:
        self._cur = cur
        self._style = paramstyle

    def execute(self, sql: str, params: tuple = ()) -> _Cursor:
        if self._style != "%s":
            sql = sql.replace("%s", self._style)
        self._cur.execute(sql, params)
        return self

    def fetchone(self) -> Any:
        return self._cur.fetchone()

    def fetchall(self) -> list[Any]:
        return list(self._cur.fetchall())

    @property
    def rowcount(self) -> int:
        return self._cur.rowcount


# --- storage --------------------------------------------------------------


class Storage:
    """The few object operations the commit store makes itself."""

    def size(self, path: str) -> int | None:  # pragma: no cover - interface
        raise NotImplementedError

    def copy(self, src: str, dst: str) -> None:  # pragma: no cover
        raise NotImplementedError

    def any_under(self, prefix: str) -> bool:  # pragma: no cover
        raise NotImplementedError


def _local(path: str) -> str:
    path = path.removeprefix("file://")
    return path if path.startswith("/") else "/" + path


class LocalStorage(Storage):
    def size(self, path: str) -> int | None:
        try:
            return os.stat(_local(path)).st_size
        except FileNotFoundError:
            return None

    def copy(self, src: str, dst: str) -> None:
        # Copy to a temporary name, then rename: a reader never sees half a
        # manifest. The content is the same for every copier of one version.
        dst_local = _local(dst)
        tmp = f"{dst_local}.{uuid.uuid4().hex}.tmp"
        shutil.copyfile(_local(src), tmp)
        os.replace(tmp, dst_local)

    def any_under(self, prefix: str) -> bool:
        folder = Path(_local(prefix))
        return folder.is_dir() and any(folder.iterdir())


class S3Storage(Storage):
    def __init__(self, client: Any, bucket: str) -> None:
        self.client = client
        self.bucket = bucket

    def _key(self, path: str) -> str:
        if "://" in path:
            path = path.split("://", 1)[1].split("/", 1)[1]
        # Lance passes other paths without the bucket: a first folder named
        # like the bucket is part of the key.
        return path.lstrip("/")

    def size(self, path: str) -> int | None:
        try:
            head = self.client.head_object(Bucket=self.bucket, Key=self._key(path))
        except Exception as exc:  # noqa: BLE001 -- 404 means missing
            status = getattr(exc, "response", {}).get("ResponseMetadata", {})
            if status.get("HTTPStatusCode") == 404:
                return None
            raise
        return int(head["ContentLength"])

    def copy(self, src: str, dst: str) -> None:
        self.client.copy_object(
            Bucket=self.bucket,
            Key=self._key(dst),
            CopySource={"Bucket": self.bucket, "Key": self._key(src)},
        )

    def any_under(self, prefix: str) -> bool:
        """True as soon as a page holds a key; False only when the last page
        (``IsTruncated`` false) is reached with no key on any page.

        A plain ``ListObjectsV2`` at the server's default page size: never a
        version listing (a tenant gateway refuses those), never ``MaxKeys=1``
        (slower on a folder of many hidden versions). An empty page may still
        be truncated, so only the last page can prove the folder empty; a
        truncated page without a continuation token, a failed call or more
        than ``LISTING_PAGE_LIMIT`` pages raise
        :class:`StorageListingInconclusive`.
        """
        key = self._key(prefix).rstrip("/") + "/"
        token: str | None = None
        for _page in range(LISTING_PAGE_LIMIT):
            kwargs: dict[str, Any] = {"Bucket": self.bucket, "Prefix": key}
            if token is not None:
                kwargs["ContinuationToken"] = token
            try:
                listed = self.client.list_objects_v2(**kwargs)
            except Exception as exc:  # noqa: BLE001 -- inconclusive, not empty
                # The type only: storage errors name the key.
                raise _inconclusive(
                    f"the listing failed with {type(exc).__name__}"
                ) from exc
            if listed.get("KeyCount") or listed.get("Contents"):
                return True
            if not listed.get("IsTruncated"):
                return False
            token = listed.get("NextContinuationToken")
            if not token:
                raise _inconclusive("a truncated page had no continuation token")
        raise _inconclusive(
            f"the listing was still truncated after {LISTING_PAGE_LIMIT} pages"
        )


def storage_for(location: str, s3: lance_options.S3Settings | None) -> Storage:
    if lance_options.is_s3(location):
        from nextcloud_mcp_server.vector.store.lance import probe  # noqa: PLC0415

        bucket, _prefix = probe.split_uri(location)
        return S3Storage(probe.make_client(s3 or lance_options.S3Settings()), bucket)
    return LocalStorage()


# --- the namespace --------------------------------------------------------


class PostgresNamespace(LanceNamespace):
    """A Lance namespace over one table location, versions kept in Postgres.

    ``table_id`` (the id Lance passes as ``_f(request, "id")[-1]``) is the random id
    of the table's registry row; version rows are keyed by it, never by the
    location.
    """

    def __init__(
        self,
        connect: Connect,
        location: str,
        *,
        storage_options: dict[str, str] | None = None,
        storage: Storage | None = None,
        paramstyle: str = "%s",
    ) -> None:
        self._pool = _Pool(connect, paramstyle=paramstyle)
        self.location = location
        self.storage_options = dict(storage_options or {})
        self.storage = storage or LocalStorage()
        self._lock = threading.Lock()

    def namespace_id(self) -> str:
        return f"PostgresNamespace({self.location})"

    # --- registry ----------------------------------------------------------

    def check_tables(self) -> None:
        """Fail with the command to run when the migration has not run."""
        try:
            with self._pool.transaction() as cur:
                cur.execute(f"SELECT 1 FROM {TABLES} WHERE 1 = 0")
                cur.execute(f"SELECT 1 FROM {VERSIONS} WHERE 1 = 0")
        except Exception as exc:
            if not is_undefined_table(exc):
                raise VersionStoreError(
                    "The Lance commit store's database (LANCE_VERSION_STORE_DSN, "
                    "or DATABASE_URL) cannot be reached: "
                    f"{type(exc).__name__}"
                ) from exc
            raise VersionStoreError(
                "The Lance commit store's tables are missing in the database of "
                "LANCE_VERSION_STORE_DSN: run `nextcloud-mcp-server db upgrade "
                "--database-url <that URL>` first"
            ) from exc

    def live_table_id(self) -> str | None:
        row = self._pool.read(
            lambda cur: cur.execute(
                f"SELECT table_id FROM {TABLES} WHERE location = %s "
                "AND retired_at IS NULL",
                (self.location,),
            ).fetchone()
        )
        return row[0] if row else None

    def has_versions(self, table_id: str) -> bool:
        row = self._pool.read(
            lambda cur: cur.execute(
                f"SELECT 1 FROM {VERSIONS} WHERE table_id = %s LIMIT 1",
                (table_id,),
            ).fetchone()
        )
        return row is not None

    def register(self) -> str:
        """The live table id of the location, a new one when it has none.

        Reuses the live row while it has no version row yet (a creation that
        never committed, or another server's creation in progress).
        """
        existing = self.live_table_id()
        if existing is not None:
            return existing
        new_id = uuid.uuid4().hex
        try:
            self._pool.write(
                lambda cur: cur.execute(
                    f"INSERT INTO {TABLES} (table_id, location, created_at) "
                    "VALUES (%s, %s, %s)",
                    (new_id, self.location, _now_ms()),
                )
            )
        except Exception:
            # Another server registered the location first.
            existing = self.live_table_id()
            if existing is None:
                raise
            return existing
        return new_id

    def retire(self, table_id: str) -> None:
        """Mark a removed table's row retired; its version rows stay."""
        self._pool.write(
            lambda cur: cur.execute(
                f"UPDATE {TABLES} SET retired_at = %s WHERE table_id = %s "
                "AND retired_at IS NULL",
                (_now_ms(), table_id),
            )
        )

    def manifests_exist(self, table_id: str) -> bool:
        """True when any object is under ``<location>/_versions/``: every
        row's final and staging manifest lies in that folder. A listing that
        cannot finish raises :class:`StorageListingInconclusive`."""
        return self.storage.any_under(f"{self.location}/_versions")

    def newest_manifest_exists(self, table_id: str) -> bool | None:
        """Whether the newest version row's manifest exists: its final path,
        and its staging path while the row still names one. None when the
        table has no version row. An error other than "not found" raises
        :class:`StorageListingInconclusive`."""
        latest = self._versions(table_id, descending=True, limit=1)
        if not latest:
            return None
        path = latest[0][1]
        paths = [final_path(path)] + ([path] if final_path(path) != path else [])
        for candidate in paths:
            try:
                if self.storage.size(candidate) is not None:
                    return True
            except Exception as exc:  # noqa: BLE001 -- inconclusive, not missing
                raise _inconclusive(
                    f"the manifest lookup failed with {type(exc).__name__}"
                ) from exc
        return False

    def retired_table_ids(self) -> list[str]:
        """The location's retired table ids, the most recently retired first."""
        rows = self._pool.read(
            lambda cur: cur.execute(
                f"SELECT table_id FROM {TABLES} WHERE location = %s "
                "AND retired_at IS NOT NULL ORDER BY retired_at DESC",
                (self.location,),
            ).fetchall()
        )
        return [r[0] for r in rows]

    def restore(self, table_id: str) -> bool:
        """Clear a retired row's ``retired_at``: one conditional ``UPDATE``.

        False when the row is not retired (another server restored it) or
        the location has a live row already (the partial unique index
        refuses the write). Only a flag is cleared; nothing is deleted.
        """
        try:
            changed = self._pool.write(
                lambda cur: (
                    cur.execute(
                        f"UPDATE {TABLES} SET retired_at = NULL WHERE table_id = %s "
                        "AND retired_at IS NOT NULL",
                        (table_id,),
                    ).rowcount
                )
            )
        except Exception as exc:
            if self._is_unique_violation(exc):
                return False
            raise
        return changed > 0

    # --- what Lance calls ---------------------------------------------------

    def _describe(self) -> dict[str, Any]:
        return {
            "location": self.location,
            "storage_options": self.storage_options or None,
            "managed_versioning": True,
        }

    def declare_table(self, request: Any) -> DeclareTableResponse:
        return DeclareTableResponse(**self._describe())

    def describe_table(self, request: Any) -> DescribeTableResponse:
        return DescribeTableResponse(**self._describe())

    def _row(self, table_id: str, version: int) -> tuple[str, int | None] | None:
        row = self._pool.read(
            lambda cur: cur.execute(
                f"SELECT manifest_path, manifest_size FROM {VERSIONS} "
                "WHERE table_id = %s AND version = %s",
                (table_id, version),
            ).fetchone()
        )
        return (row[0], row[1]) if row else None

    def _insert(self, table_id: str, request: Any) -> None:
        self._pool.write(
            lambda cur: cur.execute(
                f"INSERT INTO {VERSIONS} (table_id, version, manifest_path, "
                "manifest_size, naming_scheme, created_at) "
                "VALUES (%s, %s, %s, %s, %s, %s)",
                (
                    table_id,
                    int(_f(request, "version")),
                    _f(request, "manifest_path"),
                    _f(request, "manifest_size"),
                    _f(request, "naming_scheme"),
                    _now_ms(),
                ),
            )
        )

    def _is_unique_violation(self, exc: BaseException) -> bool:
        if getattr(exc, "sqlstate", None) == "23505":
            return True
        return "unique" in str(exc).lower() or "primary key" in str(exc).lower()

    def claim(self, table_id: str, request: Any) -> bool:
        """Claim the version; True when this call's staging path holds it.

        An error during or after the INSERT's commit leaves the outcome
        unknown: the row is read again, a bounded number of times.
        """
        staging = _f(request, "manifest_path")
        for _attempt in range(CLAIM_TRIES):
            try:
                self._insert(table_id, request)
                return True
            except Exception as exc:  # noqa: BLE001 -- resolved below
                if self._is_unique_violation(exc):
                    row = self._row(table_id, int(_f(request, "version")))
                    return row is not None and row[0] == staging
                logger.warning(
                    "Lance commit store: claim outcome unknown (%s); looking it up",
                    type(exc).__name__,
                )
            row = self._lookup(table_id, int(_f(request, "version")))
            if row is not None:
                return row[0] == staging
        raise ClaimLost(f"version {_f(request, 'version')}: claim not confirmed")

    def _lookup(self, table_id: str, version: int) -> tuple[str, int | None] | None:
        last: Exception | None = None
        for _ in range(CLAIM_TRIES):
            try:
                return self._row(table_id, version)
            except Exception as exc:  # noqa: BLE001 -- retried, then raised
                last = exc
        raise ClaimLost(f"version {version}: claim outcome unknown") from last

    def create_table_version(self, request: Any) -> CreateTableVersionResponse:
        table_id = _f(request, "id")[-1]
        if not self.claim(table_id, request):
            raise ClaimLost(
                f"version {_f(request, 'version')} is held by another writer"
            )
        final = self.complete(
            table_id, int(_f(request, "version")), _f(request, "manifest_path")
        )
        return CreateTableVersionResponse(
            version=TableVersion(
                version=int(_f(request, "version")),
                manifest_path=final,
                manifest_size=_f(request, "manifest_size"),
            )
        )

    def copy_manifest(self, staging: str, final: str) -> None:
        """Copy the recorded staging manifest (tests fail it to simulate a
        crash between claim and copy)."""
        self.storage.copy(staging, final)

    def complete(self, table_id: str, version: int, staging: str) -> str:
        """Copy the recorded staging manifest to its final path and point the
        row at it. Never deletes the staging manifest.

        The copy was just made here, so the row is pointed at it with one
        conditional ``UPDATE``: no re-read, no size check. When it matches
        no row, a reader has completed the commit first (``_published``).
        """
        final = final_path(staging)
        if final == staging:
            return final
        self.copy_manifest(staging, final)
        try:
            self._point(table_id, version, staging, final)
        except Exception:
            # The version is claimed and its final manifest exists: the
            # commit is done. A reader (repair_latest) repairs the row later;
            # raising would make Lance commit the write a second time.
            logger.exception(
                "Lance commit store: version %d committed, but its row still "
                "names the staging manifest",
                version,
            )
        return final

    def repoint(self, table_id: str, version: int, staging: str) -> bool:
        """Point the row at the final manifest once it exists with the
        recorded size; only where the row still names ``staging``."""
        row = self._row(table_id, version)
        if row is None or row[0] != staging:
            return False
        final = final_path(staging)
        size = self.storage.size(final)
        if size is None or (row[1] is not None and size != row[1]):
            return False
        self._point(table_id, version, staging, final)
        return True

    def _point(self, table_id: str, version: int, staging: str, final: str) -> bool:
        """One conditional ``UPDATE``; False when the row no longer names
        ``staging`` (another caller pointed it already): not an error."""
        return (
            self._pool.write(
                lambda cur: (
                    cur.execute(
                        f"UPDATE {VERSIONS} SET manifest_path = %s WHERE table_id = %s "
                        "AND version = %s AND manifest_path = %s",
                        (final, table_id, version, staging),
                    ).rowcount
                )
            )
            > 0
        )

    def repair_latest(self, table_id: str) -> None:
        """After an open: a latest row that still names a staging path is
        pointed at the final manifest the reader copied."""
        latest = self._versions(table_id, descending=True, limit=1)
        if latest and not latest[0][1].endswith(".manifest"):
            version, path = latest[0][0], latest[0][1]
            if self.storage.size(final_path(path)) is None:
                self.copy_manifest(path, final_path(path))
            self.repoint(table_id, version, path)

    def _versions(
        self, table_id: str, *, descending: bool, limit: int | None
    ) -> list[tuple[int, str, int | None, int]]:
        order = "DESC" if descending else "ASC"
        sql = (
            f"SELECT version, manifest_path, manifest_size, created_at "
            f"FROM {VERSIONS} WHERE table_id = %s ORDER BY version {order}"
        )
        params: tuple = (table_id,)
        if limit is not None:
            sql += " LIMIT %s"
            params = (table_id, int(limit))
        return self._pool.read(
            lambda cur: [tuple(r) for r in cur.execute(sql, params).fetchall()]  # type: ignore[misc]
        )

    @staticmethod
    def _version(row: tuple[int, str, int | None, int]) -> TableVersion:
        return TableVersion(
            version=int(row[0]),
            manifest_path=row[1],
            manifest_size=row[2],
            timestamp_millis=int(row[3]),
        )

    def _published(
        self, table_id: str, row: tuple[int, str, int | None, int]
    ) -> tuple[int, str, int | None, int]:
        """The row as Lance must see it: a final manifest path.

        A row that still names a staging path (a writer between claim and
        repoint, or one that died there) has its recorded staging manifest
        copied to the final path, then repointed. Lance would otherwise
        finalize it itself and log that the external manifest index could
        not be updated (``put_if_exists`` is not supported for namespace
        stores). Only the recorded staging path is ever copied, and nothing
        is deleted, so concurrent or repeated calls give the same result.
        A failed copy returns the row as stored, for Lance to try itself.
        """
        version, path, size, created = row
        if path.endswith(".manifest"):
            return row
        final = final_path(path)
        try:
            found = self.storage.size(final)
            if found is None or (size is not None and found != size):
                self.copy_manifest(path, final)
        except Exception as exc:  # noqa: BLE001 -- Lance finalizes it itself
            # The type only: storage errors name the manifest path.
            logger.warning(
                "Lance commit store: could not finish the manifest copy of "
                "version %d on read (%s); Lance finalizes it itself",
                version,
                type(exc).__name__,
            )
            return row
        try:
            self.repoint(table_id, version, path)
        except Exception as exc:  # noqa: BLE001 -- the final manifest exists
            logger.warning(
                "Lance commit store: version %d copied on read, but its row "
                "still names the staging manifest (%s)",
                version,
                type(exc).__name__,
            )
        return (version, final, size, created)

    def describe_table_version(self, request: Any) -> DescribeTableVersionResponse:
        table_id = _f(request, "id")[-1]
        if _f(request, "version") is None:
            rows = self._versions(table_id, descending=True, limit=1)
        else:
            version = int(_f(request, "version"))
            rows = self._pool.read(
                lambda cur: [
                    tuple(r)
                    for r in cur.execute(
                        f"SELECT version, manifest_path, manifest_size, created_at "
                        f"FROM {VERSIONS} WHERE table_id = %s AND version = %s",
                        (table_id, version),
                    ).fetchall()
                ]
            )
        if not rows:
            raise FileNotFoundError(
                f"Lance table version {_f(request, 'version')} not found"
            )
        row = self._published(table_id, rows[0])  # type: ignore[arg-type]
        return DescribeTableVersionResponse(version=self._version(row))

    def list_table_versions(self, request: Any) -> ListTableVersionsResponse:
        table_id = _f(request, "id")[-1]
        rows = self._versions(
            table_id,
            descending=bool(_f(request, "descending")),
            limit=_f(request, "limit"),
        )
        return ListTableVersionsResponse(
            versions=[self._version(self._published(table_id, r)) for r in rows]
        )

    def batch_delete_table_versions(
        self, request: Any
    ) -> BatchDeleteTableVersionsResponse:
        """Remove version rows in the given ranges (start inclusive, end
        exclusive, as Lance defines them); the manifests
        are left to Lance's cleanup."""
        table_id = _f(request, "id")[-1]
        deleted = 0
        with self._pool.transaction() as cur:
            for r in _f(request, "ranges") or []:
                deleted += max(
                    0,
                    cur.execute(
                        f"DELETE FROM {VERSIONS} WHERE table_id = %s "
                        "AND version >= %s AND version < %s",
                        (
                            table_id,
                            int(_f(r, "start_version")),
                            int(_f(r, "end_version")),
                        ),
                    ).rowcount,
                )
        return BatchDeleteTableVersionsResponse(deleted_count=deleted)
