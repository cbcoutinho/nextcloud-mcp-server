"""SAR's redaction viewer (ADR-044 §7): what a host finds, and the redaction tools.

What is pinned here is what a mistake would cost: redaction must really remove
the text, a save must never overwrite (the original or an earlier copy), a
model-supplied copy name must not escape the folder, and the model-described
review controls must stay inside their schema (the viewer renders them, so an
unknown field or action is refused at the boundary rather than trusted).
Synthetic names only.
"""

from __future__ import annotations

import base64
import logging
import re
from types import SimpleNamespace
from unittest.mock import patch

import pymupdf
import pytest
from hypothesis import event, example, given
from hypothesis import strategies as st
from mcp.server.elicitation import AcceptedElicitation, DeclinedElicitation
from mcp.server.mcpserver import MCPServer
from nextcloud_mcp_sar import redaction_view as rv
from pydantic import ValidationError
from sar_support import FakeQdrant

from nextcloud_mcp_server import apps as apps_registry
from nextcloud_mcp_server.apps import (
    EFFECT_META_KEY,
    LAUNCH_META_KEY,
    SCOPES_META_KEY,
    build_apps,
)
from nextcloud_mcp_server.apps.document_viewer import tools as dv
from nextcloud_mcp_server.vector.store.qdrant import QdrantVectorStore

pytestmark = pytest.mark.unit

BOUND = {
    "sar_open_redaction",
    "sar_read_document_chunks",
    "sar_read_document_bytes",
    "sar_read_document_text",
    "sar_detect_personal_data",
    "sar_preview_changes",
    "sar_apply_changes",
}


@pytest.fixture
def view_apps():
    """Only the redaction view, registered for this test and removed after."""
    with patch.dict(apps_registry._VIEWS, {}, clear=True):
        rv.register()
        yield build_apps(SimpleNamespace(vector_sync_enabled=True))  # ty: ignore[invalid-argument-type]


async def test_a_host_finds_the_view_and_its_one_launch_tool(view_apps):
    server = MCPServer("t", extensions=[view_apps])
    assert rv.VIEW_URI in {str(r.uri) for r in await server.list_resources()}
    bound = {
        t.name: t.meta or {}
        for t in await server.list_tools()
        if (t.meta or {}).get("ui", {}).get("resourceUri") == rv.VIEW_URI
    }
    assert set(bound) == BOUND
    assert {n for n, m in bound.items() if LAUNCH_META_KEY in m} == {
        "sar_open_redaction"
    }
    assert bound["sar_open_redaction"][LAUNCH_META_KEY]["applies_to"] == {
        "mime_types": ["application/pdf"]
    }


def test_only_saving_a_copy_needs_write_access(view_apps):
    """A host mints each call's token from _meta; it must match the gate."""
    from nextcloud_mcp_server.auth import get_required_scopes

    bindings = {b.kwargs.get("name", b.fn.__name__): b for b in view_apps.tools()}
    for name, b in bindings.items():
        published = b.meta[SCOPES_META_KEY]
        assert published == get_required_scopes(b.fn) and published, name
    write = {n for n, b in bindings.items() if "files.write" in b.meta[SCOPES_META_KEY]}
    assert write == {"sar_apply_changes"}
    effects = {n: b.meta[EFFECT_META_KEY] for n, b in bindings.items()}
    assert effects.pop("sar_apply_changes") == "copy"
    assert set(effects.values()) == {"read"}


async def test_the_page_calls_only_this_views_tools(view_apps):
    """A host relays a view's calls only to its own tools."""
    server = MCPServer("t", extensions=[view_apps])
    (content,) = await server.read_resource(rv.VIEW_URI)
    assert set(re.findall(r'callTool\("([a-z_]+)"', content.content)) == BOUND
    assert '<script src="../_shared/' not in content.content  # the bridge is inlined


def test_the_page_reaches_the_docker_image():
    """.dockerignore is a whitelist; without the page the server fails to start."""
    from fnmatch import fnmatch
    from pathlib import Path

    root = Path(__file__).resolve().parents[3]
    keep = [
        line[1:]
        for line in (root / ".dockerignore").read_text().splitlines()
        if line.startswith("!")
    ]
    # The source tree's copy: CI installs the plugin non-editable, so
    # _VIEW_FILE may resolve into site-packages.
    source = root / "plugins/sar/src/nextcloud_mcp_sar" / rv._VIEW_FILE.name
    assert source.is_file(), source
    page = source.relative_to(root).as_posix()
    # shortcut: fnmatch approximates Docker's pattern matching; fine for these globs.
    assert any(fnmatch(page, k) for k in keep), page


def test_the_page_destroys_pdfjs_documents_through_their_loading_task():
    """pdf.js 6 has no PDFDocumentProxy.destroy()."""
    calls = re.findall(r"([\w?.]+)\.destroy\(\)", rv._VIEW_FILE.read_text())
    assert calls and all(c.endswith("loadingTask") for c in calls), calls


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


def _chunk(i: int, start: int | None = None, end: int | None = None) -> dict:
    return {
        "chunk_index": i,
        "chunk_start_offset": start,
        "chunk_end_offset": end,
        "page_number": 1,
        "page_count": 1,
        "excerpt": f"Chunk {i}" if i else "Name: Jane Doe",
        "chunk_bbox": [],
    }


@pytest.fixture
def stub(mocker):
    client = mocker.MagicMock()
    client.webdav.find_files_by_ids = mocker.AsyncMock(
        return_value=[{"path": "/Docs/report.pdf", "content_type": "application/pdf"}]
    )
    client.webdav.read_file = mocker.AsyncMock(
        return_value=(PDF, "application/pdf", "e1")
    )
    client.webdav.get_file_info = mocker.AsyncMock(return_value={"etag": '"e1"'})
    mocker.patch.object(dv, "get_client", mocker.AsyncMock(return_value=client))
    # Chunk 0 twice: a shared file carries one point per owner for each chunk.
    qdrant = FakeQdrant([_chunk(0, 0, 14), _chunk(0, 0, 14)])
    mocker.patch.object(
        dv,
        "get_vector_store",
        mocker.AsyncMock(return_value=QdrantVectorStore(qdrant, "c")),
    )
    client.qdrant = qdrant  # tests add chunks through stub.qdrant.payloads
    mocker.patch.object(dv, "get_settings", return_value=mocker.MagicMock())
    mocker.patch.object(rv, "get_settings", return_value=mocker.MagicMock())
    mocker.patch(
        "nextcloud_mcp_server.auth.scope_authorization.get_settings",
        return_value=mocker.MagicMock(enable_login_flow=False),
    )
    return client


# --- region and term models ---------------------------------------------------
_unit = st.floats(0.0, 1.0)


@st.composite
def _axis(draw) -> tuple[float, float, float, float]:
    """``(lo, hi, expected_lo, expected_hi)`` for one axis of a box on the page.

    An edge at 0 or 1 may arrive overshot, as a drag past the edge does."""
    lo, hi = sorted(
        draw(
            st.lists(
                st.one_of(st.just(0.0), st.just(1.0), _unit),
                min_size=2,
                max_size=2,
                unique=True,
            )
        )
    )
    raw_lo = (
        draw(st.floats(max_value=0.0, allow_nan=False, allow_infinity=False))
        if lo == 0.0 and draw(st.booleans())
        else lo
    )
    raw_hi = (
        draw(st.floats(min_value=1.0, allow_nan=False, allow_infinity=False))
        if hi == 1.0 and draw(st.booleans())
        else hi
    )
    return raw_lo, raw_hi, lo, hi


@given(_axis(), _axis())
@example((-0.01, 1.02, 0.0, 1.0), (0.1, 0.2, 0.1, 0.2))
def test_region_clamps_a_box_on_the_page(x, y):
    """A box with area on the page is kept, clamped to its edges."""
    region = rv.Region(page=1, bbox=(x[0], y[0], x[1], y[1]))
    assert region.bbox == (x[2], y[2], x[3], y[3])


@st.composite
def _boxes_off_the_page(draw) -> tuple[float, float, float, float]:
    """A box with no area on the page: inverted, flat, non-finite, or off an edge."""
    coords = draw(st.lists(st.floats(-2.0, 3.0), min_size=4, max_size=4))
    axis = draw(st.sampled_from([0, 1]))
    kind = draw(st.sampled_from(["inverted", "nonfinite", "off_edge"]))
    if kind == "inverted":  # hi <= lo, including a flat box
        coords[axis + 2] = draw(st.floats(-2.0, coords[axis]))
    elif kind == "nonfinite":
        coords[draw(st.integers(0, 3))] = draw(
            st.sampled_from([float("nan"), float("inf"), float("-inf")])
        )
    else:  # both edges past the same side of the page: nothing left once clamped
        side = draw(st.sampled_from([(-2.0, 0.0), (1.0, 3.0)]))
        coords[axis], coords[axis + 2] = sorted(
            draw(st.lists(st.floats(*side), min_size=2, max_size=2))
        )
    event(kind)
    return tuple(coords)


@given(_boxes_off_the_page())
@example((0.5, 0.1, 0.4, 0.2))  # inverted x
@example((0.1, 0.2, 0.5, 0.2))  # zero height
@example((1.2, 0.1, 1.5, 0.2))  # entirely off the page once clamped
def test_region_refuses_boxes_that_are_not_on_the_page(bbox):
    with pytest.raises(ValidationError):
        rv.Region(page=1, bbox=bbox)


def test_region_clamps_an_edge_overshoot_and_refuses_page_zero():
    assert rv.Region(page=1, bbox=(-0.01, 0.1, 1.02, 0.2)).bbox == (0.0, 0.1, 1.0, 0.2)
    with pytest.raises(ValidationError):
        rv.Region(page=0, bbox=(0.1, 0.1, 0.2, 0.2))


def test_redact_term_refuses_extra_fields_and_overlong_text():
    with pytest.raises(ValidationError):
        rv.RedactTerm.model_validate({"text": "Jane Doe", "colour": "red"})
    with pytest.raises(ValidationError):
        rv.RedactTerm(text="x" * (rv.MAX_TERM_CHARS + 1))


# --- copy naming ---------------------------------------------------------------


_name_segment = st.text(
    st.characters(codec="utf-8", exclude_characters="/\\"), min_size=1, max_size=8
).filter(lambda s: s.strip() and s not in (".", ".."))


@st.composite
def _bad_names(draw) -> str:
    """A copy name that is empty, a folder, Windows-separated, or climbs out."""
    segments = draw(st.lists(_name_segment, max_size=3))
    kind = draw(st.sampled_from(["dotdot", "backslash", "folder", "blank"]))
    event(kind)
    if kind == "dotdot":
        segments.insert(draw(st.integers(0, len(segments))), "..")
        return "/".join(segments)
    if kind == "backslash":
        name = "/".join(segments)
        at = draw(st.integers(0, len(name)))
        return name[:at] + "\\" + name[at:]
    if kind == "folder":
        return "/".join(segments) + "/"
    return draw(st.text(" \t\n", max_size=3))


@given(_bad_names())
@example("../escape.pdf")
@example("a/../../b.pdf")
@example("dir/")
@example("a\\b.pdf")
@example("  ")
def test_target_path_refuses_names_that_escape_or_are_empty(bad):
    with pytest.raises(ValueError):
        rv._target_path("/Docs/report.pdf", bad)


def test_target_path_puts_bare_names_beside_the_source_and_adds_pdf():
    assert rv._target_path("/Docs/report.pdf", "shared") == "/Docs/shared.pdf"
    assert rv._target_path("/Docs/report.pdf", "Out/x.PDF") == "Out/x.PDF"


def test_default_name_steps_through_versions():
    assert rv._default_name("/Docs/report.pdf") == "report-redacted.pdf"
    assert rv._default_name("/Docs/report.pdf", 3) == "report-redacted-v3.pdf"


# --- model-described review controls -------------------------------------------


def test_review_accepts_the_documented_shape():
    r = rv.Review(
        heading="By person",
        buttons=[{"label": "Keep only A", "set": "only", "groups": ["A"]}],
    )
    assert r.buttons[0].set == "only"


@pytest.mark.parametrize(
    "review",
    [
        {
            "buttons": [{"label": "Save now", "set": "save", "groups": ["A"]}]
        },  # unknown action
        {
            "buttons": [{"label": "x", "set": "on", "groups": ["A"], "onclick": "y"}]
        },  # extra field
        {"script": "x"},  # extra top-level field
        {"heading": "h" * 61},
        {"buttons": [{"label": "l" * 41, "set": "on", "groups": ["A"]}]},
        {"buttons": [{"label": "x", "set": "on", "groups": []}]},
        {
            "buttons": [
                {"label": str(i), "set": "on", "groups": ["A"]} for i in range(7)
            ]
        },
    ],
)
def test_review_refuses_anything_outside_the_schema(review):
    with pytest.raises(ValidationError):
        rv.Review.model_validate(review)


async def test_open_document_stages_grouped_terms_and_reports_the_rest(stub, mocker):
    res = await rv.sar_open_redaction(
        ctx=mocker.MagicMock(),
        file_id=7,
        # Calling .fn directly skips argument validation, so pass models as the framework would.
        redact_text=[
            rv.RedactTerm(text="Jane Doe", group="Person A"),
            "1 Example Street",
            "ab",  # too short
            "Nowhere Lane",  # not in the document
        ],
        review=rv.Review(
            heading="By person",
            buttons=[{"label": "Only A", "set": "only", "groups": ["Person A"]}],
        ),
    )
    s = res.structured_content
    assert {(r["term"], r.get("group")) for r in s["staged_regions"]} == {
        ("Jane Doe", "Person A"),
        ("1 Example Street", None),
    }
    assert s["review"]["buttons"][0]["groups"] == ["Person A"]
    assert len(s["chunks"]) == 1  # duplicate points per chunk collapse to one
    text = res.content[0].text
    assert "Skipped (shorter than 3 characters): 'ab'" in text
    assert "Not found in the document text" in text and "'Nowhere Lane'" in text


async def test_open_document_does_not_stage_a_term_that_matches_too_much(stub, mocker):
    stub.webdav.read_file.return_value = (_pdf(["the"] * 40), "application/pdf", "e1")
    mocker.patch.object(rv, "MAX_TERM_REGIONS", 30)
    res = await rv.sar_open_redaction(
        ctx=mocker.MagicMock(), file_id=7, redact_text=["the"]
    )
    assert res.structured_content["staged_regions"] == []
    assert "too broad" in res.content[0].text


async def test_open_document_without_terms_does_not_download_the_file(stub, mocker):
    res = await rv.sar_open_redaction(ctx=mocker.MagicMock(), file_id=7)
    stub.webdav.read_file.assert_not_called()
    assert (
        res.structured_content["etag"] == "e1"
        and res.structured_content["review"] is None
    )


async def test_open_document_refuses_to_stage_redactions_in_a_non_pdf(stub, mocker):
    stub.webdav.find_files_by_ids.return_value = [
        {"path": "/Docs/notes.docx", "content_type": "application/msword"}
    ]
    with pytest.raises(ValueError, match="not a PDF"):
        await rv.sar_open_redaction(
            ctx=mocker.MagicMock(), file_id=7, redact_text=["Jane Doe"]
        )
    stub.webdav.read_file.assert_not_called()


# --- detect_personal_data ----------------------------------------------------------


def test_detected_terms_group_each_person_and_each_identifier_type():
    texts = ["Name: Jane Doe\nPhone: 07700 900123", "Seen by Doe and Jane\nDoe again"]
    terms = rv.detected_terms(texts, {"Jane Doe"}, set())
    # The bare "Doe" joins Jane's group, and "Jane\nDoe" (a name broken over a
    # PDF line) is the same search phrase as "Jane Doe", so it is not repeated.
    assert [(t.text, t.group) for t in terms] == [
        ("07700 900123", "Phone numbers"),
        ("Jane Doe", "Jane Doe"),
        ("Doe", "Jane Doe"),
    ]


@pytest.fixture
def detector(stub, mocker):
    mocker.patch.object(rv, "redaction_available", return_value=True)
    mocker.patch.object(rv, "get_ner_client", mocker.AsyncMock())
    detect = mocker.patch.object(
        rv,
        "detect_entities",
        mocker.AsyncMock(return_value=({"Jane Doe"}, {"1 Example Street"})),
    )
    return detect


async def test_detect_personal_data_stages_grouped_regions_and_says_only_counts(
    detector, mocker
):
    res = await rv.sar_detect_personal_data(ctx=mocker.MagicMock(), file_id=7)
    s = res.structured_content
    assert not res.is_error and s["etag"] == "e1"
    # "Jane Doe" and "jane doe" are one term, case-insensitively found twice.
    assert s["groups"] == {"Jane Doe": 2, "Addresses": 1}
    assert {r["page"] for r in s["staged_regions"]} == {1}
    # The NER read the page text, and the result text never echoes what it found.
    assert "Jane Doe" in detector.await_args.args[1][0]
    assert "Jane" not in res.content[0].text and "Example" not in res.content[0].text


async def test_detect_personal_data_needs_the_gateway(stub, mocker):
    mocker.patch.object(rv, "redaction_available", return_value=False)
    res = await rv.sar_detect_personal_data(ctx=mocker.MagicMock(), file_id=7)
    assert res.is_error and "EMBEDDING_GATEWAY_URL" in res.content[0].text


async def test_detect_personal_data_reports_a_ner_failure_as_a_tool_error(
    detector, mocker, caplog
):
    caplog.set_level(logging.WARNING, logger=rv.logger.name)
    detector.side_effect = rv.NerError("gateway 503")
    res = await rv.sar_detect_personal_data(ctx=mocker.MagicMock(), file_id=7)
    assert res.is_error and "Try again" in res.content[0].text
    assert "NER failed for file 7" in caplog.text


async def test_detect_personal_data_refuses_a_non_pdf(detector, stub, mocker):
    stub.webdav.find_files_by_ids.return_value = [
        {"path": "/Docs/notes.txt", "content_type": "text/plain"}
    ]
    res = await rv.sar_detect_personal_data(ctx=mocker.MagicMock(), file_id=7)
    assert res.is_error and "not a PDF" in res.content[0].text
    detector.assert_not_awaited()


async def test_detect_personal_data_reports_a_corrupt_pdf_as_a_tool_error(
    detector, stub, mocker, caplog
):
    caplog.set_level(logging.WARNING, logger=rv.logger.name)
    mocker.patch.object(rv, "page_texts", side_effect=RuntimeError("bad xref"))
    res = await rv.sar_detect_personal_data(ctx=mocker.MagicMock(), file_id=7)
    assert res.is_error and "Detection failed" in res.content[0].text
    assert "Detection failed for file 7" in caplog.text


async def test_a_term_over_the_limit_drops_its_whole_group(detector, mocker):
    mocker.patch.object(rv, "MAX_REGIONS", 1)  # "Jane Doe" is found twice
    res = await rv.sar_detect_personal_data(ctx=mocker.MagicMock(), file_id=7)
    s = res.structured_content
    assert s["groups"] == {"Addresses": 1}
    assert s["dropped_groups"] == 1 and "1 more group(s)" in res.content[0].text


def _r(group: str | None) -> dict:
    return {"page": 1, "bbox": (0, 0, 1, 1), "term": "t", "group": group}


def test_whole_groups_never_splits_a_group_and_lets_a_smaller_one_fit():
    regions = [_r("A"), _r("B"), _r("A"), _r("B"), _r("B"), _r("C")]
    kept, dropped = rv._whole_groups(regions, 3)
    # A (2) fits, B (3) would make 5 and is dropped whole, C (1) still fits.
    assert [r["group"] for r in kept] == ["A", "A", "C"] and dropped == 1


def test_whole_groups_keeps_everything_under_the_limit():
    regions = [_r("A"), _r(None), _r("A")]
    assert rv._whole_groups(regions, 3) == (regions, 0)


def test_detected_terms_give_a_surname_two_people_share_its_own_group():
    """A bare surname that could be either person is not filed under one of them."""
    texts = ["Jane Doe met John Doe. Doe left."]
    items = rv.detected_terms(texts, {"Jane Doe", "John Doe"}, set())
    assert [(it.text, it.group) for it in items] == [
        ("Jane Doe", "Jane Doe"),
        ("John Doe", "John Doe"),
        ("Doe", "Doe"),
    ]


@pytest.mark.parametrize("available", [True, False])
async def test_open_document_says_whether_detection_is_available(
    stub, mocker, available
):
    mocker.patch.object(rv, "redaction_available", return_value=available)
    res = await rv.sar_open_redaction(ctx=mocker.MagicMock(), file_id=7)
    assert res.structured_content["detect_available"] is available


@pytest.mark.parametrize(
    ("scopes", "can_save"),
    [({"files.read", "files.write"}, True), ({"files.read"}, False)],
)
async def test_open_document_says_whether_the_user_can_save(
    stub, mocker, scopes, can_save
):
    """can.save mirrors apply_changes' scope gate, so the view hides a save that would fail."""
    auth = "nextcloud_mcp_server.auth.scope_authorization"
    mocker.patch(
        f"{auth}.get_settings",
        return_value=mocker.MagicMock(
            enable_login_flow=False, oidc_resource_server_id=None
        ),
    )
    # The verified token both gates open_document (files.read) and feeds can.save.
    mocker.patch(
        f"{auth}.get_access_token", return_value=SimpleNamespace(scopes=scopes)
    )
    res = await rv.sar_open_redaction(ctx=mocker.MagicMock(), file_id=7)
    assert res.structured_content["can"] == {"save": can_save}


async def test_stored_scopes_also_decide_can_save(stub, mocker):
    auth = "nextcloud_mcp_server.auth.scope_authorization"
    token = SimpleNamespace(
        scopes={"files.read", "files.write"}, resource="alice", token="x"
    )
    mocker.patch(
        f"{auth}.get_settings",
        return_value=mocker.MagicMock(
            enable_login_flow=True, oidc_resource_server_id=None
        ),
    )
    mocker.patch(f"{auth}.get_access_token", return_value=token)
    mocker.patch(
        "nextcloud_mcp_server.auth.token_utils.get_access_token", return_value=token
    )
    mocker.patch(f"{auth}._get_stored_scopes", return_value=["files.read"])
    res = await rv.sar_open_redaction(ctx=mocker.MagicMock(), file_id=7)
    assert res.structured_content["can"] == {"save": False}


def test_can_save_uses_apply_changes_own_scopes():
    from nextcloud_mcp_server.auth import get_required_scopes

    assert get_required_scopes(rv.sar_apply_changes) == list(rv.SAVE_SCOPES)


# --- preview_changes / apply_changes -------------------------------------------


def _accepted(name: str = "") -> AcceptedElicitation:
    return AcceptedElicitation(data=rv.SaveConfirmation(confirm=True, name=name))


def _redact(page: int = 1, bbox=(0.1, 0.1, 0.5, 0.15)) -> rv.RedactChange:
    return rv.RedactChange(kind="redact", page=page, bbox=bbox)


async def _save(mocker, **kw):
    return await rv.sar_apply_changes(
        ctx=mocker.MagicMock(), file_id=7, changes=[_redact()], etag='"e1"', **kw
    )


def test_a_change_must_name_a_known_kind():
    with pytest.raises(ValidationError):
        rv.RedactChange.model_validate({"page": 1, "bbox": [0.1, 0.1, 0.5, 0.2]})
    with pytest.raises(ValidationError):
        rv.RedactChange.model_validate(
            {"kind": "erase", "page": 1, "bbox": [0.1, 0.1, 0.5, 0.2]}
        )


def test_apply_refuses_a_kind_it_does_not_handle():
    """A kind added to the schema but not to _apply must fail, not be dropped."""
    change = rv.RedactChange.model_construct(
        kind="annotate", page=1, bbox=(0.1, 0.1, 0.5, 0.2)
    )
    with pytest.raises(ValueError, match="annotate"):
        rv._apply(b"%PDF", [change])


def test_change_counts_read_as_plain_english():
    assert rv._describe({"redact": 1}) == "1 redaction"
    assert rv._describe({"redact": 3}) == "3 redactions"


def _pages_pdf(n: int) -> bytes:
    with pymupdf.open() as doc:
        for i in range(1, n + 1):
            doc.new_page().insert_text((72, 72), f"Secret on page {i}", fontsize=11)
        return doc.tobytes()


async def test_preview_changes_returns_only_the_changed_pages(stub, mocker):
    stub.webdav.read_file.return_value = (_pages_pdf(3), "application/pdf", "e1")
    whole = (0, 0, 1, 1)
    res = await rv.sar_preview_changes(
        ctx=mocker.MagicMock(),
        file_id=7,
        changes=[_redact(page=3, bbox=whole), _redact(page=1, bbox=whole)],
        etag='"e1"',
    )
    s = res.structured_content
    assert s["changes"] == {"redact": 2} and s["etag"] == "e1"
    assert s["pages"] == [1, 3]
    out = base64.b64decode(s["data_b64"])
    with pymupdf.open(stream=out, filetype="pdf") as doc:
        assert doc.page_count == 2
    assert "Secret" not in _text(out)  # pages 1 and 3 redacted, page 2 left out


async def test_preview_changes_refuses_a_stale_etag(stub, mocker):
    res = await rv.sar_preview_changes(
        ctx=mocker.MagicMock(), file_id=7, changes=[_redact()], etag='"old"'
    )
    assert res.is_error
    assert res.structured_content == {"conflict": True, "etag": "e1"}


async def test_save_steps_past_existing_copies_and_never_overwrites(stub, mocker):
    stub.webdav.write_file = mocker.AsyncMock(
        side_effect=[{"status_code": 412}, {"status_code": 201}]
    )
    stub.webdav.get_fileid = mocker.AsyncMock(return_value="99")
    res = await _save(mocker, confirmation=_accepted())
    paths = [c.args[0] for c in stub.webdav.write_file.call_args_list]
    assert paths == ["/Docs/report-redacted.pdf", "/Docs/report-redacted-v2.pdf"]
    assert "/Docs/report.pdf" not in paths  # the original is never a write target
    assert res.structured_content["file_id"] == 99


async def test_save_with_an_explicit_name_that_exists_fails_instead_of_renaming(
    stub, mocker
):
    stub.webdav.write_file = mocker.AsyncMock(return_value={"status_code": 412})
    res = await _save(mocker, confirmation=_accepted("mine.pdf"))
    assert res.is_error and "already exists" in res.content[0].text
    stub.webdav.write_file.assert_called_once()


async def test_save_refuses_when_the_file_changed_since_review(stub, mocker):
    stub.webdav.read_file.return_value = (PDF, "application/pdf", "e2")
    stub.webdav.write_file = mocker.AsyncMock()
    res = await _save(mocker, confirmation=_accepted())
    assert res.is_error and "conflict" in res.content[0].text
    assert res.structured_content == {"conflict": True, "etag": "e2"}
    stub.webdav.write_file.assert_not_called()


async def test_save_refuses_when_the_file_version_cannot_be_checked(stub, mocker):
    stub.webdav.read_file.return_value = (PDF, "application/pdf", None)
    stub.webdav.write_file = mocker.AsyncMock()
    res = await _save(mocker, confirmation=_accepted())
    assert res.is_error and "conflict" in res.content[0].text
    stub.webdav.write_file.assert_not_called()


async def test_save_reports_a_failed_write_instead_of_succeeding(stub, mocker):
    stub.webdav.write_file = mocker.AsyncMock(
        return_value={"status_code": 423, "message": "file is locked"}
    )
    stub.webdav.get_fileid = mocker.AsyncMock()
    res = await _save(mocker, confirmation=_accepted())
    assert res.is_error and "locked" in res.content[0].text
    stub.webdav.get_fileid.assert_not_called()


async def test_accepting_the_suggested_name_steps_like_the_default(stub, mocker):
    stub.webdav.write_file = mocker.AsyncMock(
        side_effect=[{"status_code": 412}, {"status_code": 201}]
    )
    stub.webdav.get_fileid = mocker.AsyncMock(return_value="99")
    res = await _save(mocker, confirmation=_accepted("report-redacted.pdf"))
    assert not res.is_error
    assert res.structured_content["path"] == "/Docs/report-redacted-v2.pdf"


def _big_pdf_row() -> list[dict]:
    return [
        {
            "path": "/Docs/report.pdf",
            "content_type": "application/pdf",
            "size": rv.MAX_BYTES + 1,
        }
    ]


async def test_staging_refuses_an_oversized_file_before_downloading(stub, mocker):
    """Staging loads the whole PDF into pymupdf, so the whole-file cap stays there."""
    stub.webdav.find_files_by_ids.return_value = _big_pdf_row()
    with pytest.raises(ValueError, match="cap"):
        await rv.sar_open_redaction(
            ctx=mocker.MagicMock(), file_id=7, redact_text=["x"]
        )
    stub.webdav.read_file.assert_not_called()


async def test_save_reports_a_region_off_the_document_as_an_error(stub, mocker):
    stub.webdav.write_file = mocker.AsyncMock()
    res = await rv.sar_apply_changes(
        ctx=mocker.MagicMock(),
        file_id=7,
        changes=[_redact(page=5, bbox=(0.1, 0.1, 0.5, 0.2))],
        etag='"e1"',
        confirmation=_accepted(),
    )
    assert res.is_error and "out of range" in res.content[0].text
    stub.webdav.write_file.assert_not_called()


async def test_save_refuses_a_non_pdf_as_a_tool_error(stub, mocker):
    stub.webdav.find_files_by_ids.return_value = [
        {"path": "/Docs/notes.txt", "content_type": "text/plain"}
    ]
    res = await _save(mocker, confirmation=_accepted())
    assert res.is_error and "not a PDF" in res.content[0].text


async def test_a_saved_copy_is_reported_even_if_its_id_lookup_fails(stub, mocker):
    stub.webdav.write_file = mocker.AsyncMock(return_value={"status_code": 201})
    stub.webdav.get_fileid = mocker.AsyncMock(side_effect=RuntimeError("boom"))
    res = await _save(mocker, confirmation=_accepted())
    assert not res.is_error
    assert res.structured_content["file_id"] is None
    assert res.structured_content["path"] == "/Docs/report-redacted.pdf"


async def test_save_turns_a_transport_failure_into_a_tool_error(stub, mocker):
    stub.webdav.write_file = mocker.AsyncMock(side_effect=RuntimeError("network"))
    res = await _save(mocker, confirmation=_accepted())
    assert res.is_error and "failed" in res.content[0].text


async def test_save_does_nothing_when_the_user_declines(stub, mocker):
    stub.webdav.write_file = mocker.AsyncMock()
    res = await _save(mocker, confirmation=DeclinedElicitation())
    assert res.is_error
    stub.webdav.write_file.assert_not_called()


async def _call_detect(ctx):
    return await rv.sar_detect_personal_data(ctx=ctx, file_id=7)


async def _call_preview(ctx):
    return await rv.sar_preview_changes(
        ctx=ctx, file_id=7, changes=[_redact()], etag="e1"
    )


async def _call_save(ctx):
    return await rv.sar_apply_changes(
        ctx=ctx, file_id=7, changes=[_redact()], etag="e1", confirmation=_accepted()
    )


# The redaction tools on an excluded file: preview raises, the others report it.
_RAISING = [_call_preview]
_RESULT = [_call_detect, _call_save]
_ROWS = {
    "tagged file": ["/Docs/report.pdf"],
    "file in a tagged folder": ["/Private/sub/report.pdf"],
    "file mounted twice, one path excluded": ["/Shared/report.pdf", "/Private/r.pdf"],
}


@pytest.fixture
def excluded(stub, mocker):
    """EXCLUDED_TAGS=no-ai, tagging Docs/report.pdf and the folder Private."""
    mocker.patch.object(rv, "redaction_available", return_value=True)
    mocker.patch(
        "nextcloud_mcp_server.server.tag_exclusion.get_settings",
        return_value=SimpleNamespace(excluded_tags="no-ai"),
    )
    stub.webdav.get_tag_by_name = mocker.AsyncMock(return_value={"id": 3})
    stub.webdav.get_files_by_tag = mocker.AsyncMock(
        return_value=[
            {"path": "Docs/report.pdf", "is_directory": False},
            {"path": "Private", "is_directory": True},
        ]
    )
    stub.webdav.read_file_range = mocker.AsyncMock()
    stub.webdav.write_file = mocker.AsyncMock()
    stub.qdrant_getter = mocker.patch.object(dv, "get_vector_store", mocker.AsyncMock())
    return stub


def _set_rows(stub, paths: list[str]) -> None:
    stub.webdav.find_files_by_ids.return_value = [
        {"path": p, "content_type": "application/pdf", "size": 10} for p in paths
    ]


def _assert_nothing_read(stub) -> None:
    """No bytes, text, etag or indexed passage was fetched for the file."""
    stub.webdav.read_file.assert_not_awaited()
    stub.webdav.read_file_range.assert_not_awaited()
    stub.webdav.get_file_info.assert_not_awaited()
    stub.webdav.write_file.assert_not_awaited()
    stub.qdrant_getter.assert_not_awaited()


@pytest.mark.parametrize("paths", _ROWS.values(), ids=_ROWS.keys())
@pytest.mark.parametrize("call", _RAISING, ids=lambda f: f.__name__)
async def test_raising_redaction_tools_deny_an_excluded_file(
    excluded, mocker, call, paths
):
    _set_rows(excluded, paths)
    with pytest.raises(ValueError, match="Access denied") as err:
        await call(mocker.MagicMock())
    assert "report" not in str(err.value) and "Private" not in str(err.value)
    _assert_nothing_read(excluded)


@pytest.mark.parametrize("paths", _ROWS.values(), ids=_ROWS.keys())
@pytest.mark.parametrize("call", _RESULT, ids=lambda f: f.__name__)
async def test_result_viewer_tools_report_an_excluded_file_as_an_error(
    excluded, mocker, call, paths
):
    _set_rows(excluded, paths)
    res = await call(mocker.MagicMock())
    assert res.is_error and res.structured_content is None
    text = res.content[0].text
    assert text.startswith("Access denied") and "report" not in text
    _assert_nothing_read(excluded)


async def test_the_save_prompt_is_not_shown_for_an_excluded_file(excluded, mocker):
    ctx = mocker.MagicMock()  # client_capabilities.elicitation is set: a prompting host
    out = await rv._confirm_save(ctx, 7)
    assert isinstance(out, rv.SaveConfirmation)


async def test_the_save_prompt_is_shown_for_an_untagged_file(excluded, mocker):
    _set_rows(excluded, ["/Public/report.pdf"])
    out = await rv._confirm_save(mocker.MagicMock(), 7)
    assert not isinstance(out, rv.SaveConfirmation)
