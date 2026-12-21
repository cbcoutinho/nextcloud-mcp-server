"""Unit tests for the length-preserving zero-width normaliser."""

import pytest
from hypothesis import given
from hypothesis import strategies as st

from nextcloud_mcp_server.document_processors._text_normalize import (
    normalize_zero_width,
)
from nextcloud_mcp_server.document_processors.pymupdf import PyMuPDFProcessor

pytestmark = pytest.mark.unit


def test_zero_width_space_becomes_space():
    assert normalize_zero_width("alpha\u200bbeta\u200bgamma") == "alpha beta gamma"


@pytest.mark.parametrize("ch", ["\u200c", "\u200d", "\u2060", "\ufeff"])
def test_joiners_and_no_break_marks_unchanged(ch):
    text = f"ab{ch}cd ef"
    assert normalize_zero_width(text) == text


@given(
    st.text(
        alphabet=st.sampled_from(
            ["a", "Z", " ", "\n", "\u200b", "\u200c", "\u200d", "\u2060", "\ufeff"]
        )
    )
    | st.text()
)
def test_length_is_preserved(text):
    out = normalize_zero_width(text)
    assert len(out) == len(text)
    assert "\u200b" not in out


def test_pymupdf_build_text_normalises_each_page():
    pages = [
        {"text": "First\u200bpage\u200btext.\n", "metadata": {"page": 1}},
        {"text": "Second\u200bpage\u200bhere.", "metadata": {"page": 2}},
    ]
    metadata: dict = {}

    text = PyMuPDFProcessor(extract_images=False)._build_text_and_metadata(
        pages, None, metadata
    )

    assert text == "First page text.\nSecond page here."
    first_len = len(pages[0]["text"])
    assert metadata["page_boundaries"] == [
        {"page": 1, "start_offset": 0, "end_offset": first_len},
        {"page": 2, "start_offset": first_len, "end_offset": len(text)},
    ]
