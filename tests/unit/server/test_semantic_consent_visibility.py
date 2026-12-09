"""Consent narrowing is reported back to the caller, not just applied.

``nc_semantic_search`` drops requested doc types the Astrolabe consent
allow-set excludes, and ``nc_get_vector_sync_status`` reports which indexed
types that allow-set excludes. Without these fields an excluded type looks
exactly like an empty index (Deck card #2238).
"""

from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import pytest

from nextcloud_mcp_server.server import semantic
from nextcloud_mcp_server.vector.scanner import INDEXED_DOC_TYPES
from tests.unit.server.test_semantic_search_metrics import _run
from tests.unit.vector.test_image_counts import counts  # noqa: F401 (fixture)

pytestmark = pytest.mark.unit


# --- nc_semantic_search ------------------------------------------------------


def test_short_circuit_reports_every_requested_type_consent_removed():
    _, result = _run(
        allowed=frozenset({"note"}), doc_types=["collective_page", "deck_card"]
    )

    assert result.results == []
    assert result.total_found == 0
    assert result.consent_excluded_doc_types == ["collective_page", "deck_card"]


def test_narrowed_search_reports_only_the_removed_types():
    _, narrowed = _run(
        allowed=frozenset({"note", "file"}), doc_types=["note", "collective_page"]
    )
    _, baseline = _run(allowed=None, doc_types=["note"])

    assert narrowed.consent_excluded_doc_types == ["collective_page"]
    assert narrowed.results == baseline.results
    assert narrowed.total_found == baseline.total_found


@pytest.mark.parametrize(
    ("allowed", "doc_types"),
    [
        (None, ["collective_page"]),  # no restriction
        (frozenset({"note"}), None),  # nothing requested explicitly
        (frozenset({"note", "file"}), ["note"]),  # nothing removed
    ],
)
def test_field_is_absent_when_consent_removed_nothing_requested(allowed, doc_types):
    _, result = _run(allowed=allowed, doc_types=doc_types)

    assert result.consent_excluded_doc_types is None


# --- nc_get_vector_sync_status ----------------------------------------------


def _client(allowed, monkeypatch, *, fails: bool = False) -> None:
    get_client = (
        AsyncMock(side_effect=RuntimeError("no auth"))
        if fails
        else AsyncMock(return_value=SimpleNamespace(username="alice"))
    )
    monkeypatch.setattr(semantic, "get_client", get_client)
    monkeypatch.setattr(semantic, "allowed_doc_types", AsyncMock(return_value=allowed))


async def test_status_lists_indexed_types_the_allow_set_excludes(
    counts,  # noqa: F811
    monkeypatch,
):
    _client(frozenset({"note", "file", "calendar"}), monkeypatch)

    result = await semantic.nc_get_vector_sync_status(MagicMock())

    assert result.consent_excluded_doc_types == sorted(
        INDEXED_DOC_TYPES - {"note", "file"}
    )
    assert "collective_page" in result.consent_excluded_doc_types


async def test_status_reports_an_empty_list_when_nothing_is_excluded(
    counts,  # noqa: F811
    monkeypatch,
):
    _client(frozenset(INDEXED_DOC_TYPES), monkeypatch)

    result = await semantic.nc_get_vector_sync_status(MagicMock())

    assert result.consent_excluded_doc_types == []


async def test_status_reports_null_when_unrestricted(counts, monkeypatch):  # noqa: F811
    _client(None, monkeypatch)

    result = await semantic.nc_get_vector_sync_status(MagicMock())

    assert result.consent_excluded_doc_types is None


async def test_status_reports_null_when_the_lookup_fails(counts, monkeypatch):  # noqa: F811
    _client(frozenset(), monkeypatch, fails=True)

    result = await semantic.nc_get_vector_sync_status(MagicMock())

    assert result.consent_excluded_doc_types is None
    assert result.status == "idle"  # the rest of the status is unaffected
