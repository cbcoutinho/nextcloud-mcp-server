"""Search algorithms module for BM25 hybrid search.

This module provides BM25 hybrid search combining:
- Dense semantic vectors (vector similarity via embeddings)
- Sparse BM25 vectors (keyword-based retrieval)

Results are fused using Qdrant's native Reciprocal Rank Fusion (RRF) for
optimal relevance across both semantic and keyword queries.
"""

# bm25_hybrid first: it still imports qdrant_client (ADR-047 Part 1b), so on a
# core install without the semantic extra this package fails before loading
# the store-neutral modules (tests/unit/test_core_import_boundary.py).
from nextcloud_mcp_server.search.bm25_hybrid import (
    GRANULARITY_CHUNK,
    GRANULARITY_DOCUMENT,
    VALID_GRANULARITIES,
    BM25HybridSearchAlgorithm,
)

# isort: split
from nextcloud_mcp_server.search.algorithms import (
    NextcloudClientProtocol,
    SearchAlgorithm,
    SearchResult,
    get_indexed_doc_types,
)
from nextcloud_mcp_server.search.semantic import SemanticSearchAlgorithm

__all__ = [
    "NextcloudClientProtocol",
    "SearchAlgorithm",
    "SearchResult",
    "get_indexed_doc_types",
    "SemanticSearchAlgorithm",
    "BM25HybridSearchAlgorithm",
    "GRANULARITY_CHUNK",
    "GRANULARITY_DOCUMENT",
    "VALID_GRANULARITIES",
]
