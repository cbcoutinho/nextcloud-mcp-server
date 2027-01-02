#!/usr/bin/env python3
"""Measure small payload updates: in-place patch against ``rewrite_rows``.

ADR-047 §11, *Payload updates and the indexes* (Deck card #2937). Builds a
synthetic table through the store (invented documents, invented readers,
random vectors), with ``--fragments`` fragments of ``--fragment-rows`` rows
and every scalar and full-text index up to date. Then, for each step size
of ``--step-rows``, it shares that many chunks spread evenly over the
fragments with one ``update_payloads`` call, once with the in-place patch
(``LANCE_PAYLOAD_REWRITE_MAX_ROWS=0``) and once with ``rewrite_rows``, each
on a fresh table. It reports per way and step size:

- the rows the ``acl_principals``, ``folder_ancestors`` and ``file_path``
  indexes miss afterwards;
- the write's seconds, reads and MB read / written (Lance's I/O counters
  of the store's dataset handle);
- the process's peak RSS so far (monotonic over the run, so read it per
  row in the order measured);
- the median of ``--searches`` filtered vector searches before any index
  update;
- per step (Deck card #2978): the pieces written, the seconds of the flush
  re-read (``PayloadBuffer._reread`` of the step's documents), of the step's
  scan (its read) and of the ``merge_insert`` pieces, and from
  ``MergeInsertBuilder.analyze_plan_report`` on each piece (an uncommitted
  copy, summed over the pieces): ``target_rows_read``, the fragments read,
  whether an index was used and the bytes written. If ``target_rows_read``
  follows the table's row count rather than the piece's, the join scan is
  where a piece's time and memory go.

On a local folder or ``s3://`` each configuration (way, rows per piece,
``--io-buffer``, ``--io-threads``) runs in a child process of its own, and
the peak RSS reported is that child's (``ru_maxrss``). With ``--moto`` (an
in-process server) the configurations run in this process and the peak RSS
is monotonic over the run. The flush re-read of ``PayloadBuffer`` is not
timed on its own (``re-read s``) before the step, which the script sends
as id-selected updates.

Usage::

    measure_payload_rewrite.py /tmp/bench            # a local folder
    measure_payload_rewrite.py s3://bucket/prefix    # object storage
    measure_payload_rewrite.py --moto                # in-process moto S3

Storage options come from environment variables only, as in
``measure_key_index_refresh.py``. Each table is written below the given
location in a new folder, and only that folder is removed at the end. The
summary names the storage kind only (``local``, ``s3``, ``moto``).
"""

from __future__ import annotations

import argparse
import asyncio
import importlib.util
import json
import os
import random
import resource
import statistics
import subprocess
import sys
import time
import uuid
from pathlib import Path
from typing import Any

from nextcloud_mcp_server.vector.payload_buffer import PayloadBuffer
from nextcloud_mcp_server.vector.store import (
    ChunkRecord,
    Eq,
    PayloadUpdate,
    SearchRequest,
    SparseVector,
)
from nextcloud_mcp_server.vector.store.lance.keyword import Bm25Params
from nextcloud_mcp_server.vector.store.lance.store import LanceVectorStore

DIM = 16
CHUNKS_PER_DOC = 4
WAYS = ("in_place", "rewrite_rows")
INDEXES = ("acl_principals", "folder_ancestors", "file_path")
PARAMS = Bm25Params(k=1.2, b=0.75, avg_len=256.0)


def _helpers() -> Any:
    """Storage helpers shared with ``measure_key_index_refresh.py``."""
    path = Path(__file__).with_name("measure_key_index_refresh.py")
    spec = importlib.util.spec_from_file_location("_key_index_bench", path)
    assert spec and spec.loader
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module  # its dataclasses look themselves up
    spec.loader.exec_module(module)
    return module


def _vector(rng: random.Random) -> tuple[float, ...]:
    return tuple(rng.uniform(-1, 1) for _ in range(DIM))


def _chunks(start: int, n: int, rng: random.Random) -> list[ChunkRecord]:
    out = []
    for i in range(start, start + n):
        doc = i // CHUNKS_PER_DOC
        out.append(
            ChunkRecord(
                id=i,
                payload={
                    "doc_id": f"doc{doc}",
                    "doc_type": "file",
                    "chunk_index": i % CHUNKS_PER_DOC,
                    "excerpt": f"invented text {doc} {i}",
                    "file_path": f"/folder{doc % 13}/doc{doc}.md",
                    "acl_principals": ["user:reader", f"user:owner{doc % 7}"],
                    "folder_ancestors": ["/", f"/folder{doc % 13}"],
                },
                dense=_vector(rng),
                sparse=SparseVector((i % 997,), (1.0,)),
            )
        )
    return out


def _missing(ds: Any, column: str) -> int:
    live = ds.count_rows()
    for index in ds.describe_indices():
        if list(index.field_names) == [column]:
            return live - int(index.num_rows_indexed or 0)
    return -1


def _peak_rss_mb() -> float:
    # ru_maxrss is KiB on Linux.
    return resource.getrusage(resource.RUSAGE_SELF).ru_maxrss / 1024


async def _build(uri: str, options: dict[str, str], args: Any) -> LanceVectorStore:
    store = LanceVectorStore(
        uri,
        "chunks",
        bm25_params=PARAMS,
        dense_dimension=DIM,
        storage_options=options or None,
    )
    await store.ensure_ready()
    rng = random.Random(7)
    for f in range(args.fragments):
        await store.upsert_chunks(
            _chunks(f * args.fragment_rows, args.fragment_rows, rng)
        )
    store._ds().optimize.optimize_indices()
    return store


async def _measure(uri, options, args, way: str, rows: int) -> dict[str, Any]:
    store = await _build(uri, options, args)
    limit = int(getattr(args, "piece_rows", 0) or 0) or max(rows, 1)
    store.payload_rewrite_max_rows = 0 if way == "in_place" else limit
    phases = _spy_phases(store)
    total = args.fragments * args.fragment_rows
    stride = max(1, total // rows)
    ids = tuple(range(0, total, stride))[:rows]
    ds = store._ds()
    # The flush re-read PayloadBuffer makes first: one record per document.
    docs = sorted({("file", f"doc{i // CHUNKS_PER_DOC}") for i in ids})
    t0 = time.perf_counter()
    await PayloadBuffer(store)._reread(store, docs)
    phases["reread_s"] = time.perf_counter() - t0
    ds.io_stats_incremental()
    started = time.perf_counter()
    await store.update_payloads(
        [PayloadUpdate({"acl_principals": ["user:reader", "user:new"]}, ids=ids)]
    )
    seconds = time.perf_counter() - started
    stats = ds.io_stats_incremental()
    after = store._ds()
    request = SearchRequest(filter=Eq("acl_principals", "user:reader"), limit=10)
    rng = random.Random(11)
    times = []
    for _ in range(args.searches):
        t0 = time.perf_counter()
        await store.search_dense(_vector(rng), request)
        times.append(time.perf_counter() - t0)
    result = {
        "way": way,
        "rows": len(ids),
        "seconds": seconds,
        "reads": int(stats.read_iops),
        "read_mb": getattr(stats, "read_bytes", 0) / 1e6,
        "written_mb": getattr(stats, "written_bytes", 0) / 1e6,
        "peak_rss_mb": _peak_rss_mb(),
        "search_s": statistics.median(times),
        "piece_rows": 0 if way == "in_place" else limit,
        **phases,
    }
    for column in INDEXES:
        result[f"missing_{column}"] = _missing(after, column)
    return result


def _spy_phases(store: LanceVectorStore) -> dict[str, Any]:
    """Time the step's scan and its pieces, and analyse each piece's
    ``merge_insert`` on an uncommitted copy first."""
    out: dict[str, Any] = {
        "pieces": 0,
        "reread_s": 0.0,
        "scan_s": 0.0,
        "merge_s": 0.0,
        "target_rows_read": 0,
        "fragments_read": 0,
        "index_used": False,
        "analyzed_bytes_written": 0,
    }
    read, write = store._update_ids, store._write_piece

    def timed_read(*a: Any) -> Any:
        t0 = time.perf_counter()
        try:
            return read(*a)
        finally:
            out["scan_s"] += time.perf_counter() - t0

    def timed_write(ds: Any, table: Any, mode: Any, planned: Any) -> Any:
        report = (
            ds.merge_insert("id")
            .when_matched_update_all()
            .write_mode(mode)
            .analyze_plan_report(table)
        )
        counts = report.get("counts") or {}
        out["target_rows_read"] += int(report.get("target_rows_read") or 0)
        out["fragments_read"] += int(counts.get("fragments_scanned") or 0)
        out["index_used"] |= bool(counts.get("indices_loaded"))
        stats = report.get("stats") or {}
        out["analyzed_bytes_written"] += int(stats.get("bytes_written") or 0)
        t0 = time.perf_counter()
        try:
            return write(ds, table, mode, planned)
        finally:
            out["merge_s"] += time.perf_counter() - t0
            out["pieces"] += 1

    store._update_ids = timed_read  # type: ignore[method-assign]
    store._write_piece = timed_write  # type: ignore[method-assign]
    return out


def _count(text: str) -> int:
    """A positive whole number: the only value an I/O setting may take."""
    value = int(text)
    if value < 1:
        raise ValueError(f"expected a positive number, got {value}")
    return value


def _io_value(text: str) -> str:
    """argparse type of ``--io-buffer``/``--io-threads``: default or a count."""
    if text == "default":
        return text
    try:
        return str(_count(text))
    except ValueError as exc:
        raise argparse.ArgumentTypeError(str(exc)) from exc


def _child(uri: str, args: Any, way: str, rows: int) -> dict[str, Any]:
    """One configuration in a child process of its own: its peak RSS is
    that configuration's alone."""
    env = dict(os.environ)
    if args.io_buffer != "default":
        env["LANCE_DEFAULT_IO_BUFFER_SIZE"] = str(_count(args.io_buffer))
    if args.io_threads != "default":
        env["LANCE_IO_THREADS"] = str(_count(args.io_threads))
    spec = {
        "uri": uri,
        "way": way,
        "rows": rows,
        "fragments": args.fragments,
        "fragment_rows": args.fragment_rows,
        "searches": args.searches,
        "piece_rows": args.piece_rows,
        "search_missing": args.search_missing,
    }
    # The spec goes on stdin, so no command-line value reaches the child's argv.
    done = subprocess.run(
        [sys.executable, str(Path(__file__).resolve()), "--child"],
        input=json.dumps(spec),
        env=env,
        check=True,
        capture_output=True,
        text=True,
    )
    return json.loads(done.stdout.strip().splitlines()[-1])


async def _measure_searches(
    uri: str, options: dict[str, str], args: Any, sharing: bool, rows: int
) -> dict[str, Any]:
    """Peak RSS of 4 parallel filtered vector searches (``--searches`` each)
    while the scalar indexes miss ``--search-missing`` rows, alone or while
    one sharing step of ``rows`` chunks runs."""
    store = await _build(uri, options, args)
    total = args.fragments * args.fragment_rows
    if args.search_missing:
        # Appended after the index update: no index covers these rows.
        await store.upsert_chunks(_chunks(total, args.search_missing, random.Random(5)))
    missing = _missing(store._ds(), "acl_principals")
    store.payload_rewrite_max_rows = int(args.piece_rows or 0) or max(rows, 1)
    request = SearchRequest(filter=Eq("acl_principals", "user:reader"), limit=10)
    times: list[float] = []

    async def searcher(seed: int) -> None:
        rng = random.Random(seed)
        for _ in range(args.searches):
            t0 = time.perf_counter()
            await store.search_dense(_vector(rng), request)
            times.append(time.perf_counter() - t0)

    jobs = [searcher(seed) for seed in range(4)]
    if sharing:
        stride = max(1, total // rows)
        ids = tuple(range(0, total, stride))[:rows]
        jobs.append(
            store.update_payloads(
                [
                    PayloadUpdate(
                        {"acl_principals": ["user:reader", "user:new"]}, ids=ids
                    )
                ]
            )
        )
    await asyncio.gather(*jobs)
    return {
        "mode": "searches + share" if sharing else "searches",
        "missing": missing,
        "share_rows": rows if sharing else 0,
        "searches": len(times),
        "median_s": statistics.median(times),
        "peak_rss_mb": _peak_rss_mb(),
    }


def _run_child(text: str) -> None:
    spec = json.loads(text)
    args = argparse.Namespace(**spec)
    remote = "://" in spec["uri"]
    options = _helpers().storage_options_from_env() if remote else {}
    if spec.get("search_missing") is not None:
        result = asyncio.run(
            _measure_searches(
                spec["uri"], options, args, spec["way"] == "sharing", spec["rows"]
            )
        )
    else:
        result = asyncio.run(
            _measure(spec["uri"], options, args, spec["way"], spec["rows"])
        )
    print(json.dumps(result))


def search_summary(kind: str, args: Any, results: list[dict[str, Any]]) -> str:
    lines = [
        f"storage: {kind}; {args.fragments} fragments of {args.fragment_rows} "
        f"rows; 4 parallel filtered vector searches; I/O buffer "
        f"{args.io_buffer}, read threads {args.io_threads}",
        "",
        "| mode | missing acl rows | share rows | searches | median s | peak RSS MB |",
        "|---|---:|---:|---:|---:|---:|",
    ]
    for r in results:
        lines.append(
            f"| {r['mode']} | {r['missing']} | {r['share_rows']} | "
            f"{r['searches']} | {r['median_s']:.3f} | {r['peak_rss_mb']:.0f} |"
        )
    return "\n".join(lines)


def summary(kind: str, args: Any, results: list[dict[str, Any]]) -> str:
    lines = [
        f"storage: {kind}; {args.fragments} fragments of {args.fragment_rows} "
        f"rows; median of {args.searches} filtered vector searches; I/O "
        f"buffer {args.io_buffer}, read threads {args.io_threads}",
        "",
        "| way | rows/step | missing acl / folder / path | write s | reads "
        "| MB read / written | peak RSS MB | search s | rows/piece | pieces "
        "| re-read s | scan s | merge s | target rows read | fragments read | index used "
        "| analysed MB written |",
        "|---|---:|---|---:|---:|---|---:|---:|---:|---:|---:|---:|---:|---:|---:|---|---:|",
    ]
    for r in results:
        lines.append(
            f"| {r['way']} | {r['rows']} | {r['missing_acl_principals']} / "
            f"{r['missing_folder_ancestors']} / {r['missing_file_path']} | "
            f"{r['seconds']:.2f} | {r['reads']} | {r['read_mb']:.2f} / "
            f"{r['written_mb']:.2f} | {r['peak_rss_mb']:.0f} | "
            f"{r['search_s']:.3f} | {r['piece_rows']} | {r['pieces']} | "
            f"{r['reread_s']:.3f} | {r['scan_s']:.3f} | {r['merge_s']:.3f} | {r['target_rows_read']} | "
            f"{r['fragments_read']} | {r['index_used']} | "
            f"{r['analyzed_bytes_written'] / 1e6:.3f} |"
        )
    return "\n".join(lines)


def main(argv: list[str] | None = None) -> str:
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    parser.add_argument("location", nargs="?", help="local folder or s3:// URI")
    parser.add_argument("--moto", action="store_true", help="in-process moto S3")
    parser.add_argument("--fragments", type=int, default=5)
    parser.add_argument("--fragment-rows", type=int, default=2000)
    parser.add_argument("--step-rows", default="4,40,400,2000", help="rows/step")
    parser.add_argument("--ways", default=",".join(WAYS))
    parser.add_argument("--searches", type=int, default=5)
    parser.add_argument(
        "--piece-rows",
        type=int,
        default=0,
        help="rows per piece of the rewrite (0: the step's rows, one piece)",
    )
    parser.add_argument(
        "--io-buffer",
        default="default",
        type=_io_value,
        help="LANCE_DEFAULT_IO_BUFFER_SIZE in bytes for each child, or default",
    )
    parser.add_argument(
        "--io-threads",
        default="default",
        type=_io_value,
        help="LANCE_IO_THREADS for each child, or default",
    )
    parser.add_argument(
        "--search-missing",
        type=int,
        default=None,
        help="search mode: peak RSS of 4 parallel filtered searches while the "
        "indexes miss this many rows, alone and during a sharing step of the "
        "first --step-rows (a child process each)",
    )
    parser.add_argument("--child", action="store_true", help=argparse.SUPPRESS)
    args = parser.parse_args(argv)
    if args.child:
        _run_child(sys.stdin.read())
        return ""
    ways = [w for w in args.ways.split(",") if w]
    unknown = set(ways) - set(WAYS)
    if unknown or not (args.moto or args.location):
        parser.error(f"unknown ways {sorted(unknown)}" if unknown else "no location")
    helpers = _helpers()

    def run(location: str, kind: str) -> str:
        remote = "://" in location
        options = helpers.storage_options_from_env() if remote else {}
        helpers.OPTIONS = options
        root = f"{location.rstrip('/')}/payload-rewrite-bench-{uuid.uuid4().hex[:12]}"
        results: list[dict[str, Any]] = []
        try:
            if args.search_missing is not None:
                if kind == "moto":
                    parser.error("the search mode needs a child process: no --moto")
                rows = int(args.step_rows.split(",")[0])
                found = [
                    _child(f"{root}/{mode}", args, mode, rows)
                    for mode in ("alone", "sharing")
                ]
                return search_summary(kind, args, found)
            for rows in (int(v) for v in args.step_rows.split(",") if v):
                for way in ways:
                    uri = f"{root}/{way}-{rows}"
                    if kind == "moto":
                        results.append(
                            asyncio.run(_measure(uri, options, args, way, rows))
                        )
                    else:
                        results.append(_child(uri, args, way, rows))
        finally:
            try:
                helpers._remove(root)
            except Exception as exc:  # keep the results and the first error
                print(f"cleanup failed: {type(exc).__name__}", file=sys.stderr)
        return summary(kind, args, results)

    if args.moto:
        with helpers.moto_bucket() as location:
            text = run(location, "moto")
    else:
        kind = "s3" if args.location.startswith("s3://") else "local"
        text = run(args.location, kind)
    print(text)
    return text


if __name__ == "__main__":
    main(sys.argv[1:])
    sys.exit(0)
