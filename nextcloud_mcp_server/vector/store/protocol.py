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
        self, ids: Sequence[ChunkId], *, with_vectors: bool = False
    ) -> list[ChunkRecord]: ...

    async def list_chunks(
        self,
        filter: Filter | None = None,
        cursor: ChunkId | None = None,
        limit: int = 100,
        *,
        with_vectors: bool = False,
    ) -> ChunkPage:
        """One page in a stable order by id, starting at ``cursor``."""
        ...

    async def count(self, filter: Filter | None = None) -> int: ...

    async def delete_documents(self, doc_ids: Sequence[Any]) -> None:
        """Delete every chunk whose ``doc_id`` is in ``doc_ids``."""
        ...

    async def delete_where(self, filter: Filter) -> None: ...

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

    async def search_exact(self, query: str, request: SearchRequest) -> SearchResult:
        """Chunks holding ``query`` as a phrase in ``excerpt``, or every word of
        it in ``file_path``; unranked, every hit scores 1.0."""
        ...

    async def get_collection_metadata(self) -> dict[str, Any] | None: ...

    async def set_collection_metadata(self, metadata: dict[str, Any]) -> None: ...

    async def stats(self) -> StoreStats: ...
