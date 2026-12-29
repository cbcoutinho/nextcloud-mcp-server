"""Batched payload changes for one user scan (Deck #2697, ADR-047).

Every write to a Lance table makes a new table version, so the scanner's
per-document payload changes (path reconciles, folder ancestors, claims) are
buffered here and written with one ``update_payloads`` call per batch.

The buffer never holds a finished ``acl_principals`` list. It holds "add
reader X to document Y". At flush it reads the current readers of the
buffered documents again, one ``list_chunks`` query per batch, and computes
each list from that read, so a reader added or released by another task in
the meantime is kept or dropped as the store says.

The re-read returns at most one record per document: chunk 0 for a document
with text, the image point for an image-only file (both fields carry payload
indexes). A document it does not return (legacy points without
``chunk_index``, or no real points left) gets one more read of its own,
limited to one real point. A document with no real points gets no update
(Q-4: A): the new reader's next scan indexes it again.

The chunks of one document can hold different lists for a while (a reader
write racing with a re-index). The flush does not merge them: it writes the
list computed from the chunk-0 record to every real point of the document by
filter, so the chunks agree again afterwards.

A failed flush is logged and its documents are left to the next scan, like a
failed per-document write. On cancel, :meth:`PayloadBuffer.flush_on_cancel`
runs the last flush in a shielded scope with a short deadline, so a slow
store cannot hold up a shutdown; the dropped updates are written again by the
next scan.
"""

from __future__ import annotations

import logging
from dataclasses import dataclass, field
from typing import Any

import anyio

from nextcloud_mcp_server.vector import payload_keys
from nextcloud_mcp_server.vector.sharing_state import (
    ACL_PRINCIPALS_KEY,
    _document_filter,
    _recorded_readers,
)
from nextcloud_mcp_server.vector.store import (
    AnyOf,
    Eq,
    PayloadUpdate,
    VectorStore,
    all_of,
    any_of,
)
from nextcloud_mcp_server.vector.store.factory import get_vector_store

logger = logging.getLogger(__name__)

# Buffered documents that trigger a flush. Each becomes one PayloadUpdate.
FLUSH_CAP = 256

# Deadline (seconds) of the last flush when the scan is cancelled. Short, so a
# slow store cannot hold up a server shutdown; the next scan writes the dropped
# updates again.
CANCEL_FLUSH_DEADLINE_S = 5.0

# The only payload fields the flush re-read asks for.
REREAD_FIELDS: tuple[str, ...] = (
    "doc_id",
    "doc_type",
    ACL_PRINCIPALS_KEY,
    "user_id",
    "modified_at",
)

# Records per page of the flush re-read (at most one per document).
_REREAD_PAGE_SIZE = FLUSH_CAP


@dataclass
class _Pending:
    """What one document is waiting for."""

    readers: list[str] = field(default_factory=list)
    changes: dict[str, Any] = field(default_factory=dict)
    modified_at: int | None = None


class PayloadBuffer:
    """Payload changes of one user scan, written in batches."""

    def __init__(self, store: VectorStore | None = None, cap: int = FLUSH_CAP):
        self._store = store
        self._cap = cap
        self._pending: dict[tuple[str, str], _Pending] = {}
        # True while flush_on_cancel runs, so a flush cancelled inside it
        # (its deadline) does not start another flush on cancel.
        self._cancel_flushing = False

    def __len__(self) -> int:
        return len(self._pending)

    @property
    def full(self) -> bool:
        return len(self._pending) >= self._cap

    def _entry(self, doc_id: str, doc_type: str) -> _Pending:
        return self._pending.setdefault((doc_type, str(doc_id)), _Pending())

    def add_reader(self, doc_id: str, doc_type: str, principal: str) -> None:
        """Buffer "add ``principal`` to this document's readers"."""
        readers = self._entry(doc_id, doc_type).readers
        if principal not in readers:
            readers.append(principal)

    def set_fields(self, doc_id: str, doc_type: str, changes: dict[str, Any]) -> None:
        """Buffer field changes (path, folder ancestors) for the real points.

        Later changes to the same key win, as the old writes one after
        another did. ``acl_principals`` and ``modified_at`` have their own
        methods, because they are computed at flush.
        """
        if ACL_PRINCIPALS_KEY in changes or "modified_at" in changes:
            raise ValueError("use add_reader / set_modified_at for these keys")
        self._entry(doc_id, doc_type).changes.update(changes)

    def set_modified_at(self, doc_id: str, doc_type: str, modified_at: int) -> None:
        """Buffer a ``modified_at``; written only if newer than the store's."""
        entry = self._entry(doc_id, doc_type)
        if entry.modified_at is None or modified_at > entry.modified_at:
            entry.modified_at = modified_at

    async def _get_store(self) -> VectorStore:
        if self._store is None:
            self._store = await get_vector_store()
        return self._store

    async def _reread(
        self, store: VectorStore, keys: list[tuple[str, str]]
    ) -> dict[tuple[str, str], dict]:
        """One record per document: chunk 0, or the image point of an
        image-only file. One query per batch, paged; then one one-point read
        for each document it did not return (legacy points)."""
        by_type: dict[str, list[str]] = {}
        for doc_type, doc_id in keys:
            by_type.setdefault(doc_type, []).append(doc_id)
        flt = all_of(
            payload_keys.placeholder_filter(),
            any_of(Eq("chunk_index", 0), Eq(payload_keys.IMAGE_ONLY, True)),
            any_of(
                *(
                    all_of(Eq("doc_type", t), AnyOf("doc_id", tuple(ids)))
                    for t, ids in by_type.items()
                )
            ),
        )
        found: dict[tuple[str, str], dict] = {}
        cursor = None
        while True:
            page = await store.list_chunks(
                flt,
                cursor,
                _REREAD_PAGE_SIZE,
                with_vectors=False,
                fields=list(REREAD_FIELDS),
            )
            for record in page.chunks:
                payload = dict(record.payload or {})
                key = (str(payload.get("doc_type")), str(payload.get("doc_id")))
                found.setdefault(key, payload)
            cursor = page.next_cursor
            if cursor is None:
                break
        for key in keys:
            if key in found:
                continue
            doc_type, doc_id = key
            page = await store.list_chunks(
                _document_filter(doc_id, doc_type, real_only=True),
                limit=1,
                with_vectors=False,
                fields=list(REREAD_FIELDS),
            )
            if page.chunks:
                found[key] = dict(page.chunks[0].payload or {})
        return found

    async def _write(self, pending: dict[tuple[str, str], _Pending]) -> int:
        store = await self._get_store()
        current = await self._reread(store, list(pending))
        updates: list[PayloadUpdate] = []
        for key, entry in pending.items():
            payload = current.get(key)
            if payload is None:
                continue  # Q-4: A — released or evicted meanwhile; no update
            changes = dict(entry.changes)
            readers = _recorded_readers(payload)
            new_readers = [r for r in entry.readers if r not in readers]
            if new_readers:
                # Sorted union, as the per-document writes stored it.
                changes[ACL_PRINCIPALS_KEY] = sorted(set(readers) | set(new_readers))
            if entry.modified_at is not None and entry.modified_at > (
                payload.get("modified_at") or 0
            ):
                changes["modified_at"] = entry.modified_at
            if not changes:
                continue
            doc_type, doc_id = key
            updates.append(
                PayloadUpdate(
                    changes, filter=_document_filter(doc_id, doc_type, real_only=True)
                )
            )
        if updates:
            await store.update_payloads(updates)
        return len(updates)

    def _restore(self, pending: dict[tuple[str, str], _Pending]) -> None:
        """Put back updates whose write did not finish.

        Changes buffered while the write ran are newer, so they win: their
        field changes override, readers are joined, the newer
        ``modified_at`` is kept.
        """
        newer, self._pending = self._pending, pending
        for key, entry in newer.items():
            old = self._pending.get(key)
            if old is None:
                self._pending[key] = entry
                continue
            for reader in entry.readers:
                if reader not in old.readers:
                    old.readers.append(reader)
            old.changes.update(entry.changes)
            if entry.modified_at is not None and (
                old.modified_at is None or entry.modified_at > old.modified_at
            ):
                old.modified_at = entry.modified_at

    async def flush(self) -> int:
        """Write the buffered changes; returns the number of updates written.

        Never raises for a store error: it is logged as a warning and the
        documents are left to the next scan.

        When the flush is cancelled while it writes, the updates stay in the
        buffer and :meth:`flush_on_cancel` tries them again within its
        deadline (or logs how many were dropped); then the cancellation
        propagates. Writing the same payload twice is harmless: every value
        is computed from the re-read at flush.
        """
        if not self._pending:
            return 0
        pending, self._pending = self._pending, {}
        try:
            return await self._write(pending)
        except anyio.get_cancelled_exc_class():
            self._restore(pending)
            if not self._cancel_flushing:
                # Read at call time, so a shortened deadline applies.
                await self.flush_on_cancel(CANCEL_FLUSH_DEADLINE_S)
            raise
        except Exception as e:  # noqa: BLE001 — left to the next scan
            logger.warning(
                "Payload flush of %d document(s) failed (%s); the next scan "
                "writes them again",
                len(pending),
                e,
            )
            return 0

    async def flush_if_full(self) -> int:
        return await self.flush() if self.full else 0

    async def make_room(self, doc_id: str, doc_type: str) -> int:
        """Flush when a new document would take the buffer past its cap.

        Called before a change is buffered. A document already in the buffer
        never triggers it, so the changes of one claim (path, folder
        ancestors, reader) always end up in the same ``update_payloads`` call.
        """
        if (doc_type, str(doc_id)) in self._pending:
            return 0
        return await self.flush_if_full()

    async def flush_on_cancel(self, deadline: float = CANCEL_FLUSH_DEADLINE_S) -> None:
        """The last flush of a cancelled scan: shielded, with a deadline.

        In a cancelled ``anyio`` scope every ``await`` is cancelled at once,
        so the flush runs shielded; the deadline bounds it. When it is
        reached, the updates are dropped (the next scan writes them again)
        and one warning gives their number.
        """
        if not self._pending:
            return
        self._cancel_flushing = True
        try:
            with anyio.move_on_after(deadline, shield=True) as scope:
                await self.flush()
        finally:
            self._cancel_flushing = False
        if scope.cancelled_caught:
            # A cancelled write put its updates back; they are dropped now.
            dropped, self._pending = len(self._pending), {}
            logger.warning(
                "Payload flush on cancel hit its %.1fs deadline; dropped %d "
                "update(s), the next scan writes them again",
                deadline,
                dropped,
            )
