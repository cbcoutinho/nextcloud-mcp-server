"""Unit tests for the MCP Apps document viewer tools.

What is pinned here is what a mistake would cost: redaction must really remove
the text, a save must never overwrite (the original or an earlier copy), a
model-supplied copy name must not escape the folder, and the model-described
review controls must stay inside their schema (the viewer renders them, so an
unknown field or action is refused at the boundary rather than trusted).
"""

from __future__ import annotations

import base64
import importlib.util
import logging
import re
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

import pymupdf
import pytest
from hypothesis import HealthCheck, event, example, given, settings
from hypothesis import strategies as st
from mcp.server.elicitation import AcceptedElicitation, DeclinedElicitation
from pydantic import ValidationError

from nextcloud_mcp_server import apps as apps_registry
from nextcloud_mcp_server.apps import (
    EFFECT_META_KEY,
    SCOPES_META_KEY,
    VERSION_META_KEY,
    build_apps,
)
from nextcloud_mcp_server.apps.document_viewer import tools as dv
from tests.support.fake_qdrant import FakeQdrant

pytestmark = pytest.mark.unit


def _viewer_apps():
    """The document viewer's part of the extension, as a vector-sync deployment
    builds it. Other views (the record viewer) are left out, whatever this test
    process happened to import."""
    only = {dv.VIEWER_URI: apps_registry._VIEWS[dv.VIEWER_URI]}
    with patch.dict(apps_registry._VIEWS, only, clear=True):
        return build_apps(SimpleNamespace(vector_sync_enabled=True))  # ty: ignore[invalid-argument-type]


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
    region = dv.Region(page=1, bbox=(x[0], y[0], x[1], y[1]))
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
        dv.Region(page=1, bbox=bbox)


def test_region_clamps_an_edge_overshoot_and_refuses_page_zero():
    assert dv.Region(page=1, bbox=(-0.01, 0.1, 1.02, 0.2)).bbox == (0.0, 0.1, 1.0, 0.2)
    with pytest.raises(ValidationError):
        dv.Region(page=0, bbox=(0.1, 0.1, 0.2, 0.2))


def test_redact_term_refuses_extra_fields_and_overlong_text():
    with pytest.raises(ValidationError):
        dv.RedactTerm.model_validate({"text": "Jane Doe", "colour": "red"})
    with pytest.raises(ValidationError):
        dv.RedactTerm(text="x" * (dv.MAX_TERM_CHARS + 1))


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
        dv._target_path("/Docs/report.pdf", bad)


def test_target_path_puts_bare_names_beside_the_source_and_adds_pdf():
    assert dv._target_path("/Docs/report.pdf", "shared") == "/Docs/shared.pdf"
    assert dv._target_path("/Docs/report.pdf", "Out/x.PDF") == "Out/x.PDF"


def test_default_name_steps_through_versions():
    assert dv._default_name("/Docs/report.pdf") == "report-redacted.pdf"
    assert dv._default_name("/Docs/report.pdf", 3) == "report-redacted-v3.pdf"


# --- model-described review controls -------------------------------------------


def test_review_accepts_the_documented_shape():
    r = dv.Review(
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
        dv.Review.model_validate(review)


# --- open_document -------------------------------------------------------------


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
    mocker.patch.object(dv, "get_qdrant_client", mocker.AsyncMock(return_value=qdrant))
    client.qdrant = qdrant  # tests add chunks through stub.qdrant.payloads
    mocker.patch.object(dv, "get_settings", return_value=mocker.MagicMock())
    mocker.patch(
        "nextcloud_mcp_server.auth.scope_authorization.get_settings",
        return_value=mocker.MagicMock(enable_login_flow=False),
    )
    return client


async def test_open_document_stages_grouped_terms_and_reports_the_rest(stub, mocker):
    res = await dv.open_document(
        ctx=mocker.MagicMock(),
        file_id=7,
        # Calling .fn directly skips argument validation, so pass models as the framework would.
        redact_text=[
            dv.RedactTerm(text="Jane Doe", group="Person A"),
            "1 Example Street",
            "ab",  # too short
            "Nowhere Lane",  # not in the document
        ],
        review=dv.Review(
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
    mocker.patch.object(dv, "MAX_TERM_REGIONS", 30)
    res = await dv.open_document(ctx=mocker.MagicMock(), file_id=7, redact_text=["the"])
    assert res.structured_content["staged_regions"] == []
    assert "too broad" in res.content[0].text


async def test_open_document_without_terms_does_not_download_the_file(stub, mocker):
    res = await dv.open_document(ctx=mocker.MagicMock(), file_id=7)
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
        await dv.open_document(
            ctx=mocker.MagicMock(), file_id=7, redact_text=["Jane Doe"]
        )
    stub.webdav.read_file.assert_not_called()


async def test_open_document_lists_the_first_page_and_says_how_to_reach_the_rest(
    stub, mocker
):
    mocker.patch.object(dv, "PAGE_CHUNKS", 1)
    stub.qdrant.payloads.append(_chunk(1, 14, 30))
    res = await dv.open_document(ctx=mocker.MagicMock(), file_id=7)
    s = res.structured_content
    assert [c["index"] for c in s["chunks"]] == [0]  # duplicates span two scrolls
    assert s["chunk_page"] == {"start": 0, "next": 1}
    assert "Listed: chunks c0 to c0 only." in res.content[0].text


async def test_open_document_puts_the_focus_chunk_on_the_first_page(stub, mocker):
    mocker.patch.object(dv, "PAGE_CHUNKS", 2)
    stub.qdrant.payloads += [_chunk(i, 14 * i, 14 * i + 14) for i in range(1, 5)]
    res = await dv.open_document(
        ctx=mocker.MagicMock(), file_id=7, chunk_start=42, chunk_end=56
    )
    s = res.structured_content
    assert s["focus_chunk"] == 3
    assert [c["index"] for c in s["chunks"]] == [2, 3]
    assert s["chunk_page"] == {"start": 2, "next": 4}


async def test_a_stale_index_past_the_end_lists_from_the_start(stub, mocker):
    mocker.patch.object(dv, "PAGE_CHUNKS", 2)
    stub.qdrant.payloads[:] = [{**_chunk(i), "title": "Report"} for i in range(3)]
    res = await dv.open_document(ctx=mocker.MagicMock(), file_id=7, chunk_index=9)
    s = res.structured_content
    assert s["focus_chunk"] is None
    assert (s["title"], s["page_count"]) == ("Report", 1)
    assert s["chunk_page"] == {"start": 0, "next": 2}


async def test_the_hint_names_only_chunks_that_exist(stub, mocker):
    mocker.patch.object(dv, "PAGE_CHUNKS", 2)
    stub.qdrant.payloads[:] = [_chunk(i) for i in range(3)]
    res = await dv.open_document(ctx=mocker.MagicMock(), file_id=7, chunk_index=2)
    assert "Listed: chunks c2 to c2 only." in res.content[0].text


async def test_read_document_chunks_pages_through_the_rest(stub, mocker):
    mocker.patch.object(dv, "PAGE_CHUNKS", 2)
    stub.qdrant.payloads += [_chunk(i) for i in range(1, 5)]
    pages, cursor = [], 0
    while cursor is not None:
        res = await dv.read_document_chunks(
            ctx=mocker.MagicMock(), file_id=7, cursor=cursor
        )
        pages.append([c["index"] for c in res.structured_content["chunks"]])
        cursor = res.structured_content["next_cursor"]
    assert pages == [[0, 1], [2, 3], [4]]


@pytest.mark.parametrize(
    ("args", "focus"),
    [
        ({"chunk_index": 0}, 0),
        ({"chunk_index": 5}, None),  # not in the index: open unfocused
        ({"chunk_start": 0, "chunk_end": 14}, 0),
        ({"chunk_start": 0, "chunk_end": 15}, None),  # stale link: no near match
        ({"chunk_index": 0, "chunk_start": 5, "chunk_end": 9}, 0),  # index wins
        ({}, None),
    ],
)
async def test_open_document_resolves_the_focus_chunk(stub, mocker, args, focus):
    res = await dv.open_document(ctx=mocker.MagicMock(), file_id=7, **args)
    assert res.structured_content["focus_chunk"] == focus


async def test_a_chunk_indexed_without_offsets_never_matches_an_offset_link(
    stub, mocker
):
    stub.qdrant.payloads[:] = [_chunk(0)]
    res = await dv.open_document(
        ctx=mocker.MagicMock(), file_id=7, chunk_start=0, chunk_end=0
    )
    assert res.structured_content["focus_chunk"] is None


async def test_open_document_needs_both_offsets(stub, mocker):
    with pytest.raises(ValueError, match="together"):
        await dv.open_document(ctx=mocker.MagicMock(), file_id=7, chunk_start=0)
    stub.webdav.find_files_by_ids.assert_not_called()


def test_open_document_publishes_the_focus_arguments_astrolabe_reads():
    """Astrolabe picks focus-by-offset from these names in tools/list (ADR-043 §5)."""
    from mcp.server.mcpserver.tools import Tool

    props = Tool.from_function(dv.open_document).parameters["properties"]
    assert {"chunk_start", "chunk_end"} <= props.keys()
    bound = props["chunk_index"]["anyOf"][0]
    assert (bound["minimum"], bound["maximum"]) == (0, 1_000_000)


# --- detect_personal_data ----------------------------------------------------------


def test_detected_terms_group_each_person_and_each_identifier_type():
    texts = ["Name: Jane Doe\nPhone: 07700 900123", "Seen by Doe and Jane\nDoe again"]
    terms = dv.detected_terms(texts, {"Jane Doe"}, set())
    # The bare "Doe" joins Jane's group, and "Jane\nDoe" (a name broken over a
    # PDF line) is the same search phrase as "Jane Doe", so it is not repeated.
    assert [(t.text, t.group) for t in terms] == [
        ("07700 900123", "Phone numbers"),
        ("Jane Doe", "Jane Doe"),
        ("Doe", "Jane Doe"),
    ]


@pytest.fixture
def detector(stub, mocker):
    mocker.patch.object(dv, "redaction_available", return_value=True)
    mocker.patch.object(dv, "get_ner_client", mocker.AsyncMock())
    detect = mocker.patch.object(
        dv,
        "detect_entities",
        mocker.AsyncMock(return_value=({"Jane Doe"}, {"1 Example Street"})),
    )
    return detect


async def test_detect_personal_data_stages_grouped_regions_and_says_only_counts(
    detector, mocker
):
    res = await dv.detect_personal_data(ctx=mocker.MagicMock(), file_id=7)
    s = res.structured_content
    assert not res.is_error and s["etag"] == "e1"
    # "Jane Doe" and "jane doe" are one term, case-insensitively found twice.
    assert s["groups"] == {"Jane Doe": 2, "Addresses": 1}
    assert {r["page"] for r in s["staged_regions"]} == {1}
    # The NER read the page text, and the result text never echoes what it found.
    assert "Jane Doe" in detector.await_args.args[1][0]
    assert "Jane" not in res.content[0].text and "Example" not in res.content[0].text


async def test_detect_personal_data_needs_the_gateway(stub, mocker):
    mocker.patch.object(dv, "redaction_available", return_value=False)
    res = await dv.detect_personal_data(ctx=mocker.MagicMock(), file_id=7)
    assert res.is_error and "EMBEDDING_GATEWAY_URL" in res.content[0].text


async def test_detect_personal_data_reports_a_ner_failure_as_a_tool_error(
    detector, mocker, caplog
):
    caplog.set_level(logging.WARNING, logger=dv.logger.name)
    detector.side_effect = dv.NerError("gateway 503")
    res = await dv.detect_personal_data(ctx=mocker.MagicMock(), file_id=7)
    assert res.is_error and "Try again" in res.content[0].text
    assert "NER failed for file 7" in caplog.text


async def test_detect_personal_data_refuses_a_non_pdf(detector, stub, mocker):
    stub.webdav.find_files_by_ids.return_value = [
        {"path": "/Docs/notes.txt", "content_type": "text/plain"}
    ]
    res = await dv.detect_personal_data(ctx=mocker.MagicMock(), file_id=7)
    assert res.is_error and "not a PDF" in res.content[0].text
    detector.assert_not_awaited()


async def test_detect_personal_data_reports_a_corrupt_pdf_as_a_tool_error(
    detector, stub, mocker, caplog
):
    caplog.set_level(logging.WARNING, logger=dv.logger.name)
    mocker.patch.object(dv, "page_texts", side_effect=RuntimeError("bad xref"))
    res = await dv.detect_personal_data(ctx=mocker.MagicMock(), file_id=7)
    assert res.is_error and "Detection failed" in res.content[0].text
    assert "Detection failed for file 7" in caplog.text


async def test_a_term_over_the_limit_drops_its_whole_group(detector, mocker):
    mocker.patch.object(dv, "MAX_REGIONS", 1)  # "Jane Doe" is found twice
    res = await dv.detect_personal_data(ctx=mocker.MagicMock(), file_id=7)
    s = res.structured_content
    assert s["groups"] == {"Addresses": 1}
    assert s["dropped_groups"] == 1 and "1 more group(s)" in res.content[0].text


def _r(group: str | None) -> dict:
    return {"page": 1, "bbox": (0, 0, 1, 1), "term": "t", "group": group}


def test_whole_groups_never_splits_a_group_and_lets_a_smaller_one_fit():
    regions = [_r("A"), _r("B"), _r("A"), _r("B"), _r("B"), _r("C")]
    kept, dropped = dv._whole_groups(regions, 3)
    # A (2) fits, B (3) would make 5 and is dropped whole, C (1) still fits.
    assert [r["group"] for r in kept] == ["A", "A", "C"] and dropped == 1


def test_whole_groups_keeps_everything_under_the_limit():
    regions = [_r("A"), _r(None), _r("A")]
    assert dv._whole_groups(regions, 3) == (regions, 0)


def test_detected_terms_give_a_surname_two_people_share_its_own_group():
    """A bare surname that could be either person is not filed under one of them."""
    texts = ["Jane Doe met John Doe. Doe left."]
    items = dv.detected_terms(texts, {"Jane Doe", "John Doe"}, set())
    assert [(it.text, it.group) for it in items] == [
        ("Jane Doe", "Jane Doe"),
        ("John Doe", "John Doe"),
        ("Doe", "Doe"),
    ]


@pytest.mark.parametrize("available", [True, False])
async def test_open_document_says_whether_detection_is_available(
    stub, mocker, available
):
    mocker.patch.object(dv, "redaction_available", return_value=available)
    res = await dv.open_document(ctx=mocker.MagicMock(), file_id=7)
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
    res = await dv.open_document(ctx=mocker.MagicMock(), file_id=7)
    assert res.structured_content["can"] == {"save": can_save}


async def test_open_document_links_to_the_file_in_nextcloud(stub, mocker):
    mocker.patch.object(dv, "browser_base", return_value="https://cloud.example")
    res = await dv.open_document(ctx=mocker.MagicMock(), file_id=7)
    link = "https://cloud.example/index.php/f/7"
    assert res.structured_content["deep_link"] == link
    assert f"Open in Nextcloud: {link}" in res.content[0].text


async def test_open_document_omits_the_link_without_a_browser_base(stub, mocker):
    mocker.patch.object(dv, "browser_base", return_value=None)
    res = await dv.open_document(ctx=mocker.MagicMock(), file_id=7)
    assert res.structured_content["deep_link"] is None
    assert "Open in Nextcloud" not in res.content[0].text


def test_can_save_uses_apply_changes_own_scopes():
    from nextcloud_mcp_server.auth import get_required_scopes

    assert get_required_scopes(dv.apply_changes) == list(dv.SAVE_SCOPES)


# --- preview_changes / apply_changes -------------------------------------------


def _accepted(name: str = "") -> AcceptedElicitation:
    return AcceptedElicitation(data=dv.SaveConfirmation(confirm=True, name=name))


def _redact(page: int = 1, bbox=(0.1, 0.1, 0.5, 0.15)) -> dv.RedactChange:
    return dv.RedactChange(kind="redact", page=page, bbox=bbox)


async def _save(mocker, **kw):
    return await dv.apply_changes(
        ctx=mocker.MagicMock(), file_id=7, changes=[_redact()], etag='"e1"', **kw
    )


def test_a_change_must_name_a_known_kind():
    with pytest.raises(ValidationError):
        dv.RedactChange.model_validate({"page": 1, "bbox": [0.1, 0.1, 0.5, 0.2]})
    with pytest.raises(ValidationError):
        dv.RedactChange.model_validate(
            {"kind": "erase", "page": 1, "bbox": [0.1, 0.1, 0.5, 0.2]}
        )


def test_apply_refuses_a_kind_it_does_not_handle():
    """A kind added to the schema but not to _apply must fail, not be dropped."""
    change = dv.RedactChange.model_construct(
        kind="annotate", page=1, bbox=(0.1, 0.1, 0.5, 0.2)
    )
    with pytest.raises(ValueError, match="annotate"):
        dv._apply(b"%PDF", [change])


def test_change_counts_read_as_plain_english():
    assert dv._describe({"redact": 1}) == "1 redaction"
    assert dv._describe({"redact": 3}) == "3 redactions"


def test_every_viewer_tool_publishes_the_scopes_it_enforces():
    """A host's proxy mints each call's token from _meta; it must match the gate."""
    from nextcloud_mcp_server.auth import get_required_scopes

    bindings = _viewer_apps().tools()
    assert len(bindings) == 7
    for b in bindings:
        published = b.meta[SCOPES_META_KEY]
        assert published == get_required_scopes(b.fn) and published, b.fn.__name__
    write = {
        b.fn.__name__ for b in bindings if "files.write" in b.meta[SCOPES_META_KEY]
    }
    assert write == {"apply_changes"}


def test_the_viewer_resource_publishes_every_scope_its_tools_need():
    """A host lists the viewer's tools with these; the IdP trims them per user."""
    apps = _viewer_apps()
    (binding,) = apps.resources()
    meta = binding.resource.meta
    union = {s for b in apps.tools() for s in b.meta[SCOPES_META_KEY]}
    assert meta[SCOPES_META_KEY] == sorted(union) == ["files.read", "files.write"]
    assert meta["ui"]["csp"]["resourceDomains"] == ["https://cdnjs.cloudflare.com"]


def test_every_viewer_tool_carries_the_view_version_and_its_effect():
    """A host checks freshness from tools/list; the version must match resources/read."""
    apps = _viewer_apps()
    (binding,) = apps.resources()
    version = binding.resource.meta[VERSION_META_KEY]
    assert re.fullmatch(r"[0-9a-f]{16}", version)
    effects = {}
    for b in apps.tools():
        assert b.meta[VERSION_META_KEY] == version, b.fn.__name__
        effects[b.fn.__name__] = b.meta[EFFECT_META_KEY]
        read_only = b.kwargs["annotations"].read_only_hint
        assert read_only is (b.meta[EFFECT_META_KEY] == "read"), b.fn.__name__
    assert effects.pop("apply_changes") == "copy"
    assert set(effects.values()) == {"read"}


@pytest.mark.parametrize("vector_sync", [True, False])
def test_the_server_registers_the_viewer_with_or_without_vector_sync(vector_sync):
    """ADR-043 §2: the viewer needs pymupdf, not the index; _app_extensions imports it."""
    from nextcloud_mcp_server.app import _app_extensions

    settings = SimpleNamespace(vector_sync_enabled=vector_sync)
    (apps,) = _app_extensions(settings)  # ty: ignore[invalid-argument-type]
    assert "open_document" in {b.fn.__name__ for b in apps.tools()}


async def test_open_document_without_vector_sync_skips_the_index(stub, mocker):
    """No Qdrant call, no chunks, and the launch text says why."""
    mocker.patch.object(
        dv, "get_settings", return_value=mocker.MagicMock(vector_sync_enabled=False)
    )
    qdrant = mocker.patch.object(dv, "get_qdrant_client")
    res = await dv.open_document(ctx=mocker.MagicMock(), file_id=7)
    qdrant.assert_not_called()
    assert res.structured_content["chunks"] == []
    assert res.structured_content["page_count"] is None
    assert "no search index on this server" in res.content[0].text


async def test_open_document_says_an_unindexed_file_is_not_indexed_yet(stub, mocker):
    stub_qdrant = mocker.MagicMock()
    stub_qdrant.scroll = mocker.AsyncMock(return_value=([], None))
    mocker.patch.object(
        dv, "get_qdrant_client", mocker.AsyncMock(return_value=stub_qdrant)
    )
    mocker.patch.object(
        dv, "get_settings", return_value=mocker.MagicMock(vector_sync_enabled=True)
    )
    res = await dv.open_document(ctx=mocker.MagicMock(), file_id=7)
    assert res.structured_content["chunks"] == []
    assert "0 indexed chunks (file not indexed yet)" in res.content[0].text


def test_the_viewer_tools_are_app_only():
    tools = {b.fn.__name__: b for b in _viewer_apps().tools()}
    for name in (
        "read_document_text",
        "detect_personal_data",
        "preview_changes",
        "apply_changes",
    ):
        assert tools[name].meta["ui"]["visibility"] == ["app"], name


def _pages_pdf(n: int) -> bytes:
    with pymupdf.open() as doc:
        for i in range(1, n + 1):
            doc.new_page().insert_text((72, 72), f"Secret on page {i}", fontsize=11)
        return doc.tobytes()


async def test_preview_changes_returns_only_the_changed_pages(stub, mocker):
    stub.webdav.read_file.return_value = (_pages_pdf(3), "application/pdf", "e1")
    whole = (0, 0, 1, 1)
    res = await dv.preview_changes(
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
    res = await dv.preview_changes(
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
            "size": dv.MAX_BYTES + 1,
        }
    ]


async def test_staging_refuses_an_oversized_file_before_downloading(stub, mocker):
    """Staging loads the whole PDF into pymupdf, so the whole-file cap stays there."""
    stub.webdav.find_files_by_ids.return_value = _big_pdf_row()
    with pytest.raises(ValueError, match="cap"):
        await dv.open_document(ctx=mocker.MagicMock(), file_id=7, redact_text=["x"])
    stub.webdav.read_file.assert_not_called()


async def test_read_document_bytes_reads_one_page_of_any_size_file(stub, mocker):
    stub.webdav.find_files_by_ids.return_value = _big_pdf_row()
    stub.webdav.read_file_range = mocker.AsyncMock(
        return_value=(b"%PDF", dv.MAX_BYTES + 1, "e1")
    )
    res = await dv.read_document_bytes(
        ctx=mocker.MagicMock(), file_id=7, offset=0, length=4, etag='"e1"'
    )
    s = res.structured_content
    assert not res.is_error
    assert (s["offset"], s["length"], s["size"]) == (0, 4, dv.MAX_BYTES + 1)
    stub.webdav.read_file_range.assert_called_once_with("/Docs/report.pdf", 0, 4)
    stub.webdav.read_file.assert_not_called()


async def test_read_document_bytes_reports_a_changed_file_as_a_conflict(stub, mocker):
    stub.webdav.read_file_range = mocker.AsyncMock(return_value=(b"%PDF", 4, "e2"))
    res = await dv.read_document_bytes(ctx=mocker.MagicMock(), file_id=7, etag='"e1"')
    assert res.is_error
    assert res.structured_content == {"conflict": True, "etag": "e2"}


async def test_read_document_bytes_refuses_an_offset_past_the_end(stub, mocker):
    stub.webdav.find_files_by_ids.return_value = [
        {"path": "/Docs/report.pdf", "content_type": "application/pdf", "size": 10}
    ]
    stub.webdav.read_file_range = mocker.AsyncMock()
    with pytest.raises(ValueError, match="past the end"):
        await dv.read_document_bytes(ctx=mocker.MagicMock(), file_id=7, offset=10)
    stub.webdav.read_file_range.assert_not_called()


async def test_a_file_that_shrinks_mid_read_is_a_conflict(stub, mocker):
    """The listed size allowed the offset, but the read says it is past the end."""
    stub.webdav.find_files_by_ids.return_value = [
        {"path": "/Docs/report.pdf", "content_type": "application/pdf", "size": 10}
    ]
    stub.webdav.read_file_range = mocker.AsyncMock(return_value=(b"", 4, None))
    res = await dv.read_document_bytes(
        ctx=mocker.MagicMock(), file_id=7, offset=6, etag='"e1"'
    )
    assert res.is_error and res.structured_content["conflict"] is True


async def test_read_document_bytes_falls_back_to_the_listed_size(stub, mocker):
    """No Content-Range: the size must not shrink to this page, or the view stops."""
    stub.webdav.find_files_by_ids.return_value = [
        {"path": "/Docs/report.pdf", "content_type": "application/pdf", "size": 10}
    ]
    stub.webdav.read_file_range = mocker.AsyncMock(return_value=(b"%PDF", None, "e1"))
    res = await dv.read_document_bytes(ctx=mocker.MagicMock(), file_id=7, length=4)
    assert res.structured_content["size"] == 10


async def test_read_document_bytes_reads_an_empty_file_as_one_empty_page(stub, mocker):
    stub.webdav.find_files_by_ids.return_value = [
        {"path": "/Docs/report.pdf", "content_type": "application/pdf", "size": 0}
    ]
    stub.webdav.read_file_range = mocker.AsyncMock(return_value=(b"", 0, None))
    res = await dv.read_document_bytes(ctx=mocker.MagicMock(), file_id=7, etag='"e1"')
    s = res.structured_content
    assert not res.is_error and (s["length"], s["size"]) == (0, 0)


def test_read_document_bytes_publishes_offset_and_its_page_cap():
    """Astrolabe picks the paged viewer from ``offset`` in tools/list (ADR-043 §7)."""
    from mcp.server.mcpserver.tools import Tool

    props = Tool.from_function(dv.read_document_bytes).parameters["properties"]
    assert {"offset", "length", "etag"} <= props.keys()
    assert props["length"]["maximum"] == dv.READ_PAGE_BYTES


async def test_read_document_bytes_refuses_a_text_file(stub, mocker):
    stub.webdav.find_files_by_ids.return_value = [
        {"path": "/Docs/notes.txt", "content_type": "text/plain"}
    ]
    with pytest.raises(ValueError, match="not a PDF or an image"):
        await dv.read_document_bytes(ctx=mocker.MagicMock(), file_id=7)


async def test_read_document_bytes_serves_an_image_with_its_type(stub, mocker):
    stub.webdav.find_files_by_ids.return_value = [
        {"path": "/Photos/a.png", "content_type": "image/png; charset=binary"}
    ]
    stub.webdav.read_file_range = mocker.AsyncMock(return_value=(b"\x89PNG", 4, "e1"))
    res = await dv.read_document_bytes(ctx=mocker.MagicMock(), file_id=7, etag='"e1"')
    assert res.structured_content["mime_type"] == "image/png"


@pytest.mark.parametrize(
    ("content_type", "path", "mode"),
    [
        ("application/pdf", "/a.pdf", "pdf"),
        ("image/svg+xml", "/a.svg", "image"),  # shown as an image, not as XML text
        ("text/markdown", "/Readme.md", "text"),
        ("application/zip", "/a.zip", None),
    ],
)
async def test_open_document_reports_how_the_view_shows_the_file(
    stub, mocker, content_type, path, mode
):
    stub.webdav.find_files_by_ids.return_value = [
        {"path": path, "content_type": content_type}
    ]
    res = await dv.open_document(ctx=mocker.MagicMock(), file_id=7)
    assert res.structured_content["mode"] == mode


def _text_file(stub, text: str, etag: str = "e1") -> None:
    stub.webdav.find_files_by_ids.return_value = [
        {"path": "/Docs/notes.md", "content_type": "text/markdown", "size": 100}
    ]
    stub.webdav.read_file.return_value = (text.encode(), "text/markdown", etag)


async def test_read_document_text_pages_by_code_point(stub, mocker):
    """Offsets count code points, like the index's chunk offsets, not bytes."""
    _text_file(stub, "a\N{GRINNING FACE}bc")
    pages, offset, size = [], 0, 1
    while offset < size:
        s = (
            await dv.read_document_text(
                ctx=mocker.MagicMock(), file_id=7, offset=offset, window=2, etag='"e1"'
            )
        ).structured_content
        pages.append(s["text"])
        offset, size = offset + s["length"], s["size"]
    assert pages == ["a\N{GRINNING FACE}", "bc"]
    assert s["mime_type"] == "text/markdown"


@pytest.mark.parametrize(
    ("raw", "text"),
    [
        ("\ufeffHello".encode(), "Hello"),  # a UTF-8 BOM is not text: offset 0 is "H"
        ("caf\u00e9".encode("cp1252"), "caf\u00e9"),  # not UTF-8: read as cp1252
    ],
)
async def test_read_document_text_decodes_as_the_indexer_does(stub, mocker, raw, text):
    """Chunk offsets count into the indexer's decode, so the viewer must match it."""
    _text_file(stub, "")
    stub.webdav.read_file.return_value = (raw, "text/plain", "e1")
    res = await dv.read_document_text(ctx=mocker.MagicMock(), file_id=7)
    assert res.structured_content["text"] == text


async def test_read_document_text_caps_the_downloaded_size(stub, mocker):
    """The listed size can be missing; the download itself is checked too."""
    stub.webdav.find_files_by_ids.return_value = [
        {"path": "/a.txt", "content_type": "text/plain"}
    ]
    stub.webdav.read_file.return_value = (b"x" * (dv.MAX_BYTES + 1), "text/plain", "e1")
    with pytest.raises(ValueError, match="cap"):
        await dv.read_document_text(ctx=mocker.MagicMock(), file_id=7)


async def test_read_document_text_reads_an_empty_file_as_one_empty_page(stub, mocker):
    _text_file(stub, "")
    s = (
        await dv.read_document_text(ctx=mocker.MagicMock(), file_id=7, etag='"e1"')
    ).structured_content
    assert (s["length"], s["size"], s["text"]) == (0, 0, "")


async def test_read_document_text_reports_a_changed_file_as_a_conflict(stub, mocker):
    _text_file(stub, "hello", etag="e2")
    res = await dv.read_document_text(ctx=mocker.MagicMock(), file_id=7, etag='"e1"')
    assert res.is_error
    assert res.structured_content == {"conflict": True, "etag": "e2"}


async def test_read_document_text_refuses_an_offset_past_the_end(stub, mocker):
    _text_file(stub, "hello")
    with pytest.raises(ValueError, match="past the end"):
        await dv.read_document_text(ctx=mocker.MagicMock(), file_id=7, offset=5)


async def test_read_document_text_refuses_a_pdf(stub, mocker):
    with pytest.raises(ValueError, match="not a text file"):
        await dv.read_document_text(ctx=mocker.MagicMock(), file_id=7)
    stub.webdav.read_file.assert_not_called()


async def test_read_document_text_refuses_a_file_over_the_cap(stub, mocker):
    stub.webdav.find_files_by_ids.return_value = [
        {"path": "/a.txt", "content_type": "text/plain", "size": dv.MAX_BYTES + 1}
    ]
    with pytest.raises(ValueError, match="cap"):
        await dv.read_document_text(ctx=mocker.MagicMock(), file_id=7)
    stub.webdav.read_file.assert_not_called()


def test_read_document_text_publishes_offset_window_and_etag():
    """Astrolabe probes these names (agreed on Deck #1771); renaming one is breaking."""
    from mcp.server.mcpserver.tools import Tool

    props = Tool.from_function(dv.read_document_text).parameters["properties"]
    assert {"offset", "window", "etag"} <= props.keys()
    assert props["window"]["maximum"] == dv.READ_TEXT_CHARS


async def test_save_reports_a_region_off_the_document_as_an_error(stub, mocker):
    stub.webdav.write_file = mocker.AsyncMock()
    res = await dv.apply_changes(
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


# --- served resource -----------------------------------------------------------


def test_every_external_script_is_pinned_with_sri():
    """Bumping a pdf.js URL without its hash must fail here, not in a browser."""
    tags = re.findall(
        r"<script\b[^>]*(?<![\w-])src=[^>]*>", dv._VIEWER_FILE.read_text()
    )
    # The shared bridge is ours and inlined at serve time, not an external pin.
    tags = [t for t in tags if 'src="../_shared/' not in t]
    assert len(tags) == 2
    for tag in tags:
        assert 'src="https://cdnjs.cloudflare.com/' in tag
        # The algorithms _SCRIPT_TAG accepts, each with its base64 digest length.
        assert re.search(
            r'integrity="(sha256-[A-Za-z0-9+/]{43}=|sha384-[A-Za-z0-9+/]{64}'
            r'|sha512-[A-Za-z0-9+/]{86}==)"',
            tag,
        ), tag
        assert 'crossorigin="anonymous"' in tag


def test_served_viewer_loads_no_external_script():
    """claude.ai ignores csp.resourceDomains, so pdf.js must arrive inline.

    Also fails when a pinned tag is bumped without replacing the vendored file.
    """
    html = dv._viewer_html()
    assert re.findall(r"<script\b[^>]*(?<![\w-])src=", html) == []
    assert html.count('<script type="module">/* pdf') == 2
    # an inlined file containing "</script" would end its block early
    assert html.count("<script") == html.count("</script>")


def test_served_viewer_embeds_the_wasm_image_decoders():
    """pdf.js 4+ decodes JPEG 2000/JBIG2 (scans) only with these; without them
    claude.ai rendered every page of a scanned PDF blank."""
    html = dv._viewer_html()
    blocks = dict(
        re.findall(r'data-src="[^"]*/([\w.-]+\.wasm)"[^>]*>([^<]*)</script>', html)
    )
    assert set(blocks) == {"openjpeg.wasm", "jbig2.wasm"}
    for name, b64 in blocks.items():
        assert base64.b64decode(b64) == (dv._VENDOR_DIR / name).read_bytes()


def test_wasm_pins_follow_the_pdfjs_version():
    """Renovate bumps only the cdnjs tags; a decoder from another pdf.js
    version may not match the worker's expectations."""
    html = dv._VIEWER_FILE.read_text()
    script_versions = set(re.findall(r"/pdf\.js/([\w.-]+)/", html))
    wasm_versions = {m["ver"] for m in dv._WASM_TAG.finditer(html)}
    assert len(script_versions) == 1
    assert wasm_versions == script_versions


def test_a_wasm_file_is_embedded_only_when_it_matches_its_pin(tmp_path, monkeypatch):
    data = b"\0asm fake"
    (tmp_path / "openjpeg.wasm").write_bytes(data)
    monkeypatch.setattr(dv, "_VENDOR_DIR", tmp_path)
    tag = (
        '<script type="application/wasm" data-src="https://cdn.jsdelivr.net/npm/'
        'pdfjs-dist@6.5.438/wasm/openjpeg.wasm" integrity="sha384-'
        + "A" * 64
        + '"></script>'
    )
    assert dv._embed_vendored_wasm(tag) == tag
    absent = tag.replace("openjpeg", "absent")
    assert dv._embed_vendored_wasm(absent) == absent
    good = tag.replace("sha384-" + "A" * 64, dv.sri_digest("sha384", data))
    embedded = base64.b64encode(data).decode()
    assert dv._embed_vendored_wasm(good) == good.replace(
        "></script>", f">{embedded}</script>"
    )


@pytest.mark.parametrize("alg", ["sha256", "sha384", "sha512"])
def test_a_module_tag_is_inlined_as_a_module_under_any_sri_algorithm(
    tmp_path, monkeypatch, alg
):
    """cdnjs's own SRI for pdf.js is sha512; a Renovate repin may switch algorithms."""
    (tmp_path / "x.min.mjs").write_bytes(b"globalThis.x = 1;")
    monkeypatch.setattr(dv, "_VENDOR_DIR", tmp_path)
    sri = dv.sri_digest(alg, b"globalThis.x = 1;")
    tag = (
        '<script type="module" src="https://cdnjs.cloudflare.com/ajax/libs/x/1.0.0/x.min.mjs"'
        f' integrity="{sri}" crossorigin="anonymous"></script>'
    )
    out = dv._inline_vendored_scripts(tag)
    assert out.startswith('<script type="module">') and "globalThis.x = 1;" in out


def test_sync_script_reads_pins_exactly_like_the_server():
    """scripts/sync_pdfjs.py is stdlib-only, so it carries its own copy of the tag regex."""
    spec = importlib.util.spec_from_file_location(
        "sync_pdfjs", Path(__file__).parents[3] / "scripts" / "sync_pdfjs.py"
    )
    assert spec and spec.loader
    sync = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(sync)
    assert sync.SCRIPT_TAG.pattern == dv._SCRIPT_TAG.pattern
    assert sync.WASM_TAG.pattern == dv._WASM_TAG.pattern
    stale = dv._VIEWER_FILE.read_text().replace(
        "pdfjs-dist@6.5.438/", "pdfjs-dist@1.0.0/"
    )
    assert sync.follow_pdfjs_version(stale) == dv._VIEWER_FILE.read_text()
    assert sync.VIEWER_FILE == dv._VIEWER_FILE.resolve()
    assert sync.VENDOR_DIR == dv._VENDOR_DIR.resolve()
    for alg in ("sha256", "sha384", "sha512"):
        assert sync.sri_digest(alg, b"pdf.js") == dv.sri_digest(alg, b"pdf.js")


@st.composite
def _script_enders(draw) -> bytes:
    """JavaScript holding ``</script`` (any case) or ``<!--`` somewhere."""
    marker = draw(
        st.sampled_from(["</script", "<!--"]).flatmap(
            lambda m: st.tuples(*[st.sampled_from([c.lower(), c.upper()]) for c in m])
        )
    )
    text = draw(st.text(st.characters(codec="utf-8"), max_size=20))
    at = draw(st.integers(0, len(text)))
    return (text[:at] + "".join(marker) + text[at:]).encode()


@settings(suppress_health_check=[HealthCheck.function_scoped_fixture])
@given(data=_script_enders())
@example(data=b"var s = '</SCRIPT><script>alert(1)';")
@example(data=b"var s = '<!-- <script>';")
def test_a_vendored_file_that_would_end_the_script_is_not_inlined(
    tmp_path, monkeypatch, data
):
    """The vendored file is rewritten per example, so the shared tmp_path is safe."""
    (tmp_path / "x.min.js").write_bytes(data)
    monkeypatch.setattr(dv, "_VENDOR_DIR", tmp_path)
    tag = (
        '<script src="https://cdnjs.cloudflare.com/ajax/libs/x/1.0.0/x.min.js"'
        f' integrity="{dv.sri_digest("sha384", data)}" crossorigin="anonymous"></script>'
    )
    assert dv._inline_vendored_scripts(tag) == tag


def test_a_vendored_file_that_misses_its_pin_is_not_inlined(tmp_path, monkeypatch):
    (tmp_path / "pdf.min.js").write_text("tampered")
    monkeypatch.setattr(dv, "_VENDOR_DIR", tmp_path)
    tag = (
        '<script src="https://cdnjs.cloudflare.com/ajax/libs/pdf.js/3.11.174/pdf.min.js"'
        ' integrity="sha384-' + "A" * 64 + '" crossorigin="anonymous"></script>'
    )
    assert dv._inline_vendored_scripts(tag) == tag
    assert dv._inline_vendored_scripts(tag.replace("pdf.min", "absent")) == tag.replace(
        "pdf.min", "absent"
    )


def test_vendored_pdfjs_reaches_the_docker_image():
    """.dockerignore is a whitelist; a vendored file it drops leaves the cdnjs tag
    in place, which claude.ai's CSP blocks (the viewer never renders there)."""
    from fnmatch import fnmatch

    root = Path(__file__).resolve().parents[3]
    keep = [
        line[1:]
        for line in (root / ".dockerignore").read_text().splitlines()
        if line.startswith("!")
    ]
    vendored = [
        p.relative_to(root).as_posix()
        for pattern in ("*.mjs", "*.wasm", "LICENSE_*")
        for p in dv._VENDOR_DIR.glob(pattern)
    ]
    assert len(vendored) >= 4
    # shortcut: fnmatch approximates Docker's pattern matching; fine for these globs.
    assert [p for p in vendored if not any(fnmatch(p, k) for k in keep)] == []


# --- EXCLUDED_TAGS ------------------------------------------------------------
async def _call_open(ctx):
    return await dv.open_document(ctx=ctx, file_id=7)


async def _call_chunks(ctx):
    return await dv.read_document_chunks(ctx=ctx, file_id=7)


async def _call_bytes(ctx):
    return await dv.read_document_bytes(ctx=ctx, file_id=7)


async def _call_text(ctx):
    return await dv.read_document_text(ctx=ctx, file_id=7)


async def _call_detect(ctx):
    return await dv.detect_personal_data(ctx=ctx, file_id=7)


async def _call_preview(ctx):
    return await dv.preview_changes(ctx=ctx, file_id=7, changes=[_redact()], etag="e1")


async def _call_save(ctx):
    return await dv.apply_changes(
        ctx=ctx, file_id=7, changes=[_redact()], etag="e1", confirmation=_accepted()
    )


# Tools that raise; the others report the denial as an error result.
_RAISING = [_call_open, _call_chunks, _call_bytes, _call_text, _call_preview]
_RESULT = [_call_detect, _call_save]
_ROWS = {
    "tagged file": ["/Docs/report.pdf"],
    "file in a tagged folder": ["/Private/sub/report.pdf"],
    "file mounted twice, one path excluded": ["/Shared/report.pdf", "/Private/r.pdf"],
}


@pytest.fixture
def excluded(stub, mocker):
    """EXCLUDED_TAGS=no-ai, tagging Docs/report.pdf and the folder Private."""
    mocker.patch.object(dv, "redaction_available", return_value=True)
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
    stub.qdrant_getter = mocker.patch.object(
        dv, "get_qdrant_client", mocker.AsyncMock()
    )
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
async def test_raising_viewer_tools_deny_an_excluded_file(
    excluded, mocker, call, paths
):
    _set_rows(excluded, paths)
    ctx = mocker.MagicMock()
    with pytest.raises(ValueError, match="Access denied") as err:
        await call(ctx)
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
    out = await dv._confirm_save(ctx, 7)
    assert isinstance(out, dv.SaveConfirmation)


async def test_the_save_prompt_is_shown_for_an_untagged_file(excluded, mocker):
    _set_rows(excluded, ["/Public/report.pdf"])
    out = await dv._confirm_save(mocker.MagicMock(), 7)
    assert not isinstance(out, dv.SaveConfirmation)


async def test_an_untagged_file_still_opens_with_excluded_tags_set(excluded, mocker):
    _set_rows(excluded, ["/Public/report.pdf", "/Shared/report.pdf"])
    excluded.webdav.read_file.return_value = (PDF, "application/pdf", "e1")
    res = await dv.preview_changes(
        ctx=mocker.MagicMock(), file_id=7, changes=[_redact()], etag="e1"
    )
    assert not res.is_error and res.structured_content["data_b64"]
    excluded.webdav.get_tag_by_name.assert_awaited_once_with("no-ai")


async def test_a_failed_tag_lookup_keeps_the_file_visible(excluded, mocker):
    """The shared resolver fails open per tag; the viewer inherits that."""
    excluded.webdav.get_tag_by_name.side_effect = RuntimeError("systemtags down")
    res = await dv.preview_changes(
        ctx=mocker.MagicMock(), file_id=7, changes=[_redact()], etag="e1"
    )
    assert not res.is_error


async def test_no_tag_lookup_happens_without_excluded_tags(stub, mocker):
    mocker.patch(
        "nextcloud_mcp_server.server.tag_exclusion.get_settings",
        return_value=SimpleNamespace(excluded_tags=""),
    )
    stub.webdav.get_tag_by_name = mocker.AsyncMock()
    stub.webdav.get_files_by_tag = mocker.AsyncMock()
    res = await dv.open_document(ctx=mocker.MagicMock(), file_id=7)
    assert res.structured_content["path"] == "/Docs/report.pdf"
    stub.webdav.get_tag_by_name.assert_not_awaited()
    stub.webdav.get_files_by_tag.assert_not_awaited()


@pytest.mark.unit
def test_the_view_destroys_pdfjs_documents_through_their_loading_task():
    """pdf.js 6 has no PDFDocumentProxy.destroy(): calling it threw after a
    copy was saved ("previewPdf?.destroy is not a function")."""
    html = dv._VIEWER_FILE.read_text()
    calls = re.findall(r"([\w?.]+)\.destroy\(\)", html)
    assert calls, "the view no longer frees pdf.js documents"
    assert all(c.endswith("loadingTask") for c in calls), calls
