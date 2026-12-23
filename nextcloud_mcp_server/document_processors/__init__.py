"""Document processing plugins for extracting text from various file formats.

The public names load on first use. Every PDF worker subprocess imports this
package to reach ``_isolation``, and must not pay for the processors, settings
and metrics it never uses (Deck #1474).
"""

from importlib import import_module
from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    from ._builtin import (
        CollaboraProcessor,
        DocumentProcessor,
        DocxProcessor,
        MsgProcessor,
        OcrProcessor,
        PptxProcessor,
        ProcessingResult,
        ProcessorError,
        ProcessorRegistry,
        PyMuPDFProcessor,
        Pypdfium2FastProcessor,
        TextProcessor,
        XlsxProcessor,
        get_registry,
    )

__all__ = [
    "DocumentProcessor",
    "ProcessingResult",
    "ProcessorError",
    "ProcessorRegistry",
    "get_registry",
    "CollaboraProcessor",
    "DocxProcessor",
    "MsgProcessor",
    "PptxProcessor",
    "TextProcessor",
    "XlsxProcessor",
    "PyMuPDFProcessor",
    "Pypdfium2FastProcessor",
    "OcrProcessor",
]


def __getattr__(name: str) -> Any:
    # AttributeError for anything else: ``from package import submodule`` relies
    # on it to fall back to importing the submodule.
    if name not in __all__:
        raise AttributeError(f"module {__name__!r} has no attribute {name!r}")
    return getattr(import_module("._builtin", __name__), name)
