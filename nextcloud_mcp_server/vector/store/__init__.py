"""Vector store protocol (ADR-047).

Store-neutral types and the ``VectorStore`` protocol. Importing this package
never imports a store client library; the Qdrant implementation lives in
``vector.store.qdrant`` and is imported only where it is used.
"""

from nextcloud_mcp_server.vector.store.protocol import VectorStore
from nextcloud_mcp_server.vector.store.types import (
    And,
    AnyOf,
    Capabilities,
    ChunkId,
    ChunkPage,
    ChunkRecord,
    Eq,
    Filter,
    Fusion,
    Grouping,
    IsEmpty,
    KeywordRanking,
    Not,
    Or,
    PayloadUpdate,
    Phrase,
    Range,
    ReadAfterWrite,
    SearchHit,
    SearchRequest,
    SearchResult,
    SparseVector,
    StoreStats,
    TextMatch,
    UnsupportedByStore,
    all_of,
    any_of,
)

VECTOR_BACKENDS = ("qdrant",)
"""Values ``VECTOR_BACKEND`` accepts. Part 2 adds ``lance``."""

__all__ = [
    "VECTOR_BACKENDS",
    "And",
    "AnyOf",
    "Capabilities",
    "ChunkId",
    "ChunkPage",
    "ChunkRecord",
    "Eq",
    "Filter",
    "Fusion",
    "Grouping",
    "IsEmpty",
    "KeywordRanking",
    "Not",
    "Or",
    "PayloadUpdate",
    "Phrase",
    "Range",
    "ReadAfterWrite",
    "SearchHit",
    "SearchRequest",
    "SearchResult",
    "SparseVector",
    "StoreStats",
    "TextMatch",
    "UnsupportedByStore",
    "VectorStore",
    "all_of",
    "any_of",
]
