"""Adding every match of a search keeps to the filters it was given (ADR-046 §5)."""

from types import SimpleNamespace

import pytest

from nextcloud_mcp_server.baskets import bulk
from nextcloud_mcp_server.baskets.workflow import WorkflowError
from nextcloud_mcp_server.search import access_filter, exact, verification

pytestmark = pytest.mark.unit


@pytest.fixture
def searched(monkeypatch):
    """The searches made and what was logged, with ``allowed`` set by the admin."""
    seen = SimpleNamespace(searches=[], logged="", allowed=None)

    async def search(_self, _query, _user, *, doc_type, **kwargs):
        bounds = (kwargs["modified_after"], kwargs["modified_before"])
        seen.searches.append((doc_type, *bounds))
        return []

    async def scope(*_):
        return SimpleNamespace(owners=["u"], share_root_ids=[])

    async def allowed(*_):
        return seen.allowed

    async def verify(_nc, found):
        return found, 0

    async def add(_nc, _workflow, _id, _items, logged, _truncated):
        seen.logged = logged

    monkeypatch.setattr(exact.ExactMatchAlgorithm, "search", search)
    monkeypatch.setattr(access_filter, "list_accessible_scope", scope)
    monkeypatch.setattr(verification, "verify_search_results", verify)
    monkeypatch.setattr(bulk, "allowed_doc_types", allowed)
    monkeypatch.setattr(bulk, "_add", add)
    monkeypatch.setattr(
        bulk, "get_settings", lambda: SimpleNamespace(vector_sync_enabled=True)
    )
    return seen


NC = SimpleNamespace(username="u", sharing=None, webdav=None)


async def test_types_and_dates_limit_the_search_and_are_logged(searched):
    await bulk.add_from_search(
        NC,
        "w",
        1,
        "Ann",
        doc_types=["note", "file"],
        modified_after="2026-01-01T00:00:00Z",
    )
    assert searched.searches == [("file", 1767225600, None), ("note", 1767225600, None)]
    assert searched.logged.endswith(
        ", of type file, note, modified after 2026-01-01T00:00:00Z"
    )


async def test_a_type_the_admin_turned_off_stays_off(searched):
    searched.allowed = frozenset({"note"})
    await bulk.add_from_search(NC, "w", 1, "Ann", doc_types=["note", "file"])
    assert [s[0] for s in searched.searches] == ["note"]


@pytest.mark.parametrize(
    "dates",
    [
        {"modified_after": "soon"},
        {"modified_after": "2026-02-01", "modified_before": "2026-01-01"},
    ],
)
async def test_dates_that_cannot_be_right_are_refused(searched, dates):
    with pytest.raises(WorkflowError, match="modified_after"):
        await bulk.add_from_search(NC, "w", 1, "Ann", **dates)
    assert searched.searches == []
