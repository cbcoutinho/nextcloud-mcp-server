"""Unit tests for PDFHighlighter.compute_chunk_bboxes_batch (Deck #76).

Replaces the legacy `highlight_chunks_batch`-+-base64 pipeline that inflated
Qdrant payloads with per-chunk PNG screenshots. The new path returns
normalized bounding boxes only.
"""

from __future__ import annotations

import functools
import logging

import pymupdf
import pytest
from hypothesis import example, given
from hypothesis import strategies as st

from nextcloud_mcp_server.search.pdf_highlighter import PDFHighlighter


def _make_pdf(pages: list[str]) -> bytes:
    """Build an in-memory PDF whose pages contain the given text."""
    doc = pymupdf.open()
    for body in pages:
        page = doc.new_page(width=595, height=842)  # A4
        page.insert_text((50, 50), body)
    pdf_bytes = doc.tobytes()
    doc.close()
    return pdf_bytes


def _page_boundaries(pages: list[str]) -> tuple[list[dict], str]:
    """Build (page_boundaries, full_text) compatible with the highlighter API."""
    boundaries: list[dict] = []
    cursor = 0
    parts: list[str] = []
    for i, body in enumerate(pages, start=1):
        end = cursor + len(body)
        boundaries.append({"page": i, "start_offset": cursor, "end_offset": end})
        parts.append(body)
        cursor = end
    return boundaries, "".join(parts)


@pytest.mark.unit
def test_compute_chunk_bboxes_returns_normalized_rects():
    """Each returned bbox should be 4 floats in [0, 1] tagged with the page."""
    pages = [
        "Chapter 1: Introduction. Nextcloud is a self-hosted collaboration platform "
        "covering installation, configuration and maintenance topics.",
        "Chapter 2: Installation. Download the package, extract it to the web "
        "server directory, and configure the database connection.",
    ]
    pdf_bytes = _make_pdf(pages)
    boundaries, full_text = _page_boundaries(pages)

    chunks = [
        (
            0,
            0,
            len(pages[0]),
            1,
            "Chapter 1: Introduction. Nextcloud is a self-hosted collaboration platform.",
        ),
        (
            1,
            len(pages[0]),
            len(pages[0]) + len(pages[1]),
            2,
            "Chapter 2: Installation. Download the package.",
        ),
    ]

    results = PDFHighlighter.compute_chunk_bboxes_batch(
        pdf_bytes=pdf_bytes,
        chunks=chunks,
        page_boundaries=boundaries,
        full_text=full_text,
    )

    assert set(results) == {0, 1}

    bboxes_p1, page_p1 = results[0]
    bboxes_p2, page_p2 = results[1]

    assert page_p1 == 1
    assert page_p2 == 2

    for rects in (bboxes_p1, bboxes_p2):
        assert len(rects) >= 1
        for rect in rects:
            assert len(rect) == 4
            x0, y0, x1, y1 = rect
            assert 0.0 <= x0 < x1 <= 1.0
            assert 0.0 <= y0 < y1 <= 1.0


@pytest.mark.unit
def test_compute_chunk_bboxes_empty_input():
    assert (
        PDFHighlighter.compute_chunk_bboxes_batch(
            pdf_bytes=b"",
            chunks=[],
            page_boundaries=[],
            full_text="",
        )
        == {}
    )


@pytest.mark.unit
def test_compute_chunk_bboxes_omits_when_offsets_out_of_range():
    """Chunks whose offsets fall outside every page boundary are omitted.

    Verifies the docstring contract: *"Chunks whose bbox cannot be located
    are omitted from the result."* (path: ``find_chunk_page`` returns None).
    """
    pages = ["Page one body text content here for the test."]
    pdf_bytes = _make_pdf(pages)
    boundaries, full_text = _page_boundaries(pages)

    # Offsets way beyond the document end — no page boundary matches.
    out_of_range_start = len(full_text) + 1000
    out_of_range_end = out_of_range_start + 50
    chunks = [(0, out_of_range_start, out_of_range_end, 1, "irrelevant")]

    results = PDFHighlighter.compute_chunk_bboxes_batch(
        pdf_bytes=pdf_bytes,
        chunks=chunks,
        page_boundaries=boundaries,
        full_text=full_text,
    )

    assert results == {}


@pytest.mark.unit
def test_compute_chunk_bboxes_omits_when_text_not_in_pdf():
    """Chunks whose page-relative text isn't on the page are omitted.

    Verifies the second omission path: ``_find_chunk_bbox`` returns None
    when the supplied text cannot be located on the rendered page.
    """
    pages = ["Hello world."]
    pdf_bytes = _make_pdf(pages)
    # Build boundaries from the real text but pass a *different* full_text
    # so the page-relative slice is content that does not exist in the PDF.
    boundaries, _ = _page_boundaries(pages)
    bogus_full_text = "Z" * len(pages[0])

    chunks = [(0, 0, len(pages[0]), 1, "ignored")]

    results = PDFHighlighter.compute_chunk_bboxes_batch(
        pdf_bytes=pdf_bytes,
        chunks=chunks,
        page_boundaries=boundaries,
        full_text=bogus_full_text,
    )

    assert results == {}


@pytest.mark.unit
@pytest.mark.parametrize("page_index", [0, 1])
def test_compute_chunk_bboxes_assigns_correct_page(page_index: int):
    """Verify the page number returned matches the page the chunk lives on."""
    pages = [
        "Page one talks about apples and oranges in detail.",
        "Page two discusses bananas and grapes thoroughly.",
    ]
    pdf_bytes = _make_pdf(pages)
    boundaries, full_text = _page_boundaries(pages)

    if page_index == 0:
        chunk_text = "apples and oranges"
        offsets = (0, len(pages[0]))
    else:
        chunk_text = "bananas and grapes"
        offsets = (len(pages[0]), len(pages[0]) + len(pages[1]))

    chunks = [(0, offsets[0], offsets[1], page_index + 1, chunk_text)]

    results = PDFHighlighter.compute_chunk_bboxes_batch(
        pdf_bytes=pdf_bytes,
        chunks=chunks,
        page_boundaries=boundaries,
        full_text=full_text,
    )

    assert results, "expected a bbox for the chunk"
    _, page_num = results[0]
    assert page_num == page_index + 1


@pytest.mark.unit
def test_compute_chunk_bboxes_handles_unordered_page_boundaries():
    """Page lookup must match by ``page`` key, not by list position.

    Regression guard: an earlier implementation indexed
    ``page_boundaries[page_num - 1]``, which silently produces a wrong
    bbox if boundaries are passed out of order. Reverse the boundaries
    and assert the result is identical to the in-order case.
    """
    pages = [
        "Page one talks about apples and oranges in detail.",
        "Page two discusses bananas and grapes thoroughly.",
    ]
    pdf_bytes = _make_pdf(pages)
    boundaries, full_text = _page_boundaries(pages)

    chunks = [
        (0, 0, len(pages[0]), 1, "apples and oranges"),
        (
            1,
            len(pages[0]),
            len(pages[0]) + len(pages[1]),
            2,
            "bananas and grapes",
        ),
    ]

    in_order = PDFHighlighter.compute_chunk_bboxes_batch(
        pdf_bytes=pdf_bytes,
        chunks=chunks,
        page_boundaries=boundaries,
        full_text=full_text,
    )
    reversed_order = PDFHighlighter.compute_chunk_bboxes_batch(
        pdf_bytes=pdf_bytes,
        chunks=chunks,
        page_boundaries=list(reversed(boundaries)),
        full_text=full_text,
    )

    assert in_order == reversed_order
    assert reversed_order[0][1] == 1
    assert reversed_order[1][1] == 2


@pytest.mark.unit
def test_chunk_bbox_covers_multiple_lines():
    """A chunk spanning several lines yields one tight rect PER LINE, not a single
    estimated-height box (the #404 pymupdf-path geometry fix)."""
    doc = pymupdf.open()
    page = doc.new_page(width=595, height=842)
    lines = ["Alpha beta gamma delta", "epsilon zeta eta theta", "iota kappa lambda mu"]
    for i, ln in enumerate(lines):
        page.insert_text((50, 100 + i * 30), ln)
    pdf_bytes = doc.tobytes()
    doc.close()

    body = " ".join(lines)
    boundaries = [{"page": 1, "start_offset": 0, "end_offset": len(body)}]
    chunks = [(0, 0, len(body), 1, body)]

    results = PDFHighlighter.compute_chunk_bboxes_batch(
        pdf_bytes=pdf_bytes, chunks=chunks, page_boundaries=boundaries, full_text=body
    )
    rects, page_num = results[0]
    assert page_num == 1
    # one rect per text line (3), vertically separated, each valid + normalized
    assert len(rects) >= 3
    y0s = sorted(r[1] for r in rects)
    assert y0s[0] < y0s[-1]
    for r in rects:
        assert 0.0 <= r[0] < r[2] <= 1.0
        assert 0.0 <= r[1] < r[3] <= 1.0


@pytest.mark.unit
def test_chunk_bbox_tolerates_space_fused_tokens():
    """Markdown fuses words across breaks (``issueof``) that the text layer keeps
    split; word-overlap matching still locates the chunk where the legacy exact
    phrase search dropped it (#404)."""
    doc = pymupdf.open()
    page = doc.new_page(width=595, height=842)
    page.insert_text((50, 100), "the issue of safety here today")
    pdf_bytes = doc.tobytes()
    doc.close()

    body = "the issueof safety here"  # 'issueof' fused, as markdown often renders it
    boundaries = [{"page": 1, "start_offset": 0, "end_offset": len(body)}]
    chunks = [(0, 0, len(body), 1, body)]

    results = PDFHighlighter.compute_chunk_bboxes_batch(
        pdf_bytes=pdf_bytes, chunks=chunks, page_boundaries=boundaries, full_text=body
    )
    assert 0 in results  # located despite the fused token
    rects, _ = results[0]
    assert len(rects) >= 1


@pytest.mark.unit
def test_find_chunk_bbox_returns_single_union_box():
    """The legacy PNG-overlay path's ``_find_chunk_bbox`` collapses the per-line
    rects to one union box spanning all matched lines (#404)."""
    spacing = 30
    doc = pymupdf.open()
    page = doc.new_page(width=595, height=842)
    lines = ["Alpha beta gamma", "delta epsilon zeta", "eta theta iota"]
    for i, ln in enumerate(lines):
        page.insert_text((50, 100 + i * spacing), ln)
    union = PDFHighlighter._find_chunk_bbox(page, " ".join(lines))
    doc.close()

    assert union is not None
    x0, y0, x1, y1 = union
    assert x0 < x1 and y0 < y1
    # Union spans all lines: taller than the first→last baseline gap.
    assert (y1 - y0) > spacing * (len(lines) - 1)


# --- Per-page word cache (compute_chunk_bboxes_batch reuses each page's words
# across all of its chunks -> O(pages), not O(chunks)) -----------------------


@pytest.mark.unit
def test_page_words_extracted_once_per_page_not_per_chunk(mocker):
    """``_page_flat_tokens`` runs once per distinct page, not once per chunk."""
    pages = [
        "alpha beta gamma delta epsilon zeta eta theta iota kappa lambda mu "
        "nu xi omicron pi rho sigma tau upsilon phi chi psi omega one two three.",
        "red orange yellow green blue indigo violet black white gray brown "
        "cyan magenta teal navy olive maroon silver gold coral salmon plum.",
    ]
    pdf_bytes = _make_pdf(pages)
    boundaries, full_text = _page_boundaries(pages)
    l1 = len(pages[0])
    l2 = len(pages[1])

    # 3 chunks fully inside page 1, 2 chunks fully inside page 2.
    chunks = [
        (0, 0, l1 // 3, 1, full_text[0 : l1 // 3]),
        (1, l1 // 3, 2 * l1 // 3, 1, full_text[l1 // 3 : 2 * l1 // 3]),
        (2, 2 * l1 // 3, l1, 1, full_text[2 * l1 // 3 : l1]),
        (3, l1, l1 + l2 // 2, 2, full_text[l1 : l1 + l2 // 2]),
        (4, l1 + l2 // 2, l1 + l2, 2, full_text[l1 + l2 // 2 : l1 + l2]),
    ]

    spy = mocker.spy(PDFHighlighter, "_page_flat_tokens")

    PDFHighlighter.compute_chunk_bboxes_batch(
        pdf_bytes=pdf_bytes,
        chunks=chunks,
        page_boundaries=boundaries,
        full_text=full_text,
    )

    # 5 chunks across 2 pages -> extraction runs twice (once per page), not 5x.
    assert spy.call_count == 2


@pytest.mark.unit
def test_flat_cache_yields_identical_rects_to_recompute():
    """Passing a precomputed flat list matches recomputing it per call."""
    pdf_bytes = _make_pdf(
        [
            "The quick brown fox jumps over the lazy dog near the river bank "
            "while the sun sets slowly behind the distant rolling green hills.",
        ]
    )
    doc = pymupdf.open(stream=pdf_bytes, filetype="pdf")
    try:
        page = doc[0]
        flat = PDFHighlighter._page_flat_tokens(page)
        for chunk_text in (
            "quick brown fox jumps over the lazy dog",
            "sun sets slowly behind the distant rolling green hills",
            "nonexistent words that will not match anything here",
        ):
            with_flat = PDFHighlighter._find_chunk_line_rects(
                page, chunk_text, flat=flat
            )
            recomputed = PDFHighlighter._find_chunk_line_rects(page, chunk_text)
            assert with_flat == recomputed
    finally:
        doc.close()


@pytest.mark.unit
def test_empty_page_flat_tokens_is_cached_and_reused(mocker):
    """A word-less page extracts once and reuses the empty result across chunks."""
    pages = ["   "]  # whitespace-only page -> empty word list
    pdf_bytes = _make_pdf(pages)
    boundaries, full_text = _page_boundaries(pages)
    l1 = len(pages[0])
    chunks = [
        (0, 0, l1 // 2, 1, full_text[0 : l1 // 2]),
        (1, l1 // 2, l1, 1, full_text[l1 // 2 : l1]),
    ]

    spy = mocker.spy(PDFHighlighter, "_page_flat_tokens")
    results = PDFHighlighter.compute_chunk_bboxes_batch(
        pdf_bytes=pdf_bytes,
        chunks=chunks,
        page_boundaries=boundaries,
        full_text=full_text,
    )

    # Two chunks, one page: extracted once, empty result cached and reused.
    assert spy.call_count == 1
    assert results == {}


def _many_page_fixture(n_pages: int) -> tuple[bytes, list[dict], str, list[tuple]]:
    """An n-page PDF with one chunk per page, for window-boundary testing."""
    pages = [
        f"Page {i} content about storage synchronisation and indexing behaviour."
        for i in range(1, n_pages + 1)
    ]
    pdf_bytes = _make_pdf(pages)
    boundaries, full_text = _page_boundaries(pages)
    chunks = [
        (i, b["start_offset"], b["end_offset"], b["page"], pages[i])
        for i, b in enumerate(boundaries)
    ]
    return pdf_bytes, boundaries, full_text, chunks


@functools.cache
def _many_page_pdf(n_pages: int) -> tuple[bytes, list[dict], str, list[tuple]]:
    return _many_page_fixture(n_pages)


@st.composite
def windowed_chunks(draw) -> tuple[int, list[int], int]:
    """A page count, the pages carrying a chunk, and a window over those pages:
    dividing their number, leaving a remainder, or larger than it."""
    n_pages = draw(st.integers(1, 13))
    # Any non-empty subset: one page always, each other page in or out. A
    # fixed number of draws per page count, unlike st.sets, so Hypothesis's
    # mutations never outgrow the example and discard it.
    first = draw(st.integers(0, n_pages - 1))
    pages = [p for p in range(n_pages) if draw(st.booleans()) or p == first]
    return n_pages, pages, draw(st.integers(1, len(pages) + 3))


@pytest.mark.unit
@given(windowed_chunks())
@example((12, list(range(12)), 5))  # a remainder
@example((12, list(range(12)), 13))  # larger than the document
def test_windowed_bboxes_identical_to_unwindowed(case):
    """Windowing bounds MuPDF page retention; it must NOT change results.

    MuPDF keeps parsed page objects alive for the lifetime of the Document, so
    a single open across a long document accumulates ~0.154 MB/page (+617 MB
    measured on a real 4003-page file, which OOMKilled the ingest workers).
    Reopening every `page_window` pages fixes that, but only if the output is
    identical -- otherwise it silently moves highlight rectangles. Off-by-one at
    the window boundary is the obvious failure mode.
    """
    n_pages, pages, window = case
    pdf_bytes, boundaries, full_text, chunks = _many_page_pdf(n_pages)

    kwargs = {
        "pdf_bytes": pdf_bytes,
        "chunks": [chunks[p] for p in pages],
        "page_boundaries": boundaries,
        "full_text": full_text,
    }
    unwindowed = PDFHighlighter.compute_chunk_bboxes_batch(**kwargs, page_window=0)
    windowed = PDFHighlighter.compute_chunk_bboxes_batch(**kwargs, page_window=window)

    assert windowed == unwindowed
    # Guard against the degenerate pass where both are empty and "identical".
    assert len(unwindowed) == len(pages)


@pytest.mark.unit
def test_windowing_actually_reopens_the_document(mocker):
    """The document must be REOPENED per window, not just produce equal output.

    Parity alone cannot catch a regression that stops windowing: results would
    still match while memory silently regressed. Assert the open count instead,
    which is the property that bounds retention.
    """
    pdf_bytes, boundaries, full_text, chunks = _many_page_fixture(12)
    spy = mocker.spy(pymupdf, "open")

    PDFHighlighter.compute_chunk_bboxes_batch(
        pdf_bytes=pdf_bytes,
        chunks=chunks,
        page_boundaries=boundaries,
        full_text=full_text,
        page_window=3,
    )

    # 12 pages carrying chunks / window of 3 == 4 opens.
    assert spy.call_count == 4


@pytest.mark.unit
def test_window_zero_opens_document_once(mocker):
    """page_window=0 is the documented escape hatch: one open for the document."""
    pdf_bytes, boundaries, full_text, chunks = _many_page_fixture(12)
    spy = mocker.spy(pymupdf, "open")

    PDFHighlighter.compute_chunk_bboxes_batch(
        pdf_bytes=pdf_bytes,
        chunks=chunks,
        page_boundaries=boundaries,
        full_text=full_text,
        page_window=0,
    )

    assert spy.call_count == 1


@pytest.mark.unit
def test_windowing_only_opens_pages_that_carry_chunks(mocker):
    """Windows count pages WITH chunks, so a sparse document stays cheap.

    A 12-page document with chunks on 2 pages must not cost 12/window opens.
    """
    pdf_bytes, boundaries, full_text, _ = _many_page_fixture(12)
    sparse = [
        (0, boundaries[0]["start_offset"], boundaries[0]["end_offset"], 1, "x"),
        (1, boundaries[11]["start_offset"], boundaries[11]["end_offset"], 12, "x"),
    ]
    spy = mocker.spy(pymupdf, "open")

    PDFHighlighter.compute_chunk_bboxes_batch(
        pdf_bytes=pdf_bytes,
        chunks=sparse,
        page_boundaries=boundaries,
        full_text=full_text,
        page_window=1,
    )

    # Two pages carry chunks, window of 1 -> 2 opens, not 12.
    assert spy.call_count == 2


@pytest.mark.unit
@pytest.mark.parametrize("window", [0, 100])
def test_no_resolvable_pages_returns_empty_without_error(window, caplog):
    """Chunks that match no page must return {} cleanly, at any window setting.

    With windowing disabled the window size is derived from the number of pages
    carrying chunks; if that is zero, computing the window before checking would
    build range(0, 0, 0) -> "arg 3 must not be zero", surfacing as a bogus
    "Error computing chunk bboxes" instead of an honest empty result.
    """
    pdf_bytes, boundaries, full_text, _ = _many_page_fixture(3)
    # Offsets far past every page boundary -> find_chunk_page finds nothing.
    unresolvable = [(0, 10_000, 10_100, None, "nowhere")]

    caplog.set_level(
        logging.ERROR, logger="nextcloud_mcp_server.search.pdf_highlighter"
    )
    results = PDFHighlighter.compute_chunk_bboxes_batch(
        pdf_bytes=pdf_bytes,
        chunks=unresolvable,
        page_boundaries=boundaries,
        full_text=full_text,
        page_window=window,
    )

    assert results == {}
    assert "Error computing chunk bboxes" not in caplog.text


@pytest.mark.unit
def test_compute_chunk_bboxes_from_a_bin_spool_path(tmp_path, caplog):
    """Bbox extraction must read the ingest spool, whose name ends in ``.bin``.

    ``vector.processor`` passes ``pdf_path=source.path()`` -- the spool file, named
    ``nc-ingest-XXXX.bin``. PyMuPDF derives the MuPDF magic from that suffix, so
    without an explicit ``filetype`` there is no handler and the open raises. This
    path swallows every exception (returning ``{}`` after logging), so the failure
    is silent: chunks simply get no bboxes and nothing surfaces as broken.

    The junk prefix is what makes the suffix load-bearing rather than cosmetic --
    it pushes ``%PDF-`` past MuPDF's content-sniffing window, so the type cannot be
    recovered by inspecting the bytes. Mirrors the ingest-side coverage in
    tests/unit/test_pdf_ladder_source.py.
    """
    pages = [
        "Chapter 1: Introduction. Nextcloud is a self-hosted collaboration platform "
        "covering installation, configuration and maintenance topics.",
    ]
    boundaries, full_text = _page_boundaries(pages)
    spool = tmp_path / "nc-ingest-abcd1234.bin"
    spool.write_bytes(b"\0" * (8 * 1024 * 1024) + _make_pdf(pages))

    caplog.set_level(
        logging.ERROR, logger="nextcloud_mcp_server.search.pdf_highlighter"
    )
    results = PDFHighlighter.compute_chunk_bboxes_batch(
        pdf_bytes=None,
        chunks=[(0, 0, len(pages[0]), 1, pages[0])],
        page_boundaries=boundaries,
        full_text=full_text,
        pdf_path=spool,
    )

    assert "Error computing chunk bboxes" not in caplog.text
    assert set(results) == {0}
    rects, page = results[0]
    assert page == 1
    assert len(rects) >= 1


# --- Rotated pages (Deck card #1598) ------------------------------------------
#
# ``get_text("words")`` reports unrotated page coordinates, while ``page.rect`` and
# the viewers that draw ``chunk_bbox`` work in displayed (rotated) space. The stored
# boxes must be mapped through ``page.rotation_matrix`` before normalisation.

_ROT_TEXT = "Invented sample line for rotation"


def _make_rotated_pdf(rotation: int, cropbox: pymupdf.Rect | None = None) -> bytes:
    """One A4 page with ``_ROT_TEXT`` near the unrotated top-left, then rotated."""
    doc = pymupdf.open()
    page = doc.new_page(width=595, height=842)
    if cropbox is not None:
        page.set_cropbox(cropbox)
    page.insert_text((50, 100), _ROT_TEXT)
    page.set_rotation(rotation)
    pdf_bytes = doc.tobytes()
    doc.close()
    return pdf_bytes


def _rotated_bbox(pdf_bytes: bytes) -> list[tuple[float, float, float, float]]:
    boundaries, full_text = _page_boundaries([_ROT_TEXT])
    results = PDFHighlighter.compute_chunk_bboxes_batch(
        pdf_bytes=pdf_bytes,
        chunks=[(0, 0, len(_ROT_TEXT), 1, _ROT_TEXT)],
        page_boundaries=boundaries,
        full_text=full_text,
    )
    assert 0 in results, "chunk on the rotated page was not located"
    bboxes, page_num = results[0]
    assert page_num == 1
    return bboxes


def _expected_displayed_bbox(pdf_bytes: bytes) -> tuple[float, float, float, float]:
    """Union of the page's word rects, mapped to displayed space and normalised."""
    with pymupdf.open(stream=pdf_bytes, filetype="pdf") as doc:
        page = doc[0]
        union = pymupdf.Rect()
        for w in page.get_text("words"):
            union |= pymupdf.Rect(w[:4])
        shown = union * page.rotation_matrix
        width, height = page.rect.width, page.rect.height
        return (
            shown.x0 / width,
            shown.y0 / height,
            shown.x1 / width,
            shown.y1 / height,
        )


def _assert_normalised(bboxes: list[tuple[float, float, float, float]]) -> None:
    assert bboxes
    for x0, y0, x1, y1 in bboxes:
        assert x0 < x1
        assert y0 < y1
        for v in (x0, y0, x1, y1):
            assert 0.0 <= v <= 1.0


@pytest.mark.unit
@pytest.mark.parametrize("rotation", [0, 90, 180, 270])
def test_chunk_bbox_is_in_displayed_space_on_rotated_pages(rotation: int):
    """The stored box covers where the text is shown, at every page rotation."""
    pdf_bytes = _make_rotated_pdf(rotation)
    bboxes = _rotated_bbox(pdf_bytes)
    _assert_normalised(bboxes)
    assert len(bboxes) == 1  # one text line -> one rect

    x0, y0, x1, y1 = bboxes[0]
    assert (x0, y0, x1, y1) == pytest.approx(
        _expected_displayed_bbox(pdf_bytes), abs=1e-3
    )

    # Independent check: text near the unrotated top-left of the page is shown...
    if rotation == 0:  # ...at the top-left
        assert x1 < 0.5
        assert y0 < 0.5
    elif rotation == 90:  # ...at the top-right
        assert x0 > 0.5
        assert y0 < 0.5
    elif rotation == 180:  # ...at the bottom-right
        assert x0 > 0.5
        assert y0 > 0.5
    else:  # 270: ...at the bottom-left
        assert x1 < 0.5
        assert y0 > 0.5


@pytest.mark.unit
def test_chunk_bbox_on_cropped_page_rotated_90():
    """A cropbox offset from the mediabox, rotated 90, still lands on the text."""
    pdf_bytes = _make_rotated_pdf(90, cropbox=pymupdf.Rect(40, 60, 440, 660))
    bboxes = _rotated_bbox(pdf_bytes)
    _assert_normalised(bboxes)
    assert len(bboxes) == 1

    x0, y0, x1, y1 = bboxes[0]
    assert (x0, y0, x1, y1) == pytest.approx(
        _expected_displayed_bbox(pdf_bytes), abs=1e-3
    )
    # Displayed page is 600 wide x 400 high; text near the cropbox's unrotated
    # top-left is shown near the displayed top-right.
    with pymupdf.open(stream=pdf_bytes, filetype="pdf") as doc:
        assert doc[0].rect.width == pytest.approx(600)
        assert doc[0].rect.height == pytest.approx(400)
    assert x0 > 0.5
    assert y0 < 0.5
