"""ODF (``.odt``/``.ods``/``.odp``) read in-process via odfkit — no service.

Legacy ``.doc``/``.xls``/``.ppt`` and ODF went to a shared Collabora Online
service for conversion to OOXML (ADR-039); without ``COLLABORA_URL`` those
types had no processor at all. odfkit — pure Python, stdlib-only (zipfile +
ElementTree), MIT — reads the ODF XML parts directly and renders the block
model as Markdown, the same ``parse_mode: markdown`` convention as the OOXML
readers.

Priority 12 sits below the native readers, TextProcessor and
CollaboraProcessor (15) — with Collabora configured it keeps winning ODF, so
this can never shadow it — and above the optional Unstructured processor
(10), which also claims ``.odt`` but flattens structure.

Semantics:

- Tracked changes are extracted as the "accept all changes" view: inserted
  text kept, deleted text and change comments dropped.
- Malformed *content* degrades gracefully; odfkit only raises for genuinely
  broken containers (bad ZIP, missing or unparseable ``content.xml``, unknown
  kind), which becomes a ``ProcessorError`` like any other parse failure.
- Parsing is CPU-bound and offloaded with ``run_sync`` like the native
  readers; odfkit is imported lazily so this module imports fine without the
  ``documents`` extra, matching the other extra-backed readers.
"""

from collections.abc import Awaitable, Callable
from typing import TYPE_CHECKING, Any

from anyio.to_thread import run_sync

from .base import DocumentProcessor, ProcessingResult, ProcessorError

if TYPE_CHECKING:
    from odfkit import Document

ODT_MIME = "application/vnd.oasis.opendocument.text"
ODS_MIME = "application/vnd.oasis.opendocument.spreadsheet"
ODP_MIME = "application/vnd.oasis.opendocument.presentation"


class OdfProcessor(DocumentProcessor):
    """Read ``.odt``/``.ods``/``.odp`` as Markdown via odfkit."""

    @property
    def name(self) -> str:
        return "odf"

    @property
    def tier(self) -> str:
        return "fast"

    @property
    def supported_mime_types(self) -> set[str]:
        return {ODT_MIME, ODS_MIME, ODP_MIME}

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
        try:
            doc = await run_sync(_extract, content, abandon_on_cancel=True)
        except Exception as exc:
            raise ProcessorError(f"ODF document parse failed: {exc}") from exc

        from odfkit.render import to_markdown  # noqa: PLC0415

        text = to_markdown(doc)
        final = text + ("\n" if text else "")
        return ProcessingResult(
            text=final,
            metadata={
                "text_length": len(final),
                "parse_mode": "markdown",
                "odf_kind": doc.kind,
                "title": doc.title or "",
            },
            processor=self.name,
            success=True,
        )

    async def health_check(self) -> bool:
        try:
            import odfkit  # noqa: F401, PLC0415
        except ImportError:
            return False
        return True


def _extract(content: bytes) -> "Document":
    """Synchronous extraction half, run off the event loop."""
    import odfkit  # noqa: PLC0415

    return odfkit.extract(content)
