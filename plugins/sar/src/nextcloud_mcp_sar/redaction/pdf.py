"""PDF redaction: find text, stage regions, and burn redactions into a copy.

Shared by the document viewer (ADR-043 §2) and any non-UI caller. Regions are
normalised to the page (0..1, top-left origin) in displayed, i.e. rotated,
page space, the way a viewer draws the page. Every PyMuPDF call runs under
:func:`pymupdf_serialized`; callers on the event loop offload these
functions to a worker thread.

pymupdf is imported here at module level, so this submodule stays off the core
import path: ``nextcloud_mcp_sar.redaction`` never imports it eagerly.
"""

import logging
import re
from collections import Counter
from collections.abc import Sequence
from dataclasses import dataclass, field
from typing import Annotated, Any

import pymupdf
from pydantic import BaseModel, ConfigDict, Field, field_validator

from nextcloud_mcp_sar.redaction import (
    ADDRESS,
    EMAIL,
    NI,
    PERSON,
    PHONE,
    Redactor,
)
from nextcloud_mcp_server.plugin_api import pymupdf_serialized

MAX_TERM_CHARS = 200
# pymupdf's PDF_REDACT_* values (set at runtime, so invisible to type checkers).
REDACT_IMAGE_PIXELS = 2
REDACT_IMAGE_REMOVE = 1
REDACT_LINE_ART_IF_TOUCHED = 2
REDACT_TEXT_REMOVE = 0

logger = logging.getLogger(__name__)


class RedactTerm(BaseModel):
    model_config = ConfigDict(extra="forbid")
    text: str = Field(
        max_length=MAX_TERM_CHARS,
        description="Exact text as it appears in the document",
    )
    group: str | None = Field(
        default=None,
        max_length=60,
        description=(
            "Label to group this text under for review: a person ('Mother', "
            "'Person A'), a data type ('Phone numbers', 'Addresses') or a section, "
            "whichever fits the user's request."
        ),
    )


_Coord = Annotated[float, Field(allow_inf_nan=False)]


class Region(BaseModel):
    model_config = ConfigDict(extra="forbid")
    page: int = Field(ge=1)  # 1-based
    bbox: tuple[_Coord, _Coord, _Coord, _Coord]  # normalised 0..1, top-left origin

    @field_validator("bbox")
    @classmethod
    def _ordered_on_page(
        cls, v: tuple[float, float, float, float]
    ) -> tuple[float, float, float, float]:
        """Clamp to the page (a drag may overshoot an edge); refuse inverted boxes."""
        x0, y0, x1, y1 = (min(max(c, 0.0), 1.0) for c in v)
        if x0 >= x1 or y0 >= y1:
            raise ValueError("bbox must have x0 < x1 and y0 < y1 within the page")
        return x0, y0, x1, y1


def open_pdf(pdf: bytes) -> pymupdf.Document:
    """Open ``pdf``, turning an unreadable or locked file into a ValueError."""
    try:
        doc = pymupdf.open(stream=pdf, filetype="pdf")
    except Exception as e:  # pymupdf raises several types for bad input
        raise ValueError("Could not read the PDF") from e
    if doc.needs_pass:
        doc.close()
        raise ValueError("The PDF is password-protected")
    _drop_zero_width(doc)
    return doc


# A glyph that stands for nothing but zero-width characters, as a browser prints
# them: marked content whose replacement text holds only those. The step after it
# is relative to the line's start, so leaving the glyph out moves nothing.
_ZERO_WIDTH = re.compile(
    rb"/Span\s*<<\s*/ActualText\s*<\s*FEFF"
    rb"(?:200[B-F]|202[A-E]|206[0-9]|FEFF|00AD)+\s*>\s*>>\s*BDC\b"
    rb"((?:(?!\b(?:BDC|BMC|EMC)\b).)*?)<[0-9A-F\s]*>\s*Tj(\s*)EMC"
    rb"(?=\s*(?:ET\b|EMC\b|[-+.\d]+\s+[-+.\d]+\s+T[dD]\b))",
    re.DOTALL | re.IGNORECASE,
)


def _rewrite(doc: pymupdf.Document, pattern: re.Pattern[bytes], to: bytes) -> None:
    """Substitute in the content of every page and form XObject."""
    forms = (
        x
        for x in range(1, doc.xref_length())
        if doc.xref_get_key(x, "Subtype") == ("name", "/Form")
    )
    for xref in {x for page in doc for x in page.get_contents()}.union(forms):
        content, n = pattern.subn(to, doc.xref_stream(xref) or b"")
        if n:
            logger.debug("Rewrote %d piece(s) of content stream %d", n, xref)
            doc.update_stream(xref, content)


def _drop_zero_width(doc: pymupdf.Document) -> None:
    """Without these, "07700<zero width>900123" is neither detected as a phone
    number nor found on the page."""
    _rewrite(doc, _ZERO_WIDTH, rb"/Span BMC\1\2EMC")


def find_text(pdf: bytes, needles: list[str]) -> list[dict[str, Any]]:
    """Every hit of each needle as a normalised region (the model-proposes path)."""
    found = []
    with pymupdf_serialized(), open_pdf(pdf) as doc:
        for page in doc:
            w, h = page.rect.width, page.rect.height
            for needle in needles:
                for hit in page.search_for(needle):
                    # Hits are in unrotated page space; the viewer draws the
                    # page as displayed, so normalise in displayed space.
                    r = hit * page.rotation_matrix
                    found.append(
                        {
                            "page": page.number + 1,
                            "bbox": [r.x0 / w, r.y0 / h, r.x1 / w, r.y1 / h],
                            "term": needle,
                        }
                    )
    return found


def _whole_words(pdf: bytes, regions: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """``regions`` without those that start or end inside a word."""
    by_page: dict[int, list[tuple[int, dict[str, Any]]]] = {}
    for i, r in enumerate(regions):
        by_page.setdefault(r["page"], []).append((i, r))
    inside: set[int] = set()  # indexes into ``regions``
    with pymupdf_serialized(), open_pdf(pdf) as doc:
        for number, hits in by_page.items():
            page = doc[number - 1]
            lines = [
                [c for span in line["spans"] for c in span["chars"]]
                for block in page.get_text("rawdict")["blocks"]
                for line in block.get("lines", ())
            ]
            w, h = page.rect.width, page.rect.height
            for i, hit in hits:
                x0, y0, x1, y1 = hit["bbox"]
                shown = pymupdf.Rect(x0 * w, y0 * h, x1 * w, y1 * h)
                rect = shown * page.derotation_matrix
                if any(_cuts_a_word(line, rect) for line in lines):
                    inside.add(i)
    return [r for i, r in enumerate(regions) if i not in inside]


def _cuts_a_word(line: list[dict[str, Any]], rect: pymupdf.Rect) -> bool:
    def covered(char: dict[str, Any]) -> bool:
        x0, y0, x1, y1 = char["bbox"]
        return pymupdf.Point((x0 + x1) / 2, (y0 + y1) / 2) in rect

    # Of every two neighbours, one is under the box and the other is not.
    return any(
        covered(a) != covered(b) and a["c"].isalnum() and b["c"].isalnum()
        for a, b in zip(line, line[1:], strict=False)
    )


def page_texts(pdf: bytes, *, whole: bool = False) -> list[str]:
    """Each page's text layer, in page order.

    By default only the visible text, as ``get_text`` clips to the CropBox
    and the MediaBox. ``whole`` reads every character in the content
    streams, including text cropped off or drawn outside the page, which a
    viewer shows again once the CropBox is reset.
    """
    with pymupdf_serialized(), open_pdf(pdf) as doc:
        if not whole:
            return [page.get_text() for page in doc]
        flags = pymupdf.TEXTFLAGS_TEXT & ~pymupdf.TEXT_MEDIABOX_CLIP
        return [
            page.get_text(flags=flags, clip=pymupdf.INFINITE_RECT()) for page in doc
        ]


# Review group for each pattern-detected type; a person gets their own group.
DETECT_GROUPS = {
    ADDRESS: "Addresses",
    EMAIL: "Email addresses",
    NI: "NI numbers",
    PHONE: "Phone numbers",
}


def detected_terms(
    texts: list[str], names: set[str], addresses: set[str]
) -> list[RedactTerm]:
    """What the SAR redactor would replace in ``texts``, as review terms.

    Each person is one group, named by the longest form seen for them, holding
    every form found ("Jane Doe", "Doe", "J. Doe" when detected); other
    identifiers are grouped by type. Matching reuses the SAR export's rules
    (ADR-040): propagation, token expansion, role words never names.
    """
    found: list[tuple[str, str, str]] = []
    redactor = Redactor(names, addresses=addresses)
    for text in texts:
        redactor.redact(text, found=found)
    shown: dict[str, str] = {}
    for label, key, surface in found:
        if label == PERSON:
            # A PDF line break inside a name is a space to search_for.
            surface = " ".join(surface.split())
            if len(surface) > len(shown.get(key, "")):
                shown[key] = surface
    terms: dict[str, RedactTerm] = {}
    for label, key, surface in found:
        text = " ".join(surface.split())[:MAX_TERM_CHARS]
        group = shown[key] if label == PERSON else DETECT_GROUPS[label]
        # First group wins, as in open_document: a surface is staged once.
        terms.setdefault(text.casefold(), RedactTerm(text=text, group=group[:60]))
    return list(terms.values())


@dataclass
class Staging:
    """What :func:`stage` located, and every term it could not stage."""

    texts: list[str]
    terms: list[str]
    regions: list[dict[str, Any]]
    hits: Counter[str]
    too_broad: set[str]
    short: list[str] = field(default_factory=list)

    @property
    def missing(self) -> list[str]:
        """Searched-for terms with no hit in the text layer."""
        return [t for t in self.terms if t not in self.hits]


def stage(
    pdf: bytes,
    items: list[RedactTerm],
    max_term_regions: int | None = None,
    min_term_chars: int = 1,
    whole_words: bool = False,
) -> Staging:
    """Find each term's regions, reporting every term it could not stage.

    A term shorter than ``min_term_chars`` (after stripping) is not searched
    (``short``); one with more than ``max_term_regions`` hits is left out whole
    (``too_broad``; ``None`` means no limit); one with no hit is ``missing``.
    A region carries its term's ``group`` when it has one. ``whole_words``
    leaves out a hit inside a longer word ("Ann" in "Annual").
    """
    groups: dict[str, str] = {}
    for it in items:
        if it.group:
            groups.setdefault(it.text, it.group)
    texts = [it.text for it in items]
    terms = [t for t in texts if len(t.strip()) >= min_term_chars]
    short = [t for t in texts if len(t.strip()) < min_term_chars]
    found = find_text(pdf, terms)
    if whole_words:
        found = _whole_words(pdf, found)
    hits = Counter(r["term"] for r in found)
    too_broad = (
        set()
        if max_term_regions is None
        else {t for t, n in hits.items() if n > max_term_regions}
    )
    regions = [
        {**r, "group": groups[r["term"]]} if r["term"] in groups else r
        for r in found
        if r["term"] not in too_broad
    ]
    return Staging(texts, terms, regions, hits, too_broad, short)


# "0 0 Td" as a whole operation: the first number starts a token, so it follows
# whitespace, the start of the stream, or the end of an array, dict or string.
_NO_STEP = re.compile(rb"(?<![^\s\]>)])[-+]?0*\.?0+\s+[-+]?0*\.?0+\s+Td\b")


def redact(
    pdf: bytes, regions: Sequence[Region], *, blank_images: bool = False
) -> bytes:
    """``pdf`` with everything under each region removed, as a new PDF.

    Text under a box is removed, not covered; scan pixels under it are blanked
    and line art it touches goes too. Boxes are plain black: nothing is
    printed on them. Metadata, XMP, embedded files
    and every other place a PDF can hold text outside its pages' text layer
    (see :func:`_strip_hidden`) are stripped. With ``blank_images`` every
    raster image (each placement, inline images and images inside form
    XObjects too) is removed and replaced by a black box, as a name in a
    picture has no text to find; a caller
    that must fail closed checks :func:`has_images` on the result. Raises
    ValueError for a region off the document.
    """
    with pymupdf_serialized(), open_pdf(pdf) as doc:
        for r in regions:
            if not 1 <= r.page <= doc.page_count:
                raise ValueError(f"Page {r.page} out of range 1..{doc.page_count}")
            page = doc[r.page - 1]
            w, h = page.rect.width, page.rect.height
            x0, y0, x1, y1 = r.bbox
            # Regions are in displayed (rotated) space, as the viewer shows the
            # page; redaction annotations take unrotated page coordinates.
            shown = pymupdf.Rect(x0 * w, y0 * h, x1 * w, y1 * h)
            rect = shown * page.derotation_matrix
            page.add_redact_annot(rect, fill=(0, 0, 0))
        if blank_images:
            _box_images(doc)
        # MuPDF leaves "0 0 Td" out when it rewrites a page, though that goes
        # back to the start of the line: every letter after it would shift. A
        # step of a thousandth of a unit is kept, and cannot be seen.
        _rewrite(doc, _NO_STEP, b"0 .001 Td")
        for page in doc:
            # Scans are one page-sized image, so blank only the pixels under a
            # box (removing the image would drop the whole page), unless every
            # image goes. Line art the box touches goes too.
            page.apply_redactions(
                images=REDACT_IMAGE_REMOVE if blank_images else REDACT_IMAGE_PIXELS,
                graphics=REDACT_LINE_ART_IF_TOUCHED,
                text=REDACT_TEXT_REMOVE,
            )
        # Metadata, XMP and attachments can repeat what was redacted; drop them.
        doc.set_metadata({})
        doc.del_xml_metadata()
        for name in doc.embfile_names():
            doc.embfile_del(name)
        _strip_hidden(doc)
        return doc.tobytes(garbage=3, deflate=True)


def _box_images(doc: pymupdf.Document) -> None:
    """Put a redaction box over every image placement in ``doc``.

    ``get_image_info`` lists each placement,
    inline images and images drawn by form XObjects included, in unrotated
    page space as redaction annotations take. A placement wholly off the
    page gets no box; :func:`has_images` still finds it.
    """
    for page in doc:
        for info in page.get_image_info():
            rect = pymupdf.Rect(info["bbox"]) & page.mediabox
            if rect.is_empty:
                continue
            page.add_redact_annot(rect, fill=(0, 0, 0))


def has_images(pdf: bytes) -> bool:
    """Whether ``pdf`` still holds any raster image, placed or not."""
    with pymupdf_serialized(), open_pdf(pdf) as doc:
        if any(
            doc.xref_get_key(xref, "Subtype") == ("name", "/Image")
            for xref in range(1, doc.xref_length())
        ):
            return True
        return any(page.get_image_info() for page in doc)


# Catalog entries that can carry text outside the pages' text layer: the
# outline, form fields, document JavaScript and named destinations (the Names
# tree), open actions, page labels, alt/actual text in the structure tree,
# optional-content (layer) names, and private application data.
_HIDDEN_CATALOG_KEYS = (
    "Outlines",
    "AcroForm",
    "Names",
    "Dests",
    "OpenAction",
    "AA",
    "PageLabels",
    "StructTreeRoot",
    "PieceInfo",
    "Threads",
    "SpiderInfo",
    "Collection",
    "OCProperties",
)
# Page entries likewise: annotations (notes, free text, popups, form widgets,
# links), page actions, the pre-redaction thumbnail, private data and the
# page's own XMP metadata stream.
_HIDDEN_PAGE_KEYS = ("Annots", "AA", "Thumb", "PieceInfo", "B", "Metadata")


def _strip_hidden(doc: pymupdf.Document) -> None:
    """Remove everything that holds text outside the pages' text layer.

    ``get_text`` never reads these, so a name in them would survive both the
    redaction and any residual check over the page text. Runs after the
    redactions are applied, so no redaction annotation is left to keep.
    """
    doc.set_toc([])
    catalog = doc.pdf_catalog()
    for key in _HIDDEN_CATALOG_KEYS:
        doc.xref_set_key(catalog, key, "null")
    for page in doc:
        for key in _HIDDEN_PAGE_KEYS:
            doc.xref_set_key(page.xref, key, "null")
    # A layer's name stays reachable from the page resources of the content it
    # marks, so dropping OCProperties alone keeps it.
    for xref in _layers(doc):
        doc.xref_set_key(xref, "Name", "()")


def _layers(doc: pymupdf.Document) -> list[int]:
    """Every optional-content group (layer) object in ``doc``, named or not."""
    return [
        xref
        for xref in range(1, doc.xref_length())
        if doc.xref_get_key(xref, "Type") == ("name", "/OCG")
    ]


def hidden_content(pdf: bytes) -> list[str]:
    """What in ``pdf`` can hold text outside its pages' text layer.

    Empty for anything :func:`redact` produced; a caller that must fail
    closed checks it rather than trusting the stripping.
    """
    found: set[str] = set()
    with pymupdf_serialized(), open_pdf(pdf) as doc:
        if doc.get_toc():
            found.add("outline")
        if doc.embfile_count():
            found.add("embedded files")
        catalog = doc.pdf_catalog()
        for key in _HIDDEN_CATALOG_KEYS:
            if doc.xref_get_key(catalog, key)[0] != "null":
                found.add(key)
        for page in doc:
            if page.first_annot or page.first_widget or page.get_links():
                found.add("annotations")
            for key in _HIDDEN_PAGE_KEYS:
                if doc.xref_get_key(page.xref, key)[0] != "null":
                    found.add(key)
        if any(doc.xref_get_key(x, "Name")[1] for x in _layers(doc)):
            found.add("layer names")
    return sorted(found)


def select_pages(pdf: bytes, pages: Sequence[int]) -> bytes:
    """Only ``pages`` (1-based, in the order given) of ``pdf``, as a new PDF.

    A preview sends the view just the pages a change touched, not the whole
    file again (ADR-043 §5). Callers pass pages already checked against the
    document (``redact`` refuses one off it).
    """
    with pymupdf_serialized(), open_pdf(pdf) as doc:
        doc.select([n - 1 for n in pages])
        return doc.tobytes(garbage=3, deflate=True)
