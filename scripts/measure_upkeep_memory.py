#!/usr/bin/env python3
"""Peak memory and run time of one Lance upkeep (ADR-047 §11).

Builds a synthetic local table with the store's own schema and its scalar
and full-text indexes, all created empty as the store creates them. It then
appends ``--rows`` rows in fragments of ``--fragment-rows`` rows and runs one
upkeep (``maintenance.upkeep_steps``) in a child process with
``LANCE_DEFAULT_IO_BUFFER_SIZE`` at 256 MiB. The child first runs the held
last compaction attempt alone (``maintenance.held_compaction`` at
``UPKEEP_HOLD_MAX_SOURCE_ROWS``) and reports its length as ``held_seconds``
and ``held_rows``: how long that attempt holds this process's writes. It
prints one JSON line with the child's peak RSS, its run time, the held
attempt, the row count and the Lance version.

With ``--vector-build`` the child instead builds the default vector index
(``IVF_PQ``, ``auto`` partitions, as the upkeep's build does through
``build.build_vector``) on a table of ``--dim`` dimensions (default 1,024 in
this mode), and the JSON line adds ``vector_index``, ``partitions`` and
``build_seconds``.

Not collected by pytest and not run in CI (a unit test runs it at a tiny row
count). Usage::

    uv run python scripts/measure_upkeep_memory.py --rows 200000
    uv run python scripts/measure_upkeep_memory.py --vector-build --rows 200000
"""

# Lance and the server package load lazily: importing the script stays cheap.
# ruff: noqa: PLC0415

from __future__ import annotations

import argparse
import json
import os
import random
import resource
import subprocess
import sys
import tempfile
import time

DIM = 384
VECTOR_BUILD_DIM = 1024
WORDS = (
    "alpha beta gamma delta invoice report contract meeting budget project "
    "summary review draft plan quarter figure table chapter appendix note"
).split()
BUFFER_BYTES = 256 * 1024 * 1024
# The child reads the table path from the environment, not from its argv.
TABLE_ENV = "UPKEEP_MEASURE_TABLE"
MODE_ENV = "UPKEEP_MEASURE_MODE"
DIM_ENV = "UPKEEP_MEASURE_DIM"
VECTOR_BUILD = "vector-build"


def _store(path: str, dim: int = DIM):
    from nextcloud_mcp_server.vector.store.lance.keyword import Bm25Params
    from nextcloud_mcp_server.vector.store.lance.store import LanceVectorStore

    return LanceVectorStore(
        path,
        "chunks",
        bm25_params=Bm25Params(k=1.2, b=0.75, avg_len=256.0),
        dense_dimension=dim,
    )


def build(
    path: str, rows: int, fragment_rows: int, seed: int = 1, dim: int = DIM
) -> None:
    import lance
    import pyarrow as pa

    from nextcloud_mcp_server.vector.store import ChunkRecord, SparseVector
    from nextcloud_mcp_server.vector.store.lance.store import (
        _schema,
        _without_meta,
    )

    store = _store(path, dim)
    schema = _schema(dim, None)
    lance.write_dataset(schema.empty_table(), store.uri, schema=schema, mode="create")
    store._ensure_indexes(store._ds())
    rng = random.Random(seed)
    ds = store._ds()
    columns = store._columns(ds)
    arrow_schema = _without_meta(ds.schema)
    for start in range(0, rows, fragment_rows):
        batch = []
        for i in range(start, min(rows, start + fragment_rows)):
            text = " ".join(rng.choice(WORDS) for _ in range(60))
            chunk = ChunkRecord(
                id=i,
                payload={
                    "doc_id": str(i // 10),
                    "excerpt": text,
                    "file_path": f"/docs/{i // 10}.pdf",
                },
                dense=tuple(rng.uniform(-1, 1) for _ in range(dim)),
                sparse=SparseVector((i % 1000,), (1.0,)),
            )
            batch.append(store._row(chunk, columns))
        table = pa.Table.from_pylist(batch, schema=arrow_schema)
        lance.write_dataset(table, store.uri, mode="append")


def child(path: str) -> None:
    """Runs in the measured process: one upkeep's steps, no claim."""
    from nextcloud_mcp_server.vector.store.lance import maintenance as m

    store = _store(path)
    before = m.table_state(store._ds())
    held = m.HoldStats()
    m.held_compaction(store, stats=held)
    m.upkeep_steps(store)
    after = m.table_state(store._ds())
    print(
        json.dumps(
            {
                "fragments_before": before.fragments,
                "fragments_after": after.fragments,
                "rows_compacted": after.rows_gone_since(before),
                "unindexed_before": before.unindexed_rows,
                "unindexed_after": after.unindexed_rows,
                "held_seconds": held.seconds,
                "held_rows": held.rows,
                "held_max_source_rows": m.UPKEEP_HOLD_MAX_SOURCE_ROWS,
            }
        )
    )


def vector_child(path: str, dim: int) -> None:
    """Runs in the measured process: the upkeep's vector build, no claim."""
    from nextcloud_mcp_server.vector.store.lance import build as b
    from nextcloud_mcp_server.vector.store.lance import maintenance as m

    store = _store(path, dim)
    rows = store._ds().count_rows()
    started = time.monotonic()
    b.build_vector(store)
    ds = store._ds()
    index = store._vector_index(ds, "dense")
    print(
        json.dumps(
            {
                "vector_index": index is not None,
                "index_type": store.vector_index_type,
                "partitions": m._partitions_for(store, rows),
                "dim": dim,
                "build_seconds": time.monotonic() - started,
            }
        )
    )


def measure(path: str, mode: str = "upkeep", dim: int = DIM) -> dict:
    env = {
        **os.environ,
        "LANCE_DEFAULT_IO_BUFFER_SIZE": str(BUFFER_BYTES),
        TABLE_ENV: path,
        MODE_ENV: mode,
        DIM_ENV: str(dim),
    }
    started = time.monotonic()
    out = subprocess.run(  # noqa: S603 -- fixed argv; the path goes by env
        [sys.executable, os.path.abspath(__file__), "--child"],
        env=env,
        check=True,
        capture_output=True,
        text=True,
    )
    seconds = time.monotonic() - started
    peak_kib = resource.getrusage(resource.RUSAGE_CHILDREN).ru_maxrss
    result = json.loads(out.stdout.strip().splitlines()[-1])
    return {**result, "peak_rss_mb": round(peak_kib / 1024, 1), "seconds": seconds}


def main(argv: list[str] | None = None) -> dict | None:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--rows", type=int, default=200_000)
    parser.add_argument("--fragment-rows", type=int, default=1_000)
    parser.add_argument("--dir", default=None, help="where to build the table")
    parser.add_argument(
        "--vector-build",
        action="store_true",
        help="measure the upkeep's vector index build instead",
    )
    parser.add_argument("--dim", type=int, default=None, help="dense dimensions")
    parser.add_argument("--child", action="store_true", help=argparse.SUPPRESS)
    args = parser.parse_args(argv)
    if args.child:
        if os.environ.get(MODE_ENV) == VECTOR_BUILD:
            vector_child(os.environ[TABLE_ENV], int(os.environ[DIM_ENV]))
        else:
            child(os.environ[TABLE_ENV])
        return None
    mode = VECTOR_BUILD if args.vector_build else "upkeep"
    dim = args.dim or (VECTOR_BUILD_DIM if args.vector_build else DIM)
    import lance

    folder = args.dir or tempfile.mkdtemp(prefix="upkeep-measure-")
    path = os.path.join(folder, "table")
    build(path, args.rows, args.fragment_rows, dim=dim)
    report = {
        "mode": mode,
        "rows": args.rows,
        "fragment_rows": args.fragment_rows,
        "lance": lance.__version__,
        **measure(path, mode, dim),
    }
    print(json.dumps(report))
    return report


if __name__ == "__main__":
    main()
