"""Clearing failed documents on both real stores (Deck #2826).

Seeds invented documents into Qdrant (in memory) and Lance (temporary folder):
two terminal dead-letter markers, one soft marker, one failed file placeholder
and one indexed document, then clears through ``clear_failed_documents``.
"""

from __future__ import annotations

from collections.abc import AsyncIterator
from typing import Any

import pytest

from nextcloud_mcp_server.config import get_settings
from nextcloud_mcp_server.vector import dead_letter, payload_keys, placeholder
from nextcloud_mcp_server.vector.collection_metadata import build_embedding_identity
from nextcloud_mcp_server.vector.dead_letter import (
    PLACEHOLDER_FAILED_REASON,
    RedriveError,
    clear_failed_documents,
)
from nextcloud_mcp_server.vector.store import ChunkRecord, Eq, SparseVector
from nextcloud_mcp_server.vector.store.factory import set_vector_store_override

pytestmark = pytest.mark.unit

DIM = 4
ETAG = "etag-1"
SIG = "sig-1"
USER = "alice"
ZERO = (0.0,) * DIM
EMPTY = SparseVector((), ())

INDEXED_DOC = "100"
ERROR_DOC = "101"
TIMEOUT_DOC = "102"
SOFT_DOC = "103"
PLACEHOLDER_DOC = "104"


def _marker(doc_id: str, reason: str, *, terminal: bool = True) -> ChunkRecord:
    return ChunkRecord(
        id=dead_letter._generate_dead_letter_id("file", doc_id),
        payload={
            "doc_id": doc_id,
            "doc_type": "file",
            "is_placeholder": True,
            dead_letter.DEAD_LETTER_KEY: terminal,
            dead_letter.ATTEMPTS_KEY: 1,
            "etag": ETAG,
            "tiers_sig": SIG,
            "reason": reason,
            "failed_at": 1_700_000_000,
            "file_path": f"/Invented/doc-{doc_id}.pdf",
            dead_letter.PARSE_REV_KEY: dead_letter.PARSE_REV,
        },
        dense=ZERO,
        sparse=EMPTY,
    )


def _failed_placeholder(doc_id: str) -> ChunkRecord:
    return ChunkRecord(
        id=placeholder._generate_placeholder_id("file", doc_id),
        payload={
            "user_id": USER,
            "doc_id": doc_id,
            "doc_type": "file",
            "is_placeholder": True,
            "status": "failed",
            "modified_at": 1_700_000_000,
            "etag": ETAG,
            "queued_at": 1_700_000_000,
            "file_path": f"/Invented/doc-{doc_id}.pdf",
        },
        dense=ZERO,
        sparse=EMPTY,
    )


def _indexed_chunks() -> list[ChunkRecord]:
    return [
        ChunkRecord(
            id=f"00000000-0000-0000-0000-00000000000{i}",
            payload={
                "user_id": USER,
                "doc_id": INDEXED_DOC,
                "doc_type": "file",
                "is_placeholder": False,
                "etag": ETAG,
                "modified_at": 100,
                payload_keys.EMBEDDING_IDENTITY: build_embedding_identity(
                    get_settings()
                ),
                "chunk_index": i,
                "excerpt": f"invented text {i}",
                "file_path": "/Invented/indexed.pdf",
            },
            dense=tuple(1.0 if j == i else 0.0 for j in range(DIM)),
            sparse=SparseVector((i,), (1.0,)),
        )
        for i in range(2)
    ]


SEED = [
    *_indexed_chunks(),
    _marker(ERROR_DOC, "error"),
    _marker(TIMEOUT_DOC, "timeout"),
    _marker(SOFT_DOC, "embed_error", terminal=False),
    _failed_placeholder(PLACEHOLDER_DOC),
]


async def _qdrant(_tmp_path) -> AsyncIterator[Any]:
    from qdrant_client import AsyncQdrantClient

    from nextcloud_mcp_server.vector.store.qdrant import QdrantVectorStore

    client = AsyncQdrantClient(location=":memory:")
    try:
        yield QdrantVectorStore(
            client, "failures", dense_dimension=DIM, image_dimension=DIM
        )
    finally:
        await client.close()


async def _lance(tmp_path) -> AsyncIterator[Any]:
    from nextcloud_mcp_server.vector.store.lance import Bm25Params, LanceVectorStore

    yield LanceVectorStore(
        str(tmp_path),
        "failures",
        bm25_params=Bm25Params(k=1.2, b=0.75, avg_len=256.0),
        dense_dimension=DIM,
        image_dimension=DIM,
    )


STORES = {"qdrant": _qdrant, "lance": _lance}


@pytest.fixture(params=sorted(STORES))
async def store(request, tmp_path, mocker):
    # The embedding provider is never needed to clear: a call would fail here.
    provider = mocker.MagicMock()
    mocker.patch.object(dead_letter, "get_provider", return_value=provider)
    mocker.patch.object(placeholder, "get_provider", return_value=provider)
    async for s in STORES[request.param](tmp_path):
        await s.ensure_ready()
        await s.upsert_chunks(SEED)
        set_vector_store_override(s)
        s.test_provider = provider
        try:
            yield s
        finally:
            set_vector_store_override(None)


async def _placeholder_points(store) -> dict[str, dict]:
    page = await store.list_chunks(Eq("is_placeholder", True), limit=100)
    return {str(c.payload["doc_id"]): c.payload for c in page.chunks}


async def test_clear_removes_terminal_markers_and_failed_placeholders(store):
    """AC-1."""
    assert await dead_letter.is_dead_lettered(ERROR_DOC, "file", ETAG, SIG)
    assert await dead_letter.is_dead_lettered(TIMEOUT_DOC, "file", ETAG, SIG)
    meta = await placeholder.query_document_metadata(PLACEHOLDER_DOC, "file", USER)
    assert meta is not None and meta["status"] == "failed"

    await clear_failed_documents(dry_run=False)

    assert not await dead_letter.is_dead_lettered(ERROR_DOC, "file", ETAG, SIG)
    assert not await dead_letter.is_dead_lettered(TIMEOUT_DOC, "file", ETAG, SIG)
    assert (
        await placeholder.query_document_metadata(PLACEHOLDER_DOC, "file", USER) is None
    )
    # The soft marker is still counting.
    assert set(await _placeholder_points(store)) == {SOFT_DOC}


@pytest.mark.parametrize(
    ("reasons", "cleared_doc"),
    [(["timeout"], TIMEOUT_DOC), ([PLACEHOLDER_FAILED_REASON], PLACEHOLDER_DOC)],
)
async def test_reason_filter_clears_only_that_reason(store, reasons, cleared_doc):
    """AC-3."""
    before = set(await _placeholder_points(store))

    result = await clear_failed_documents(dry_run=False, reasons=reasons)

    assert result["cleared"] == 1
    assert set(await _placeholder_points(store)) == before - {cleared_doc}


async def test_unknown_reason_matches_nothing(store):
    result = await clear_failed_documents(dry_run=False, reasons=["no-such-reason"])
    assert result["matched"] == 0
    assert result["by_reason"] == {}


async def test_indexed_chunks_are_untouched_and_nothing_is_embedded(store):
    """AC-4."""
    ids = [c.id for c in _indexed_chunks()]
    before = await store.get_chunks(ids, with_vectors=True)

    await clear_failed_documents(dry_run=False)

    after = await store.get_chunks(ids, with_vectors=True)
    key = lambda c: str(c.id)  # noqa: E731
    before, after = sorted(before, key=key), sorted(after, key=key)
    assert [str(c.id) for c in after] == [str(c.id) for c in before]
    for old, new in zip(before, after, strict=True):
        assert new.payload == old.payload
        assert new.dense == pytest.approx(old.dense)
    assert store.test_provider.mock_calls == []


EXPECTED_MATCHED = {"error": 1, "timeout": 1, PLACEHOLDER_FAILED_REASON: 1}


async def test_counts_per_reason_on_dry_run_and_real_run(store):
    """AC-5."""
    dry = await clear_failed_documents()
    assert dry["dry_run"] is True
    assert (dry["matched"], dry["cleared"]) == (3, 0)
    assert dry["by_reason"] == {
        r: {"matched": n, "cleared": 0} for r, n in EXPECTED_MATCHED.items()
    }
    assert len(await _placeholder_points(store)) == 4

    real = await clear_failed_documents(dry_run=False)
    assert (real["matched"], real["cleared"]) == (3, 3)
    assert real["by_reason"] == {
        r: {"matched": n, "cleared": n} for r, n in EXPECTED_MATCHED.items()
    }


async def test_second_run_finds_nothing(store):
    """AC-6: repeating the call is harmless."""
    await clear_failed_documents(dry_run=False)
    again = await clear_failed_documents(dry_run=False)
    assert (again["matched"], again["cleared"], again["by_reason"]) == (0, 0, {})


async def test_marker_without_doc_id_is_skipped(store):
    """A malformed terminal marker never puts None into the delete filter."""
    bad = _marker("999", "error")
    payload = dict(bad.payload)
    del payload["doc_id"]
    await store.upsert_chunks(
        [ChunkRecord(id=bad.id, payload=payload, dense=ZERO, sparse=EMPTY)]
    )

    result = await clear_failed_documents(dry_run=False)

    assert result["matched"] == 3
    assert result["by_reason"]["error"] == {"matched": 1, "cleared": 1}
    page = await store.list_chunks(Eq("is_placeholder", True), limit=100)
    assert bad.id in {str(c.id) for c in page.chunks}


class _Wrapper:
    """Delegates to a real store; tests hook single calls."""

    def __init__(self, inner) -> None:
        self.inner = inner
        self.list_calls = 0
        self.fail_list_on: int | None = None
        self.before_delete_where = None

    def __getattr__(self, name):
        return getattr(self.inner, name)

    async def list_chunks(self, *args, **kwargs):
        self.list_calls += 1
        if self.fail_list_on == self.list_calls:
            raise RuntimeError("store unavailable")
        return await self.inner.list_chunks(*args, **kwargs)

    async def delete_where(self, flt):
        if self.before_delete_where is not None:
            await self.before_delete_where()
        return await self.inner.delete_where(flt)


async def test_marker_rewritten_to_soft_before_delete_survives(store):
    """AC-6: a concurrent failure that makes the marker soft keeps it."""
    wrapper = _Wrapper(store)
    set_vector_store_override(wrapper)

    async def rewrite_soft() -> None:
        await store.upsert_chunks([_marker(TIMEOUT_DOC, "timeout", terminal=False)])

    wrapper.before_delete_where = rewrite_soft

    await clear_failed_documents(dry_run=False, reasons=["timeout"])

    remaining = await _placeholder_points(store)
    assert remaining[TIMEOUT_DOC][dead_letter.DEAD_LETTER_KEY] is False


async def test_store_error_on_second_page_reports_counts_so_far(store):
    """AC-7 (core): the error carries what the first page cleared."""
    wrapper = _Wrapper(store)
    wrapper.fail_list_on = 2
    set_vector_store_override(wrapper)

    with pytest.raises(RedriveError) as excinfo:
        await clear_failed_documents(dry_run=False, batch_size=2)

    err = excinfo.value
    assert err.deleted == sum(c["cleared"] for c in err.by_reason.values())
    remaining = await _placeholder_points(store)
    # Four placeholder-flagged points minus what the first page cleared.
    assert len(remaining) == 4 - err.deleted


def _tagged_file(doc_id: str) -> dict:
    return {
        "id": int(doc_id),
        "path": f"/Invented/doc-{doc_id}.pdf",
        "etag": ETAG,
        "size": 10,
        "content_type": "application/pdf",
        "last_modified_timestamp": 100,
        "_index_mode": "hybrid",
    }


async def test_next_scan_queues_exactly_the_cleared_documents(store, mocker):
    """AC-2: after the clear, the scan queues the three formerly failed
    documents, not the indexed one and not the one whose marker is soft
    (that document also has an indexed version, so it is not due)."""
    from nextcloud_mcp_server.document_processors import escalation
    from nextcloud_mcp_server.vector import scanner

    from .test_scan_payload_batching import _patch_scan, _Sink

    await store.upsert_chunks(
        [
            ChunkRecord(
                id="00000000-0000-0000-0000-0000000000aa",
                payload={**_indexed_chunks()[0].payload, "doc_id": SOFT_DOC},
                dense=(1.0, 0.0, 0.0, 0.0),
                sparse=SparseVector((0,), (1.0,)),
            )
        ]
    )
    docs = [INDEXED_DOC, ERROR_DOC, TIMEOUT_DOC, SOFT_DOC, PLACEHOLDER_DOC]
    _patch_scan(mocker, [_tagged_file(d) for d in docs])
    # The real gates: dead-letter skip and stored metadata.
    mocker.patch.object(scanner, "is_dead_lettered", dead_letter.is_dead_lettered)
    mocker.patch.object(escalation, "escalation_tiers_signature", return_value=SIG)
    mocker.patch.object(escalation, "image_tiers_suffix", return_value="")
    nc_client = mocker.MagicMock()

    async def scan() -> set[str]:
        sink = _Sink([])
        await scanner.scan_user_documents(USER, sink, nc_client)
        return {doc_id for op, doc_id in sink.tasks if op == "index"}

    assert await scan() == set()

    await clear_failed_documents(dry_run=False)

    assert await scan() == {ERROR_DOC, TIMEOUT_DOC, PLACEHOLDER_DOC}
