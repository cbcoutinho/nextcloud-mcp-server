"""Unit tests for SAR export archives (ADR-040). Synthetic names only."""

import io
import json
import re
import zipfile

import anyio
import httpx2
import pymupdf
import pytest
from hypothesis import event, example, given
from hypothesis import strategies as st
from nextcloud_mcp_sar import export as sar_export
from nextcloud_mcp_sar.models import (
    SarExportStatus,
    SarItem,
)
from nextcloud_mcp_sar.ner import NerError

from nextcloud_mcp_server.vector.oauth_sync import NotProvisionedError

pytestmark = pytest.mark.unit

NAMES = ("Jane Doe", "Karen Smith", "Tom Brown")
ADDRESSES = ("14 Mill Lane", "3 Oak Road")


class FakeNer:
    """Detects the synthetic NAMES, like tests/fixtures/ner_stub.py."""

    def __init__(self, fail: bool = False) -> None:
        self.fail = fail

    async def detect(
        self, texts: list[str], labels: tuple[str, ...] = ("person",)
    ) -> list[set[tuple[str, str]]]:
        if self.fail:
            raise NerError("down")
        return [
            {("person", n) for n in NAMES if n in t}
            | {("address", a) for a in ADDRESSES if a in t and "address" in labels}
            for t in texts
        ]


def _http_error(status: int) -> httpx2.HTTPStatusError:
    request = httpx2.Request("PUT", "http://nc/remote.php/dav/files/dpo/x")
    return httpx2.HTTPStatusError(
        str(status), request=request, response=httpx2.Response(status, request=request)
    )


class FakeWebDAV:
    def __init__(self, existing: set[str] = frozenset()) -> None:
        self.files: dict[str, bytes] = {}
        self.existing = set(existing)
        self.fail_writes_with: int | None = None
        # file id -> (bytes, content type) of an original in Nextcloud
        self.originals: dict[str, tuple[bytes, str]] = {}

    async def find_files_by_ids(self, file_ids):
        return [
            {
                "file_id": i,
                "path": f"/private/{i}",
                "content_type": self.originals[str(i)][1],
                "size": len(self.originals[str(i)][0]),
            }
            for i in file_ids
            if str(i) in self.originals
        ]

    async def stream_to_file(self, path, dest, *, max_bytes=None, expected_type=None):
        data = self.originals[path.rsplit("/", 1)[1]][0]
        dest.write_bytes(data)
        return len(data), "application/pdf", "e"

    async def write_file(self, path, content, content_type=None, if_match=None):
        if self.fail_writes_with is not None:
            raise _http_error(self.fail_writes_with)
        if if_match is None and (path in self.files or path in self.existing):
            return {"status_code": 412, "message": "exists"}
        self.files[path] = content
        return {"status_code": 201, "etag": "e"}

    async def read_file(self, path):
        if path not in self.files:
            raise _http_error(404)
        return self.files[path], "application/json", "e"


class FakeClient:
    def __init__(self, webdav: FakeWebDAV) -> None:
        self.username = "dpo"
        self.webdav = webdav
        self.closed = False

    async def close(self) -> None:
        self.closed = True


DOCS = {
    "1": (
        "Letter re Karen Smith",
        "Jane Doe met Karen Smith (karen@example.org). Later Smith left. "
        "Jane Doe lives at 3 Oak Road, XK1 1AA.",
    ),
    "2": (
        "Minutes",
        "Tom Brown chaired. Jane Doe, 07700 900111, attended. "
        "Tom Brown, 14 Mill Lane, XA9 8QT.",
    ),
}


@pytest.fixture
def indexed(monkeypatch):
    async def fake_document_text(nc, user_id, item):
        if item.doc_id not in DOCS:
            raise sar_export._ItemError("not in the search index")
        return DOCS[item.doc_id]

    monkeypatch.setattr(sar_export, "document_text", fake_document_text)


def _status(tmp: str = "/Team/SAR") -> SarExportStatus:
    archive, status = sar_export.archive_paths(tmp, "SAR-1")
    return SarExportStatus(
        state="running",
        archive_path=archive,
        status_path=status,
        total=3,
        processed=0,
        failed=0,
        started_at="t",
        updated_at="t",
    )


def _pdf_text(data: bytes) -> str:
    with pymupdf.open(stream=data, filetype="pdf") as doc:
        return "".join(page.get_text() for page in doc)


async def test_run_export_builds_redacted_archive(indexed):
    webdav = FakeWebDAV()
    nc = FakeClient(webdav)
    status = _status()
    items = [
        SarItem(
            doc_type="file",
            doc_id="1",
            reason="Karen Smith's complaint about the subject",
        ),
        SarItem(doc_type="note", doc_id="2", reason="Subject attended"),
        SarItem(doc_type="file", doc_id="99", reason="missing"),
    ]
    await sar_export.run_export(
        nc,
        FakeNer(),
        status,
        "SAR-1",
        keep=["Jane Doe", "07700 900111", "3 Oak Road, XK1 1AA"],
        items=items,
        queries=["Jane Doe", "Karen Smith complaint"],
    )

    assert status.state == "done"
    assert status.processed == 3
    assert status.failed == 1
    assert status.failed_items[0].doc_id == "99"
    saved = json.loads(webdav.files["/Team/SAR/SAR-1.status.json"])
    assert saved["state"] == "done"

    zf = zipfile.ZipFile(io.BytesIO(webdav.files["/Team/SAR/SAR-1.zip"]))
    names = sorted(zf.namelist())
    assert names == [
        "documents/001-Letter-re-[PERSON_1].pdf",
        "documents/002-Minutes.pdf",
        "index.pdf",
        "searches.pdf",
    ]
    everything = " ".join(_pdf_text(zf.read(n)) for n in names)
    for leak in (
        "Karen",
        "Smith",
        "Tom Brown",
        "karen@example.org",
        "Mill Lane",
        "XA9 8QT",
    ):
        assert leak not in everything, leak
    assert "Jane Doe" in everything
    assert "07700 900111" in everything  # the subject's own number is kept
    assert "3 Oak Road, XK1 1AA" in everything  # and their own address
    assert "[EMAIL_1]" in everything
    assert "[ADDRESS_1], [ADDRESS_2]" in everything  # street, then postcode
    # Archive-wide numbering: Karen Smith is PERSON_1 in the title, reason
    # and the query log alike.
    assert "[PERSON_1]'s complaint" in _pdf_text(zf.read("index.pdf"))
    assert "[PERSON_1] complaint" in _pdf_text(zf.read("searches.pdf"))
    index = _pdf_text(zf.read("index.pdf"))
    assert "Not exported: not in the search index" in index


def test_blank_reason_is_left_out(monkeypatch):
    monkeypatch.setattr(sar_export, "_pdf", str.encode)
    assert b"Reason for inclusion" not in sar_export.render_document("L", " ", "b")
    assert b"Reason for inclusion" in sar_export.render_document("L", "why", "b")
    row = {"n": 1, "title": "Letter", "reason": "", "pages": "", "counts": {}}
    failed = {"n": 2, "error": "not in the search index", "pages": "", "counts": {}}
    index = sar_export.render_index("SAR-1", [row, failed])
    assert b"<td>Letter</td>" in index
    assert b"<i></i>" not in index
    assert b"Not exported:</b> not in the search index" in index
    row["reason"] = "why"
    assert b"<i>why</i>" in sar_export.render_index("SAR-1", [row])


async def test_ner_failure_fails_the_export_and_writes_nothing(indexed):
    webdav = FakeWebDAV()
    nc = FakeClient(webdav)
    status = _status()
    await sar_export._run_and_close(
        nc,
        FakeNer(fail=True),
        status,
        "SAR-1",
        ["Jane Doe"],
        [SarItem(doc_type="file", doc_id="1", reason="r")],
        [],
    )
    assert "/Team/SAR/SAR-1.zip" not in webdav.files
    saved = json.loads(webdav.files["/Team/SAR/SAR-1.status.json"])
    assert saved["state"] == "failed"
    assert saved["message"] == "export failed (NerError)"
    assert nc.closed


async def _start(nc, tg, folder="/Team/SAR", on_finish=None):
    return await sar_export.start_export(
        nc=nc,
        ner=FakeNer(),
        task_group=tg,
        output_folder=folder,
        name="SAR-1",
        keep=["Jane Doe"],
        items=[SarItem(doc_type="file", doc_id="1", reason="r")],
        queries=[],
        on_finish=on_finish,
    )


async def test_start_runs_job_in_background_and_calls_on_finish(indexed):
    nc = FakeClient(FakeWebDAV())
    finished = []

    async def on_finish(status):
        assert not nc.closed  # runs before the job closes its client
        finished.append(status.state)

    async with anyio.create_task_group() as tg:
        status = await _start(nc, tg, on_finish=on_finish)
        assert status.state == "running"
    assert "/Team/SAR/SAR-1.zip" in nc.webdav.files
    assert nc.closed
    assert finished == ["done"]
    assert (await sar_export.read_status(nc, status.status_path)).state == "done"


async def test_start_refuses_existing_name(indexed):
    nc = FakeClient(FakeWebDAV(existing={"/Team/SAR/SAR-1.status.json"}))
    async with anyio.create_task_group() as tg:
        with pytest.raises(sar_export.ExportError, match="already exists") as info:
            await _start(nc, tg, folder="Team/SAR/")
    assert info.value.status == 409
    assert not nc.closed  # the caller still owns it


async def test_start_refuses_unwritable_folder(indexed):
    webdav = FakeWebDAV()
    webdav.fail_writes_with = 403
    async with anyio.create_task_group() as tg:
        with pytest.raises(sar_export.ExportError, match="writable") as info:
            await _start(FakeClient(webdav), tg)
    assert info.value.status == 403


async def test_start_without_task_group_is_unavailable():
    with pytest.raises(sar_export.ExportError) as info:
        await _start(FakeClient(FakeWebDAV()), None)
    assert info.value.status == 503


async def test_background_client_needs_provisioning(monkeypatch):
    async def resolve(user_id):
        raise NotProvisionedError("no app password")

    monkeypatch.setattr(sar_export, "resolve_background_client", resolve)
    with pytest.raises(sar_export.ExportError, match="background access") as info:
        await sar_export.background_client("dpo")
    assert info.value.status == 403


async def test_read_status_of_unknown_export_is_404():
    nc = FakeClient(FakeWebDAV())
    with pytest.raises(sar_export.ExportError, match="no export status") as info:
        await sar_export.read_status(nc, "/Team/SAR-9.status.json")
    assert info.value.status == 404


_NAME_START = "ABCXYZabcxyz0189"
_NAME_REST = _NAME_START + "._ -"
_plain_names = (
    st.tuples(st.sampled_from(_NAME_START), st.text(_NAME_REST, max_size=99))
    .map("".join)
    .filter(lambda n: ".." not in n)
)


@st.composite
def archive_names(draw) -> tuple[str, bool]:
    """An archive name and whether it is one plain segment."""
    name = draw(_plain_names)
    kind = draw(
        st.sampled_from(["plain", "empty", "dotdot", "start", "long", "foreign"])
    )
    event(kind)
    at = draw(st.integers(1, len(name)))
    if kind == "empty":
        name = ""
    elif kind == "dotdot":
        name = name[:at] + ".." + name[at:]
    elif kind == "start":  # must start with a letter or digit
        name = draw(st.sampled_from("._ -/")) + name
    elif kind == "long":
        name = name + "x" * (101 - len(name))
    elif kind == "foreign":  # "/", "\\", ":", a newline, ...
        foreign = draw(
            st.characters(codec="utf-8").filter(
                lambda c: not re.fullmatch(r"[A-Za-z0-9._ -]", c)
            )
        )
        name = name[:at] + foreign + name[at:]
    return name, kind == "plain"


@given(archive_names())
@example(("../x", False))
@example(("a/b", False))
@example(("-x", False))
@example(("a..b", False))
def test_archive_name_is_one_plain_segment(case):
    name, plain = case
    if plain:
        assert sar_export.archive_paths("/Team", name) == (
            f"/Team/{name}.zip",
            f"/Team/{name}.status.json",
        )
    else:
        with pytest.raises(sar_export.ExportError):
            sar_export.archive_paths("/Team", name)


_folder_segment = st.text("ab.-_", min_size=1, max_size=4).filter(
    lambda s: s not in (".", "..")
)


@st.composite
def output_folders(draw) -> tuple[str, str | None]:
    """A folder as typed (extra slashes, outer spaces), and its absolute form
    (None: it has a ``.`` or ``..`` segment)."""
    segments = draw(st.lists(_folder_segment, max_size=4))
    expected = "/" + "/".join(segments) if segments else ""
    if draw(st.booleans()):
        event("dot segment")
        segments.insert(
            draw(st.integers(0, len(segments))), draw(st.sampled_from([".", ".."]))
        )
        expected = None
    slashes = st.text("/", min_size=1, max_size=2)
    typed = "".join(s + draw(slashes) for s in segments)
    typed = draw(st.text("/", max_size=2)) + typed[: -1 if typed else None]
    return draw(st.text(" ", max_size=2)) + typed + draw(
        st.text(" ", max_size=2)
    ), expected


@given(output_folders())
@example(("/Team/../Other", None))
@example(("Team/./x", None))
def test_output_folder_is_normalised_and_refuses_dot_segments(case):
    folder, expected = case
    if expected is None:
        with pytest.raises(sar_export.ExportError, match="segments"):
            sar_export.archive_paths(folder, "SAR-1")
    else:
        assert sar_export.archive_paths(folder, "SAR-1")[0] == f"{expected}/SAR-1.zip"


def test_archive_paths_normalise_folder():
    assert sar_export.archive_paths("/", "SAR") == ("/SAR.zip", "/SAR.status.json")
    assert sar_export.archive_paths(" Team/SAR/ ", "SAR 1") == (
        "/Team/SAR/SAR 1.zip",
        "/Team/SAR/SAR 1.status.json",
    )


def test_stitch_drops_overlap_and_marks_gaps():
    chunks = [(10, "klmno"), (0, "abcdefghij"), (8, "ijklm"), (20, "uvw")]
    assert sar_export.stitch(chunks) == "abcdefghijklmno\nuvw"


_MAX_RUNS = 4
_MAX_CUTS = 4


@st.composite
def chunked_documents(draw):
    """``(chunks in any order, the text stitch must rebuild)``.

    The document is runs of text separated by gaps no chunk covers. Each run is
    cut into chunks that may overlap the previous one (the chunker's repeated
    tail) without starting before it. Rebuilt, the runs join with line breaks.

    Every run slot draws the same values whether it is used or not, and the
    order is a permutation of every chunk slot, so the number of draws is
    fixed: Hypothesis's mutations never outgrow the example and discard it.
    """
    n_runs = draw(st.integers(1, _MAX_RUNS))
    slots = []  # (run, cuts, overlaps, gap) per run slot
    for _ in range(_MAX_RUNS):
        run = draw(st.text(min_size=1, max_size=20))
        n_cuts = draw(st.integers(0, _MAX_CUTS))
        cut_at = [draw(st.integers(0, len(run))) for _ in range(_MAX_CUTS)]
        overlaps = [draw(st.integers(0, 20)) for _ in range(_MAX_CUTS + 1)]
        slots.append((run, set(cut_at[:n_cuts]), overlaps, draw(st.integers(1, 5))))
    order = draw(st.permutations(range(_MAX_RUNS * (_MAX_CUTS + 1))))

    runs = [run for run, *_ in slots[:n_runs]]
    chunks: list[tuple[int, tuple[int, str]]] = []  # (slot in order, chunk)
    offset = 0
    for r, (run, cut_at, overlaps, gap) in enumerate(slots[:n_runs]):
        bounds = [0, *sorted(cut_at - {0, len(run)}), len(run)]
        prev_start = 0
        for i in range(len(bounds) - 1):
            # Any overlap from none back to the previous chunk's start.
            start = bounds[i] - overlaps[i] % (bounds[i] - prev_start + 1)
            chunk = (offset + start, run[start : bounds[i + 1]])
            chunks.append((order[r * (_MAX_CUTS + 1) + i], chunk))
            prev_start = start
        offset += len(run) + gap
    chunks.sort()
    event(f"overlap: {sum(len(t) for _, (_, t) in chunks) > sum(map(len, runs))}")
    return [chunk for _, chunk in chunks], "\n".join(runs)


@given(chunked_documents())
def test_stitch_rebuilds_the_chunked_text(case):
    chunks, text = case
    assert sar_export.stitch(chunks) == text


def test_item_page_range_validation():
    with pytest.raises(ValueError):
        SarItem(doc_type="file", doc_id="1", reason="r", page_start=5, page_end=2)
    assert SarItem(doc_type="file", doc_id=7, reason="r").doc_id == "7"


def _chunk(i, start, text, page):
    return {
        "title": "Scan",
        "excerpt": text,
        "chunk_index": i,
        "chunk_start_offset": start,
        "page_number": page,
    }


class FakeIndex:
    """``indexed_chunks``: the document's chunks, one per index, unordered."""

    def __init__(self, chunks):
        self.chunks = chunks
        self.calls = []

    async def __call__(self, user_id, owners, doc_id, doc_type, fields):
        self.calls.append((user_id, owners, doc_id, doc_type))
        return list(self.chunks)


@pytest.fixture
def index(monkeypatch):
    fake = FakeIndex(
        [
            _chunk(2, 28, "page three", 3),
            _chunk(0, 0, "page one text", 1),
            _chunk(1, 14, "page two text", 2),
        ]
    )

    async def list_accessible_owners(sharing, user_id):
        return [user_id, "owner"]

    monkeypatch.setattr(sar_export, "indexed_chunks", fake)
    monkeypatch.setattr(sar_export, "list_accessible_owners", list_accessible_owners)
    return fake


class FakeAccessWebDAV:
    def __init__(self, accessible: bool) -> None:
        self.accessible = accessible

    async def file_accessible_by_id(self, file_id):
        return self.accessible


class FakeReader:
    def __init__(self, accessible=True):
        self.webdav = FakeAccessWebDAV(accessible)
        self.sharing = object()


async def test_document_text_reassembles_all_pages(index):
    title, text = await sar_export.document_text(
        FakeReader(), "dpo", SarItem(doc_type="file", doc_id="5", reason="r")
    )
    assert title == "Scan"
    assert text == "page one text\npage two text\npage three"
    # A file the user can open: the lookup widens to the owners sharing it.
    assert index.calls == [("dpo", ["dpo", "owner"], "5", "file")]


async def test_document_text_honours_page_range(index):
    _, text = await sar_export.document_text(
        FakeReader(),
        "dpo",
        SarItem(doc_type="file", doc_id="5", reason="r", page_start=2, page_end=2),
    )
    assert text == "page two text"
    item = SarItem(doc_type="file", doc_id="5", reason="r", page_start=9)
    with pytest.raises(sar_export._ItemError, match="requested pages"):
        await sar_export.document_text(FakeReader(), "dpo", item)


async def test_document_text_refuses_inaccessible_file(index):
    item = SarItem(doc_type="file", doc_id="5", reason="r")
    with pytest.raises(sar_export._ItemError, match="not accessible"):
        await sar_export.document_text(FakeReader(accessible=False), "dpo", item)
    assert index.calls == []  # refused before touching the index


@pytest.mark.parametrize("doc_type", ["file", "collective_page"])
async def test_document_text_refuses_a_document_the_tag_policy_hides(
    index, monkeypatch, doc_type
):
    async def withholds(nc, user_id, kind, doc_id):
        return (user_id, kind, doc_id) == ("dpo", doc_type, "5")

    monkeypatch.setattr(sar_export, "tag_policy_withholds", withholds)
    item = SarItem(doc_type=doc_type, doc_id="5", reason="r")
    with pytest.raises(sar_export._ItemError, match="not accessible"):
        await sar_export.document_text(FakeReader(), "dpo", item)
    assert index.calls == []


# --- Original layout (ADR-040 v2) --------------------------------------------

LETTER_LINES = [
    "Jane Doe met Karen Smith on Monday.",
    "Karen Smith wrote to karen@example.org later.",
    "Nothing else of note happened here at all.",
]


def _text_pdf(pages: list[list[str]], fontsize: float = 11) -> bytes:
    with pymupdf.open() as doc:
        for lines in pages:
            page = doc.new_page()
            for i, line in enumerate(lines):
                page.insert_text((72, 72 + 18 * i), line, fontsize=fontsize)
        doc.set_metadata({"author": "Karen Smith"})
        return doc.tobytes()


def _image_pdf() -> bytes:
    pix = pymupdf.Pixmap(pymupdf.csRGB, pymupdf.IRect(0, 0, 50, 50), False)
    pix.set_rect(pix.irect, (200, 200, 200))
    with pymupdf.open() as doc:
        page = doc.new_page()
        page.insert_image(page.rect, pixmap=pix)
        return doc.tobytes()


@pytest.fixture
def originals(monkeypatch):
    """Index text for ids 1-9 and a FakeWebDAV to put originals in."""
    index_text = {
        str(i): (f"Doc {i}", "Jane Doe met Karen Smith. Tom Brown chaired.")
        for i in range(1, 10)
    }

    async def fake_document_text(nc, user_id, item):
        return index_text[item.doc_id]

    monkeypatch.setattr(sar_export, "document_text", fake_document_text)
    return FakeWebDAV()


async def _export(webdav, items, keep=("Jane Doe",)):
    status = _status()
    status.total = len(items)
    await sar_export.run_export(
        FakeClient(webdav), FakeNer(), status, "SAR-1", list(keep), items, []
    )
    zf = zipfile.ZipFile(io.BytesIO(webdav.files["/Team/SAR/SAR-1.zip"]))
    docs = sorted(n for n in zf.namelist() if n.startswith("documents/"))
    return status, zf, [zf.read(n) for n in docs]


def _file(doc_id: str, **pages) -> SarItem:
    return SarItem(doc_type="file", doc_id=doc_id, reason="r", **pages)


def _page_count(data: bytes) -> int:
    with pymupdf.open(stream=data, filetype="pdf") as doc:
        return doc.page_count


async def test_text_pdf_is_exported_as_the_redacted_original(originals):
    pdf = _text_pdf([LETTER_LINES, ["Page two mentions Tom Brown again today."]])
    originals.originals["1"] = (pdf, "application/pdf")
    status, zf, (exported, note) = await _export(
        originals, [_file("1"), SarItem(doc_type="note", doc_id="2", reason="r")]
    )
    text = _pdf_text(exported)
    assert _page_count(exported) == 2
    assert "Karen" not in text and "Tom Brown" not in text
    assert "karen@example.org" not in text
    assert "Jane Doe" in text  # the subject is kept
    # Plain black boxes: no placeholder is printed on them.
    assert "[PERSON_" not in text and "[EMAIL_" not in text
    assert "Nothing else of note" in text  # layout kept: untouched lines stay
    with pymupdf.open(stream=exported, filetype="pdf") as doc:
        assert not doc.metadata.get("author")
    assert "Reason for inclusion" in _pdf_text(note)  # the note is a text render
    index = _pdf_text(zf.read("index.pdf"))
    assert "Original layout" in index and "Text" in index
    assert status.rendering is not None
    assert (status.rendering.original_layout, status.rendering.text) == (1, 1)
    assert status.rendering.original_layout + status.rendering.text == (
        status.processed - status.failed
    )
    saved = json.loads(originals.files["/Team/SAR/SAR-1.status.json"])
    assert saved["rendering"] == {"original_layout": 1, "text": 1}


async def test_scans_non_pdfs_and_oversized_files_are_text_renders(
    originals, monkeypatch
):
    originals.originals["1"] = (_image_pdf(), "application/pdf")
    originals.originals["2"] = (b"Karen Smith", "text/plain")
    originals.originals["3"] = (_text_pdf([LETTER_LINES]), "application/pdf")
    monkeypatch.setattr(sar_export, "MAX_ORIGINAL_BYTES", 100)
    status, _, exported = await _export(
        originals, [_file("1"), _file("2"), _file("3"), _file("4")]
    )
    assert status.rendering is not None
    assert (status.rendering.original_layout, status.rendering.text) == (0, 4)
    for data in exported:
        text = _pdf_text(data)
        assert "Reason for inclusion" in text
        assert "Karen" not in text and "[PERSON_" in text


async def test_a_residual_hit_falls_back_to_text(originals, monkeypatch):
    from nextcloud_mcp_sar.redaction import pdf as redaction_pdf

    originals.originals["1"] = (_text_pdf([LETTER_LINES]), "application/pdf")
    # The redacted copy still reads "Karen Smith", as if every box missed.
    monkeypatch.setattr(redaction_pdf, "redact", lambda pdf, regions, **kw: pdf)
    status, zf, (exported,) = await _export(originals, [_file("1")])
    text = _pdf_text(exported)
    assert "Reason for inclusion" in text and "Karen" not in text
    assert "[PERSON_1]" in text  # same numbering as the attempt
    index = _pdf_text(zf.read("index.pdf"))
    assert "fallback: text remained after redaction" in " ".join(index.split())
    assert status.rendering is not None and status.rendering.text == 1


async def test_an_unlocatable_hit_falls_back_to_text(originals, monkeypatch):
    from nextcloud_mcp_sar.redaction import pdf as redaction_pdf

    originals.originals["1"] = (_text_pdf([LETTER_LINES]), "application/pdf")
    monkeypatch.setattr(redaction_pdf, "find_text", lambda pdf, needles: [])
    status, zf, (exported,) = await _export(originals, [_file("1")])
    assert "Karen" not in _pdf_text(exported)
    index = " ".join(_pdf_text(zf.read("index.pdf")).split())
    assert "could not be located" in index
    assert status.rendering is not None and status.rendering.original_layout == 0


async def test_a_pymupdf_error_falls_back_for_that_document_only(
    originals, monkeypatch
):
    from nextcloud_mcp_sar.redaction import pdf as redaction_pdf

    def broken(pdf, regions, **kw):
        raise RuntimeError("mupdf")

    originals.originals["1"] = (_text_pdf([LETTER_LINES]), "application/pdf")
    monkeypatch.setattr(redaction_pdf, "redact", broken)
    status, _, (exported, _) = await _export(originals, [_file("1"), _file("2")])
    assert status.state == "done"
    assert "Karen" not in _pdf_text(exported)
    assert status.rendering is not None and status.rendering.text == 2


async def test_a_page_range_exports_only_those_pages_of_the_original(originals):
    pages = [
        ["Page one is about Tom Brown and others."],
        ["Page two is about Karen Smith alone here."],
        ["Page three is about Tom Brown once more."],
    ]
    originals.originals["1"] = (_text_pdf(pages), "application/pdf")
    status, _, (exported,) = await _export(
        originals, [_file("1", page_start=2, page_end=2)]
    )
    text = _pdf_text(exported)
    assert _page_count(exported) == 1
    assert "Page two" in text and "Page one" not in text and "Page three" not in text
    assert "Karen" not in text and "[PERSON_" not in text
    assert status.rendering is not None and status.rendering.original_layout == 1


async def test_a_name_in_small_print_is_boxed(originals):
    pdf = _text_pdf([["Seen by Karen Smith and Jane Doe on the day."]], fontsize=3)
    originals.originals["1"] = (pdf, "application/pdf")
    status, _, (exported,) = await _export(originals, [_file("1")])
    text = _pdf_text(exported)
    assert "Karen" not in text and "Smith" not in text
    assert "Jane Doe" in text
    assert status.rendering is not None and status.rendering.original_layout == 1


def _pdf_with_hidden_names() -> bytes:
    """A text PDF that also names someone in a note, a form field, a bookmark,
    a mailto link, a page label, document JavaScript, a layer name and a page
    XMP stream."""
    with pymupdf.open() as doc:
        page = doc.new_page()
        for i, line in enumerate(LETTER_LINES):
            page.insert_text((72, 72 + 18 * i), line, fontsize=11)
        page.add_text_annot((400, 72), "Ask Karen Smith about this")
        page.add_freetext_annot(pymupdf.Rect(300, 600, 500, 640), "Karen Smith")
        field = pymupdf.Widget()
        field.field_type = pymupdf.PDF_WIDGET_TYPE_TEXT
        field.field_name = "contact"
        field.field_value = "Karen Smith"
        field.rect = pymupdf.Rect(72, 300, 300, 330)
        page.add_widget(field)
        page.insert_link(
            {
                "kind": pymupdf.LINK_URI,
                "from": pymupdf.Rect(72, 400, 300, 420),
                "uri": "mailto:karen.smith@example.org",
            }
        )
        doc.set_toc([[1, "Letter from Karen Smith", 1]])
        doc.set_page_labels([{"startpage": 0, "prefix": "Karen-", "style": "D"}])
        catalog = doc.pdf_catalog()
        js = doc.get_new_xref()
        doc.update_object(js, "<< /S /JavaScript /JS (app.alert('Karen Smith')) >>")
        doc.xref_set_key(catalog, "OpenAction", f"{js} 0 R")
        # A layer named after someone, and a page-level XMP stream.
        ocg = doc.add_ocg("Notes by Karen Smith")
        page.insert_text((72, 500), "On a layer", fontsize=11, oc=ocg)
        xmp = doc.get_new_xref()
        doc.update_object(xmp, "<< /Type /Metadata /Subtype /XML >>")
        doc.update_stream(xmp, b"<x:xmpmeta><dc:creator>Karen Smith</dc:creator>")
        doc.xref_set_key(page.xref, "Metadata", f"{xmp} 0 R")
        return doc.tobytes()


def _every_pdf_object(data: bytes) -> str:
    """Every object and decompressed stream in ``data``, as text."""
    parts = []
    with pymupdf.open(stream=data, filetype="pdf") as doc:
        for xref in range(1, doc.xref_length()):
            parts.append(doc.xref_object(xref))
            if doc.xref_is_stream(xref):
                parts.append((doc.xref_stream(xref) or b"").decode("latin-1"))
    return "\n".join(parts)


async def test_names_outside_the_page_text_are_stripped_from_the_original(
    originals,
):
    pdf = _pdf_with_hidden_names()
    assert "Karen" in _every_pdf_object(pdf)  # the fixture does carry them
    originals.originals["1"] = (pdf, "application/pdf")
    status, _, (exported,) = await _export(originals, [_file("1")])
    assert status.rendering is not None and status.rendering.original_layout == 1
    assert "Karen" not in _every_pdf_object(exported)
    assert "karen" not in _every_pdf_object(exported)
    # Independent of ``hidden_content``: the saved file's raw bytes carry no
    # name, and every hidden-content key left in a catalog or page dictionary
    # is null, which the PDF spec treats as absent (ISO 32000 7.3.7).
    assert b"Karen" not in exported and b"karen" not in exported
    for key in (
        b"/Annots",
        b"/AcroForm",
        b"/Outlines",
        b"/OpenAction",
        b"/Names",
        b"/OCProperties",
        b"/Metadata",
    ):
        assert re.findall(re.escape(key) + rb"(?!\s*null\b)", exported) == [], key
    assert b"/JS" not in exported and b"/JavaScript" not in exported
    with pymupdf.open(stream=exported, filetype="pdf") as doc:
        assert doc.get_toc() == []
        page = doc[0]
        assert page.first_annot is None and page.first_widget is None
        assert page.get_links() == []
        assert not doc.is_form_pdf
    assert "Karen" not in _pdf_text(exported)


async def test_a_failed_item_drops_its_spooled_original_at_once(originals, monkeypatch):
    real_spool, real_write = sar_export.spool_original, sar_export._write_status
    spooled = []

    async def spool_then_fail(nc, doc, dest):
        await real_spool(nc, doc, dest)
        assert dest.exists()
        spooled.append(dest)
        raise sar_export._ItemError("gone")

    async def write_status(nc, status):
        # Written right after each item in pass 1: the spool file is gone by
        # then, not left until the export's temp dir closes.
        assert not any(p.exists() for p in spooled)
        await real_write(nc, status)

    monkeypatch.setattr(sar_export, "spool_original", spool_then_fail)
    monkeypatch.setattr(sar_export, "_write_status", write_status)
    originals.originals["1"] = (_text_pdf([LETTER_LINES]), "application/pdf")
    status, _, exported = await _export(originals, [_file("1")])
    assert spooled and exported == [] and status.failed == 1


async def test_a_name_in_actual_text_does_not_survive(originals):
    # MuPDF reads /ActualText as the page text, so NER, staging and the
    # residual check all see the name (test_redaction_pdf pins that).
    with pymupdf.open() as doc:
        page = doc.new_page()
        for i, line in enumerate(LETTER_LINES[2:] + ["Signed:"]):
            page.insert_text((72, 72 + 18 * i), line, fontsize=11)
        xref = page.get_contents()[0]
        stream = doc.xref_stream(xref)
        doc.update_stream(
            xref,
            stream.replace(
                b"BT", b"/Span <</ActualText (Karen Smith)>> BDC BT", 1
            ).rsplit(b"ET", 1)[0]
            + b"ET EMC\nQ\n",
        )
        pdf = doc.tobytes()
    assert "Karen Smith" in _pdf_text(pdf)
    originals.originals["1"] = (pdf, "application/pdf")
    _, _, (exported,) = await _export(originals, [_file("1")])
    assert "Karen" not in _pdf_text(exported)


async def test_hidden_content_left_after_redaction_falls_back(originals, monkeypatch):
    from nextcloud_mcp_sar.redaction import pdf as redaction_pdf

    originals.originals["1"] = (_text_pdf([LETTER_LINES]), "application/pdf")
    monkeypatch.setattr(redaction_pdf, "hidden_content", lambda pdf: ["annotations"])
    status, zf, (exported,) = await _export(originals, [_file("1")])
    assert "Reason for inclusion" in _pdf_text(exported)
    index = " ".join(_pdf_text(zf.read("index.pdf")).split())
    assert "outside the page text" in index
    assert status.rendering is not None and status.rendering.text == 1


async def test_a_page_with_unmapped_glyphs_is_a_text_render(originals, monkeypatch):
    originals.originals["1"] = (_text_pdf([LETTER_LINES]), "application/pdf")
    real_get_text = pymupdf.Page.get_text
    with monkeypatch.context() as m:
        # U+FFFD: glyphs the text layer cannot map, e.g. a name in a font
        # without a ToUnicode map.
        m.setattr(
            pymupdf.Page,
            "get_text",
            lambda self, *a, **k: real_get_text(self, *a, **k) + "\ufffd" * 3,
        )
        status, zf, (exported,) = await _export(originals, [_file("1")])
    assert status.rendering is not None
    assert (status.rendering.original_layout, status.rendering.text) == (0, 1)
    assert "Reason for inclusion" in _pdf_text(exported)


def _picture_of(text: str) -> pymupdf.Pixmap:
    """A raster image of ``text``: a signature or a scanned stamp."""
    with pymupdf.open() as src:
        page = src.new_page(width=250, height=200)
        page.insert_text((20, 100), text, fontsize=24)
        return page.get_pixmap()


def _no_images_left(data: bytes) -> bool:
    with pymupdf.open(stream=data, filetype="pdf") as doc:
        return not any(
            doc.xref_get_key(x, "Subtype") == ("name", "/Image")
            for x in range(1, doc.xref_length())
        ) and not any(page.get_image_info() for page in doc)


async def test_a_name_in_a_picture_does_not_reach_the_original(originals):
    with pymupdf.open() as doc:
        page = doc.new_page()
        for i, line in enumerate(LETTER_LINES):
            page.insert_text((72, 72 + 18 * i), line, fontsize=11)
        # About 10% of the page: under the scan threshold, so original layout.
        page.insert_image(
            pymupdf.Rect(72, 300, 322, 500), pixmap=_picture_of("Tom Brown")
        )
        pdf = doc.tobytes()
    originals.originals["1"] = (pdf, "application/pdf")
    status, _, (exported,) = await _export(originals, [_file("1")])
    assert status.rendering is not None and status.rendering.original_layout == 1
    assert _no_images_left(exported)
    assert "[IMAGE]" not in _pdf_text(exported)


async def test_every_kind_of_image_placement_is_blanked(originals):
    pix = _picture_of("Tom Brown")
    with pymupdf.open() as src:
        form = src.new_page(width=125, height=100)
        form.insert_image(form.rect, pixmap=pix)
        with pymupdf.open() as doc:
            page = doc.new_page()
            for i, line in enumerate(LETTER_LINES):
                page.insert_text((72, 72 + 18 * i), line, fontsize=11)
            # One image placed twice, once more inside a form XObject.
            page.insert_image(pymupdf.Rect(72, 300, 197, 400), pixmap=pix)
            page.insert_image(pymupdf.Rect(222, 300, 347, 400), pixmap=pix)
            page.show_pdf_page(pymupdf.Rect(72, 450, 197, 550), src, 0)
            # And an inline image.
            page.clean_contents()
            xref = page.get_contents()[0]
            inline = b"\nq 60 0 0 40 400 100 cm BI /W 2 /H 1 /CS /G /BPC 8 ID \x80\x40 EI Q\n"
            doc.update_stream(xref, page.read_contents() + inline)
            pdf = doc.tobytes()
    with pymupdf.open(stream=pdf, filetype="pdf") as doc:
        assert len(doc[0].get_image_info()) == 4
    originals.originals["1"] = (pdf, "application/pdf")
    status, _, (exported,) = await _export(originals, [_file("1")])
    assert status.rendering is not None and status.rendering.original_layout == 1
    assert _no_images_left(exported)
    assert "Karen" not in _pdf_text(exported)


async def test_an_image_that_cannot_be_blanked_falls_back(originals, monkeypatch):
    from nextcloud_mcp_sar.redaction import pdf as redaction_pdf

    originals.originals["1"] = (_text_pdf([LETTER_LINES]), "application/pdf")
    monkeypatch.setattr(redaction_pdf, "has_images", lambda pdf: True)
    status, zf, (exported,) = await _export(originals, [_file("1")])
    assert "Reason for inclusion" in _pdf_text(exported)
    index = " ".join(_pdf_text(zf.read("index.pdf")).split())
    assert "an image could not be blanked" in index
    assert status.rendering is not None and status.rendering.text == 1


@pytest.mark.parametrize("y", [700, 900], ids=["below-cropbox", "outside-mediabox"])
async def test_text_outside_the_visible_page_is_not_recoverable(originals, y):
    with pymupdf.open() as doc:
        page = doc.new_page()  # 595 x 842
        for i, line in enumerate(LETTER_LINES):
            page.insert_text((72, 72 + 18 * i), line, fontsize=11)
        page.insert_text((72, y), "Copy to Tom Brown", fontsize=11)
        page.set_cropbox(pymupdf.Rect(0, 0, 595, 600))
        pdf = doc.tobytes()
    originals.originals["1"] = (pdf, "application/pdf")
    status, zf, (exported,) = await _export(originals, [_file("1")])
    with pymupdf.open(stream=exported, filetype="pdf") as doc:
        page = doc[0]
        page.set_cropbox(page.mediabox)
        flags = pymupdf.TEXTFLAGS_TEXT & ~pymupdf.TEXT_MEDIABOX_CLIP
        whole = page.get_text(flags=flags, clip=pymupdf.INFINITE_RECT())
    assert "Tom" not in whole and "Brown" not in whole
    index = " ".join(_pdf_text(zf.read("index.pdf")).split())
    assert "text outside the visible page area" in index
    assert status.rendering is not None and status.rendering.text == 1
