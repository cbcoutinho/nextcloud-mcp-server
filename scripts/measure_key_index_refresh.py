#!/usr/bin/env python3
"""Measure the key-index refresh against its alternatives (ADR-047 §11).

Builds synthetic Lance tables (invented ids and documents, fixed-size random
vectors, short invented text) with the store's index layout for the write
path (BTREEs on ``id`` and the delete predicates' columns, a full-text index
on the text), then grows the unindexed rows in small commits and measures
one upsert of existing ids and one ``cleanup_selection``-shaped delete in
each of five ways:

- ``today``: ``merge_insert("id")`` with the indexes as they are;
- ``no_index``: the same upsert with ``use_index(False)``;
- ``lookup_append``: look the ids up, delete the existing ones, append;
- ``refresh``: the key-index refresh before each measurement;
- ``refresh_no_index``: ``use_index(False)`` while the ``id`` index misses
  fewer than ``--threshold`` rows, the refresh once it misses more.

Usage::

    measure_key_index_refresh.py /tmp/bench            # a local folder
    measure_key_index_refresh.py s3://bucket/prefix    # object storage
    measure_key_index_refresh.py --moto                # in-process moto S3

Storage options come from environment variables only, never from arguments:
``AWS_ACCESS_KEY_ID``, ``AWS_SECRET_ACCESS_KEY``, ``AWS_REGION`` and
``AWS_ENDPOINT_URL`` (plus any ``LANCE_STORAGE_<KEY>=<value>``, passed to
Lance as ``<key>``). Each run writes below the given location in a new folder
and removes only the keys below that folder at the end (with boto3 on
``s3://``, so no folder marker is left behind). On ``s3://`` it commits
without Lance's conditional writes (see ``_no_commit_lock``), so it also runs
on object storage that answers ``If-None-Match`` with 501. The summary names the storage kind
only (``local``, ``s3``, ``moto``): no bucket, host or credential.
"""

from __future__ import annotations

import argparse
import os
import random
import shutil
import sys
import time
import uuid
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from dataclasses import dataclass
from typing import Any

import lance
import pyarrow as pa

WAYS = ("today", "no_index", "lookup_append", "refresh", "refresh_no_index")
BTREE_COLUMNS = ("id", "doc_id", "doc_type", "user_id", "chunk_index", "vector_kind")
DIM = 16
CHUNKS_PER_DOC = 4
MERGE_ALL_SEGMENTS = 1_000_000  # as the store's maintenance

SCHEMA = pa.schema(
    [
        pa.field("id", pa.string()),
        pa.field("doc_id", pa.string()),
        pa.field("doc_type", pa.string()),
        pa.field("user_id", pa.string()),
        pa.field("chunk_index", pa.int64()),
        pa.field("vector_kind", pa.string()),
        pa.field("is_placeholder", pa.bool_()),
        pa.field("text", pa.string()),
        pa.field("vector", pa.list_(pa.float32(), DIM)),
    ]
)


def storage_options_from_env() -> dict[str, str]:
    options: dict[str, str] = {}
    for env, key in (
        ("AWS_ACCESS_KEY_ID", "aws_access_key_id"),
        ("AWS_SECRET_ACCESS_KEY", "aws_secret_access_key"),
        ("AWS_REGION", "aws_region"),
        ("AWS_ENDPOINT_URL", "aws_endpoint"),
    ):
        if os.environ.get(env):
            options[key] = os.environ[env]
    for env, value in os.environ.items():
        if env.startswith("LANCE_STORAGE_"):
            options[env.removeprefix("LANCE_STORAGE_").lower()] = value
    if options.get("aws_endpoint", "").startswith("http://"):
        options.setdefault("allow_http", "true")
    return options


def _docs(prefix: str, n: int, rng: random.Random, etag: str = "a") -> pa.Table:
    rows: dict[str, list[Any]] = {f.name: [] for f in SCHEMA}
    for d in range(n):
        for c in range(CHUNKS_PER_DOC):
            rows["id"].append(f"{prefix}{d}:{c}")
            rows["doc_id"].append(f"{prefix}{d}")
            rows["doc_type"].append("note")
            rows["user_id"].append(f"user{d % 7}")
            rows["chunk_index"].append(c)
            rows["vector_kind"].append("text")
            rows["is_placeholder"].append(False)
            rows["text"].append(f"invented text {etag} {d} {c}")
            rows["vector"].append([rng.random() for _ in range(DIM)])
    return pa.table(rows, schema=SCHEMA)


@dataclass
class Cost:
    reads: int = 0
    read_mb: float = 0.0
    written_mb: float = 0.0
    seconds: float = 0.0


@contextmanager
def _no_commit_lock(_version: int) -> Iterator[None]:
    """A commit lock that does nothing.

    Lance's own commit on S3 writes the manifest with ``If-None-Match: *``,
    which some object storage answers with 501. Passing any ``commit_lock``
    makes Lance commit with a plain ``PUT`` instead. A no-op lock is safe
    only because this script is the single writer of each table: every
    table is new, in the run's own folder, and written from this one
    process, one operation at a time, so no two commits ever race.
    """
    yield


def _lance_kwargs() -> dict[str, Any]:
    kwargs: dict[str, Any] = {"storage_options": OPTIONS}
    if REMOTE:
        kwargs["commit_lock"] = _no_commit_lock
    return kwargs


def _measure(uri: str, op: Callable[[Any], Any]) -> Cost:
    ds = lance.dataset(uri, **_lance_kwargs())
    ds.io_stats_incremental()
    started = time.perf_counter()
    op(ds)
    seconds = time.perf_counter() - started
    stats = ds.io_stats_incremental()
    return Cost(
        int(stats.read_iops),
        getattr(stats, "read_bytes", 0) / 1e6,
        getattr(stats, "written_bytes", 0) / 1e6,
        seconds,
    )


def _btree_names(ds: Any) -> list[str]:
    return [
        i.name
        for i in ds.describe_indices()
        if len(i.field_names) == 1
        and i.field_names[0] in BTREE_COLUMNS
        and "btree" in str(i.index_type).lower()
    ]


def refresh(ds: Any) -> None:
    ds.optimize.optimize_indices(
        index_names=_btree_names(ds), num_indices_to_merge=MERGE_ALL_SEGMENTS
    )


def id_unindexed(ds: Any) -> int:
    for i in ds.describe_indices():
        if i.field_names == ["id"]:
            return ds.count_rows() - int(i.num_rows_indexed or 0)
    return 0


def _upsert(rows: pa.Table, use_index: bool) -> Callable[[Any], Any]:
    def run(ds: Any) -> None:
        builder = ds.merge_insert("id").when_matched_update_all()
        builder = builder.when_not_matched_insert_all()
        if not use_index:
            builder = builder.use_index(False)
        builder.execute(rows)

    return run


def _lookup_append(rows: pa.Table) -> Callable[[Any], Any]:
    def run(ds: Any) -> None:
        ids = ", ".join(f"'{i}'" for i in rows.column("id").to_pylist())
        found = ds.to_table(columns=["id"], filter=f"id IN ({ids})").num_rows
        if found:
            ds.delete(f"id IN ({ids})")
        lance.write_dataset(rows, ds.uri, mode="append", **_lance_kwargs())

    return run


def _cleanup_delete(doc: str) -> Callable[[Any], Any]:
    predicate = (
        f"(doc_id = '{doc}' AND doc_type = 'note' AND user_id = 'user1' "
        "AND is_placeholder = true) OR "
        f"(doc_id = '{doc}' AND doc_type = 'file' AND vector_kind = 'image') OR "
        f"(doc_id = '{doc}' AND doc_type = 'note' AND chunk_index >= 2)"
    )
    return lambda ds: ds.delete(predicate)


OPTIONS: dict[str, str] = {}
REMOTE = False  # an ``s3://`` run: commit through ``_no_commit_lock``


def run_way(
    root: str, way: str, size: int, steps: list[int], rows_per_file: int, threshold: int
) -> list[dict[str, Any]]:
    rng = random.Random(size)
    uri = f"{root}/{way}-{size}.lance"
    base_docs = max(1, size // CHUNKS_PER_DOC)
    ds = lance.write_dataset(_docs("b", base_docs, rng), uri, **_lance_kwargs())
    for column in BTREE_COLUMNS:
        ds.create_scalar_index(column, "BTREE")
    ds.create_scalar_index("text", "INVERTED")
    docs_per_file = max(1, rows_per_file // CHUNKS_PER_DOC)
    results: list[dict[str, Any]] = []
    files = 0
    probe = 0
    for step in steps:
        while files < step:
            lance.write_dataset(
                _docs(f"n{files}-", docs_per_file, rng),
                uri,
                mode="append",
                **_lance_kwargs(),
            )
            files += 1
        refresh_cost: Cost | None = None
        use_index = way not in ("no_index",)
        current = lance.dataset(uri, **_lance_kwargs())
        if way == "refresh" or (
            way == "refresh_no_index" and id_unindexed(current) >= threshold
        ):
            refresh_cost = _measure(uri, refresh)
        elif way == "refresh_no_index":
            use_index = False
        doc = f"b{probe % base_docs}"
        probe += 1
        # Doc ``b<k>`` is the base table's ``k``-th document: rebuild only it.
        rows = _docs("b", probe % base_docs + 1, rng, etag="b").slice(
            (probe - 1) % base_docs * CHUNKS_PER_DOC, CHUNKS_PER_DOC
        )
        upsert = _measure(
            uri,
            _lookup_append(rows)
            if way == "lookup_append"
            else _upsert(rows, use_index),
        )
        delete = _measure(uri, _cleanup_delete(doc))
        results.append(
            {
                "way": way,
                "size": size,
                "files": files,
                "upsert": upsert,
                "delete": delete,
                "refresh": refresh_cost,
            }
        )
    return results


def summary(kind: str, results: list[dict[str, Any]]) -> str:
    lines = [
        f"### Key-index refresh benchmark ({kind})",
        "",
        "| rows | unindexed files | way "
        "| upsert reads | upsert MB read | upsert MB written | upsert s "
        "| delete reads | delete MB read | delete MB written | delete s "
        "| refresh reads | refresh MB read | refresh MB written | refresh s |",
        "|---:|---:|---|" + "---:|" * 12,
    ]

    def cells(c: Cost | None) -> str:
        if c is None:
            return "- | - | - | -"
        return f"{c.reads} | {c.read_mb:.2f} | {c.written_mb:.2f} | {c.seconds:.2f}"

    for r in results:
        lines.append(
            f"| {r['size']} | {r['files']} | {r['way']} | {cells(r['upsert'])} "
            f"| {cells(r['delete'])} | {cells(r['refresh'])} |"
        )
    return "\n".join(lines)


def _s3_client() -> Any:
    """A boto3 client for the same endpoint, region and addressing as Lance.

    Keys are passed only when the environment sets them; otherwise boto3's
    standard credential chain applies (web identity in a pod included).
    """
    import boto3  # noqa: PLC0415
    from botocore.config import Config  # noqa: PLC0415

    path_style = any(
        OPTIONS.get(key, "").lower() == "false"
        for key in ("virtual_hosted_style_request", "aws_virtual_hosted_style_request")
    )
    kwargs: dict[str, Any] = {
        "config": Config(s3={"addressing_style": "path" if path_style else "auto"})
    }
    if OPTIONS.get("aws_endpoint"):
        kwargs["endpoint_url"] = OPTIONS["aws_endpoint"]
    if OPTIONS.get("aws_region"):
        kwargs["region_name"] = OPTIONS["aws_region"]
    if OPTIONS.get("aws_access_key_id"):
        kwargs["aws_access_key_id"] = OPTIONS["aws_access_key_id"]
        kwargs["aws_secret_access_key"] = OPTIONS.get("aws_secret_access_key")
    return boto3.client("s3", **kwargs)


def _remove(root: str) -> None:
    """Remove the run's own folder, and nothing outside it."""
    if "://" not in root:
        shutil.rmtree(root, ignore_errors=True)
        return
    bucket, _, prefix = root.split("://", 1)[1].partition("/")
    prefix = prefix.rstrip("/") + "/"
    client = _s3_client()
    for page in client.get_paginator("list_objects_v2").paginate(
        Bucket=bucket, Prefix=prefix
    ):
        for item in page.get("Contents", []):
            client.delete_object(Bucket=bucket, Key=item["Key"])


@contextmanager
def moto_bucket() -> Iterator[str]:
    from moto.server import ThreadedMotoServer  # noqa: PLC0415

    os.environ.setdefault("NO_PROXY", "127.0.0.1,localhost")
    server = ThreadedMotoServer(ip_address="127.0.0.1", port=0, verbose=False)
    server.start()
    _, port = server.get_host_and_port()
    env = {
        "AWS_ACCESS_KEY_ID": "test-key",
        "AWS_SECRET_ACCESS_KEY": "test-secret",
        "AWS_REGION": "us-east-1",
        "AWS_ENDPOINT_URL": f"http://127.0.0.1:{port}",
    }
    saved = {name: os.environ.get(name) for name in env}
    os.environ.update(env)
    import boto3  # noqa: PLC0415

    boto3.client(
        "s3", endpoint_url=os.environ["AWS_ENDPOINT_URL"], region_name="us-east-1"
    ).create_bucket(Bucket="bench")
    try:
        yield "s3://bench/runs"
    finally:
        server.stop()
        for name, value in saved.items():
            if value is None:
                os.environ.pop(name, None)
            else:
                os.environ[name] = value


def _ints(text: str) -> list[int]:
    return [int(v) for v in text.split(",") if v]


def main(argv: list[str] | None = None) -> str:
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    parser.add_argument("location", nargs="?", help="local folder or s3:// URI")
    parser.add_argument("--moto", action="store_true", help="in-process moto S3")
    parser.add_argument("--sizes", default="2000,20000", help="table rows")
    parser.add_argument("--steps", default="5,20,40", help="unindexed files")
    parser.add_argument("--ways", default=",".join(WAYS))
    parser.add_argument("--rows-per-file", type=int, default=50)
    parser.add_argument("--threshold", type=int, default=1000, help="refresh_no_index")
    args = parser.parse_args(argv)
    ways = [w for w in args.ways.split(",") if w]
    unknown = set(ways) - set(WAYS)
    if unknown or not (args.moto or args.location):
        parser.error(f"unknown ways {sorted(unknown)}" if unknown else "no location")

    def run(location: str, kind: str) -> str:
        global OPTIONS, REMOTE  # noqa: PLW0603
        REMOTE = "://" in location
        OPTIONS = storage_options_from_env() if REMOTE else {}
        root = f"{location.rstrip('/')}/key-index-bench-{uuid.uuid4().hex[:12]}"
        results: list[dict[str, Any]] = []
        try:
            for size in _ints(args.sizes):
                for way in ways:
                    results += run_way(
                        root,
                        way,
                        size,
                        _ints(args.steps),
                        args.rows_per_file,
                        args.threshold,
                    )
        finally:
            try:
                _remove(root)
            except Exception as exc:  # keep the results and the first error
                print(f"cleanup failed: {type(exc).__name__}", file=sys.stderr)
        return summary(kind, results)

    if args.moto:
        with moto_bucket() as location:
            text = run(location, "moto")
    else:
        kind = "s3" if args.location.startswith("s3://") else "local"
        text = run(args.location, kind)
    print(text)
    return text


if __name__ == "__main__":
    main(sys.argv[1:])
    sys.exit(0)
