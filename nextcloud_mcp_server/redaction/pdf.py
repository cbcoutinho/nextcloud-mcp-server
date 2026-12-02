"""PDF redaction: find text, stage regions, and burn redactions into a copy.

Shared by the document viewer (ADR-043 §2) and any non-UI caller. Regions are
normalised to the page (0..1, top-left origin) in displayed, i.e. rotated,
page space, the way a viewer draws the page. Every PyMuPDF call runs under
:func:`pymupdf_serialized`; callers on the event loop offload these
functions to a worker thread.

pymupdf is imported here at module level, so this submodule stays off the core
import path: ``nextcloud_mcp_server.redaction`` never imports it eagerly.
"""

from collections import Counter
from collections.abc import Sequence
from dataclasses import dataclass, field
from typing import Annotated, Any

import pymupdf
from pydantic import BaseModel, ConfigDict, Field, field_validator

from nextcloud_mcp_server.document_processors._native_locks import (
    pymupdf_serialized,
)
from nextcloud_mcp_server.redaction import (
    ADDRESS,
    EMAIL,
    NI,
    PERSON,
    PHONE,
    Redactor,
)

MAX_TERM_CHARS = 200
MAX_LABEL_CHARS = 60
# pymupdf's PDF_REDACT_* values (set at runtime, so invisible to type checkers).
REDACT_IMAGE_PIXELS = 2
REDACT_IMAGE_REMOVE = 1
REDACT_LINE_ART_IF_TOUCHED = 2
REDACT_TEXT_REMOVE = 0
# pymupdf.TEXT_ALIGN_CENTER, likewise.
_ALIGN_CENTER = 1
# A label starts at this size and shrinks in steps until it fits its box; below
# the minimum the box stays unlabelled rather than printing illegible text.
LABEL_FONT_SIZE = 11.0
MIN_LABEL_FONT_SIZE = 4.0
_LABEL_FONT_STEP = 0.5
_WHITE = (1, 1, 1)
# What a blanked picture's box says.
IMAGE_LABEL = "[IMAGE]"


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


class LabelledRegion(Region):
    """A region whose black box carries a label, e.g. ``[PERSON_3]``."""

    label: str | None = Field(default=None, max_length=MAX_LABEL_CHARS)


def open_pdf(pdf: bytes) -> pymupdf.Document:
    """Open ``pdf``, turning an unreadable or locked file into a ValueError."""
    try:
        doc = pymupdf.open(stream=pdf, filetype="pdf")
    except Exception as e:  # pymupdf raises several types for bad input
        raise ValueError("Could not read the PDF") from e
    if doc.needs_pass:
        doc.close()
        raise ValueError("The PDF is password-protected")
    return doc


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
) -> Staging:
    """Find each term's regions, reporting every term it could not stage.

    A term shorter than ``min_term_chars`` (after stripping) is not searched
    (``short``); one with more than ``max_term_regions`` hits is left out whole
    (``too_broad``; ``None`` means no limit); one with no hit is ``missing``.
    A region carries its term's ``group`` when it has one.
    """
    groups: dict[str, str] = {}
    for it in items:
        if it.group:
            groups.setdefault(it.text, it.group)
    texts = [it.text for it in items]
    terms = [t for t in texts if len(t.strip()) >= min_term_chars]
    short = [t for t in texts if len(t.strip()) < min_term_chars]
    found = find_text(pdf, terms)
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


def redact(
    pdf: bytes, regions: Sequence[Region], *, blank_images: bool = False
) -> bytes:
    """``pdf`` with everything under each region removed, as a new PDF.

    Text under a box is removed, not covered; scan pixels under it are blanked
    and line art it touches goes too. A :class:`LabelledRegion` with a label
    prints it, white on the black box, shrinking it to fit down to
    :data:`MIN_LABEL_FONT_SIZE`; a label that cannot fit even then is left
    off, and the box is applied all the same. Metadata, XMP, embedded files
    and every other place a PDF can hold text outside its pages' text layer
    (see :func:`_strip_hidden`) are stripped. With ``blank_images`` every
    raster image (each placement, inline images and images inside form
    XObjects too) is removed and replaced by a black box labelled
    :data:`IMAGE_LABEL`, as a name in a picture has no text to find; a caller
    that must fail closed checks :func:`has_images` on the result. Raises
    ValueError for a region off the document.
    """
    labels: list[tuple[int, pymupdf.Rect, str]] = []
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
            label = getattr(r, "label", None)
            if label:
                labels.append((r.page - 1, rect, label))
        if blank_images:
            labels += _box_images(doc)
        for page in doc:
            # Scans are one page-sized image, so blank only the pixels under a
            # box (removing the image would drop the whole page), unless every
            # image goes. Line art the box touches goes too.
            page.apply_redactions(
                images=REDACT_IMAGE_REMOVE if blank_images else REDACT_IMAGE_PIXELS,
                graphics=REDACT_LINE_ART_IF_TOUCHED,
                text=REDACT_TEXT_REMOVE,
            )
        # Labels go on after the redactions, so removing text cannot take them.
        for number, rect, label in labels:
            _draw_label(doc[number], rect, label)
        # Metadata, XMP and attachments can repeat what was redacted; drop them.
        doc.set_metadata({})
        doc.del_xml_metadata()
        for name in doc.embfile_names():
            doc.embfile_del(name)
        _strip_hidden(doc)
        return doc.tobytes(garbage=3, deflate=True)


def _box_images(doc: pymupdf.Document) -> list[tuple[int, pymupdf.Rect, str]]:
    """Put a redaction box over every image placement in ``doc``.

    Returns the boxes to label. ``get_image_info`` lists each placement,
    inline images and images drawn by form XObjects included, in unrotated
    page space as redaction annotations take. A placement wholly off the
    page gets no box; :func:`has_images` still finds it.
    """
    boxes: list[tuple[int, pymupdf.Rect, str]] = []
    for number in range(doc.page_count):
        page = doc[number]
        for info in page.get_image_info():
            rect = pymupdf.Rect(info["bbox"]) & page.mediabox
            if rect.is_empty:
                continue
            page.add_redact_annot(rect, fill=(0, 0, 0))
            boxes.append((number, rect, IMAGE_LABEL))
    return boxes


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


def _draw_label(page: pymupdf.Page, rect: pymupdf.Rect, label: str) -> bool:
    """Print ``label`` centred in ``rect`` at the largest size that fits.

    PyMuPDF's own redaction label silently draws nothing when its text does
    not fit, which leaves narrow hits (a short surname in small type) as blank
    boxes, so the label is drawn here. Returns whether it was printed.
    """
    size = LABEL_FONT_SIZE
    while size >= MIN_LABEL_FONT_SIZE:
        if pymupdf.get_text_length(label, fontsize=size) > rect.width:
            # One line only: a label wrapped mid-word reads as two fragments.
            size -= _LABEL_FONT_STEP
            continue
        shape = page.new_shape()
        spare = shape.insert_textbox(
            rect, label, fontsize=size, color=_WHITE, align=_ALIGN_CENTER
        )
        if spare >= 0:
            # Fits: redraw it centred vertically in the spare height.
            shape = page.new_shape()
            shape.insert_textbox(
                rect + (0, spare / 2, 0, spare / 2),
                label,
                fontsize=size,
                color=_WHITE,
                align=_ALIGN_CENTER,
            )
            shape.commit()
            return True
        size -= _LABEL_FONT_STEP
    return False


def select_pages(pdf: bytes, pages: Sequence[int]) -> bytes:
    """Only ``pages`` (1-based, in the order given) of ``pdf``, as a new PDF.

    A preview sends the view just the pages a change touched, not the whole
    file again (ADR-043 §5). Callers pass pages already checked against the
    document (``redact`` refuses one off it).
    """
    with pymupdf_serialized(), open_pdf(pdf) as doc:
        doc.select([n - 1 for n in pages])
        return doc.tobytes(garbage=3, deflate=True)
