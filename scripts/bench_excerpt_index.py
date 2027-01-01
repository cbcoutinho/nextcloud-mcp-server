#!/usr/bin/env python3
"""Memory, disk and exact-search cost of the Qdrant ``excerpt`` text index.

Fills one Qdrant collection per case with generated chunks and reports, per
case, one JSON line with the memory and disk per chunk and the time of an
exact (phrase) search. The three cases differ only in the ``excerpt`` index:

- ``in-memory``: ``_EXCERPT_INDEX`` with ``on_disk`` unset, as servers
  before Deck card #2911 created it;
- ``on-disk``: ``_EXCERPT_INDEX`` as the server creates it (``on_disk=True``);
- ``absent``: no ``excerpt`` index.

The collection is created with the server's own ``create_collection``
arguments (those of ``QdrantVectorStore.ensure_ready``) and every payload
index of ``_PAYLOAD_INDEX_FIELDS``, plus a ``metadata`` marker. The script
only ever writes to or deletes collections that carry its marker. It never
starts, stops or restarts a Qdrant server. The API key is read from
``QDRANT_API_KEY``, never from the command line.

Phases (``--phase``):

- ``all`` (default): fill, settle, measure, search, delete. "Cold" is the
  first search after the build, not after a restart.
- ``fill``: one ``--case`` only. Fills, settles, measures and keeps the
  collection; the line names it (``collection``). A ``fill`` that fails
  also keeps what it created: ``search`` refuses that collection, so delete
  it by hand (or drop the throwaway server).
- ``search``: ``--collection NAME`` from a ``fill`` line, run after the
  operator restarted the server. Measures again against the baseline stored
  in the marker, runs the cold and warm searches, then deletes the
  collection unless ``--keep``.

Running at scale (about 500,000 chunks):

- One case per fresh, throwaway Qdrant of the deployed version. Never a
  shared server: memory figures are process-wide, so anything else on the
  server is counted too (``shared_server`` is true when one invocation ran
  several cases on one server, and those figures are not comparable).
- The deployed collection settings: ``--quantization int8 --hnsw-on-disk
  --dim 1024``.
- ``--cgroup-dir`` at the Qdrant container's cgroup v2 directory and
  ``--storage-dir`` at its storage volume, both readable from where the
  script runs.
- Per case: ``--phase fill``, restart the instance, ``--phase search``::

    QDRANT_API_KEY=... uv run python scripts/bench_excerpt_index.py \\
        --url http://qdrant-bench:6333 --chunks 500000 --case on-disk \\
        --phase fill --quantization int8 --hnsw-on-disk --dim 1024 \\
        --cgroup-dir /sys/fs/cgroup/<qdrant container> \\
        --storage-dir /mnt/qdrant-bench/storage
    # restart the Qdrant instance, then:
    QDRANT_API_KEY=... uv run python scripts/bench_excerpt_index.py \\
        --url http://qdrant-bench:6333 --phase search \\
        --collection bench_excerpt_on-disk_<hex> \\
        --cgroup-dir /sys/fs/cgroup/<qdrant container> \\
        --storage-dir /mnt/qdrant-bench/storage

How long: an estimate, not a measurement at scale. Generating the corpus
and vectors runs at very roughly 1,000 to 2,000 chunks a second on one core
at 1,024 dimensions, and upserts of 2 kB chunks with 1,024-dimension
vectors add about as much again on a small server. So a 500,000-chunk fill
takes in the order of 10 to 20 minutes per case, plus the index build and
the optimizers. Measure a 20,000-chunk run first and scale.

Reading the result: compare between the three cases
``memory.working_set_bytes_per_chunk`` (the working-set figure the dev
measurement used) and ``memory.resident_bytes_per_chunk``. The run plan's
decision rule: the cause is confirmed if "in memory" minus "absent" is
about 2 kB per chunk or more, and "on disk" is close to "absent"; otherwise
it is not confirmed. The jemalloc gauges of ``/metrics`` (``resident``,
``allocated``) do not count the page cache of memory-mapped files, which an
on-disk index is read through, so ``on-disk`` looks cheaper in them than in
the working set. Use the working set for the rule, and the cold
``exact.cold_seconds`` of the ``search`` phase for the cost of the on-disk
index. ``disk_bytes_per_chunk`` sums apparent file sizes (as
``du --apparent-size``), so sparse or preallocated files count at their full
length: fine for comparing the cases, not an exact block count.

Text: pseudo-words from a fixed syllable list, a vocabulary that grows by
Heaps' law ``V = K * n^beta`` (``--heaps-k``, ``--heaps-beta``), a Zipf-like
word frequency, about 5% number-like codes, documents of 1 to 20 chunks of
``--chunk-chars`` with the chunker's overlap. No real text is used.

Not collected by pytest and not run in CI at full size (the tests run it at
a tiny size).
"""

# The server package and qdrant_client load lazily: importing stays cheap.
# ruff: noqa: PLC0415

from __future__ import annotations

import argparse
import json
import math
import os
import random
import secrets
import statistics
import sys
import time
from collections.abc import Iterator
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

CASES = ("in-memory", "on-disk", "absent")
MARKER = "bench_excerpt_index"
DEFAULT_PREFIX = "bench_excerpt_"
PHRASE_WORDS = 3
CODE_SHARE = 0.05
SPARSE_TERMS = 100
BATCH = 256
# Written to the marker at the end of a fill; ``search`` needs all of them.
SEARCH_KEYS = ("case", "chunks", "baseline", "phrase", "settings", "corpus")
GAUGES = ("memory_resident_bytes", "memory_allocated_bytes")
_CONSONANTS = "bdfgklmnprstvz"
_VOWELS = "aeiou"
# Every syllable is one consonant and one vowel, so a concatenation parses
# back in one way only and distinct syllable sequences are distinct words.
SYLLABLES = [c + v for c in _CONSONANTS for v in _VOWELS]


class BenchError(Exception):
    """A refusal: the script exits non-zero and writes nothing."""


# --- generated text ---------------------------------------------------------


class WordStream:
    """Seeded pseudo-word tokens with a Heaps' law vocabulary.

    After ``n`` word tokens the vocabulary holds ``ceil(K * n^beta)`` words
    (capped at ``n``). A token is a new word while the vocabulary is below
    that size; otherwise an existing word of rank ``r`` with weight about
    ``1/r`` (a log-uniform rank).
    """

    def __init__(self, seed: int, heaps_k: float, heaps_beta: float) -> None:
        self.rng = random.Random(seed)
        self.heaps_k = heaps_k
        self.heaps_beta = heaps_beta
        syllables = list(SYLLABLES)
        self.rng.shuffle(syllables)
        self.syllables = syllables
        self.vocab: list[str] = []
        self.word_tokens = 0
        self.code_tokens = 0

    def _word(self, index: int) -> str:
        base = len(self.syllables)
        length = 2
        while index >= base**length:
            index -= base**length
            length += 1
        parts = []
        for _ in range(length):
            index, digit = divmod(index, base)
            parts.append(self.syllables[digit])
        return "".join(parts)

    def _code(self) -> str:
        rng = self.rng
        kind = rng.randrange(3)
        if kind == 0:
            return f"{rng.randint(1990, 2030)}-{rng.randint(1, 12):02d}-{rng.randint(1, 28):02d}"
        if kind == 1:
            return f"{rng.randint(1, 99_999):,}.{rng.randint(0, 99):02d}"
        return f"REF-{rng.randint(10_000, 999_999)}"

    def next_word(self) -> str:
        self.word_tokens += 1
        target = min(
            self.word_tokens,
            math.ceil(self.heaps_k * self.word_tokens**self.heaps_beta),
        )
        if len(self.vocab) < target:
            word = self._word(len(self.vocab))
            self.vocab.append(word)
            return word
        rank = int(len(self.vocab) ** self.rng.random())
        return self.vocab[min(rank, len(self.vocab)) - 1]

    def next_token(self) -> str:
        if self.rng.random() < CODE_SHARE:
            self.code_tokens += 1
            return self._code()
        return self.next_word()


@dataclass
class Chunk:
    doc: int
    index: int
    total: int
    text: str
    start: int
    end: int


@dataclass
class Corpus:
    """Documents of 1 to 20 chunks, cut like the chunker cuts them."""

    seed: int
    chunk_chars: int
    overlap: int
    heaps_k: float
    heaps_beta: float
    characters: int = 0
    words: WordStream = field(init=False)
    _pending: str | None = field(default=None, init=False)

    def __post_init__(self) -> None:
        self.words = WordStream(self.seed, self.heaps_k, self.heaps_beta)
        self.rng = random.Random(self.seed + 1)

    @property
    def tokens(self) -> int:
        return self.words.word_tokens + self.words.code_tokens

    def _fill(self, text: str, target: int) -> str:
        parts = [text] if text else []
        length = len(text)
        while True:
            token = self._pending or self.words.next_token()
            self._pending = None
            add = len(token) + (1 if length else 0)
            if length + add > target:
                if length == 0:  # a single token longer than the target
                    return token[:target]
                self._pending = token
                return " ".join(parts)
            parts.append(token)
            length += add

    def documents(self, chunks: int) -> Iterator[Chunk]:
        doc = 0
        made = 0
        while made < chunks:
            total = min(self.rng.randint(1, 20), chunks - made)
            prefix = ""
            offset = 0
            for index in range(total):
                last = index == total - 1
                target = (
                    max(1, int(self.chunk_chars * self.rng.uniform(0.1, 1.0)))
                    if last
                    else self.chunk_chars
                )
                target = max(target, len(prefix) + 1)
                text = self._fill(prefix, target)
                self.characters += len(text) - len(prefix)
                yield Chunk(doc, index, total, text, offset, offset + len(text))
                prefix = text[-self.overlap :] if self.overlap else ""
                offset += len(text) - len(prefix)
                made += 1
            self._pending = None
            doc += 1


def phrase_of(text: str) -> str:
    """Three consecutive pseudo-words of ``text`` (no codes)."""
    tokens = text.split(" ")
    # Skip the first token: it may be the cut tail of the overlap.
    for i in range(1, len(tokens) - PHRASE_WORDS + 1):
        window = tokens[i : i + PHRASE_WORDS]
        if all(t.isalpha() for t in window):
            return " ".join(window)
    raise BenchError("no phrase of three words in the first chunk")


def payload_for(chunk: Chunk, doc_words: list[str]) -> dict[str, Any]:
    """Every indexed key, plus excerpt, title and total_chunks."""
    from nextcloud_mcp_server.vector import payload_keys as pk
    from nextcloud_mcp_server.vector.store.qdrant.client import (
        _PAYLOAD_INDEX_FIELDS,
    )

    user = f"u{chunk.doc % 97:04d}"
    title = " ".join(doc_words).title() or f"Draft {chunk.doc}"
    known: dict[str, Any] = {
        "doc_id": str(100_000 + chunk.doc),
        "user_id": user,
        "owner_id": user,
        "doc_type": "file",
        pk.VECTOR_KIND: "text",
        pk.IMAGE_SKIPPED_REASON: "none",
        pk.IMAGE_ONLY: False,
        pk.IMAGE_PENDING: False,
        "is_placeholder": False,
        "dead_letter": False,
        "chunk_index": chunk.index,
        "chunk_start_offset": chunk.start,
        "chunk_end_offset": chunk.end,
        "modified_at": 1_700_000_000 + chunk.doc * 37,
        "file_path": f"/Projects/Plan {chunk.doc % 1000:04d}/{title}.pdf",
        "etag": f"{chunk.doc:08x}{chunk.doc * 7919 % 65536:04x}",
        "acl_principals": [f"user:{user}"],
        "folder_ancestors": [str(10 + chunk.doc % 5), str(200 + chunk.doc % 50)]
        + ([str(5000 + chunk.doc % 500)] if chunk.doc % 2 else []),
        pk.INDEX_MODE: pk.INDEX_MODE_HYBRID,
    }
    defaults = {"keyword": "x", "bool": False, "integer": 0, "text": ""}
    payload = {
        key: known.get(key, defaults.get(str(getattr(kind, "value", kind)), ""))
        for key, kind in _PAYLOAD_INDEX_FIELDS.items()
    }
    payload.update(excerpt=chunk.text, title=title, total_chunks=chunk.total)
    return payload


def vectors_for(rng: random.Random, dim: int):
    from qdrant_client import models

    raw = [rng.random() - 0.5 for _ in range(dim)]
    norm = math.sqrt(sum(x * x for x in raw)) or 1.0
    indices = sorted(rng.sample(range(1, 2**31), SPARSE_TERMS))
    return {
        "dense": [x / norm for x in raw],
        "sparse": models.SparseVector(
            indices=indices, values=[rng.uniform(0.1, 5.0) for _ in indices]
        ),
    }


# --- collection -------------------------------------------------------------


def create_collection_kwargs(dim: int, image_dim: int | None) -> dict[str, Any]:
    """The ``create_collection`` arguments ``ensure_ready`` sends (AC-2)."""
    from qdrant_client import models

    vectors = {"dense": models.VectorParams(size=dim, distance=models.Distance.COSINE)}
    if image_dim is not None:
        vectors["image"] = models.VectorParams(
            size=image_dim, distance=models.Distance.COSINE
        )
    return {
        "vectors_config": vectors,
        "sparse_vectors_config": {
            "sparse": models.SparseVectorParams(
                index=models.SparseIndexParams(on_disk=False)
            )
        },
    }


def excerpt_index_for(case: str):
    from nextcloud_mcp_server.vector.store.qdrant.client import _EXCERPT_INDEX

    if case == "in-memory":
        return _EXCERPT_INDEX.model_copy(update={"on_disk": None})
    if case == "on-disk":
        return _EXCERPT_INDEX
    return None


async def create_bench_collection(
    client, name: str, args, marker: dict[str, Any]
) -> None:
    """Create the collection; refuse an existing one (Qdrant refuses it too)."""
    from qdrant_client.http.exceptions import UnexpectedResponse

    try:
        await client.create_collection(
            collection_name=name,
            **create_collection_kwargs(args.dim, args.image_dim),
            metadata=marker,
        )
    except UnexpectedResponse as e:
        raise BenchError(f"collection {name!r} could not be created: {e}") from e


async def configure_bench_collection(client, name: str, args) -> None:
    """The deployed settings, when asked for, and the server's payload indexes."""
    from qdrant_client import models

    from nextcloud_mcp_server.vector.store.qdrant.client import (
        _ensure_payload_indexes,
    )

    if args.quantization == "int8":
        await client.update_collection(
            collection_name=name,
            quantization_config=models.ScalarQuantization(
                scalar=models.ScalarQuantizationConfig(
                    type=models.ScalarType.INT8, always_ram=True
                )
            ),
        )
    if args.hnsw_on_disk:
        await client.update_collection(
            collection_name=name, hnsw_config=models.HnswConfigDiff(on_disk=True)
        )
    await _ensure_payload_indexes(
        client, name, existing_schema={}, exact_match_index=False
    )


async def create_excerpt_index(client, name: str, case: str) -> None:
    schema = excerpt_index_for(case)
    if schema is not None:
        await client.create_payload_index(
            collection_name=name, field_name="excerpt", field_schema=schema, wait=True
        )


async def delete_collection(client, name: str) -> None:
    """Delete; a collection already gone counts as deleted."""
    from qdrant_client.http.exceptions import UnexpectedResponse

    try:
        await client.delete_collection(collection_name=name)
    except UnexpectedResponse as e:
        if e.status_code != 404:
            raise


def marker_of(info) -> dict[str, Any] | None:
    metadata = getattr(info.config, "metadata", None) or {}
    if metadata.get("created_by") != MARKER:
        return None
    return dict(metadata)


# --- measurements -----------------------------------------------------------


def _warn(message: str) -> None:
    print(f"bench_excerpt_index: warning: {message}", file=sys.stderr, flush=True)


async def server_info(client) -> dict[str, Any]:
    """``GET /`` through the Qdrant client: version and commit."""
    info = await client.info()
    return {"version": info.version or "", "commit": info.commit}


def parse_gauges(text: str) -> dict[str, float | None]:
    found: dict[str, float | None] = dict.fromkeys(GAUGES)
    for line in text.splitlines():
        if line.startswith("#") or not line.strip():
            continue
        name, _, value = line.rpartition(" ")
        name = name.split("{", 1)[0].strip()
        if name in found:
            try:
                found[name] = float(value)
            except ValueError:
                _warn(f"/metrics gauge {name} has no number ({value!r}); it is null")
    return found


async def read_gauges(args) -> dict[str, float | None]:
    """``GET <url>/metrics`` as text over ``httpx2``; all ``None`` when it fails.

    Not through the Qdrant client: its ``service_api.metrics()`` parses the
    Prometheus text body as JSON and always fails. The ``api-key`` header is
    sent only when ``QDRANT_API_KEY`` is set.
    """
    from nextcloud_mcp_server.user_agent import service_httpx_client

    api_key = os.environ.get("QDRANT_API_KEY")
    headers = {"api-key": api_key} if api_key else {}
    try:
        async with service_httpx_client(timeout=60) as http:
            response = await http.get(
                f"{args.url.rstrip('/')}/metrics", headers=headers
            )
            response.raise_for_status()
            text = response.text
    except Exception as e:  # noqa: BLE001 - missing gauges are reported as null
        _warn(f"/metrics could not be read ({type(e).__name__}: {e}); gauges are null")
        return dict.fromkeys(GAUGES)
    return parse_gauges(text)


def _inside(base_dir: str, *parts: str) -> Path:
    """``base_dir/parts`` resolved, refused when it leaves ``base_dir``.

    The directories come from the command line, so a ``..`` part or a symlink
    out of the directory is refused rather than followed.
    """
    base = Path(base_dir).resolve()
    target = base.joinpath(*parts).resolve()
    if target != base and base not in target.parents:
        raise BenchError(f"{target} is outside {base}; refusing to read it")
    return target


def working_set(cgroup_dir: str | None) -> int | None:
    """cgroup v2 ``memory.current`` minus ``inactive_file`` (as cAdvisor)."""
    if not cgroup_dir:
        return None
    with _inside(cgroup_dir, "memory.current").open() as f:
        current = int(f.read().strip())
    inactive = 0
    with _inside(cgroup_dir, "memory.stat").open() as f:
        for line in f:
            key, _, value = line.partition(" ")
            if key == "inactive_file":
                inactive = int(value)
    return max(0, current - inactive)


def disk_bytes(storage_dir: str | None, name: str) -> int | None:
    if not storage_dir:
        return None
    directory = _inside(storage_dir, "collections", name)
    if not directory.is_dir():
        # A wrong --storage-dir would otherwise report 0 bytes, which reads
        # like a result.
        raise BenchError(
            f"--storage-dir has no collections/{name} directory: {directory}"
        )
    total = 0
    for root, _dirs, files in os.walk(directory):
        for file in files:
            path = os.path.join(root, file)
            try:
                total += os.lstat(path).st_size
            except OSError as e:
                # Qdrant's optimizer can remove a segment file mid-walk.
                _warn(f"skipped {path} in the disk size ({type(e).__name__}: {e})")
    return total


async def baseline(client, args) -> dict[str, Any]:
    gauges = await read_gauges(args)
    return {
        "resident_bytes": gauges["memory_resident_bytes"],
        "allocated_bytes": gauges["memory_allocated_bytes"],
        "working_set_bytes": working_set(args.cgroup_dir),
    }


async def memory_report(
    client, args, base: dict[str, Any], chunks: int
) -> dict[str, Any]:
    gauges = await read_gauges(args)
    ws = working_set(args.cgroup_dir)

    def per_chunk(now, before):
        if now is None or before is None or not chunks:
            return None
        return (now - before) / chunks

    resident = gauges["memory_resident_bytes"]
    allocated = gauges["memory_allocated_bytes"]
    return {
        "baseline_resident_bytes": base.get("resident_bytes"),
        "baseline_allocated_bytes": base.get("allocated_bytes"),
        "baseline_working_set_bytes": base.get("working_set_bytes"),
        "resident_bytes": resident,
        "allocated_bytes": allocated,
        "resident_bytes_per_chunk": per_chunk(resident, base.get("resident_bytes")),
        "allocated_bytes_per_chunk": per_chunk(allocated, base.get("allocated_bytes")),
        "working_set_bytes": ws,
        "working_set_bytes_per_chunk": per_chunk(ws, base.get("working_set_bytes")),
    }


async def wait_green(client, name: str, timeout: float) -> Any:
    """Wait for the optimizers to finish; a ``BenchError`` after ``timeout``."""
    import anyio
    from qdrant_client import models

    deadline = time.monotonic() + timeout
    while True:
        info = await client.get_collection(name)
        if info.status == models.CollectionStatus.GREEN:
            return info
        if time.monotonic() >= deadline:
            raise BenchError(
                f"collection {name!r} is still {info.status} after {timeout:g} s"
            )
        await anyio.sleep(1)


def excerpt_params(info) -> dict[str, Any] | None:
    entry = (info.payload_schema or {}).get("excerpt")
    if entry is None:
        return None
    params = getattr(entry, "params", None)
    if params is None:
        return {"data_type": str(getattr(entry, "data_type", ""))}
    return params.model_dump(mode="json", exclude_none=True)


async def exact_search(client, name: str, phrase: str, warm: int) -> dict[str, Any]:
    """``search_exact`` paged to the end, as ``search/exact.py`` pages it."""
    from nextcloud_mcp_server.search.exact import _PAYLOAD, _SCROLL_PAGE
    from nextcloud_mcp_server.vector.store.qdrant import QdrantVectorStore
    from nextcloud_mcp_server.vector.store.types import SearchRequest

    store = QdrantVectorStore(client, name)
    request = SearchRequest(limit=_SCROLL_PAGE)

    async def once() -> tuple[float, int]:
        started = time.perf_counter()
        cursor = None
        matches = 0
        while True:
            page = await store.search_exact(phrase, request, cursor, fields=_PAYLOAD)
            matches += len(page.chunks)
            cursor = page.next_cursor
            if cursor is None:
                return time.perf_counter() - started, matches

    try:
        cold, matches = await once()
        times = [(await once())[0] for _ in range(warm)]
    except Exception as e:  # noqa: BLE001 - a refused search is a result
        _warn(f"exact search failed: {type(e).__name__}: {e}")
        return {"error": type(e).__name__, "message": str(e)[:500]}
    return {
        "phrase_words": PHRASE_WORDS,
        "matches": matches,
        "cold_seconds": cold,
        "warm_median_seconds": statistics.median(times) if times else None,
        "warm_p95_seconds": (
            sorted(times)[max(0, math.ceil(0.95 * len(times)) - 1)] if times else None
        ),
    }


# --- phases -----------------------------------------------------------------


def _settings(args, overlap: int) -> dict[str, Any]:
    return {
        "dim": args.dim,
        "image_dim": args.image_dim,
        "quantization": args.quantization,
        "hnsw_on_disk": args.hnsw_on_disk,
        "chunk_chars": args.chunk_chars,
        "overlap": overlap,
        "heaps_k": args.heaps_k,
        "heaps_beta": args.heaps_beta,
        "seed": args.seed,
        "settle_seconds": args.settle_seconds,
    }


async def fill_case(client, args, case: str, name: str, overlap: int) -> dict:
    """Create, fill, index, settle and measure one case's collection."""
    import anyio
    from qdrant_client import models

    from nextcloud_mcp_server.vector.store.qdrant.client import (
        get_collection_or_none,
    )

    if await get_collection_or_none(client, name) is not None:
        raise BenchError(f"collection {name!r} exists; refusing to touch it")
    base = await baseline(client, args)
    corpus = Corpus(args.seed, args.chunk_chars, overlap, args.heaps_k, args.heaps_beta)
    marker = {
        "created_by": MARKER,
        "case": case,
        "chunks": args.chunks,
        "seed": args.seed,
        "baseline": base,
    }
    await create_bench_collection(client, name, args, marker)
    state: dict[str, Any] = {"name": name}
    # From here on the collection is ours: a failure in ``all`` drops it.
    try:
        await configure_bench_collection(client, name, args)
        vector_rng = random.Random(args.seed + 2)
        phrase = None
        batch: list[Any] = []
        doc_words: list[str] = []
        started = time.perf_counter()
        for i, chunk in enumerate(corpus.documents(args.chunks)):
            if chunk.index == 0:
                doc_words = [t for t in chunk.text.split(" ")[1:4] if t.isalpha()]
            if phrase is None:
                phrase = phrase_of(chunk.text)
            batch.append(
                models.PointStruct(
                    id=i + 1,
                    vector=vectors_for(vector_rng, args.dim),
                    payload=payload_for(chunk, doc_words),
                )
            )
            if len(batch) >= BATCH:
                await client.upsert(collection_name=name, points=batch, wait=True)
                batch = []
        if batch:
            await client.upsert(collection_name=name, points=batch, wait=True)
        fill_seconds = time.perf_counter() - started
        started = time.perf_counter()
        await create_excerpt_index(client, name, case)
        build_seconds = time.perf_counter() - started
        info = await wait_green(client, name, args.green_timeout)
        if args.settle_seconds:
            await anyio.sleep(args.settle_seconds)
        state.update(
            phrase=phrase,
            marker=marker,
            info=info,
            settings={
                **_settings(args, overlap),
                "excerpt_index": excerpt_params(info),
            },
            corpus={
                "tokens": corpus.tokens,
                "distinct_words": len(corpus.words.vocab),
                "characters": corpus.characters,
                "fill_seconds": fill_seconds,
                "index_build_seconds": build_seconds,
            },
            memory=await memory_report(client, args, base, args.chunks),
            disk=disk_bytes(args.storage_dir, name),
        )
        # The search phase needs these; the marker is the collection's own.
        await client.update_collection(
            collection_name=name,
            metadata={
                **marker,
                "phrase": phrase,
                "settings": state["settings"],
                "corpus": state["corpus"],
            },
        )
    except BaseException:
        if args.phase == "all" and not args.keep:
            # Shielded, so that the cleanup also runs on a cancellation (Ctrl-C).
            with anyio.CancelScope(shield=True):
                await delete_collection(client, name)
        raise
    return state


def _report(
    case: str, phase: str, name: str, chunks: int, server: dict, **rest
) -> dict:
    import qdrant_client

    disk = rest.pop("disk")
    return {
        "case": case,
        "phase": phase,
        "chunks": chunks,
        "collection": name,
        "qdrant_version": server["version"],
        "commit": server["commit"],
        "qdrant_client": getattr(qdrant_client, "__version__", None)
        or _dist_version("qdrant-client"),
        "settings": rest["settings"],
        "corpus": rest["corpus"],
        "memory": rest["memory"],
        "disk_bytes_per_chunk": disk / chunks if disk is not None and chunks else None,
        "exact": rest["exact"],
        "shared_server": rest["shared_server"],
    }


def _dist_version(name: str) -> str | None:
    from importlib.metadata import PackageNotFoundError, version

    try:
        return version(name)
    except PackageNotFoundError:
        return None


def _emit(report: dict, reports: list[dict]) -> None:
    print(json.dumps(report), flush=True)
    reports.append(report)


def _check_phase_args(args, cases: list[str]) -> None:
    if args.phase == "fill" and len(cases) != 1:
        raise BenchError("--phase fill takes exactly one --case")
    if args.phase == "search" and not args.collection:
        raise BenchError("--phase search needs --collection")
    if args.phase != "search" and args.collection and len(cases) != 1:
        raise BenchError("--collection names one collection: give one --case")


async def search_phase(client, args, server: dict) -> dict:
    """Search a collection the fill phase left, after the operator's restart."""
    from nextcloud_mcp_server.vector.store.qdrant.client import (
        get_collection_or_none,
    )

    info = await get_collection_or_none(client, args.collection)
    marker = marker_of(info) if info is not None else None
    if marker is None:
        raise BenchError(
            f"collection {args.collection!r} has no {MARKER} marker; refusing"
        )
    missing = [key for key in SEARCH_KEYS if key not in marker]
    if missing:
        raise BenchError(
            f"collection {args.collection!r} is from a fill that did not finish"
            f" (its marker lacks {', '.join(missing)}); refusing"
        )
    chunks = int(marker["chunks"])
    exact = await exact_search(
        client, args.collection, marker["phrase"], args.warm_queries
    )
    exact["cold_after_restart"] = True
    report = _report(
        marker["case"],
        "search",
        args.collection,
        chunks,
        server,
        settings={
            **marker.get("settings", {}),
            "excerpt_index": excerpt_params(info),
        },
        corpus=marker.get("corpus", {}),
        memory=await memory_report(client, args, marker["baseline"], chunks),
        disk=disk_bytes(args.storage_dir, args.collection),
        exact=exact,
        shared_server=False,
    )
    return report


async def fill_phase(
    client, args, case: str, overlap: int, server: dict, shared: bool
) -> dict:
    """Fill one case; in ``all`` also search it and drop it."""
    import anyio

    name = args.collection or (f"{args.prefix}{case}_{secrets.token_hex(4)}")
    state = await fill_case(client, args, case, name, overlap)
    exact: dict[str, Any] | None = None
    if args.phase == "all":
        try:
            exact = await exact_search(client, name, state["phrase"], args.warm_queries)
            exact["cold_after_restart"] = False
        finally:
            if not args.keep:
                with anyio.CancelScope(shield=True):
                    await delete_collection(client, name)
    return _report(
        case,
        args.phase,
        name,
        args.chunks,
        server,
        settings=state["settings"],
        corpus=state["corpus"],
        memory=state["memory"],
        disk=state["disk"],
        exact=exact,
        shared_server=shared,
    )


async def run(args) -> list[dict]:
    from qdrant_client import AsyncQdrantClient

    from nextcloud_mcp_server.config import get_settings

    settings = get_settings()
    if args.chunk_chars is None:
        args.chunk_chars = settings.document_chunk_size
    overlap = min(settings.document_chunk_overlap, args.chunk_chars - 1)
    cases = args.case or list(CASES)
    _check_phase_args(args, cases)
    client = AsyncQdrantClient(
        url=args.url, api_key=os.environ.get("QDRANT_API_KEY"), timeout=600
    )
    reports: list[dict] = []
    try:
        server = await server_info(client)
        if args.phase == "search":
            # Print the measurements before the delete, so a failed delete
            # does not lose them.
            _emit(await search_phase(client, args, server), reports)
            if not args.keep:
                await delete_collection(client, args.collection)
            return reports
        shared = len(cases) > 1
        for case in cases:
            report = await fill_phase(client, args, case, overlap, server, shared)
            _emit(report, reports)
        return reports
    finally:
        await client.close()


def parse_args(argv: list[str] | None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        prog="bench_excerpt_index.py",
        description=__doc__,
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    parser.add_argument(
        "--url", default=os.environ.get("QDRANT_URL") or "http://localhost:6333"
    )
    parser.add_argument("--chunks", type=int, default=1000)
    parser.add_argument("--case", action="append", choices=CASES)
    parser.add_argument("--phase", choices=("all", "fill", "search"), default="all")
    parser.add_argument(
        "--collection",
        help="the collection for search; a name prefix for fill and all",
    )
    parser.add_argument("--dim", type=int, default=1024)
    parser.add_argument("--image-dim", type=int, default=None)
    parser.add_argument("--quantization", choices=("none", "int8"), default="none")
    parser.add_argument("--hnsw-on-disk", action="store_true")
    parser.add_argument("--chunk-chars", type=int, default=None)
    parser.add_argument("--heaps-k", type=float, default=44.0)
    parser.add_argument("--heaps-beta", type=float, default=0.49)
    parser.add_argument("--seed", type=int, default=1)
    parser.add_argument("--settle-seconds", type=float, default=60.0)
    parser.add_argument(
        "--green-timeout",
        type=float,
        default=3600.0,
        help="seconds to wait for the collection to turn green before failing",
    )
    parser.add_argument("--warm-queries", type=int, default=20)
    parser.add_argument("--storage-dir", default=None)
    parser.add_argument("--cgroup-dir", default=None)
    parser.add_argument("--keep", action="store_true")
    args = parser.parse_args(argv)
    # In fill/all, --collection is a name prefix unless it names one case's
    # collection outright (one --case): then it is the name, checked as free.
    args.prefix = DEFAULT_PREFIX
    if args.phase != "search" and args.collection and len(args.case or CASES) > 1:
        args.prefix, args.collection = args.collection, None
    return args


def main(argv: list[str] | None = None) -> list[dict]:
    args = parse_args(argv)
    try:
        import anyio

        return anyio.run(run, args)
    except BenchError as e:
        print(f"bench_excerpt_index: {e}", file=sys.stderr)
        raise SystemExit(2) from e


if __name__ == "__main__":
    main(sys.argv[1:])
