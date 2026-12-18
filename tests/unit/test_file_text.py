"""Reading a file's text straight from Nextcloud, without the index."""

import contextlib

import pymupdf
import pytest

from nextcloud_mcp_server.document_source import SpooledDocumentSource
from nextcloud_mcp_server.utils import file_text

pytestmark = pytest.mark.unit


def _pdf(path, pages: int) -> None:
    with pymupdf.open() as doc:
        for n in range(1, pages + 1):
            doc.new_page().insert_text((72, 72), f"This is the text of page {n}.")
        doc.save(path)


@pytest.fixture
def spooled(monkeypatch, tmp_path):
    """Make ``spooled_document`` serve a local file of the given type."""

    def serve(content_type: str):
        path = tmp_path / "in.bin"

        @contextlib.asynccontextmanager
        async def fake(nc, name, **kw):
            yield SpooledDocumentSource(
                spool_path=path, content_type=content_type, filename=name, etag="e"
            )

        monkeypatch.setattr(file_text, "spooled_document", fake)
        return path

    return serve


async def _read(**kw):
    return await file_text.read_file_text(object(), "/f", **kw)  # type: ignore[arg-type]


async def test_a_short_pdf_is_not_sliced(spooled, monkeypatch):
    _pdf(spooled("application/pdf"), 2)

    async def slice_pdf(*a, **kw):
        raise AssertionError("a process per short file takes seconds each")

    monkeypatch.setattr(file_text, "slice_pdf_pages", slice_pdf)
    got = await _read()
    assert "page 2" in got.text
    assert got.etag == "e"


async def test_only_the_first_pages_of_a_long_pdf_are_read(spooled):
    _pdf(spooled("application/pdf"), 4)
    got = await _read(max_pages=2)
    assert "page 2" in got.text
    assert "page 3" not in got.text


async def test_a_long_pdf_with_good_text_needs_no_process(spooled, monkeypatch):
    with pymupdf.open() as doc:
        for n in range(1, 5):
            page = doc.new_page()
            for line in range(20):
                page.insert_text((72, 72 + line * 20), f"Page {n} has readable text.")
        doc.save(spooled("application/pdf"))

    async def slice_pdf(*a, **kw):
        raise AssertionError("a process per long file takes seconds each")

    monkeypatch.setattr(file_text, "slice_pdf_pages", slice_pdf)
    got = await _read(max_pages=2)
    assert "Page 2" in got.text
    assert "Page 3" not in got.text


async def test_a_long_pdf_without_a_text_layer_goes_to_the_full_pipeline(
    spooled, monkeypatch
):
    with pymupdf.open() as doc:
        for _ in range(4):
            doc.new_page()
        doc.save(spooled("application/pdf"))
    sliced = []
    real = file_text.slice_pdf_pages

    async def slice_pdf(*a, **kw):
        sliced.append(a[2:4])
        return await real(*a, **kw)

    monkeypatch.setattr(file_text, "slice_pdf_pages", slice_pdf)
    await _read(max_pages=2)
    assert sliced == [(1, 2)]


@pytest.mark.parametrize("content", [b"", b"not a pdf"])
async def test_a_broken_pdf_is_a_note_not_an_error(spooled, content):
    spooled("application/pdf").write_bytes(content)
    got = await _read()
    assert (got.text, got.note) == ("", "the PDF could not be opened")


async def test_text_is_read_as_is_and_unknown_types_say_so(spooled):
    spooled("text/plain; charset=utf-8").write_bytes("caf\u00e9 \u20ac5".encode())
    assert (await _read()).text == "café €5"
    spooled("application/x-bin").write_bytes(b"\0\1")
    assert "application/x-bin" in (await _read()).note
