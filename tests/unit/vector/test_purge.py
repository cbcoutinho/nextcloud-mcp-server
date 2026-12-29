"""Unit tests for global purge-by-doc-type (admin consent enforcement)."""

from __future__ import annotations

import pytest

from nextcloud_mcp_server.vector.purge import purge_doc_types
from nextcloud_mcp_server.vector.store import Eq, factory

pytestmark = pytest.mark.unit


class _FakeStore:
    """Counts per doc_type from ``counts``; ``delete_where`` optionally raises
    for given doc_types. Records the delete filters it gets."""

    def __init__(self, counts: dict[str, int], delete_raises) -> None:
        self.counts = dict(counts)
        self.delete_raises = delete_raises or set()
        self.deletes: list = []

    async def count(self, flt):
        return self.counts.get(flt.value, 0)

    async def delete_where(self, flt):
        if flt.value in self.delete_raises:
            raise RuntimeError(f"delete failed for {flt.value}")
        self.deletes.append(flt)
        self.counts.pop(flt.value, None)


def _patch_qdrant(monkeypatch, *, counts: dict[str, int], delete_raises=None):
    """Put a fake store in place of the configured one."""
    store = _FakeStore(counts, delete_raises)
    monkeypatch.setattr(factory, "_override", store)
    return store


async def test_purges_each_doc_type_and_reports_counts(monkeypatch):
    client = _patch_qdrant(monkeypatch, counts={"file": 7, "note": 3})

    result = await purge_doc_types(["file", "note"])

    assert result == {"file": 7, "note": 3}
    assert client.deletes == [Eq("doc_type", "file"), Eq("doc_type", "note")]


async def test_purge_is_owner_agnostic_global(monkeypatch):
    # The admin disable is global, so the delete filter must match by doc_type
    # ONLY — no owner_id/user_id condition that would scope it to one user.
    client = _patch_qdrant(monkeypatch, counts={"file": 1})

    await purge_doc_types(["file"])

    # Exactly one condition, on doc_type: the same selection as before.
    assert client.deletes == [Eq("doc_type", "file")]


async def test_dedupes_doc_types(monkeypatch):
    client = _patch_qdrant(monkeypatch, counts={"file": 2})

    result = await purge_doc_types(["file", "file"])

    assert result == {"file": 2}
    assert len(client.deletes) == 1


async def test_zero_points_is_safe(monkeypatch):
    _patch_qdrant(monkeypatch, counts={})
    assert await purge_doc_types(["deck_card"]) == {"deck_card": 0}


async def test_partial_failure_returns_partial(monkeypatch):
    _patch_qdrant(
        monkeypatch,
        counts={"file": 5, "note": 4},
        delete_raises={"note"},
    )
    # "note" delete fails, "file" succeeds — partial progress is returned.
    result = await purge_doc_types(["file", "note"])
    assert result == {"file": 5}


async def test_total_failure_raises(monkeypatch):
    _patch_qdrant(monkeypatch, counts={"file": 5}, delete_raises={"file"})
    with pytest.raises(RuntimeError):
        await purge_doc_types(["file"])
