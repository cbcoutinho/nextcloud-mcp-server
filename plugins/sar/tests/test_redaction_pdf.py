"""Unit tests for the shared PDF redaction helpers (ADR-043 §2).

Redaction must really remove the text, not cover it, wherever the page is
rotated; blank scan pixels under a box; and drop metadata and attachments.
Boxes are plain black: redaction adds no text to the page.
"""

import subprocess
import sys

import pymupdf
import pytest
from nextcloud_mcp_sar.redaction.pdf import (
    REDACT_IMAGE_PIXELS,
    REDACT_IMAGE_REMOVE,
    REDACT_LINE_ART_IF_TOUCHED,
    REDACT_TEXT_REMOVE,
    RedactTerm,
    Region,
    detected_terms,
    find_text,
    has_images,
    hidden_content,
    page_texts,
    redact,
    stage,
)

pytestmark = pytest.mark.unit


def _pdf(lines: list[str]) -> bytes:
    with pymupdf.open() as doc:
        page = doc.new_page()
        for i, line in enumerate(lines):
            page.insert_text((72, 72 + 18 * i), line, fontsize=11)
        return doc.tobytes()


def _text(pdf: bytes) -> str:
    with pymupdf.open(stream=pdf, filetype="pdf") as doc:
        return "".join(p.get_text() for p in doc)


PDF = _pdf(["Name: Jane Doe", "Address: 1 Example Street", "Notes: jane doe called"])


def test_find_text_is_case_insensitive_and_normalised():
    hits = find_text(PDF, ["Jane Doe"])
    assert len(hits) == 2  # "Jane Doe" and "jane doe"
    for h in hits:
        assert h["page"] == 1 and h["term"] == "Jane Doe"
        assert all(0 <= v <= 1 for v in h["bbox"])


def test_redact_removes_the_text_not_just_covers_it():
    regions = [
        Region(page=h["page"], bbox=h["bbox"])
        for h in find_text(PDF, ["1 Example Street"])
    ]
    out = redact(PDF, regions)
    assert "Example Street" not in _text(out)
    assert "Jane Doe" in _text(out)  # only the region is removed


def _rotated_pdf(rotation: int) -> bytes:
    with pymupdf.open() as doc:
        page = doc.new_page(width=595, height=842)
        page.insert_text((72, 100), "Name: Jane Doe", fontsize=11)
        page.insert_text((72, 700), "Keep this line", fontsize=11)
        page.set_rotation(rotation)
        return doc.tobytes()


@pytest.mark.parametrize("rotation", [0, 90, 180, 270])
def test_redaction_lands_on_the_text_of_a_rotated_page(rotation):
    src = _rotated_pdf(rotation)
    hits = find_text(src, ["Jane Doe"])
    out = redact(src, [Region(page=1, bbox=h["bbox"]) for h in hits])
    assert "Jane Doe" not in _text(out)
    assert "Keep this line" in _text(out)


def test_staged_boxes_are_in_displayed_page_space():
    """At 180 degrees the line near the top is drawn near the bottom right."""
    (upright,) = find_text(_rotated_pdf(0), ["Jane Doe"])
    (flipped,) = find_text(_rotated_pdf(180), ["Jane Doe"])
    x0, y0, x1, y1 = upright["bbox"]
    assert flipped["bbox"] == pytest.approx([1 - x1, 1 - y1, 1 - x0, 1 - y0], abs=1e-6)


def test_a_box_drawn_on_a_rotated_page_redacts_what_the_user_saw():
    """A box the user draws arrives in displayed space, with no search behind it."""
    (upright,) = find_text(_rotated_pdf(0), ["Jane Doe"])
    x0, y0, x1, y1 = upright["bbox"]
    drawn = Region(page=1, bbox=(1 - x1, 1 - y1, 1 - x0, 1 - y0))
    out = redact(_rotated_pdf(180), [drawn])
    assert "Jane Doe" not in _text(out)
    assert "Keep this line" in _text(out)


def test_redaction_blanks_the_pixels_of_a_scanned_page_under_the_box():
    """A scan is one page-sized image: the box must blank its pixels, not keep them."""
    red = pymupdf.Pixmap(pymupdf.csRGB, pymupdf.IRect(0, 0, 100, 100), False)
    red.set_rect(red.irect, (255, 0, 0))
    with pymupdf.open() as doc:
        page = doc.new_page(width=100, height=100)
        page.insert_image(page.rect, pixmap=red)
        scan = doc.tobytes()
    out = redact(scan, [Region(page=1, bbox=(0.4, 0.4, 0.6, 0.6))])
    with pymupdf.open(stream=out, filetype="pdf") as doc:
        (xref, *_), *_ = doc[0].get_images()
        img = pymupdf.Pixmap(doc, xref)
        sx, sy = img.width / 100, img.height / 100
        assert img.pixel(int(50 * sx), int(50 * sy)) != (255, 0, 0)  # under the box
        assert img.pixel(int(5 * sx), int(5 * sy)) == (255, 0, 0)  # rest of the page


def test_redaction_modes_match_pymupdf():
    assert REDACT_IMAGE_PIXELS == pymupdf.PDF_REDACT_IMAGE_PIXELS
    assert REDACT_IMAGE_REMOVE == pymupdf.PDF_REDACT_IMAGE_REMOVE
    assert REDACT_LINE_ART_IF_TOUCHED == pymupdf.PDF_REDACT_LINE_ART_REMOVE_IF_TOUCHED
    assert REDACT_TEXT_REMOVE == pymupdf.PDF_REDACT_TEXT_REMOVE


def _page_with_images(*rects: tuple[float, float, float, float]) -> bytes:
    grey = pymupdf.Pixmap(pymupdf.csRGB, pymupdf.IRect(0, 0, 20, 20), False)
    grey.set_rect(grey.irect, (128, 128, 128))
    with pymupdf.open() as doc:
        page = doc.new_page()
        page.insert_text((72, 72), "Some text on the page", fontsize=11)
        for rect in rects:
            page.insert_image(pymupdf.Rect(rect), pixmap=grey)
        return doc.tobytes()


def test_blank_images_removes_every_image_without_adding_text():
    pdf = _page_with_images((72, 200, 272, 300), (72, 400, 272, 500))
    assert has_images(pdf)
    out = redact(pdf, [], blank_images=True)
    assert not has_images(out)
    assert _text(out) == _text(pdf)
    # Without it, images stay: the viewer keeps pictures it was not asked to redact.
    assert has_images(redact(pdf, []))


def test_a_tiny_image_is_blanked():
    out = redact(_page_with_images((300, 300, 306, 304)), [], blank_images=True)
    assert not has_images(out)


def test_whole_page_text_includes_text_off_the_visible_page():
    with pymupdf.open() as doc:
        page = doc.new_page()
        page.insert_text((72, 72), "Shown", fontsize=11)
        page.insert_text((72, 700), "Cropped", fontsize=11)
        page.insert_text((72, 900), "Offpage", fontsize=11)
        page.set_cropbox(pymupdf.Rect(0, 0, 595, 600))
        pdf = doc.tobytes()
    assert page_texts(pdf) == ["Shown\n"]
    assert page_texts(pdf, whole=True) == ["Shown\nCropped\nOffpage\n"]


def test_redact_rejects_a_page_out_of_range():
    with pytest.raises(ValueError, match="out of range"):
        redact(PDF, [Region(page=2, bbox=(0, 0, 1, 1))])


def test_redacted_copy_drops_metadata_and_attachments():
    with pymupdf.open(stream=PDF, filetype="pdf") as doc:
        doc.set_metadata({"title": "Jane Doe", "author": "Jane Doe"})
        doc.embfile_add("notes.txt", b"Jane Doe")
        src = doc.tobytes()
    out = redact(src, [Region(page=1, bbox=(0.0, 0.0, 0.01, 0.01))])
    with pymupdf.open(stream=out, filetype="pdf") as doc:
        assert not any(doc.metadata.get(k) for k in ("title", "author"))
        assert doc.embfile_names() == []


def _marked_content_pdf() -> bytes:
    """ "Hello" drawn inside marked content whose /ActualText names someone,
    followed by an empty marked-content span with an /Alt naming someone else."""
    with pymupdf.open() as doc:
        page = doc.new_page()
        page.insert_text((72, 72), "Hello", fontsize=11)
        xref = page.get_contents()[0]
        doc.update_stream(
            xref,
            b"/Span <</ActualText (Jane Doe)>> BDC\n"
            + doc.xref_stream(xref)
            + b"\nEMC\n/Span <</Alt (Tom Brown)>> BDC EMC\n",
        )
        return doc.tobytes()


def test_page_text_reads_actual_text_but_not_alt():
    """Pins what the SAR residual check sees in marked content (MuPDF 1.28):
    ``/ActualText`` replaces the glyphs it spans, so a name in it is caught
    (and the glyphs are not read); ``/Alt`` is not read at all."""
    assert page_texts(_marked_content_pdf()) == ["Jane Doe\n"]


def test_layer_names_are_blanked_and_checked():
    with pymupdf.open(stream=PDF, filetype="pdf") as doc:
        ocg = doc.add_ocg("Jane Doe's notes")
        doc[0].insert_text((72, 400), "On a layer", fontsize=11, oc=ocg)
        src = doc.tobytes()
    assert "layer names" in hidden_content(src)
    out = redact(src, [])
    assert hidden_content(out) == []
    assert b"Jane" not in pymupdf.open(stream=out, filetype="pdf").tobytes(expand=255)


def test_an_unreadable_pdf_is_a_value_error():
    with pytest.raises(ValueError, match="Could not read"):
        find_text(b"not a pdf", ["Jane Doe"])


def test_a_password_protected_pdf_is_refused():
    with pymupdf.open(stream=PDF, filetype="pdf") as doc:
        locked = doc.tobytes(
            encryption=pymupdf.PDF_ENCRYPT_AES_256, user_pw="u", owner_pw="o"
        )
    with pytest.raises(ValueError, match="password"):
        redact(locked, [Region(page=1, bbox=(0.1, 0.1, 0.5, 0.2))])


def test_a_box_removes_the_text_under_it_and_adds_none():
    (hit,) = find_text(PDF, ["1 Example Street"])
    text = _text(redact(PDF, [Region(page=1, bbox=hit["bbox"])]))
    assert "Example Street" not in text and "[" not in text
    assert "Jane Doe" in text


def test_stage_reports_every_term_it_could_not_stage():
    items = [
        RedactTerm(text="Jane Doe", group="Person A"),
        RedactTerm(text="1 Example Street"),
        RedactTerm(text="Nowhere Lane"),
        RedactTerm(text="J"),
    ]
    st = stage(PDF, items, max_term_regions=1, min_term_chars=3)
    assert st.too_broad == {"Jane Doe"}  # found twice
    assert st.missing == ["Nowhere Lane"]
    assert st.short == ["J"]
    assert [r["term"] for r in st.regions] == ["1 Example Street"]


def test_stage_without_a_limit_keeps_every_hit_with_its_group():
    st = stage(PDF, [RedactTerm(text="Jane Doe", group="Person A")])
    assert st.too_broad == set()
    assert [r["group"] for r in st.regions] == ["Person A", "Person A"]


def test_the_redaction_package_does_not_load_its_pdf_submodule():
    """Only redaction.pdf needs pymupdf; importing the package must not load it."""
    code = (
        "import sys, nextcloud_mcp_sar.redaction; "
        "assert 'nextcloud_mcp_sar.redaction.pdf' not in sys.modules; "
        "assert 'pymupdf' not in sys.modules"
    )
    proc = subprocess.run(
        [sys.executable, "-c", code], capture_output=True, text=True, timeout=120
    )
    assert proc.returncode == 0, proc.stderr[-2000:]


def _browser_pdf() -> bytes:
    """One line as Chrome prints it: an invisible glyph before each part, then a
    step back to the start of the line."""
    with pymupdf.open() as doc:
        page = doc.new_page()
        page.insert_text((72, 72), "x", fontsize=11)
        xref = page.get_contents()[0]
        font = page.get_fonts()[0][4].encode()

        def part(x: int, text: bytes, mark: bytes) -> bytes:
            return (
                b"BT\n/Span<</ActualText <FEFF%s> >> BDC\n/%s 11 Tf\n"
                b"1 0 0 1 %d 700 Tm\n<20> Tj\nEMC\n0 0 Td (%s) Tj\nET\n"
            ) % (mark, font, x, text)

        doc.update_stream(
            xref, part(72, b"07700", b"200B") + part(106, b"900123 home", b"202D")
        )
        return doc.tobytes()


def _letters(pdf: bytes) -> list[tuple[str, int, int]]:
    with pymupdf.open(stream=pdf, filetype="pdf") as doc:
        return [
            (c["c"], round(c["origin"][0]), round(c["origin"][1]))
            for block in doc[0].get_text("rawdict")["blocks"]
            for line in block["lines"]
            for span in line["spans"]
            for c in span["chars"]
            if c["c"].isalnum()
        ]


def test_redacting_leaves_every_other_letter_where_it_was():
    src = _browser_pdf()
    out = redact(src, [Region(page=1, bbox=(0.0, 0.0, 0.01, 0.01))])
    assert _letters(out) == _letters(src)


def test_a_number_with_invisible_characters_in_it_is_found_and_removed():
    src = _browser_pdf()
    (text,) = page_texts(src)
    assert text.strip() == "07700 900123 home"
    (term,) = detected_terms([text], set(), set())
    staged = stage(src, [term])
    assert not staged.missing
    out = redact(src, [Region(page=1, bbox=r["bbox"]) for r in staged.regions])
    assert _text(out).strip() == "home"


def test_whole_words_leaves_longer_words_alone():
    src = _pdf(["Ann met Annual and Joann", "(Ann)"])
    terms = [RedactTerm(text="Ann")]
    assert len(stage(src, terms).regions) == 4
    assert len(stage(src, terms, whole_words=True).regions) == 2


def test_a_term_found_only_inside_longer_words_is_missing():
    """The export then falls back to its text-only copy rather than keep a hit
    it left out."""
    staged = stage(_pdf(["Annual report"]), [RedactTerm(text="Ann")], whole_words=True)
    assert staged.missing == ["Ann"]
