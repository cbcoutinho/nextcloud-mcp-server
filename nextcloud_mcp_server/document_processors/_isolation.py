"""Subprocess isolation for PDF parsing.

PDF text/markdown extraction (pymupdf + pymupdf4llm) is CPU-bound C code that can
balloon memory or hang on a pathological document -- e.g. a page with ~1M vector
path items drives pymupdf4llm's table detection past the pod memory limit and
OOM-kills the whole process. Running the parse in a worker *subprocess* (via
``anyio.to_process``) with an address-space rlimit and a wall-clock timeout means
one bad file fails *that document*, not the pod: an rlimit breach raises
``MemoryError`` in the worker, a hang is killed when the timeout cancels the call.

The worker function is module-level (picklable) so ``anyio.to_process`` can run it
in a worker process.

Every parse is one-shot: it runs on a private event loop whose exit tears that
loop's process pool down (see :func:`_run_one_shot`), so each document gets a new
process and a worker never parses a second document. anyio's shared pool would
keep a finished worker alive and hand it the next call. On an API pod that left
the worker holding its parse's high-water RSS (~640 MiB after one markdown read
of a 114-page PDF, Deck #1337). On the ingest fleet it let a worker that had just
hit its memory cap parse the next document with what was left of its address
space, so one failure dragged the next documents down with it. A new process
costs ~0.35 s, small next to a markdown parse.
"""

import contextlib
import functools
import logging
import os
import re
import sys
import threading
from collections.abc import AsyncGenerator, Callable
from pathlib import Path
from typing import Any, cast

import anyio
import anyio.to_process
import anyio.to_thread
from anyio import BrokenWorkerProcess, CapacityLimiter
from anyio.lowlevel import RunVar

from nextcloud_mcp_server.document_processors._pymupdf4llm_classic import (
    load_classic_pymupdf4llm,
)

# ``resource`` is a Unix-only stdlib module -- it does not exist on Windows, and
# importing it unconditionally crashed Windows startup (#877). The RLIMIT_AS cap
# it provides is a Linux-pod safety measure, not a correctness requirement, so on
# platforms without it we fall back to a no-op (``resource is None``).
if sys.platform == "win32":  # pragma: no cover - win32-only path
    resource = None
else:
    import resource

logger = logging.getLogger(__name__)

# Guard so the address-space limit is applied once per worker process. A parse
# worker only ever runs one document (every parse is one-shot), so in practice the
# cap is applied once, at the start of that document.
_MEM_LIMIT_APPLIED = False

# Bounds how many parse subprocesses may run at once. anyio's default process
# limiter is os.cpu_count(), which is decoupled from both the worker's
# --concurrency and the pod memory limit: on an 8-core node that allows 8 x
# document_parse_mem_limit_mb of address space inside a 3 GiB pod. A CapacityLimiter
# belongs to the event loop that created it, so hold it in a RunVar (the same
# mechanism anyio uses for its own default) rather than a module global.
_PARSE_LIMITER: RunVar[CapacityLimiter] = RunVar("_pdf_parse_process_limiter")


def parse_process_limiter(slots: int) -> CapacityLimiter:
    """The per-event-loop limiter bounding concurrent parse subprocesses.

    Created on first use from ``document_parse_process_slots``. Later changes to
    the setting do not resize an existing limiter -- like the RLIMIT_AS cap it
    pairs with, it is fixed for the worker's lifetime and a change needs a
    restart.
    """
    try:
        return _PARSE_LIMITER.get()
    except LookupError:
        limiter = CapacityLimiter(max(1, slots))
        _PARSE_LIMITER.set(limiter)
        return limiter


# pymupdf4llm reconstructs reading-order markdown, which can DROP most of the text
# on non-prose layouts (engineering drawings, scattered labels): observed 598 of a
# 5080-char text layer on an A1 ventilation drawing -- which then mis-escalated to
# the (paid) OCR tier despite the layer already containing the answer. When a page's
# markdown recovers far less than its raw text layer, fall back to plain get_text for
# that page: the text layer is the source of truth; markdown's value is structure,
# not completeness, and the structured/pymupdf tier exists precisely to re-extract a
# layer correctly. Trigger only on a CLEAR under-extraction (raw >= ratio x markdown
# AND raw non-trivial) so clean prose -- whose markdown matches/exceeds get_text -- is
# untouched.
_TEXTLAYER_FALLBACK_RATIO = 3.0
_TEXTLAYER_FALLBACK_MIN_CHARS = 64


def _recover_underextracted_pages(doc: Any, chunks: list[dict[str, Any]]) -> None:
    """Replace a page's markdown with its raw ``get_text`` layer (in place) when
    ``to_markdown`` dropped most of it -- see ``_TEXTLAYER_FALLBACK_*``.

    page_chunks=True yields one chunk per page in page order, so ``chunks[i]`` maps
    to ``doc[i]`` (this worker always parses the full doc -- no ``pages=`` subset).
    Per-page best effort: a get_text failure leaves that page's markdown as-is.
    """
    for i, chunk in enumerate(chunks):
        if i >= doc.page_count:
            break
        md = (chunk.get("text") or "").strip()
        try:
            raw = doc[i].get_text("text")
        except Exception:  # noqa: BLE001 -- per-page best effort, never fail the parse
            logger.debug("Skipping page %d: text extraction failed", i, exc_info=True)
            continue
        raw_len = len(raw.strip())
        if raw_len >= _TEXTLAYER_FALLBACK_MIN_CHARS and raw_len >= (
            _TEXTLAYER_FALLBACK_RATIO * max(len(md), 1)
        ):
            chunk["text"] = raw


def uses_markdown(page_count: int, markdown_max_pages: int) -> bool:
    """Whether a document of ``page_count`` pages gets markdown reconstruction.

    Single source of truth for the page gate (Deck #399). The worker uses it to
    choose the parse path; ``PyMuPDFProcessor`` uses it to label
    ``astrolabe_document_parse_mode_total``. Duplicating the comparison would let
    the metric drift from the decision it claims to describe.

    ``markdown_max_pages <= 0`` disables markdown entirely; the bound is
    inclusive, so a document exactly at the ceiling still gets markdown.
    """
    return markdown_max_pages > 0 and page_count <= markdown_max_pages


def _text_only_chunks(doc: Any) -> list[dict[str, Any]]:
    """Build ``page_chunks``-shaped output from the raw text layer alone.

    Emits the same contract ``to_markdown(page_chunks=True)`` does, as far as
    callers actually consume it: ``PyMuPDFProcessor._build_page_boundaries``
    reads only ``chunk["text"]`` and ``chunk["metadata"]["page"]`` (with a
    positional fallback for the latter), so page boundaries, the chunker and
    bbox computation are unaffected by which path produced the list.

    ``metadata.page`` is 1-based, matching what pymupdf4llm's classic
    (``pymupdf_rag``) extractor emits -- the one the worker pins itself to via
    ``use_layout(False)``. Layout mode names the same field ``page_number``, so
    this pairing only holds while that call and the exact version pin do.
    """
    chunks: list[dict[str, Any]] = []
    for i in range(doc.page_count):
        try:
            text = doc[i].get_text("text")
        # Per-page best effort, mirroring the markdown path above: one
        # unreadable page degrades to "" rather than failing the document.
        except Exception:  # noqa: BLE001
            text = ""
        chunks.append({"text": text, "metadata": {"page": i + 1}})
    return chunks


class PdfParseFailed(Exception):
    """A PDF parse failed in the isolated worker.

    ``reason`` is one of ``timeout`` | ``oom`` | ``worker_died`` |
    ``interrupted`` | ``error`` and maps directly to the
    ``astrolabe_document_parse_failed_total{reason}`` metric label.
    """

    def __init__(self, reason: str, message: str | None = None) -> None:
        self.reason = reason
        super().__init__(message or f"PDF parse failed ({reason})")


class PdfWorkerError(Exception):
    """A parse failure re-raised from the worker as plain, picklable data.

    Deliberately carries a single string arg and no attributes, so
    ``BaseException.__reduce__`` round-trips it as ``cls(message)``.

    This exists because the worker's exception is pickled back to the parent by
    ``anyio.to_process``, and pymupdf raises errors that hold SWIG objects. When
    that pickling fails, anyio does NOT propagate the original -- it catches the
    pickling error and sends THAT instead (anyio/to_process.py, the
    ``except BaseException`` around ``pickle.dumps(exception, ...)``). The real
    cause is destroyed in transit and the parent sees only
    ``TypeError: cannot pickle 'swig_runtime_data5.SwigPyObject' object``.

    That is not cosmetic: an out-of-memory parse arrived as reason=``error``
    instead of reason=``oom``, which the caller treats as terminal, so healthy
    documents were dead-lettered permanently rather than retried (Deck #911).
    Normalising to a string here keeps the classification honest.
    """


# MuPDF's allocator failures (fz_malloc / fz_calloc / fz_realloc), as pymupdf
# raises them: FzErrorSystem with "code=2: malloc (N bytes) failed",
# "calloc (N x N bytes) failed", optionally "(overflow)", or "realloc (N bytes)
# failed". Lenient on the size part (realloc may also carry "N x N"), and the
# code prefix and suffix are left unanchored.
_MUPDF_ALLOC_FAILURE = re.compile(
    r"\b(?:malloc|calloc|realloc) \(\d+(?: x \d+)? bytes\) failed"
)


def _is_mupdf_alloc_failure(exc: BaseException) -> bool:
    """Whether ``exc`` is MuPDF failing to allocate memory.

    Matched on the type name and message, so the parent never imports pymupdf
    (the stand-in classes in the tests rely on this too). Under the worker's
    RLIMIT_AS such a failure is the cap, exactly like a Python ``MemoryError``.
    Every other MuPDF error -- other ``FzErrorSystem`` messages, the JPX decode
    failure -- is not.
    """
    if type(exc).__name__ != "FzErrorSystem":
        return False
    try:
        message = str(exc)
    except Exception:  # noqa: BLE001 -- unformattable: not provably an allocation
        return False
    return _MUPDF_ALLOC_FAILURE.search(message) is not None


def _worker_failure(exc: Exception) -> Exception:
    """The picklable exception the worker raises in place of ``exc``.

    A MuPDF allocation failure becomes ``MemoryError`` so the parent labels it
    ``oom``; anything else becomes :class:`PdfWorkerError` (reason ``error``).
    """
    if _is_mupdf_alloc_failure(exc):
        return MemoryError(_picklable_message(exc))
    return PdfWorkerError(_picklable_message(exc))


def _picklable_message(exc: BaseException) -> str:
    """``TypeName: message`` for ``exc``, tolerating a broken ``__str__``.

    pymupdf's SWIG-backed exceptions can raise while formatting themselves, and
    this runs on the failure path -- losing the reason to a secondary error
    would put us right back to an opaque boundary failure.
    """
    try:
        return f"{type(exc).__name__}: {exc}"
    # Last resort: this already runs on the failure path, so a secondary error
    # while formatting must not mask the failure being reported.
    except Exception:  # noqa: BLE001
        return type(exc).__name__


def _apply_mem_limit(mem_limit_mb: int) -> None:
    """Cap the worker's address space (RLIMIT_AS) so a bomb raises MemoryError.

    Applied once per worker process. The hard limit is left untouched (we only
    lower the soft limit), and we never set a soft limit above the hard limit.

    On a platform without the Unix-only ``resource`` module (e.g. Windows, see
    #877) the cap is skipped -- the worker still runs, just without the
    address-space limit. The same applies where ``resource`` exists but the
    kernel refuses the cap: macOS rejects any finite ``RLIMIT_AS`` with
    ``ValueError: current limit exceeds maximum limit``, which otherwise failed
    every page-range read before the PDF was opened.
    """
    global _MEM_LIMIT_APPLIED
    if _MEM_LIMIT_APPLIED or mem_limit_mb <= 0:
        return
    if resource is None:
        logger.debug("resource module unavailable; skipping RLIMIT_AS cap")
        _MEM_LIMIT_APPLIED = True
        return
    # numpy is imported after the cap (pymupdf4llm loads it lazily), and its
    # OpenBLAS starts one thread per HOST core, whatever the container's CPU
    # quota. On an 8-core host those threads' address space was enough to make
    # the import fail under a 640 MiB cap: KeyboardInterrupt out of numpy, or
    # ImportError mapping onnxruntime right after (#1635). The parse makes no
    # real use of BLAS, so one thread costs nothing. OpenBLAS reads this when
    # it loads, so it must be set before the first numpy import.
    #
    # Assigned, not setdefault: under the cap, more threads is exactly what
    # breaks, so an operator's larger value must not win here. Only OpenBLAS
    # is pinned because it is the pool the pinned numpy wheel ships and the
    # one that failed; a numpy built on MKL/OpenMP would need its own variable.
    os.environ["OPENBLAS_NUM_THREADS"] = "1"
    target = mem_limit_mb * 1024 * 1024
    soft, hard = resource.getrlimit(resource.RLIMIT_AS)
    soft_target = target if hard == resource.RLIM_INFINITY else min(target, hard)
    try:
        resource.setrlimit(resource.RLIMIT_AS, (soft_target, hard))
    except (ValueError, OSError) as exc:
        logger.warning("RLIMIT_AS cap refused by the OS (%s); parsing without it", exc)
    _MEM_LIMIT_APPLIED = True


def _parse_pdf_worker(
    source_path: str,
    write_images: bool,
    image_path: str | None,
    graphics_limit: int,
    mem_limit_mb: int,
    markdown_max_pages: int,
) -> list[dict[str, Any]]:
    """Extract a PDF in the worker subprocess, raising only picklable errors.

    Thin wrapper over :func:`_parse_pdf_extract`. Everything it raises must
    survive ``pickle.dumps`` in the child, because anyio replaces an unpicklable
    exception with the pickling error itself -- see :class:`PdfWorkerError`.

    ``MemoryError`` is re-raised as ``MemoryError`` (rather than folded into
    ``PdfWorkerError``) because the caller maps it to reason=``oom``, which is a
    different failure from a broken document: it escalates to the next tier, and
    at the terminal tier it is dead-lettered as ``oom`` rather than ``error``. A
    fresh instance is raised so a SWIG object in the original's ``args`` cannot
    break pickling on the way back. A MuPDF allocation failure (``FzErrorSystem``
    "malloc/calloc/realloc ... failed") is the same cap hit from C, so it becomes
    a ``MemoryError`` too (see :func:`_worker_failure`).
    """
    try:
        return _parse_pdf_extract(
            source_path,
            write_images,
            image_path,
            graphics_limit,
            mem_limit_mb,
            markdown_max_pages,
        )
    except MemoryError as exc:
        raise MemoryError(_picklable_message(exc)) from exc
    # Unreachable today -- nothing under _parse_pdf_extract raises this. Kept so
    # the normalisation stays idempotent if a helper down there ever does: without
    # it, the clause below would re-wrap an already-normalised error and its
    # message would grow a "PdfWorkerError: " prefix per layer. Not dead code by
    # oversight.
    except PdfWorkerError:
        raise
    except Exception as exc:
        raise _worker_failure(exc) from exc


def _parse_pdf_extract(
    source_path: str,
    write_images: bool,
    image_path: str | None,
    graphics_limit: int,
    mem_limit_mb: int,
    markdown_max_pages: int,
) -> list[dict[str, Any]]:
    """Extract a PDF in the worker subprocess (positional args only).

    Runs ``pymupdf4llm.to_markdown`` when :func:`uses_markdown` allows it for this
    document's page count, and falls back to the raw text layer
    (:func:`_text_only_chunks`) otherwise. Both paths return the same
    ``page_chunks`` shape, so the caller does not branch.

    Takes a PATH, not bytes. Passing bytes meant every argument crossing the
    ``to_process`` pipe was a full copy of the document -- one in the parent, one
    pickled into the pipe, one in the child -- so a large file breached the
    child's RLIMIT_AS before pymupdf4llm ran at all. Measured on a real 1040 MB
    document: the worker died during initialisation in 0.9s while the parent
    peaked at 2185 MB. Opening the path uses ``fz_open_file``, which reads
    incrementally, so the rlimit now bounds parse working set as intended.

    Returns the ``page_chunks`` list (picklable dicts of text + metadata). Imports
    pymupdf lazily so the parent process isn't forced to load them here.
    """
    _apply_mem_limit(mem_limit_mb)

    # Imported inside the worker so the parent process (and any module that
    # imports this one) doesn't load pymupdf4llm -- which prints a banner to
    # stdout on import, the channel anyio's worker uses for IPC.
    #
    # Stay on pymupdf4llm's classic (pymupdf_rag) extractor, via the shared
    # loader that owns that mechanism (see _pymupdf4llm_classic for the full
    # rationale). Layout mode is a poor fit for this worker in four independent
    # ways:
    #
    # * The import alone costs ~1157 MiB of address space (VmSize 34 -> 1191
    #   MiB) against our 1536 MiB RLIMIT_AS, leaving ~117 MiB for the parse
    #   itself -- which is how a healthy document dead-letters (Deck #911).
    # * Inference aborts under the same cap with "[ONNXRuntimeError] Missing
    #   Input: image_features", failing the parse. It is content-dependent, so
    #   PDFs fail unpredictably rather than consistently. Raising the cap is not
    #   an option; capping memory is why this worker exists (the OOM hotfix).
    # * Its chunks are ``defaultdict(lambda: None)``, and a local lambda as
    #   default_factory is unpicklable, so results cannot cross the
    #   anyio.to_process boundary back to the parent at all.
    # * It reconstructs from the visual layout, dropping text rendered outside
    #   the page box that the classic extractor kept.
    #
    # Net effect: the extractor we were on before the bump -- plain picklable
    # dicts, ``metadata["page"]``, no ML inference in the ingest path. The exact
    # pin in pyproject.toml keeps that a fixed, known target. Adopting layout
    # mode later needs its own memory budget plus a re-check of the chunk type
    # and the metadata key; test_worker_disables_pymupdf4llm_layout_mode fails
    # loudly if it turns back on by accident.
    import pymupdf  # noqa: PLC0415

    pymupdf4llm = load_classic_pymupdf4llm()

    # filetype="pdf": source_path is the ingest spool (``*.bin``); inferring the
    # type from that suffix finds no MuPDF handler. Must match the parent's
    # metadata open (pymupdf.py) or a document that opened there fails here.
    doc = pymupdf.open(source_path, filetype="pdf")
    try:
        # Page gate (Deck #399). to_markdown is superlinear in page count, so a
        # large document burns the entire parse timeout and then dead-letters
        # reason="timeout" -- discarding a text layer that get_text extracts in
        # ~4.5 ms/page. Decide from page_count BEFORE parsing: a runtime budget
        # would still pay the full timeout on every doomed document to learn
        # what page_count gives for free. page_count is metadata, so this costs
        # nothing beyond the open we already did.
        if not uses_markdown(doc.page_count, markdown_max_pages):
            return _text_only_chunks(doc)

        # page_chunks=True makes to_markdown return list[dict], not str. With
        # layout disabled above these are plain, picklable dicts -- an invariant
        # the boundary tests in tests/unit/test_pdf_parse_isolation.py assert
        # directly, so flipping the extractor fails there rather than in prod.
        chunks = cast(
            "list[dict[str, Any]]",
            pymupdf4llm.to_markdown(
                doc,
                write_images=write_images,
                image_path=image_path if write_images else None,
                page_chunks=True,
                graphics_limit=graphics_limit,
            ),
        )
        # Recover pages where markdown reconstruction dropped most of the text layer.
        _recover_underextracted_pages(doc, chunks)
        return chunks
    finally:
        doc.close()


def _slice_pdf_worker(
    source_path: str, target_path: str, first: int, last: int, mem_limit_mb: int
) -> int:
    """Write pages ``first``..``last`` (1-based, inclusive) of a PDF to a new file.

    Returns the SOURCE document's page count. Writes nothing when ``first`` is
    past the end, so the caller can report that range against the real count.
    ``last`` is clamped to the page count.

    Runs in the parse subprocess, not the API process: ``insert_pdf`` copies the
    pages' objects through MuPDF's allocator, and on a large document that is
    the same kind of high-water RSS the isolation exists to keep out of the
    parent. Errors are normalised to picklable ones, as in :func:`_parse_pdf_worker`.
    """
    _apply_mem_limit(mem_limit_mb)
    import pymupdf  # noqa: PLC0415

    try:
        src = pymupdf.open(source_path, filetype="pdf")
        try:
            total = src.page_count
            if first > total:
                return total
            out = pymupdf.open()
            try:
                out.insert_pdf(src, from_page=first - 1, to_page=min(last, total) - 1)
                # garbage=1 drops objects only the excluded pages referenced.
                out.save(target_path, garbage=1)
            finally:
                out.close()
            return total
        finally:
            src.close()
    except MemoryError as exc:
        raise MemoryError(_picklable_message(exc)) from exc
    except Exception as exc:
        raise _worker_failure(exc) from exc


async def _run_classified(
    func: Callable[..., Any],
    args: tuple[Any, ...],
    timeout_seconds: float,
    limiter: CapacityLimiter | None,
) -> Any:
    """Run ``func`` in a worker process, mapping every failure to ``PdfParseFailed``.

    Only ever called inside :func:`_run_one_shot`'s private event loop, so the
    process pool it uses is that loop's own and dies with it.
    """
    with anyio.move_on_after(timeout_seconds):
        try:
            return await anyio.to_process.run_sync(
                func, *args, cancellable=True, limiter=limiter
            )
        except MemoryError as e:
            # A clean rlimit breach: the worker raised MemoryError (or a MuPDF
            # allocation failure it converted). The worker never parses a second
            # document -- the one-shot loop's exit kills it -- so whatever
            # address space it still held cannot carry over to the next one.
            raise PdfParseFailed("oom", str(e)) from e
        except BrokenWorkerProcess as e:
            # The worker died or was gone before it answered: the kernel OOM
            # killer beating the rlimit, a crash in native code, or a pooled
            # worker killed while idle. Labelled apart from "oom" because anyio
            # raises it bare (empty message), so folding it into "oom" hid a
            # test-harness kill as a memory problem for a month (Deck #1686).
            # Retryable like "oom"; the cause chain is logged since the label
            # alone cannot say which of these it was.
            logger.warning("PDF parse worker died: %r", e.__cause__ or e)
            raise PdfParseFailed(
                "worker_died", f"parse worker died: {e.__cause__ or e!r}"
            ) from e
        except (KeyboardInterrupt, SystemExit) as e:  # NOSONAR(S5754)
            # The worker raised a BaseException and anyio re-raises it here.
            # Uncaught, it escapes every `except Exception` above us and tears
            # down the lifespan task group, restarting the whole server
            # (#1635). Our own shutdown arrives as cancellation, not this, so
            # it is the worker's. Retryable like a dead worker, but labelled
            # apart: reporting it as "oom" sent operators to raise memory
            # limits when the cause was OpenBLAS failing to start threads (see
            # _apply_mem_limit).
            raise PdfParseFailed("interrupted", f"worker interrupted: {e!r}") from e
        except PdfWorkerError as e:
            # Already normalised in the worker: its message is
            # "OriginalType: text", so re-prefixing would read
            # "PdfWorkerError: FzErrorBase: ...".
            raise PdfParseFailed("error", str(e)) from e
        except Exception as e:
            raise PdfParseFailed("error", f"{type(e).__name__}: {e}") from e
    # Reached only when move_on_after swallowed the timeout cancellation.
    raise PdfParseFailed("timeout", f"parse exceeded {timeout_seconds}s")


async def _run_one_shot(
    func: Callable[..., Any],
    args: tuple[Any, ...],
    timeout_seconds: float,
    limiter: CapacityLimiter,
) -> Any:
    """Like :func:`_run_classified`, but no worker process outlives the call.

    anyio's process pool belongs to the event loop that started it, and
    ``anyio.run`` kills that pool's workers when its loop exits
    (``setup_process_pool_exit_at_shutdown``). So the call runs on a fresh loop
    in a worker thread: when it returns, its subprocess is gone and the memory is
    back with the OS. Public anyio behaviour only -- no reaching into the pool.

    The timeout and failure mapping run INSIDE that loop, so a hung parse is
    still killed at ``timeout_seconds``. ``limiter`` bounds the threads, which
    keeps concurrent one-shot parses within ``document_parse_process_slots``.

    ``abandon_on_cancel``: if the CALLER is cancelled (the tool's
    DOCUMENT_READ_TIMEOUT_SECONDS cap), it returns at once rather than waiting
    for the parse. The private loop runs on until its own timeout and still
    reaps its worker, so nothing leaks. From anyio 4.17 its limiter slot stays
    taken until then, so later parses may wait up to ``timeout_seconds`` for it.
    Older versions free the slot at once, so more parses than
    ``document_parse_process_slots`` can run for that long.
    """
    gate = parse_gate()
    # The gate and the limiter come before ``_run_classified`` starts the
    # timeout: waiting during an upkeep never fails a parse with ``timeout``.
    await gate.wait_open()
    return await anyio.to_thread.run_sync(
        functools.partial(
            gate.counted, anyio.run, _run_classified, func, args, timeout_seconds, None
        ),
        limiter=limiter,
        abandon_on_cancel=True,
    )


class GateBusy(RuntimeError):
    """The parse gate could not be held within its wait bound."""


GATE_POLL_SECONDS = 0.05


class ParseGate:
    """Holds parses back in this event loop while a Lance upkeep runs.

    ``counted`` runs in the thread that owns a parse subprocess, around its
    private ``anyio.run``, so a parse whose caller was cancelled still counts
    until it is gone, even where anyio (< 4.17) already freed its limiter slot.
    """

    def __init__(self) -> None:
        self._open = anyio.Event()
        self._open.set()
        self._lock = threading.Lock()
        self._live = 0

    @property
    def live(self) -> int:
        with self._lock:
            return self._live

    @property
    def is_open(self) -> bool:
        return self._open.is_set()

    async def wait_open(self) -> None:
        while not self._open.is_set():
            await self._open.wait()

    def counted(self, fn: Callable[..., Any], *args: Any) -> Any:
        with self._lock:
            self._live += 1
        try:
            return fn(*args)
        finally:
            with self._lock:
                self._live -= 1

    @contextlib.asynccontextmanager
    async def hold(
        self, limiter: CapacityLimiter, wait_seconds: float | None
    ) -> AsyncGenerator[None]:
        """Close the gate, take every token, wait for no live parse.

        ``wait_seconds`` None waits without a bound. Raises ``GateBusy`` when
        the bound passes; the tokens are given back and the gate reopens, as
        they are when the body ends (also on failure or cancellation).
        """
        self._open = anyio.Event()  # closed: new parses wait before the limiter
        borrowers: list[object] = []
        try:
            try:
                with anyio.fail_after(wait_seconds):
                    for _ in range(int(limiter.total_tokens)):
                        borrower = object()
                        await limiter.acquire_on_behalf_of(borrower)
                        borrowers.append(borrower)
                    while self.live:
                        await anyio.sleep(GATE_POLL_SECONDS)
            except TimeoutError as exc:
                raise GateBusy("parses still running") from exc
            yield
        finally:
            for borrower in borrowers:
                limiter.release_on_behalf_of(borrower)
            self._open.set()


_PARSE_GATE: RunVar[ParseGate] = RunVar("_pdf_parse_gate")


def parse_gate() -> ParseGate:
    """This event loop's parse gate (open unless an upkeep holds it)."""
    try:
        return _PARSE_GATE.get()
    except LookupError:
        gate = ParseGate()
        _PARSE_GATE.set(gate)
        return gate


async def run_isolated_pdf_parse(
    source_path: str,
    *,
    write_images: bool,
    image_path: Path | None,
    graphics_limit: int,
    timeout_seconds: float,
    mem_limit_mb: int,
    markdown_max_pages: int,
    process_slots: int = 2,
) -> list[dict[str, Any]]:
    """Parse a PDF in an isolated worker subprocess with a memory cap and timeout.

    Raises ``PdfParseFailed`` (reason ``timeout`` | ``oom`` | ``worker_died`` |
    ``interrupted`` | ``error``) instead of taking the pod down. On timeout the worker process is
    killed (``cancellable``).

    Always one-shot (:func:`_run_one_shot`): the call gets a new process, which
    is gone when it returns. ``process_slots`` bounds how many parses run
    concurrently, through the threads that each own one parse process.

    ``markdown_max_pages`` is required rather than defaulted: <=0 legitimately
    means "never run to_markdown", so a default would silently pick a parse mode
    for any caller that forgot to pass one.
    """
    args = (
        source_path,
        write_images,
        str(image_path) if image_path is not None else None,
        graphics_limit,
        mem_limit_mb,
        markdown_max_pages,
    )
    return await _run_one_shot(
        _parse_pdf_worker, args, timeout_seconds, parse_process_limiter(process_slots)
    )


async def slice_pdf_pages(
    source_path: str,
    target_path: str,
    first: int,
    last: int,
    *,
    timeout_seconds: float,
    mem_limit_mb: int,
    process_slots: int = 2,
) -> int:
    """Copy pages ``first``..``last`` of a PDF to ``target_path`` in a one-shot subprocess.

    Returns the source's total page count. Nothing is written when ``first`` is
    past the end -- compare the return value to ``first`` to detect that.
    Raises ``PdfParseFailed`` like the parse does.
    """
    return await _run_one_shot(
        _slice_pdf_worker,
        (source_path, target_path, first, last, mem_limit_mb),
        timeout_seconds,
        parse_process_limiter(process_slots),
    )
