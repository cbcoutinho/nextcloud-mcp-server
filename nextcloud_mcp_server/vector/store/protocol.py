"""The ``VectorStore`` protocol (ADR-047): the index in the server's terms."""

from __future__ import annotations

from collections.abc import Sequence
from typing import Any, Protocol, runtime_checkable

from nextcloud_mcp_server.vector.store.types import (
    Capabilities,
    ChunkId,
    ChunkPage,
    ChunkRecord,
    Filter,
    Fusion,
    PayloadUpdate,
    SearchRequest,
    SearchResult,
    SparseVector,
    StoreStats,
)


@runtime_checkable
class VectorStore(Protocol):
    """A search index of chunk records. Every write is a batch."""

    @property
    def name(self) -> str:
        """Short store name used in errors and logs, e.g. ``"qdrant"``."""
        ...

    @property
    def capabilities(self) -> Capabilities: ...

    async def ensure_ready(self) -> None:
        """Create the collection or table and its indexes when missing."""
        ...

    async def upsert_chunks(self, chunks: Sequence[ChunkRecord]) -> None: ...

    async def get_chunks(
        self,
        ids: Sequence[ChunkId],
        *,
        with_vectors: bool = False,
        fields: Sequence[str] | None = None,
    ) -> list[ChunkRecord]:
        """The chunks with these ids; ``fields`` limits the payload keys
        returned (the full payload when None)."""
        ...

    async def list_chunks(
        self,
        filter: Filter | None = None,
        cursor: ChunkId | None = None,
        limit: int = 100,
        *,
        with_vectors: bool = False,
        fields: Sequence[str] | None = None,
    ) -> ChunkPage:
        """One page in a stable order by id, starting at ``cursor``.

        ``fields`` limits the payload keys returned (the full payload when
        None). The store's own marker points (collection metadata) never
        appear here, in ``count``, in any search or in ``stats().chunks``.
        """
        ...

    async def count(self, filter: Filter | None = None, *, exact: bool = True) -> int:
        """Chunks matching ``filter``, marker points left out.

        ``exact=False`` lets a store answer with an estimate where that is
        cheaper (Qdrant); a store that always counts exactly ignores it.
        """
        ...

    async def delete_documents(self, doc_ids: Sequence[Any]) -> None:
        """Delete every chunk whose ``doc_id`` is in ``doc_ids``."""
        ...

    async def delete_where(self, filter: Filter) -> None: ...

    async def delete_chunks(self, ids: Sequence[ChunkId]) -> None:
        """Delete the chunks with these ids in one store call; ids that are
        not present are ignored."""
        ...

    async def update_payloads(self, updates: Sequence[PayloadUpdate]) -> None:
        """Apply a batch of payload changes in one store call."""
        ...

    async def search_dense(
        self, vector: Sequence[float], request: SearchRequest
    ) -> SearchResult: ...

    async def search_keyword(
        self, sparse: SparseVector, request: SearchRequest
    ) -> SearchResult: ...

    async def search_hybrid(
        self,
        request: SearchRequest,
        *,
        dense: Sequence[float] | None,
        sparse: SparseVector,
        fusion: Fusion = Fusion.RRF,
        k: int = 60,
        image: Sequence[float] | None = None,
        image_filter: Filter | None = None,
        image_score_threshold: float | None = None,
        prefetch_limit: int | None = None,
    ) -> SearchResult:
        """Fuse sparse, optional dense and optional image rankings.

        ``request.score_threshold`` applies to the fused score;
        ``image_score_threshold`` is the cosine floor of the image ranking.
        """
        ...

    async def search_exact(
        self,
        query: str,
        request: SearchRequest,
        cursor: ChunkId | None = None,
        *,
        fields: Sequence[str] | None = None,
    ) -> ChunkPage:
        """One id-ordered page of chunks holding ``query`` as a phrase in
        ``excerpt``, or every word of it in ``file_path``.

        ``request.limit`` is the page size and ``request.filter`` narrows the
        matches; pass the page's ``next_cursor`` back for the next page. The
        store does no grouping: ``request.group_by_document`` is refused, and
        the caller dedups per document. ``fields`` is as for ``list_chunks``.
        """
        ...

    async def get_collection_metadata(self) -> dict[str, Any] | None: ...

    async def set_collection_metadata(self, metadata: dict[str, Any]) -> None: ...

    async def stats(self) -> StoreStats: ...
