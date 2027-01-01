"""Lance settings shared by ``config`` and the Lance store (ADR-047).

This module imports neither ``lance`` nor ``boto3``: ``config`` validates the
``LANCE_*`` settings with it whatever backend is configured. It lives outside
``nextcloud_mcp_server.vector`` so that the core install never loads that package.
"""

from __future__ import annotations

import os
import re
from collections.abc import Mapping
from dataclasses import dataclass
from typing import Any

VECTOR_INDEX_TYPES: tuple[str, ...] = (
    "IVF_FLAT",
    "IVF_PQ",
    "IVF_SQ",
    "IVF_RQ",
    "IVF_HNSW_PQ",
    "IVF_HNSW_SQ",
)

COMMIT_MODES: tuple[str, ...] = ("auto", "conditional", "postgres")

# Session cache defaults: they fit a 1 GiB pod together with the rest of the
# server (pylance's own defaults are 6 GiB and 1 GiB). 512 MiB keeps every
# vector partition and the full-text indexes of about 100,000 chunks, with
# pylance 15 counting the PQ codebook once per cached partition.
DEFAULT_INDEX_CACHE_SIZE_BYTES = 512 * 1024 * 1024
DEFAULT_METADATA_CACHE_SIZE_BYTES = 64 * 1024 * 1024
DEFAULT_PRELOAD_TIMEOUT_SECONDS = 120
# The API server's index watcher (ADR-047 §13): seconds between checks for a
# new or updated index to warm; 0 turns it off.
DEFAULT_INDEX_WATCH_SECONDS = 60
# Cache weight per on-disk index byte for a field the store has never warmed
# (ADR-047 §13), replaced by the ratio the store measures at its first warm-up
# of that field. Constants, not settings.
# Full-text (INVERTED) indexes: measured 2026-12-31, one index per fresh
# process, server 0.311.0, pylance 15.0.0, one segment per index: 1.9 to 2.8
# from 1 million chunks up (5.0 to 5.5 at 10,000 chunks, a few MB too low).
DEFAULT_TEXT_INDEX_CACHE_RATIO = 3.0
# A vector index whose stats cannot be read or lack a field (else the stats
# estimate is used): measured 2026-12-31, same setup, 5.0 at 1 million chunks
# and 15 at 10,000 chunks.
DEFAULT_VECTOR_INDEX_CACHE_RATIO = 8.0
# 0 keeps today's behaviour: the search asks ``nearest`` for exactly ``k``.
# Provisional index defaults (ADR-047 §8), measured on about 100,000 chunks.
DEFAULT_SEARCH_CANDIDATES = 40
AUTO = "auto"
DEFAULT_NPROBES = AUTO
DEFAULT_VECTOR_INDEX_PARTITIONS = AUTO
_ROWS_PER_PARTITION = 3072
_MIN_PARTITIONS = 16
_MAX_PARTITIONS = 1024


@dataclass(frozen=True)
class S3Settings:
    """What the store and the probe client need to reach an ``s3://`` table."""

    endpoint: str | None = None
    region: str | None = None
    access_key_id: str | None = None
    secret_access_key: str | None = None
    path_style: bool = False
    unsigned_payload: bool = False


def is_s3(uri: str) -> bool:
    return uri.strip().lower().startswith("s3://")


def check_table_uri(uri: str) -> None:
    """Local paths, ``file://`` and ``s3://`` only."""
    scheme, sep, _rest = uri.partition("://")
    if sep and scheme.lower() not in ("file", "s3"):
        raise ValueError(
            f"LANCE_TABLE_URI must be a local folder, a file:// URI or an "
            f"s3:// URI; got a {scheme}:// URI"
        )


def check_commit_mode(value: str) -> None:
    if value not in COMMIT_MODES:
        raise ValueError(
            f"LANCE_COMMIT must be one of: {', '.join(COMMIT_MODES)}; got {value!r}"
        )


def check_credentials(s3: S3Settings, environ: Mapping[str, str] | None = None) -> None:
    """Both ``LANCE_*`` keys or neither; ambient ``AWS_*`` keys stop startup.

    Without ``LANCE_*`` keys, Lance's credential chain would read
    ``AWS_ACCESS_KEY_ID`` / ``AWS_SECRET_ACCESS_KEY`` first, which may be the
    keys of another service (for example the Bedrock provider).
    """
    env = os.environ if environ is None else environ
    has_id, has_secret = bool(s3.access_key_id), bool(s3.secret_access_key)
    if has_id != has_secret:
        raise ValueError(
            "LANCE_ACCESS_KEY_ID and LANCE_SECRET_ACCESS_KEY must be set "
            "together, or neither"
        )
    if has_id:
        return
    ambient = [k for k in ("AWS_ACCESS_KEY_ID", "AWS_SECRET_ACCESS_KEY") if env.get(k)]
    if ambient:
        raise ValueError(
            f"{' and '.join(ambient)} set without LANCE_ACCESS_KEY_ID and "
            "LANCE_SECRET_ACCESS_KEY: set LANCE_ACCESS_KEY_ID and "
            "LANCE_SECRET_ACCESS_KEY for the Lance table, or remove the AWS_* keys"
        )


def check_positive(name: str, value: Any) -> None:
    if isinstance(value, bool) or not isinstance(value, int) or value < 1:
        raise ValueError(f"{name} must be a positive integer; got {value!r}")


def is_auto(value: Any) -> bool:
    return isinstance(value, str) and value.strip().lower() == AUTO


def check_auto_or_positive(name: str, value: Any) -> None:
    """``auto`` or a positive integer (LANCE_NPROBES, LANCE_VECTOR_INDEX_PARTITIONS)."""
    if is_auto(value):
        return
    if isinstance(value, bool) or not isinstance(value, int) or value < 1:
        raise ValueError(f"{name} must be 'auto' or a positive integer; got {value!r}")


def auto_partitions(rows: int) -> int:
    """The power of two nearest to rows / 3072, within 16 and 1024.

    The cap keeps the index cache of a 10 million row table near 3.6 GB (about
    10 GB with 4096) and the IVF training sample at 65,536 rows (ADR-047).
    """
    target = rows / _ROWS_PER_PARTITION
    if target <= _MIN_PARTITIONS:
        return _MIN_PARTITIONS
    low = 1 << (int(target).bit_length() - 1)
    best = low if target - low <= 2 * low - target else 2 * low
    return min(_MAX_PARTITIONS, max(_MIN_PARTITIONS, best))


def auto_nprobes(partitions: int) -> int:
    """ceil(partitions / 5), at least 1."""
    return max(1, -(-partitions // 5))


def storage_options(s3: S3Settings) -> dict[str, str]:
    """The ``storage_options`` dict Lance gets for an ``s3://`` table.

    Without keys, none are passed: Lance's own credential chain logs in and
    renews (web identity from the standard variables).
    """
    opts: dict[str, str] = {}
    if s3.endpoint:
        opts["aws_endpoint"] = s3.endpoint
        if s3.endpoint.lower().startswith("http://"):
            opts["allow_http"] = "true"
    if s3.region:
        opts["aws_region"] = s3.region
    if s3.access_key_id and s3.secret_access_key:
        opts["aws_access_key_id"] = s3.access_key_id
        opts["aws_secret_access_key"] = s3.secret_access_key
    if s3.path_style:
        opts["aws_virtual_hosted_style_request"] = "false"
    if s3.unsigned_payload:
        opts["aws_unsigned_payload"] = "true"
    return opts


def _is_postgres(url: str | None) -> bool:
    return bool(url) and url.strip().lower().startswith("postgres")  # type: ignore[union-attr]


def version_store_dsn(explicit: str | None, database_url: str | None) -> str | None:
    """The libpq DSN of the Lance commit store, or None when there is none.

    ``LANCE_VERSION_STORE_DSN`` when set, else ``DATABASE_URL`` when that is a
    Postgres URL (ADR-026). A SQLAlchemy driver tag (``+psycopg``) is removed:
    psycopg wants a plain libpq URL. A non-Postgres ``LANCE_VERSION_STORE_DSN``
    stops startup.
    """
    if explicit and explicit.strip():
        if not _is_postgres(explicit):
            scheme = explicit.split("://", 1)[0]
            raise ValueError(
                "LANCE_VERSION_STORE_DSN must be a PostgreSQL URL; got a "
                f"{scheme!r} URL"
            )
        url = explicit.strip()
    elif _is_postgres(database_url):
        url = (database_url or "").strip()
    else:
        return None
    return re.sub(r"^(postgres(?:ql)?)\+\w+://", r"\1://", url, count=1, flags=re.I)


def no_version_store_error() -> ValueError:
    return ValueError(
        "The Lance commit store needs PostgreSQL: set LANCE_VERSION_STORE_DSN, "
        "or a PostgreSQL DATABASE_URL (neither LANCE_VERSION_STORE_DSN nor "
        "DATABASE_URL is a PostgreSQL URL)"
    )


# Maintenance (ADR-047 §10): compaction, index updates and version cleanup.
DEFAULT_VERSION_RETENTION = "1d"
DEFAULT_MAINTENANCE_INTERVAL = "1d"
_DURATION = re.compile(r"^\s*(\d+)\s*([smhd]?)\s*$", re.I)
_UNIT_SECONDS = {"": 1, "s": 1, "m": 60, "h": 3600, "d": 86400}


def parse_duration(name: str, value: Any) -> int:
    """Seconds of a duration such as ``1d``, ``12h``, ``30m``, ``90s`` or ``3600``.

    ``0`` is allowed (``LANCE_MAINTENANCE_INTERVAL=0`` turns the schedule off).
    """
    if isinstance(value, bool):
        raise ValueError(f"{name} must be a duration such as 1d, 12h or 30m")
    if isinstance(value, int):
        if value < 0:
            raise ValueError(f"{name} must not be negative; got {value!r}")
        return value
    match = _DURATION.match(str(value))
    if match is None:
        raise ValueError(
            f"{name} must be a duration such as 1d, 12h, 30m, 90s or a number "
            f"of seconds; got {value!r}"
        )
    return int(match.group(1)) * _UNIT_SECONDS[match.group(2).lower()]
