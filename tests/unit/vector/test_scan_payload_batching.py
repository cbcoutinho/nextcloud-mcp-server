"""The scan writes its payload changes in batches (Deck card #2697, ADR-047).

``scan_user_documents`` runs the real tagged-file loop and the real
``sharing_state`` claims against the Qdrant store in local in-memory mode,
behind a proxy that records each ``update_payloads`` call and can make it
fail or hang. Nextcloud is stubbed. All data is invented.
"""

from __future__ import annotations

import logging
from collections.abc import AsyncIterator
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock, MagicMock

import anyio
import pytest

from nextcloud_mcp_server.config import get_settings
from nextcloud_mcp_server.vector import folder_ancestors, payload_keys, scanner
from nextcloud_mcp_server.vector import payload_buffer as pb
from nextcloud_mcp_server.vector import sharing_state as ss
from nextcloud_mcp_server.vector.collection_metadata import build_embedding_identity
from nextcloud_mcp_server.vector.payload_buffer import PayloadBuffer
from nextcloud_mcp_server.vector.store import ChunkRecord, Eq, SparseVector
from nextcloud_mcp_server.vector.store.factory import set_vector_store_override

pytestmark = [
    pytest.mark.unit,
    pytest.mark.filterwarnings("ignore:Payload indexes have no effect:UserWarning"),
]

DIM = 4
OWNER, NEWBIE = "owner-a", "reader-b"
ANCESTORS = ["11", "12"]


class RecordingStore:
    """Delegates to a real store; records update_payloads; can fail or hang."""

    def __init__(self, inner, events: list | None = None):
        self.inner = inner
        self.writes: list[list] = []
        self.events = events if events is not None else []
        self.fail_writes = False
        self.hang_writes = False

    async def update_payloads(self, updates):
        self.writes.append(list(updates))
        self.events.append("flush")
        if self.hang_writes:
            await anyio.sleep(60)
        if self.fail_writes:
            raise RuntimeError("store down")
        await self.inner.update_payloads(updates)

    def __getattr__(self, name: str) -> Any:
        return getattr(self.inner, name)


async def _new_store(name: str):
    from qdrant_client import AsyncQdrantClient

    from nextcloud_mcp_server.vector.store.qdrant import QdrantVectorStore

    client = AsyncQdrantClient(location=":memory:")
    s = QdrantVectorStore(client, name, dense_dimension=DIM)
    await s.ensure_ready()
    return client, s


@pytest.fixture
async def store() -> AsyncIterator[RecordingStore]:
    client, s = await _new_store("batching")
    rec = RecordingStore(s)
    set_vector_store_override(rec)  # ty: ignore[invalid-argument-type]
    try:
        yield rec
    finally:
        set_vector_store_override(None)
        await client.close()


_ids = iter(range(1, 1_000_000))


def _indexed(
    doc_id: str,
    *,
    doc_type: str = "file",
    path: str | None = None,
    chunks: int = 3,
    modified_at: int = 100,
) -> list[ChunkRecord]:
    """A document indexed for OWNER: real chunks plus a placeholder."""
    common: dict[str, Any] = {
        "doc_id": doc_id,
        "doc_type": doc_type,
        "user_id": OWNER,
        "acl_principals": [f"user:{OWNER}"],
        "is_placeholder": False,
        "modified_at": modified_at,
        "etag": f"etag-{doc_id}",
        payload_keys.EMBEDDING_IDENTITY: build_embedding_identity(get_settings()),
    }
    if path is not None:
        common |= {"file_path": path, "title": path.rsplit("/", 1)[-1]}
    points = [
        ChunkRecord(
            id=next(_ids),
            payload={**common, "chunk_index": i},
            dense=(1.0, 0.0, 0.0, 0.0),
            sparse=SparseVector((), ()),
        )
        for i in range(chunks)
    ]
    points.append(
        ChunkRecord(
            id=next(_ids),
            payload={**common, "is_placeholder": True},
            dense=(0.0, 0.0, 0.0, 0.0),
            sparse=SparseVector((), ()),
        )
    )
    return points


async def _payloads(s, doc_id: str) -> list[dict]:
    page = await s.list_chunks(Eq("doc_id", doc_id), limit=1000)
    return sorted(
        (dict(c.payload or {}) for c in page.chunks),
        key=lambda p: (p["is_placeholder"], p.get("chunk_index", -1)),
    )


def _tagged(doc_id: str, path: str) -> dict:
    return {
        "id": int(doc_id),
        "path": path,
        "etag": f"etag-{doc_id}",
        "size": 10,
        "content_type": "application/pdf",
        "last_modified_timestamp": 100,
        "_index_mode": "hybrid",
    }


class _Sink:
    """The scan's task sink; records the order of sends against flushes."""

    def __init__(self, events: list):
        self.events = events
        self.tasks: list = []

    async def send(self, task, /) -> None:
        self.events.append(("send", task.operation, task.doc_id))
        self.tasks.append((task.operation, task.doc_id))


def _patch_scan(mocker, files: list[dict], *, to_delete: tuple[str, ...] = ()):
    mocker.patch.object(
        scanner, "get_last_indexed_timestamp", AsyncMock(return_value=None)
    )
    mocker.patch.object(scanner, "_scroll_doc_ids", AsyncMock(return_value=set()))

    async def _no_points(*_a, **_k):
        return
        yield

    mocker.patch.object(scanner, "_iter_all_points", _no_points)
    mocker.patch.object(
        scanner, "_get_enabled_apps_or_none", AsyncMock(return_value=None)
    )
    mocker.patch.object(scanner, "allowed_doc_types", AsyncMock(return_value=None))
    mocker.patch.object(
        scanner, "_enqueue_deletes_for_disabled_types", AsyncMock(return_value=0)
    )
    mocker.patch.object(scanner, "_should_scan", return_value=False)
    mocker.patch.object(scanner, "_log_scan_skip", AsyncMock())
    mocker.patch.object(
        scanner, "_discover_tagged_files", AsyncMock(return_value=files)
    )
    mocker.patch.object(
        scanner, "_filter_by_file_access", AsyncMock(side_effect=lambda _c, f, _s: f)
    )
    mocker.patch.object(
        scanner, "_local_mode_file_snapshot", AsyncMock(return_value=None)
    )
    paths = MagicMock()
    paths.upsert = AsyncMock()
    mocker.patch.object(
        scanner.DocumentPathStore, "shared", AsyncMock(return_value=paths)
    )
    mocker.patch.object(scanner, "is_dead_lettered", AsyncMock(return_value=False))
    mocker.patch.object(scanner, "write_placeholder_points", AsyncMock())
    mocker.patch.object(
        folder_ancestors,
        "resolve_folder_ancestors",
        AsyncMock(return_value=list(ANCESTORS)),
    )
    mocker.patch.object(
        scanner,
        "_plan_file_deletions",
        return_value=SimpleNamespace(
            to_delete=list(to_delete), suppressed_by_mode={}, streaks={}
        ),
    )
    mocker.patch.object(scanner, "_record_suppressed_deletions")


async def _scan(sink: _Sink) -> None:
    nc_client = SimpleNamespace(webdav=MagicMock())
    await scanner.scan_user_documents(NEWBIE, sink, nc_client)  # ty: ignore[invalid-argument-type]


async def _seed(s, n: int) -> list[dict]:
    files = []
    for i in range(n):
        doc_id = str(100 + i)
        await s.upsert_chunks(_indexed(doc_id, path=f"Old/f{i}.pdf"))
        files.append(_tagged(doc_id, f"New/f{i}.pdf"))
    return files


async def _apply_one_by_one(files: list[dict]) -> dict[str, list[dict]]:
    # Seeded as _seed does: "Old/f<i>.pdf" for the i-th file.
    """The old behaviour: each claim's writes made one after another."""
    client, twin = await _new_store("twin")
    set_vector_store_override(twin)
    try:
        for i, f in enumerate(files):
            doc_id = str(f["id"])
            old = f"Old/f{i}.pdf"
            await twin.upsert_chunks(_indexed(doc_id, path=old))
            await ss.reconcile_document_path(doc_id, "file", old, f["path"])
            await ss.set_folder_ancestors(doc_id, "file", list(ANCESTORS))
            await ss.add_principal(doc_id, "file", NEWBIE, [f"user:{OWNER}"])
        return {str(f["id"]): await _payloads(twin, str(f["id"])) for f in files}
    finally:
        await client.close()


def _strip(payloads: list[dict]) -> list[dict]:
    return [{k: v for k, v in p.items() if k != "chunk_index"} for p in payloads]


async def test_scan_pass_writes_its_path_changes_in_one_call(store, mocker):
    """AC-1, AC-2, AC-18 (files): one update_payloads call for the pass, with
    the same final payloads as the old writes one after another."""
    files = await _seed(store.inner, 4)
    _patch_scan(mocker, files)
    sink = _Sink(store.events)

    await _scan(sink)

    assert len(store.writes) == 1
    assert len(store.writes[0]) == len(files)
    assert sink.tasks == []  # every file was claimed, none queued
    expected = await _apply_one_by_one(files)
    set_vector_store_override(store)
    for f in files:
        got = await _payloads(store.inner, str(f["id"]))
        assert _strip(got) == _strip(expected[str(f["id"])])
        real = [p for p in got if not p["is_placeholder"]]
        for p in real:
            assert p["file_path"] == f["path"]
            assert p[payload_keys.FOLDER_ANCESTORS] == ANCESTORS
            assert p["acl_principals"] == [f"user:{OWNER}", f"user:{NEWBIE}"]


async def test_claim_existing_index_buffers_path_ancestors_and_reader_together(
    store, mocker
):
    """AC-2: the three changes of one claim end up in one PayloadUpdate."""
    await store.inner.upsert_chunks(_indexed("7", path="Old/a.pdf"))
    mocker.patch.object(
        folder_ancestors,
        "resolve_folder_ancestors",
        AsyncMock(return_value=list(ANCESTORS)),
    )
    buffer = PayloadBuffer(cap=1)  # even at the cap, one claim stays together
    token = ss.activate_payload_buffer(buffer)
    try:
        assert await ss.claim_existing_index(
            "7", "file", "etag-7", NEWBIE, current_path="New/a.pdf", webdav=MagicMock()
        )
        assert store.writes == []
        await buffer.flush()
    finally:
        ss.deactivate_payload_buffer(token)

    assert len(store.writes) == 1 and len(store.writes[0]) == 1
    changes = store.writes[0][0].changes
    assert changes == {
        "file_path": "New/a.pdf",
        "title": "a.pdf",
        payload_keys.FOLDER_ANCESTORS: ANCESTORS,
        "acl_principals": [f"user:{OWNER}", f"user:{NEWBIE}"],
    }


async def test_new_reader_claims_files_cards_and_notes_in_one_call(store, mocker):
    """AC-18: a new reader claims files (claim_existing_index), Deck cards and
    a note (claim_shared_version / _refresh_claimed) already indexed for
    another user; one batch, one update_payloads call."""
    files = await _seed(store.inner, 3)
    shared = [("201", "deck_card"), ("202", "deck_card"), ("301", "note")]
    for doc_id, doc_type in shared:
        await store.inner.upsert_chunks(_indexed(doc_id, doc_type=doc_type))
    mocker.patch.object(
        folder_ancestors,
        "resolve_folder_ancestors",
        AsyncMock(return_value=list(ANCESTORS)),
    )
    buffer = PayloadBuffer()
    token = ss.activate_payload_buffer(buffer)
    try:
        for f in files:
            assert await ss.claim_existing_index(
                str(f["id"]),
                "file",
                f["etag"],
                NEWBIE,
                current_path=f["path"],
                webdav=MagicMock(),
            )
        for doc_id, doc_type in shared:
            assert not await scanner._shared_text_needs_indexing(
                doc_id, doc_type, NEWBIE, 100
            )
        assert store.writes == []  # nothing written per document
        await buffer.flush()
    finally:
        ss.deactivate_payload_buffer(token)

    assert len(store.writes) == 1
    assert len(store.writes[0]) == len(files) + len(shared)
    for doc_id in [str(f["id"]) for f in files] + [d for d, _ in shared]:
        real = [
            p for p in await _payloads(store.inner, doc_id) if not p["is_placeholder"]
        ]
        assert real
        for p in real:
            assert p["acl_principals"] == [f"user:{OWNER}", f"user:{NEWBIE}"]


async def test_failed_flush_leaves_the_scan_and_its_queue_as_they_were(
    store, mocker, caplog
):
    """AC-4: update_payloads raises; the scan finishes, warns, queues the same."""
    files = await _seed(store.inner, 3)
    files.append(_tagged("999", "New/fresh.pdf"))  # not indexed: queued
    mocker.patch.object(
        scanner, "query_document_metadata", AsyncMock(return_value=None)
    )
    _patch_scan(mocker, files)

    ok = _Sink([])
    await _scan(ok)
    # Fresh documents for the failing run.
    for i in range(3):
        await store.inner.delete_documents([str(100 + i)])
    await _seed(store.inner, 3)
    store.fail_writes = True
    failing = _Sink([])
    with caplog.at_level(logging.WARNING, logger=pb.__name__):
        await _scan(failing)

    assert failing.tasks == ok.tasks == [("index", "999")]
    assert any("Payload flush" in r.getMessage() for r in caplog.records)


async def test_buffer_is_flushed_before_the_first_delete_task(store, mocker):
    """AC-17: buffered claims reach the store before a delete is queued."""
    files = await _seed(store.inner, 2)
    _patch_scan(mocker, files, to_delete=("555",))
    sink = _Sink(store.events)

    await _scan(sink)

    first_delete = store.events.index(("send", "delete", "555"))
    assert "flush" in store.events[:first_delete]
    assert sink.tasks == [("delete", "555")]


async def test_flush_before_delete_send_proxy_flushes_a_pending_buffer(store):
    """AC-17: every delete task is preceded by a flush of the buffer."""
    await store.inner.upsert_chunks(_indexed("8"))
    buffer = PayloadBuffer()
    buffer.add_reader("8", "file", f"user:{NEWBIE}")
    sink = _Sink(store.events)
    proxy = scanner._FlushBeforeDeletes(sink, buffer)  # ty: ignore[invalid-argument-type]

    await proxy.send(
        scanner.DocumentTask(
            user_id=NEWBIE,
            doc_id="9",
            doc_type="file",
            operation="delete",
            modified_at=0,
        )
    )

    assert store.events == ["flush", ("send", "delete", "9")]
    assert len(buffer) == 0


@pytest.mark.parametrize("cancel", [False, True])
async def test_last_flush_runs_when_the_scan_raises_or_is_cancelled(
    store, mocker, cancel
):
    """AC-17: a scan that raises or is cancelled still flushes, and the
    exception or cancellation propagates."""
    await store.inner.upsert_chunks(_indexed("8"))

    async def _inner(*_a, **_k):
        await ss.add_principal("8", "file", NEWBIE, [f"user:{OWNER}"])
        if cancel:
            raise anyio.get_cancelled_exc_class()()
        raise RuntimeError("scan broke")

    mocker.patch.object(scanner, "_scan_user_documents", _inner)
    expected = anyio.get_cancelled_exc_class() if cancel else RuntimeError
    with pytest.raises(expected):
        await _scan(_Sink(store.events))

    assert store.events == ["flush"]
    real = [p for p in await _payloads(store.inner, "8") if not p["is_placeholder"]]
    assert all(f"user:{NEWBIE}" in p["acl_principals"] for p in real)


async def test_cancelled_scan_with_a_hanging_store_ends_at_the_deadline(
    store, mocker, caplog
):
    """AC-31: the scan is cancelled while update_payloads hangs; it ends within
    the (shortened) deadline, warns with the dropped count, and the
    cancellation propagates."""
    await store.inner.upsert_chunks(_indexed("8") + _indexed("9"))
    store.hang_writes = True
    mocker.patch.object(pb, "CANCEL_FLUSH_DEADLINE_S", 0.2)
    started = anyio.Event()

    async def _inner(*_a, **_k):
        await ss.add_principal("8", "file", NEWBIE, [f"user:{OWNER}"])
        await ss.add_principal("9", "file", NEWBIE, [f"user:{OWNER}"])
        started.set()
        await anyio.sleep(60)

    mocker.patch.object(scanner, "_scan_user_documents", _inner)
    outer_cancelled = False
    with caplog.at_level(logging.WARNING, logger=pb.__name__):
        with anyio.fail_after(5):
            async with anyio.create_task_group() as tg:

                async def _run():
                    nonlocal outer_cancelled
                    try:
                        await _scan(_Sink(store.events))
                    except anyio.get_cancelled_exc_class():
                        outer_cancelled = True
                        raise

                tg.start_soon(_run)
                await started.wait()
                t0 = anyio.current_time()
                tg.cancel_scope.cancel()
            elapsed = anyio.current_time() - t0

    assert outer_cancelled
    assert elapsed < 2
    assert store.writes  # the flush was attempted
    msgs = [r.getMessage() for r in caplog.records]
    assert any("deadline" in m and "dropped 2 update(s)" in m for m in msgs)


class _FirstWriteBlocks(RecordingStore):
    """The first update_payloads blocks until cancelled; later ones work."""

    def __init__(self, inner, events: list | None = None):
        super().__init__(inner, events)
        self.first_write_started = anyio.Event()

    async def update_payloads(self, updates):
        if not self.first_write_started.is_set():
            self.writes.append(list(updates))
            self.events.append("flush")
            self.first_write_started.set()
            await anyio.sleep(60)
        await super().update_payloads(updates)


async def _cancel_during_first_write(rec: _FirstWriteBlocks) -> bool:
    """Run the scan, cancel it while its first bulk write runs; returns
    whether the cancellation reached the caller."""
    reached = False
    with anyio.fail_after(5):
        async with anyio.create_task_group() as tg:

            async def _run():
                nonlocal reached
                try:
                    await _scan(_Sink(rec.events))
                except anyio.get_cancelled_exc_class():
                    reached = True
                    raise

            tg.start_soon(_run)
            await rec.first_write_started.wait()
            tg.cancel_scope.cancel()
    return reached


@pytest.mark.parametrize("final", [False, True], ids=["bulk-write", "final-write"])
async def test_cancel_during_a_write_keeps_its_updates_for_the_flush_on_cancel(
    store, mocker, final
):
    """A scan cancelled while a flush writes (a bulk flush during the scan, or
    the final flush at its end): the flush on cancel writes those updates
    again, and the cancellation still reaches the caller."""
    rec = _FirstWriteBlocks(store.inner, store.events)
    set_vector_store_override(rec)  # ty: ignore[invalid-argument-type]
    await store.inner.upsert_chunks(_indexed("8") + _indexed("9"))

    async def _inner(*_a, **_k):
        await ss.add_principal("8", "file", NEWBIE, [f"user:{OWNER}"])
        await ss.add_principal("9", "file", NEWBIE, [f"user:{OWNER}"])
        if not final:
            await ss.flush_active_payload_buffer()  # blocks until cancelled
            await anyio.sleep(60)

    mocker.patch.object(scanner, "_scan_user_documents", _inner)

    assert await _cancel_during_first_write(rec)
    assert len(rec.writes) == 2  # the cancelled write, then the retry
    for doc_id in ("8", "9"):
        real = [
            p for p in await _payloads(store.inner, doc_id) if not p["is_placeholder"]
        ]
        assert real and all(f"user:{NEWBIE}" in p["acl_principals"] for p in real)


@pytest.mark.parametrize("final", [False, True], ids=["bulk-write", "final-write"])
async def test_cancel_during_a_hanging_write_reports_the_dropped_updates(
    store, mocker, caplog, final
):
    """Same, with a store that keeps hanging: the warning gives the number of
    updates the cancelled write left behind, and the cancellation reaches the
    caller."""
    rec = _FirstWriteBlocks(store.inner, store.events)
    rec.hang_writes = True
    set_vector_store_override(rec)  # ty: ignore[invalid-argument-type]
    mocker.patch.object(pb, "CANCEL_FLUSH_DEADLINE_S", 0.2)
    await store.inner.upsert_chunks(_indexed("8") + _indexed("9"))

    async def _inner(*_a, **_k):
        await ss.add_principal("8", "file", NEWBIE, [f"user:{OWNER}"])
        await ss.add_principal("9", "file", NEWBIE, [f"user:{OWNER}"])
        if not final:
            await ss.flush_active_payload_buffer()
            await anyio.sleep(60)

    mocker.patch.object(scanner, "_scan_user_documents", _inner)

    with caplog.at_level(logging.WARNING, logger=pb.__name__):
        assert await _cancel_during_first_write(rec)
    msgs = [r.getMessage() for r in caplog.records]
    assert [m for m in msgs if "deadline" in m and "dropped 2 update(s)" in m]
