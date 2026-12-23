"""OCR tier processor.

Routes scanned / no-text-layer PDFs (the tier-0 classifier's ``ocr`` verdict) to
an OCR backend that returns per-page markdown. The single ``ocr`` tier is fully
configurable: operators enable OCR, pick the backend, the model, and sync/batch.

Two interchangeable backends, selected by ``document_ocr_provider``:

  * ``gateway`` -- POST the document to the Astrolabe Cloud model gateway's
    ``POST /v1/ocr`` (the same M2M-authenticated gateway as embeddings; NO
    provider keys in the pod). The gateway routes on the ``<provider>/`` model
    prefix, so one backend serves Mistral, surya, etc. The platform default.
  * ``mistral`` -- call the Mistral OCR API directly from the pod
    (``MISTRAL_API_KEY``), for self-hosters / deployments without the gateway.

``auto`` prefers the gateway (if ``EMBEDDING_GATEWAY_URL`` is set) then direct
Mistral (if ``MISTRAL_API_KEY``). Both return GitHub-flavoured markdown + exact
``page_boundaries``; bbox is re-derived from the PDF bytes + boundaries by
``search/pdf_highlighter``, as for the other tiers.

Batch mode (``document_ocr_mode=batch``) always routes through the embedding
gateway's async Batch OCR job — the gateway is the batching layer, so it works
even when the chosen sync backend is direct Mistral (or, in principle, any
backend that lacks a native batch API). With no gateway configured there is no
batch path from the pod, and ``Settings`` rejects ``mode=batch`` at startup.
"""

import base64
import html as _html
import logging
import re
from abc import ABC, abstractmethod
from collections.abc import Awaitable, Callable, Sequence
from typing import TYPE_CHECKING, Any

import anyio
import httpx2
from nextcloud_client.log_safety import FileDescriptor, describe_file

from nextcloud_mcp_server.config import Settings, get_settings
from nextcloud_mcp_server.user_agent import service_httpx_client
from nextcloud_mcp_server.utils.parsing import split_csv

from .base import (
    EMPTY_DOCUMENT_REASON,
    DocumentProcessor,
    ProcessingResult,
    ProcessorError,
)

if TYPE_CHECKING:
    # Annotation-only imports (the runtime imports are lazy — inside
    # build_gateway_batch_client, and inside the batch methods — to avoid a
    # document_processors -> providers cycle and to keep the vector/DB stack off
    # this module's load path).
    from ..providers.gateway_batch import GatewayBatchOcrClient
    from ..vector.batch_ocr_store import BatchOcrJob, BatchOcrJobStore

logger = logging.getLogger(__name__)

#: Log stand-in for a document handed over as bare bytes, with no filename.


def _describe(filename: str | None, options: dict[str, Any] | None) -> FileDescriptor:
    """The log placeholder for the document: its id (when the per-tier path
    threads one in via ``options``) and extension, never its name."""
    opts = options or {}
    return describe_file(
        opts.get("doc_id"), filename, doc_type=opts.get("doc_type") or None
    )


# Connect timeout for the OCR backend request. The overall (read) timeout is
# configurable via DOCUMENT_OCR_TIMEOUT_SECONDS and resolved per call.
_OCR_CONNECT_TIMEOUT_SECONDS = 10.0

# Sentinel keys on a ProcessingResult.metadata that mark "batch OCR job still in
# flight — poll again later". The processor can't raise across the registry, so
# it returns this sentinel and ``vector/processor._parse_pdf_tier`` translates it
# into a ``BatchPending`` control-flow raise (same site as ``EscalateError``).
OCR_BATCH_PENDING_KEY = "ocr_batch_pending"
OCR_BATCH_RETRY_IN_KEY = "ocr_batch_retry_in"

# Standalone image types the OCR tier claims when DOCUMENT_OCR_IMAGES is on
# (#1882). Every backend accepts them: the gateway (surya/Mistral) and docling
# natively, direct Mistral as an ``image_url`` chunk.
OCR_IMAGE_MIME_TYPES = frozenset({"image/png", "image/jpeg", "image/webp"})

# Ceiling on how long one batch-OCR poll may defer. The gateway's Retry-After is
# honoured (floored at the poll interval), but capped here so a malformed header
# (e.g. an accidental extra zero) can't stall a document for an absurd duration.
# This is NOT a give-up deadline — the job keeps polling forever, just never slower
# than this ceiling (Deck #523).
_BATCH_POLL_MAX_DEFER_SECONDS = 3600


def _batch_defer_seconds(poll_seconds: int, retry_after: int | None) -> int:
    """Seconds to wait before the next batch poll. Honour the gateway's ``Retry-After``,
    floored at ``poll_seconds`` (a tiny value can't busy-loop the gateway) and capped at
    ``_BATCH_POLL_MAX_DEFER_SECONDS`` (a malformed header can't stall a document absurdly
    long). No give-up — this only paces re-polls (Deck #523)."""
    raw = retry_after or poll_seconds
    # ceiling = max(poll_seconds, cap): the cap must never clamp BELOW the operator's
    # configured floor (poll_seconds has no upper-bound validator), else a re-poll
    # could fire faster than they asked. So an interval above the 1h cap raises the
    # effective ceiling to that interval — floor and ceiling coincide, still bounded.
    ceiling = max(poll_seconds, _BATCH_POLL_MAX_DEFER_SECONDS)
    return min(max(raw, poll_seconds), ceiling)


# Metadata key carrying per-block geometry from a layout-aware OCR backend (surya
# via the gateway). A list of ``{"page", "bbox", "start_offset", "end_offset"}``:
# the block's normalized [0,1] ``bbox`` plus its char span in the document text,
# so ``vector/processor.generate_highlights`` can attribute a chunk to the blocks
# it covers and store a pre-computed chunk bbox (else it falls back to pymupdf).
OCR_BLOCK_SPANS_KEY = "ocr_block_spans"

_TAG_RE = re.compile(r"<[^>]+>")


def _strip_html(html: str) -> str:
    """Plain text of a block's ``html`` (tags removed, entities unescaped).

    surya emits per-block ``html`` (e.g. ``<h1>Title</h1>``); the page markdown is
    those texts joined by ``\\n\\n``, so the stripped text appears in the page
    markdown modulo whitespace — which is how a block is located within the text
    (below, whitespace-insensitively)."""
    return _html.unescape(_TAG_RE.sub("", html)).strip()


def _normalize_bbox(raw: Any) -> list[float] | None:
    """A ``[x0, y0, x1, y1]`` bbox of four floats in [0, 1], or ``None`` if malformed.

    The gateway returns normalized [0,1] coords (astrolabe-cloud-website#414). We
    validate shape AND range: a value outside [0, 1] means the gateway sent
    unnormalized (e.g. pixel) coords — a contract drift (API/version skew) — so we
    drop the bbox (-> pymupdf fallback) rather than storing geometry that would
    render off-page. Either malformed shape or out-of-range degrades to no-bbox."""
    if not isinstance(raw, (list, tuple)) or len(raw) != 4:
        return None
    out: list[float] = []
    for v in raw:
        if not isinstance(v, (int, float)) or isinstance(v, bool):
            return None
        out.append(float(v))
    if not all(0.0 <= v <= 1.0 for v in out):
        logger.debug("dropping out-of-range OCR bbox (expected normalized): %s", out)
        return None
    # Degenerate (zero/negative-area) boxes render as an invisible highlight — drop
    # them so a chunk falls back to pymupdf rather than storing a useless rect.
    if out[2] <= out[0] or out[3] <= out[1]:
        logger.debug("dropping zero/negative-area OCR bbox: %s", out)
        return None
    return out


def _ws_index_map(s: str) -> tuple[str, list[int]]:
    """Whitespace-free projection of ``s`` plus the original index of each kept char.

    Lets a block's tag-stripped text be located in the page markdown ignoring
    whitespace: surya's per-block ``html`` fuses tokens across ``<br/>``/``<li>``/
    ``<td>`` when tags are removed, while the markdown renders those boundaries as
    spaces/newlines. Match on ``"".join(s.split())`` of both, then map a hit at
    normalized position ``k`` back to ``s`` via the returned index list.
    """
    kept: list[str] = []
    idx: list[int] = []
    for j, ch in enumerate(s):
        if not ch.isspace():
            kept.append(ch)
            idx.append(j)
    return "".join(kept), idx


def _pages_to_text(
    pages: Sequence[tuple[Any, ...]],
) -> tuple[str, list[dict[str, Any]], list[dict[str, Any]]]:
    """Join per-page markdown (ordered by index) into one string + boundaries, and
    compute per-block char spans when the page carries layout ``blocks``.

    Each page is ``(index, markdown)`` or ``(index, markdown, blocks)`` where
    ``blocks`` is the gateway's raw block list (each ``{"html", "bbox", …}``) or
    ``None``. Pages are joined with a blank line. Boundaries are kept CONTIGUOUS
    (each page owns its leading ``\\n\\n`` separator) so they index exactly into the
    returned text and ``boundaries[-1]["end_offset"] == len(text)`` -- the
    ``search/pdf_highlighter`` contract. Consequence: a page's range starts at its
    separator, not its first glyph (the fast pypdfium2 path joins with no
    separator, so its ranges are glyph-tight). The 2-char offset is immaterial to
    page-level chunk attribution.

    Block spans: within a page, each block's stripped-html text is located in the
    page markdown in ``reading_order`` (advancing a cursor), giving a doc-absolute
    char span paired with the block's normalized bbox. Matching IGNORES whitespace
    (tag stripping fuses tokens across ``<br/>``/``<li>``/``<td>`` that the markdown
    renders as spaces/newlines) and maps the hit back to real offsets. A block whose
    text isn't found even whitespace-insensitively, or has no usable bbox, is skipped
    (that region falls back to pymupdf) rather than guessed at.
    """
    sep = "\n\n"
    parts: list[str] = []
    boundaries: list[dict[str, Any]] = []
    block_spans: list[dict[str, Any]] = []
    offset = 0
    for i, page in enumerate(sorted(pages, key=lambda p: p[0])):
        index, markdown = page[0], page[1]
        blocks = page[2] if len(page) > 2 else None
        chunk = markdown if i == 0 else sep + markdown
        start = offset
        offset += len(chunk)
        parts.append(chunk)
        boundaries.append(
            {"page": index + 1, "start_offset": start, "end_offset": offset}
        )
        if not blocks:
            continue
        # markdown begins after this page's leading separator (none for page 0).
        md_start = start + (0 if i == 0 else len(sep))
        # Locate blocks IGNORING whitespace: tag stripping fuses tokens across
        # <br/>/<li>/<td> (``recommendation`` + ``that`` -> ``recommendationthat``)
        # that the page markdown renders as spaces/newlines, so a verbatim find
        # dropped ~40% of blocks -> missing/disconnected highlights. We search the
        # whitespace-free projection and map hits back to real offsets via norm_idx.
        norm_md, norm_idx = _ws_index_map(markdown)
        # ncursor advances only on a successful match (below), never on a skip — so
        # a dropped block can't cause later in-order blocks to be missed.
        ncursor = 0
        for raw in blocks:
            if not isinstance(raw, dict):
                continue
            bbox = _normalize_bbox(raw.get("bbox"))
            text = _strip_html(raw.get("html") or "")
            if bbox is None or not text:
                continue
            needle = "".join(text.split())
            if not needle:
                continue
            npos = norm_md.find(needle, ncursor)
            if npos < 0:
                # Not in the page markdown at/after the cursor even
                # whitespace-insensitively — genuine drift (gateway reformatting /
                # version skew / block reordering). Skip it (that region falls back
                # to pymupdf); log so a systematic break is diagnosable rather than
                # silently losing highlights.
                logger.debug(
                    "OCR block text %r not located in page %s markdown after cursor "
                    "%s; skipping its bbox",
                    text[:40],
                    index + 1,
                    ncursor,
                )
                continue
            o_start = norm_idx[npos]
            o_end = norm_idx[npos + len(needle) - 1] + 1
            ncursor = npos + len(needle)
            block_spans.append(
                {
                    "page": index + 1,
                    "bbox": bbox,
                    "start_offset": md_start + o_start,
                    "end_offset": md_start + o_end,
                }
            )
    return "".join(parts), boundaries, block_spans


def _batch_identity(
    options: dict[str, Any] | None,
) -> tuple[str, str, str, str] | None:
    """Extract ``(user_id, doc_id, doc_type, etag)`` from the processor options
    the per-tier path threads in, or ``None`` if identity is absent (the inline
    pool, which can't defer a poll). ``etag`` may be empty (a file with no etag is
    still one tracked job keyed on "").
    """
    if not options:
        return None
    user_id = options.get("user_id")
    doc_id = options.get("doc_id")
    doc_type = options.get("doc_type")
    if not user_id or not doc_id or not doc_type:
        return None
    return str(user_id), str(doc_id), str(doc_type), str(options.get("etag") or "")


class _OcrBackend(ABC):
    @abstractmethod
    async def ocr(
        self, content: bytes, mime_type: str
    ) -> tuple[str, list[dict[str, Any]], list[dict[str, Any]]]:
        """Return ``(text, page_boundaries, block_spans)``. ``block_spans`` is empty
        for backends without layout geometry (Mistral)."""
        ...


class _GatewayOcrBackend(_OcrBackend):
    """Calls the model gateway's ``POST /v1/ocr`` (key-isolated, M2M-authed)."""

    def __init__(self, base_url: str, model: str, token_provider: Any = None):
        base = base_url.rstrip("/")
        if not base.endswith("/v1"):
            base = f"{base}/v1"
        self._url = f"{base}/ocr"
        self._model = model
        self._token_provider = token_provider

    async def ocr(
        self, content: bytes, mime_type: str
    ) -> tuple[str, list[dict[str, Any]], list[dict[str, Any]]]:
        headers: dict[str, str] = {}
        if self._token_provider is not None:
            headers["Authorization"] = (
                f"Bearer {await self._token_provider.get_token()}"
            )
        payload = {
            "model": self._model,
            "document_b64": base64.b64encode(content).decode("ascii"),
            "mime_type": mime_type,
        }
        # Resolved per call (get_settings builds fresh) so test monkeypatching is
        # honoured; a live tenant change still needs a restart because the backend
        # instance itself is cached for the pod's lifetime.
        ocr_timeout = get_settings().document_ocr_timeout_seconds
        async with service_httpx_client(
            timeout=httpx2.Timeout(ocr_timeout, connect=_OCR_CONNECT_TIMEOUT_SECONDS)
        ) as client:
            resp = await client.post(self._url, json=payload, headers=headers)
            resp.raise_for_status()
            body = resp.json()
        # ``blocks`` carries per-block layout + normalized bbox from a layout-aware
        # backend (surya); ``None`` for markdown-only backends (Mistral) — threaded
        # to _pages_to_text, which turns it into per-block char spans. ``index``
        # falls back to position (defensive, matching the batch client) so a missing
        # field degrades to ordered pages rather than a KeyError.
        pages = [
            (p.get("index", i), p.get("markdown", ""), p.get("blocks"))
            for i, p in enumerate(body.get("pages", []))
        ]
        return _pages_to_text(pages)


class _MistralOcrBackend(_OcrBackend):
    """Calls the Mistral OCR API directly (provider key lives in the pod)."""

    def __init__(self, api_key: str, model: str, base_url: str | None = None):
        from mistralai.client import Mistral  # noqa: PLC0415 -- lazy SDK import

        self._client = Mistral(api_key=api_key, server_url=base_url)
        # The gateway-namespaced "mistral/<model>" id strips down to the bare
        # upstream model the SDK expects.
        self._model = model.split("/", 1)[-1]

    async def ocr(
        self, content: bytes, mime_type: str
    ) -> tuple[str, list[dict[str, Any]], list[dict[str, Any]]]:
        data_url = (
            f"data:{mime_type};base64,{base64.b64encode(content).decode('ascii')}"
        )
        # Apply DOCUMENT_OCR_TIMEOUT_SECONDS uniformly with the gateway backend.
        # The Mistral SDK manages its own httpx2 client, so wrap the call in an
        # anyio cancel-scope timeout rather than threading a per-request timeout
        # through the SDK; on expiry this raises TimeoutError, which the
        # OcrProcessor turns into a clean parse failure.
        ocr_timeout = get_settings().document_ocr_timeout_seconds
        # Mistral OCR takes images as ``image_url`` chunks; ``document_url`` is
        # for PDFs (and other documents) only.
        kind = "image_url" if mime_type.startswith("image/") else "document_url"
        with anyio.fail_after(ocr_timeout):
            resp = await self._client.ocr.process_async(
                model=self._model,
                document={"type": kind, kind: data_url},
            )
        pages = [(p.index, p.markdown or "") for p in (resp.pages or [])]
        return _pages_to_text(pages)


class _DoclingServeBackend(_OcrBackend):
    """Routes scanned/no-text-layer PDFs to a docling-serve instance
    (``DOCLING_API_URL``), for self-hosters who prefer docling's OCR over the
    gateway/Mistral backends (esp. photographed/handwritten text)."""

    def __init__(
        self,
        api_url: str,
        ocr_lang: list[str] | None,
        pipeline: str = "standard",
        vlm_preset: str | None = None,
    ) -> None:
        self._api_url = api_url
        self._ocr_lang = ocr_lang or None
        self._pipeline = pipeline
        self._vlm_preset = vlm_preset

    async def ocr(
        self, content: bytes, mime_type: str
    ) -> tuple[str, list[dict[str, Any]], list[dict[str, Any]]]:
        # Lazy import keeps docling_serve off the ocr module-load path.
        from .docling_serve import convert_file, docling_pages  # noqa: PLC0415

        # Resolved per call (get_settings builds fresh) so test monkeypatching of
        # the timeout is honoured, matching _GatewayOcrBackend.
        ocr_timeout = get_settings().document_ocr_timeout_seconds
        document = await convert_file(
            self._api_url,
            content,
            mime_type,
            to_formats=["md", "json"],
            # This IS the OCR tier -- always OCR. (DOCLING_DO_OCR tunes only the
            # image processor; honoring it here would silently no-OCR scanned PDFs.)
            # In VLM mode do_ocr is inert -- convert_file omits it.
            do_ocr=True,
            ocr_lang=self._ocr_lang,
            pipeline=self._pipeline,
            vlm_pipeline_preset=self._vlm_preset,
            timeout=ocr_timeout,
        )
        pages = docling_pages(document.get("json_content"))
        if not pages:
            # No per-page provenance in the DoclingDocument: fall back to a single
            # whole-text page. convert_file guarantees non-empty text, so this
            # still satisfies the _pages_to_text contract (end_offset == len(text)).
            whole = document.get("md_content") or document.get("text_content") or ""
            pages = [(0, whole)]
        # docling has no normalized [0,1] block bbox contract, so block_spans stays
        # empty (like the Mistral backend) and highlighting falls back to pymupdf.
        return _pages_to_text(pages)


def _build_gateway_token_provider(settings: Settings) -> Any:
    """Thin alias kept for this module's existing callers.

    The implementation moved to ``providers.gateway`` when rerank became a third
    gateway sub-client needing it, so the all-or-nothing M2M-triple validation
    still lives in exactly one place. Still a function with a lazy import rather
    than a module-level alias, because a top-level ``providers`` import here
    would reintroduce the document_processors -> providers cycle this module
    deliberately avoids (see the import note at the top of the file).
    """
    from ..providers.gateway import build_gateway_token_provider  # noqa: PLC0415

    return build_gateway_token_provider(settings)


def build_gateway_batch_client(
    settings: Settings, *, model: str | None = None
) -> "GatewayBatchOcrClient | None":
    """Build a ``GatewayBatchOcrClient`` for batch OCR, or ``None`` when batch is
    not possible (OCR disabled, or no gateway configured).

    The embedding gateway is the batching layer: batch OCR is always reached
    *through* the gateway's ``/v1/ocr/batch`` routes (the model's namespaced prefix
    picks the upstream — Mistral's Batch API, surya, etc.). So batch works even
    when the chosen *sync* backend is direct Mistral — we leverage the gateway to
    batch for backends that have no native batch path from the pod. With no
    ``EMBEDDING_GATEWAY_URL`` there is no batch path, and ``Settings`` rejects
    ``document_ocr_mode=batch`` at startup; this returns ``None`` defensively.

    ``model`` overrides ``settings.document_ocr_model``."""
    if settings.document_ocr_provider == "none":
        return None
    if not settings.embedding_gateway_url:
        return None
    from ..providers.gateway_batch import GatewayBatchOcrClient  # noqa: PLC0415

    return GatewayBatchOcrClient(
        settings.embedding_gateway_url,
        model or settings.document_ocr_model,
        _build_gateway_token_provider(settings),
    )


# Module-level cached batch client for the poll fast-path (Deck #518). Built once
# and reused so the GatewayTokenProvider's M2M token cache survives across the many
# ~5s poll retries — mirrors OcrProcessor._get_batch_client (per-instance cache).
# Without it, rebuilding the client on every poll forces a fresh OAuth
# client_credentials fetch each retry, trading the skipped WebDAV download for a
# token round-trip on M2M-auth gateways.
_poll_batch_client: "GatewayBatchOcrClient | None" = None
_poll_batch_client_resolved: bool = False
_poll_batch_client_lock: "anyio.Lock | None" = None


async def _get_poll_batch_client(settings: Settings) -> "GatewayBatchOcrClient | None":
    global _poll_batch_client, _poll_batch_client_resolved, _poll_batch_client_lock
    if not _poll_batch_client_resolved:
        if _poll_batch_client_lock is None:
            _poll_batch_client_lock = anyio.Lock()
        async with _poll_batch_client_lock:
            if not _poll_batch_client_resolved:  # double-checked
                _poll_batch_client = build_gateway_batch_client(settings)
                _poll_batch_client_resolved = True
    return _poll_batch_client


def _reset_poll_batch_client() -> None:
    """Test hook: drop the cached poll client so a monkeypatched
    ``build_gateway_batch_client`` (or fresh settings) takes effect on the next call."""
    global _poll_batch_client, _poll_batch_client_resolved, _poll_batch_client_lock
    _poll_batch_client = None
    _poll_batch_client_resolved = False
    _poll_batch_client_lock = None


def _job_is_stale_for_model(job_id: str, model: str) -> bool:
    """Whether a tracked batch job was submitted under a provider we no longer use.

    ``batch_ocr_jobs`` is keyed on ``(user_id, doc_id, doc_type, etag)`` — the
    document's *content* version. Nothing in that key covers the *configuration*
    version, so re-pointing ``DOCUMENT_OCR_MODEL`` at another provider leaves
    every in-flight row intact, and the next poll of unchanged content (same
    etag) replays the OLD provider's job id forever. Deck #1192: a tenant moved
    from ``mistral/*`` to ``surya/surya-ocr-2`` and its re-index kept polling
    ``/v1/ocr/batch/mistral/<job>`` — an OCR leg that config said it had left.

    Both ids are namespaced ``<provider>/<rest>`` (the submit pact pins the job id
    to ``[^/]+/.+``), so the provider segment is the comparison, case-insensitively
    (``Mistral`` and ``mistral`` are one provider, not a config change). Fails OPEN
    — an id carrying no usable provider segment (absent, or empty as in ``/rest``)
    is not attributable to a provider, and a false "stale" re-submits, and re-pays
    for, OCR on every single poll.
    """
    job_provider = job_id.split("/", 1)[0].lower() if "/" in job_id else ""
    model_provider = model.split("/", 1)[0].lower() if "/" in model else ""
    if not job_provider or not model_provider:
        return False
    return job_provider != model_provider


async def poll_pending_batch_ocr(
    *, user_id: str, doc_id: str, etag: str, settings: Settings
) -> int | None:
    """Fast-path the OCR poll loop (Deck #516): if a batch OCR job is already in
    flight for this exact content (same ``etag``), poll it by ``job_id`` and return
    how many seconds to defer while it is still PENDING — so the ingest worker can
    re-defer WITHOUT re-downloading the file. A poll needs only the ``job_id``; the
    file bytes are needed only to SUBMIT, and indexing uses the gateway's OCR text,
    not the original bytes. Re-fetching the file over WebDAV on every poll retry was
    ~half the OCR worker's single-slot wall-time, starving the co-resident GPU.

    Returns ``None`` — meaning "fall through to the normal download + parse path" —
    when: there is no in-flight job (nothing submitted yet); batch OCR isn't
    configured; the gateway has no record of the job (re-submit, #1019); or the poll
    is TERMINAL (succeeded/failed — the pipeline re-polls and indexes the result, and
    its post-parse quality gate needs the real bytes). A still-PENDING job ALWAYS
    returns a positive int (Deck #523: no give-up deadline — the gateway owns the OCR
    lifecycle and never fails an item for a GPU outage), and that is the ONLY case in
    which the caller may skip the fetch.
    """
    from ..vector.batch_ocr_store import BatchOcrJobStore  # noqa: PLC0415

    store = await BatchOcrJobStore.shared()
    job = await store.get(user_id=user_id, doc_id=doc_id, doc_type="file", etag=etag)
    if job is None:
        return None
    if _job_is_stale_for_model(job.job_id, settings.document_ocr_model):
        # Submitted under a provider this instance no longer uses. Don't poll it:
        # fall through so the normal path drops the row and re-submits under the
        # configured model (which needs the file bytes anyway).
        return None
    client = await _get_poll_batch_client(settings)
    if client is None:
        return None
    from ..providers.gateway_batch import OcrBatchJobNotFound  # noqa: PLC0415

    try:
        result = await client.poll(job.job_id)
    except OcrBatchJobNotFound:
        # Gateway purged/orphaned the job — fall through so the normal path re-hits
        # the same 404 and re-submits (#1019), which needs the file bytes anyway.
        return None
    if not result.is_pending:
        return None  # terminal — fall through to index the result via the pipeline
    # Poll forever: in batch mode the gateway owns the OCR lifecycle for an accepted
    # document (Deck #523), so a pending job is NEVER abandoned on a worker-side
    # deadline — it re-defers until the gateway completes it (the gateway never fails
    # an item for a GPU outage). Back off by the gateway's Retry-After, floored at our
    # poll interval (no busy-loop) and capped (no absurd stall); fall back when absent.
    return _batch_defer_seconds(
        settings.document_ocr_batch_poll_seconds, result.retry_after
    )


def build_ocr_backend(
    settings: Settings, *, model: str | None = None
) -> _OcrBackend | None:
    """Select the synchronous OCR backend from settings, or None when none is
    available.

    ``model`` overrides ``settings.document_ocr_model`` (rarely needed; the OCR
    tier binds its own provider-namespaced model id). Backend selection is purely
    provider/model-driven: ``gateway``/``auto`` use the gateway (which routes on the
    model's ``<provider>/`` prefix — Mistral, surya, etc.), ``mistral``/``auto`` use
    the direct Mistral API, and ``none`` disables OCR.
    """
    provider = settings.document_ocr_provider
    # `is not None` (not truthiness): an empty model string must NOT silently fall
    # back to the upstream default.
    model = model if model is not None else settings.document_ocr_model

    if provider == "none":
        return None

    if provider in ("gateway", "auto") and settings.embedding_gateway_url:
        return _GatewayOcrBackend(
            settings.embedding_gateway_url,
            model,
            _build_gateway_token_provider(settings),
        )

    if provider in ("mistral", "auto") and settings.mistral_api_key:
        return _MistralOcrBackend(
            settings.mistral_api_key,
            model,
            settings.mistral_base_url,
        )

    # docling is explicit-only: "auto" never selects it (it needs a self-hosted
    # URL that auto can't presume), so this branch omits "auto" deliberately.
    if provider == "docling" and settings.docling_api_url:
        lang = split_csv(settings.docling_ocr_lang)
        # VLM OCR is ~30-150s per page; the default 180s OCR timeout is often too
        # low. Warn (don't override) so the operator raises it deliberately (D3).
        if (
            settings.docling_pipeline == "vlm"
            and settings.document_ocr_timeout_seconds < 300
        ):
            logger.warning(
                "DOCLING_PIPELINE=vlm but DOCUMENT_OCR_TIMEOUT_SECONDS=%.0fs is low "
                "for Vision-LLM OCR; consider raising it (e.g. >= 600)",
                settings.document_ocr_timeout_seconds,
            )
        return _DoclingServeBackend(
            settings.docling_api_url,
            lang or None,
            settings.docling_pipeline,
            settings.docling_vlm_preset,
        )

    # An EXPLICIT provider that's missing its config is an operator error -- warn
    # loudly (once, since the backend is resolved+cached) rather than silently
    # disabling OCR. "auto"/"none" fall through to None quietly by design.
    if provider == "gateway":
        logger.warning(
            "DOCUMENT_OCR_PROVIDER=gateway but EMBEDDING_GATEWAY_URL is unset; "
            "OCR is disabled"
        )
    elif provider == "mistral":
        logger.warning(
            "DOCUMENT_OCR_PROVIDER=mistral but MISTRAL_API_KEY is unset; "
            "OCR is disabled"
        )
    elif provider == "docling":
        logger.warning(
            "DOCUMENT_OCR_PROVIDER=docling but DOCLING_API_URL is unset; "
            "OCR is disabled"
        )
    return None


class OcrProcessor(DocumentProcessor):
    """The single configurable OCR tier. Backend (gateway vs direct Mistral),
    model, and sync/batch are all chosen from settings; one registered instance
    serves the ``ocr`` tier."""

    def __init__(
        self,
        # The defaults describe the ``ocr`` tier; the keyword args exist for
        # test/bare-construction convenience. Application wiring
        # (document_processors/_builtin.py) passes them explicitly.
        *,
        name: str = "ocr",
        tier: str = "ocr",
        model_setting: str = "document_ocr_model",
    ) -> None:
        # The instance is bound to a tier + the settings attribute holding its
        # provider-namespaced model id. Fail fast on a misconfigured model_setting
        # (a typo in a constructor call) so it surfaces at startup, not as an
        # AttributeError mid-OCR. The string only ever comes from hardcoded defaults
        # in __init__.py, never user input.
        if not hasattr(Settings, model_setting):
            raise ValueError(f"Unknown model_setting: {model_setting!r}")
        self._name = name
        self._tier = tier
        self._model_setting = model_setting
        # Resolve the backend once and reuse it: rebuilding per call would create
        # a fresh GatewayTokenProvider each time (discarding its M2M-token cache
        # -> a token fetch per document) and a new Mistral SDK client per call.
        # A config change needs a pod restart anyway, so caching for the pod's
        # lifetime is safe.
        self._backend_resolved = False
        self._backend: _OcrBackend | None = None
        # Serialise first-call resolution so a burst of concurrent OCR requests
        # doesn't each build a backend (and fetch its own M2M token). Lazy-init:
        # anyio primitives must not be created at import time.
        self._backend_lock: anyio.Lock | None = None
        # Batch-mode (Deck #332): the gateway batch client is cached like the sync
        # backend so its GatewayTokenProvider keeps its M2M-token cache across
        # documents.
        self._batch_client_resolved = False
        self._batch_client: GatewayBatchOcrClient | None = None
        self._batch_client_lock: anyio.Lock | None = None

    @property
    def name(self) -> str:
        return self._name

    @property
    def tier(self) -> str:
        return self._tier

    @property
    def supported_mime_types(self) -> set[str]:
        # Read per call so tests (and set_override) can flip the flag.
        settings = get_settings()
        if settings.document_ocr_enabled and settings.document_ocr_images:
            return {"application/pdf", *OCR_IMAGE_MIME_TYPES}
        return {"application/pdf"}

    async def process(
        self,
        content: bytes,
        content_type: str,
        filename: str | None = None,
        options: dict[str, Any] | None = None,
        progress_callback: (
            Callable[[float, float | None, str | None], Awaitable[None]] | None
        ) = None,
    ) -> ProcessingResult:
        file_desc = _describe(filename, options)
        # An empty payload base64-encodes to "" and the gateway rejects the
        # submission with 422 "document decodes to empty bytes" -- a permanent
        # validation failure that dead-letters the document under the generic
        # "error" reason, invisibly (card #1230). Refuse it locally under its own
        # name instead, before any gateway round-trip. The ingest path also
        # guards the download itself (``vector.processor.empty_download_result``);
        # this is the backstop for every other caller of a processor.
        if not content:
            logger.warning("OCR skipped for %s: document has no bytes", file_desc)
            return ProcessingResult(
                text="",
                metadata={"parse_failed_reason": EMPTY_DOCUMENT_REASON},
                processor=self.name,
                success=False,
                error="document is empty",
            )

        settings = get_settings()

        # Batch mode (Deck #332): submit to the gateway's async Batch OCR job and
        # poll across procrastinate retries. ``_process_batch`` always handles the
        # document — it returns a result (incl. the "pending" sentinel) or RAISES.
        # It never silently downgrades to synchronous OCR: if no batch-capable
        # backend is configured the operator opted into a mode that can't run, and
        # the failure is surfaced (``Settings`` also rejects this at startup) rather
        # than quietly transcribing synchronously.
        #
        # A transport error from _process_batch (e.g. the gateway briefly down)
        # is intentionally NOT caught here: it propagates to procrastinate for a
        # durable retry.
        if settings.document_ocr_mode == "batch":
            return await self._process_batch(
                content, content_type, filename, options, settings
            )

        if not self._backend_resolved:
            if self._backend_lock is None:
                self._backend_lock = anyio.Lock()
            async with self._backend_lock:
                if not self._backend_resolved:  # double-checked
                    self._backend = build_ocr_backend(
                        settings,
                        model=getattr(settings, self._model_setting),
                    )
                    self._backend_resolved = True
        backend = self._backend
        if backend is None:
            logger.warning(
                "OCR requested for %s but no backend is configured (provider=%s)",
                file_desc,
                settings.document_ocr_provider,
            )
            return ProcessingResult(
                text="",
                metadata={"parse_failed_reason": "unsupported"},
                processor=self.name,
                success=False,
                error="no OCR backend configured",
            )
        try:
            text, boundaries, block_spans = await backend.ocr(
                content, content_type.split(";")[0].strip().lower()
            )
        except (TimeoutError, httpx2.TimeoutException):
            # Two timeout shapes reach here: the Mistral backend's
            # anyio.fail_after raises the builtin TimeoutError, while the gateway
            # backend's httpx2.Timeout raises httpx2.ReadTimeout (a
            # httpx2.TimeoutException, NOT a TimeoutError). Catch both so a
            # too-low DOCUMENT_OCR_TIMEOUT_SECONDS lands in its own reason bucket
            # rather than being conflated with provider errors.
            timeout = settings.document_ocr_timeout_seconds
            logger.warning("OCR timed out for %s after %.1fs", file_desc, timeout)
            return ProcessingResult(
                text="",
                metadata={"parse_failed_reason": "timeout"},
                processor=self.name,
                success=False,
                error=f"OCR timed out after {timeout:.1f}s",
            )
        except Exception as e:
            logger.warning("OCR failed for %s: %s", file_desc, e)
            return ProcessingResult(
                text="",
                metadata={"parse_failed_reason": "error"},
                processor=self.name,
                success=False,
                error=f"{type(e).__name__}: {e}",
            )
        return ProcessingResult(
            text=text,
            metadata={
                "page_count": len(boundaries),
                "page_boundaries": boundaries,
                "file_size": len(content),
                # Every OCR backend returns GitHub-flavoured markdown per page.
                "parse_mode": "markdown",
                # Only when the backend returned layout geometry (surya); absent for
                # markdown-only backends so generate_highlights uses pymupdf.
                **({OCR_BLOCK_SPANS_KEY: block_spans} if block_spans else {}),
            },
            processor=self.name,
        )

    async def _get_batch_client(self) -> "GatewayBatchOcrClient | None":
        """Cached gateway batch client (or ``None`` when batch isn't possible — OCR
        disabled, or no gateway configured). Resolved once under its own lock so the
        token provider's M2M cache survives across documents.

        Batch OCR always routes through the embedding gateway (the batching layer),
        so this is non-``None`` whenever a gateway is configured, regardless of the
        chosen *sync* backend — that is how we batch for direct backends that lack a
        native batch API."""
        if not self._batch_client_resolved:
            if self._batch_client_lock is None:
                self._batch_client_lock = anyio.Lock()
            async with self._batch_client_lock:
                if not self._batch_client_resolved:  # double-checked
                    settings = get_settings()
                    self._batch_client = build_gateway_batch_client(
                        settings,
                        model=getattr(settings, self._model_setting),
                    )
                    self._batch_client_resolved = True
        return self._batch_client

    async def _live_tracked_job(
        self,
        store: "BatchOcrJobStore",
        *,
        user_id: str,
        doc_id: str,
        doc_type: str,
        etag: str,
        settings: Settings,
        label: str,
    ) -> "BatchOcrJob | None":
        """The in-flight batch job for this document+version, or ``None`` to submit.

        ``None`` also covers a tracked job whose provider we no longer use (Deck
        #1192): its row is dropped here so the caller's submit branch re-submits
        under the configured model instead of polling the old OCR leg for as long
        as the content is unchanged.
        """
        job = await store.get(
            user_id=user_id, doc_id=doc_id, doc_type=doc_type, etag=etag
        )
        if job is None:
            return None
        model = getattr(settings, self._model_setting)
        if not _job_is_stale_for_model(job.job_id, model):
            return job
        logger.warning(
            "batch OCR job %s was submitted under a different provider than the "
            "configured model %s; re-submitting %s",
            job.job_id,
            model,
            label,
        )
        await store.delete(user_id=user_id, doc_id=doc_id, doc_type=doc_type, etag=etag)
        return None

    async def _process_batch(
        self,
        content: bytes,
        content_type: str,
        filename: str | None,
        options: dict[str, Any] | None,
        settings: Settings,
    ) -> ProcessingResult:
        """Submit + poll a one-document batch OCR job.

        Always handles the document in batch mode: returns a terminal
        :class:`ProcessingResult` (success/failure), or the *pending sentinel*
        (``success=False`` + ``OCR_BATCH_PENDING_KEY`` metadata) that
        ``_parse_pdf_tier`` turns into a ``BatchPending`` re-poll. It NEVER falls
        back to synchronous OCR — when batch can't run it raises
        :class:`ProcessorError` rather than silently downgrading (``Settings`` also
        rejects ``mode=batch`` without a gateway at startup).
        """
        client = await self._get_batch_client()
        if client is None:
            # No batch path from the pod. Two distinct causes — name the real one so
            # an operator isn't sent chasing a gateway problem when OCR is simply off.
            if settings.document_ocr_provider == "none":
                raise ProcessorError(
                    "DOCUMENT_OCR_PROVIDER=none disables OCR, so batch OCR cannot "
                    "run. Set DOCUMENT_OCR_PROVIDER to gateway/auto (with "
                    "EMBEDDING_GATEWAY_URL) to use DOCUMENT_OCR_MODE=batch."
                )
            # Otherwise: batch OCR routes through the embedding gateway, which isn't
            # configured. Fail loud rather than transcribe synchronously.
            raise ProcessorError(
                "DOCUMENT_OCR_MODE=batch requires the embedding gateway: set "
                "EMBEDDING_GATEWAY_URL so batch OCR can route through the gateway's "
                "async Batch API, or use DOCUMENT_OCR_MODE=sync."
            )
        # Per-doc identity is threaded via ``options`` only on the per-tier
        # procrastinate path; the inline/memory pool omits it and can't defer a
        # poll, so batch cannot run there.
        identity = _batch_identity(options)
        if identity is None:
            raise ProcessorError(
                "DOCUMENT_OCR_MODE=batch is only supported on the worker (postgres) "
                "ingest path, which defers the batch poll across retries; the "
                "inline/memory pool cannot. Use DOCUMENT_OCR_MODE=sync for in-process "
                "ingestion."
            )

        # Lazy import: keep the vector/DB stack off the document_processors load
        # path (mirrors the EscalateError lazy import in vector/processor).
        from ..vector.batch_ocr_store import BatchOcrJobStore  # noqa: PLC0415

        user_id, doc_id, doc_type, etag = identity
        file_desc = _describe(filename, options)
        store = await BatchOcrJobStore.shared()
        mime = content_type.split(";")[0].strip().lower()
        poll_seconds = settings.document_ocr_batch_poll_seconds

        job = await self._live_tracked_job(
            store,
            user_id=user_id,
            doc_id=doc_id,
            doc_type=doc_type,
            etag=etag,
            settings=settings,
            label=str(file_desc),
        )
        if job is None:
            # New submission. Drop any superseded-version rows for this doc first
            # (a re-edited file changes etag) — a no-op on the very first submit,
            # one cheap DELETE on a resubmit. Then submit + record.
            await store.delete_stale_for_doc(
                user_id=user_id, doc_id=doc_id, doc_type=doc_type, keep_etag=etag
            )
            job_id = await client.submit(content, mime, custom_id=doc_id)
            await store.insert_pending(
                user_id=user_id,
                doc_id=doc_id,
                doc_type=doc_type,
                etag=etag,
                job_id=job_id,
            )
            logger.info(
                "batch OCR job submitted for %s (job_id=%s); deferring poll",
                file_desc,
                job_id,
            )
            return self._pending(poll_seconds)

        # Existing job — poll the gateway. Lazy import (mirrors the client import
        # above) to keep document_processors off the providers import path.
        from ..providers import gateway_batch as _gbc  # noqa: PLC0415

        try:
            result = await client.poll(job.job_id)
        except _gbc.OcrBatchJobNotFound:
            # The gateway lost this job — its row was purged (retention) or
            # orphaned by a gateway pod move. Polling it 404s forever. Drop our
            # tracking row so the NEXT cycle re-submits a fresh job (store.get →
            # None → new submission) instead of looping on a dead id. A genuine
            # poison-pill still terminalises via the failed paths below and is
            # dead-lettered by the scanner (incident 2026-07-03).
            logger.warning(
                "batch OCR job %s not found on gateway (404); re-submitting %s",
                job.job_id,
                file_desc,
            )
            await store.delete(
                user_id=user_id, doc_id=doc_id, doc_type=doc_type, etag=etag
            )
            return self._pending(poll_seconds)
        if result.is_pending:
            # Poll forever: in batch mode the gateway owns the OCR lifecycle for an
            # accepted document (Deck #523), so a pending job is NEVER abandoned on a
            # worker-side deadline — it re-defers until the gateway completes it (the
            # gateway never fails an item for a GPU outage). Back off by the gateway's
            # Retry-After, floored at our poll interval (no busy-loop) and capped (no
            # absurd stall); fall back to poll_seconds when absent.
            return self._pending(_batch_defer_seconds(poll_seconds, result.retry_after))

        # Terminal — drop the tracking row either way.
        await store.delete(user_id=user_id, doc_id=doc_id, doc_type=doc_type, etag=etag)
        if result.is_failed:
            logger.warning(
                "batch OCR job %s failed: %s", job.job_id, result.error or "unknown"
            )
            return ProcessingResult(
                text="",
                metadata={"parse_failed_reason": "error"},
                processor=self.name,
                success=False,
                error=f"batch OCR failed: {result.error or 'unknown'}",
            )
        if not result.is_succeeded:
            # Defensive: poll() maps anything that isn't "succeeded" to its raw
            # status, and only pending/succeeded/failed are handled above. An
            # unexpected terminal status (gateway version skew, a new lifecycle
            # state) must NOT fall through to _pages_to_text([]) -> a 0-chunk
            # "success" that silently indexes empty text and re-submits forever.
            logger.warning(
                "batch OCR job %s returned unexpected status %r; marking failed",
                job.job_id,
                result.status,
            )
            return ProcessingResult(
                text="",
                metadata={"parse_failed_reason": "error"},
                processor=self.name,
                success=False,
                error=f"unexpected batch status: {result.status}",
            )
        # Block spans are populated when the batch backend returned layout geometry
        # (surya via the gateway's batch route, normalized [0,1]); empty for
        # markdown-only backends (Mistral), where bbox falls back to pymupdf.
        text, boundaries, block_spans = _pages_to_text(result.pages)
        return ProcessingResult(
            text=text,
            metadata={
                "page_count": len(boundaries),
                "page_boundaries": boundaries,
                "file_size": len(content),
                "parse_mode": "markdown",
                **({OCR_BLOCK_SPANS_KEY: block_spans} if block_spans else {}),
            },
            processor=self.name,
        )

    def _pending(self, retry_in: int) -> ProcessingResult:
        """The pending sentinel — ``_parse_pdf_tier`` raises ``BatchPending`` from
        it. ``success=False`` keeps it out of the index path, and the sentinel key
        keeps it out of the parse-failed path (it isn't a failure)."""
        return ProcessingResult(
            text="",
            metadata={OCR_BATCH_PENDING_KEY: True, OCR_BATCH_RETRY_IN_KEY: retry_in},
            processor=self.name,
            success=False,
        )

    async def health_check(self) -> bool:
        # Backends are resolved lazily (and configured per tenant), so there is
        # nothing to probe here without making a billable upstream call -- the
        # processor reports healthy and surfaces a real failure per-document.
        return True
