"""The Qdrant implementation of ``VectorStore`` (ADR-047).

It maps the store-neutral calls onto the same Qdrant calls the server makes
today: named ``dense`` / ``sparse`` / ``image`` vectors, ``query_points`` with
prefetches and ``RrfQuery`` / ``FusionQuery``, ``query_points_groups`` on
``doc_id``, and ``must_not`` for ``Not``.
"""

from __future__ import annotations

import logging
from collections.abc import AsyncGenerator, Awaitable, Callable, Sequence
from dataclasses import replace
from datetime import datetime
from typing import Any

import anyio
from qdrant_client import AsyncQdrantClient, models

from nextcloud_mcp_server.vector.collection_metadata import (
    CHUNKING_CONFIG,
    EMBEDDING_IDENTITY,
    IS_SENTINEL,
    SENTINEL_POINT_ID,
)
from nextcloud_mcp_server.vector.store.qdrant.client import (
    DOC_ID_BACKFILL_SENTINEL_ID,
    _ensure_payload_indexes,
    get_collection_or_none,
)
from nextcloud_mcp_server.vector.store.spans import store_call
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
)

logger = logging.getLogger(__name__)

DENSE = "dense"
SPARSE = "sparse"
IMAGE = "image"
DOC_ID = "doc_id"
DOC_TYPE = "doc_type"

QDRANT_CAPABILITIES = Capabilities(
    keyword_ranking=KeywordRanking.SPARSE_BM25,
    fusions=frozenset({Fusion.RRF, Fusion.DBSF}),
    image_vectors=True,
    grouping=Grouping.NATIVE,
    read_after_write=ReadAfterWrite.IMMEDIATE,
)


# --- Filter translation ---------------------------------------------------


def _range(node: Range) -> models.Range | models.DatetimeRange:
    bounds = (node.gt, node.gte, node.lt, node.lte)
    if any(isinstance(b, datetime) for b in bounds):
        return models.DatetimeRange(gt=node.gt, gte=node.gte, lt=node.lt, lte=node.lte)
    gt, gte, lt, lte = (b if isinstance(b, int | float) else None for b in bounds)
    return models.Range(gt=gt, gte=gte, lt=lt, lte=lte)


def _condition(node: Filter) -> models.Condition:
    match node:
        case Eq(field=key, value=value):
            return models.FieldCondition(
                key=key,
                match=models.MatchValue(value=value),  # type: ignore[arg-type]
            )
        case AnyOf(field=key, values=values):
            return models.FieldCondition(
                key=key,
                match=models.MatchAny(any=list(values)),  # type: ignore[arg-type]
            )
        case Range():
            return models.FieldCondition(key=node.field, range=_range(node))
        case TextMatch(field=key, text=text):
            return models.FieldCondition(key=key, match=models.MatchText(text=text))
        case Phrase(field=key, text=text):
            return models.FieldCondition(key=key, match=models.MatchPhrase(phrase=text))
        case IsEmpty(field=key):
            return models.IsEmptyCondition(is_empty=models.PayloadField(key=key))
        case And(children=children):
            return models.Filter(must=[_condition(c) for c in children])
        case Or(children=children):
            return models.Filter(should=[_condition(c) for c in children])
        case Not(child=child):
            # must_not keeps rows that lack the field: the protocol's semantics.
            return models.Filter(must_not=[_condition(child)])
    raise TypeError(f"Unknown filter node: {node!r}")


def _condition_filter(node: Filter) -> models.Filter:
    condition = _condition(node)
    if isinstance(condition, models.Filter):
        return condition
    return models.Filter(must=[condition])


def to_qdrant_condition(node: Filter) -> models.Condition:
    """Translate one store-neutral filter node into a Qdrant condition, for
    callers not yet on the protocol that nest it in their own ``Filter``."""
    return _condition(node)


def to_qdrant_filter(node: Filter | None) -> models.Filter | None:
    """Translate a store-neutral filter tree into a Qdrant ``Filter``."""
    return None if node is None else _condition_filter(node)


# The collection's two marker points: the collection metadata and the
# doc_id-backfill marker. Neither is a chunk, so every chunk read and count
# leaves them out by point id. Not by payload: ``is_sentinel`` has no payload
# index, and Qdrant's strict mode answers 400 to a filter on an unindexed
# field (ADR-047).
MARKER_POINT_IDS: tuple[str, ...] = (SENTINEL_POINT_ID, DOC_ID_BACKFILL_SENTINEL_ID)
_HIDE_MARKERS = models.HasIdCondition(has_id=list(MARKER_POINT_IDS))


def _chunk_filter(node: Filter | None) -> models.Filter:
    """``node`` in Qdrant form, with the marker points excluded by id."""
    must: list[models.Condition] = [] if node is None else [_condition_filter(node)]
    return models.Filter(must=must or None, must_not=[_HIDE_MARKERS])


def _with_payload(fields: Sequence[str] | None) -> bool | list[str]:
    return True if fields is None else list(fields)


# --- Record conversion ----------------------------------------------------


def _to_point(chunk: ChunkRecord) -> models.PointStruct:
    vector: dict[str, Any] = {}
    if chunk.dense is not None:
        vector[DENSE] = list(chunk.dense)
    if chunk.sparse is not None:
        vector[SPARSE] = models.SparseVector(
            indices=list(chunk.sparse.indices), values=list(chunk.sparse.values)
        )
    if chunk.image is not None:
        vector[IMAGE] = list(chunk.image)
    return models.PointStruct(id=chunk.id, vector=vector, payload=chunk.payload)


def _from_point(point: Any) -> ChunkRecord:
    vectors = point.vector if isinstance(point.vector, dict) else {}
    sparse = vectors.get(SPARSE)
    dense = vectors.get(DENSE)
    image = vectors.get(IMAGE)
    return ChunkRecord(
        id=point.id,
        payload=dict(point.payload or {}),
        dense=tuple(dense) if dense is not None else None,
        sparse=(
            SparseVector(tuple(sparse.indices), tuple(sparse.values))
            if sparse is not None
            else None
        ),
        image=tuple(image) if image is not None else None,
    )


def _hit(point: Any) -> SearchHit:
    return SearchHit(id=point.id, score=point.score, payload=dict(point.payload or {}))


def _doc_types_of(node: Filter | None) -> tuple[Any, ...] | None:
    """The values of a top-level ``AnyOf("doc_type", …)`` with two or more types."""
    children = node.children if isinstance(node, And) else (node,)
    for child in children:
        if (
            isinstance(child, AnyOf)
            and child.field == DOC_TYPE
            and len(child.values) > 1
        ):
            return child.values
    return None


def _with_doc_type(node: Filter | None, doc_type: Any) -> Filter | None:
    """``node`` with its top-level ``AnyOf("doc_type", …)`` narrowed to one type."""

    def narrow(child: Filter) -> Filter:
        if isinstance(child, AnyOf) and child.field == DOC_TYPE:
            return Eq(DOC_TYPE, doc_type)
        return child

    if isinstance(node, And):
        return And(tuple(narrow(c) for c in node.children))
    return None if node is None else narrow(node)


def _merge_groups(results: Sequence[SearchResult], limit: int) -> SearchResult:
    """Merge per-type grouped results by each group's best score, cut to ``limit``."""
    groups = [(key, hits) for r in results for key, hits in (r.groups or {}).items()]
    groups.sort(key=lambda g: -max((h.score for h in g[1]), default=0.0))
    merged = dict(groups[:limit])
    return SearchResult(
        hits=[h for hits in merged.values() for h in hits], groups=merged
    )


class QdrantVectorStore:
    """``VectorStore`` over one Qdrant collection.

    ``dense_dimension`` is needed only when ``ensure_ready`` may create the
    collection; ``image_dimension`` adds the ADR-042 image vector at creation.
    """

    name = "qdrant"
    capabilities = QDRANT_CAPABILITIES

    def __init__(
        self,
        client: AsyncQdrantClient,
        collection: str,
        *,
        dense_dimension: int | None = None,
        image_dimension: int | None = None,
        exact_match_index: bool = True,
    ) -> None:
        self.client = client
        self.collection = collection
        self.dense_dimension = dense_dimension
        self.image_dimension = image_dimension
        self.exact_match_index = exact_match_index

    def _require(self, fusion: Fusion) -> None:
        if fusion not in self.capabilities.fusions:
            raise UnsupportedByStore(f"search_hybrid(fusion={fusion})", self.name)

    # --- lifecycle -------------------------------------------------------

    async def ensure_ready(self) -> None:
        """Create the collection when missing, then every missing payload index.

        Runs at every start, so an index dropped or added since the collection
        was created is repaired. Fields already indexed are skipped; a failed
        index is logged and the rest go on.

        The existence probe is ``get_collection`` (not ``collection_exists``,
        which a collection-scoped Qdrant Cloud key is refused), and its
        ``payload_schema`` is reused so a start makes no extra request.
        """
        info = await get_collection_or_none(self.client, self.collection)
        if info is not None:
            await _ensure_payload_indexes(
                self.client,
                self.collection,
                existing_schema=info.payload_schema or {},
                exact_match_index=self.exact_match_index,
            )
            return
        if self.dense_dimension is None:
            raise ValueError(
                f"Collection {self.collection!r} does not exist and no dense "
                "dimension was given to create it"
            )
        vectors = {
            DENSE: models.VectorParams(
                size=self.dense_dimension, distance=models.Distance.COSINE
            )
        }
        if self.image_dimension is not None:
            vectors[IMAGE] = models.VectorParams(
                size=self.image_dimension, distance=models.Distance.COSINE
            )
        await self.client.create_collection(
            collection_name=self.collection,
            vectors_config=vectors,
            sparse_vectors_config={
                SPARSE: models.SparseVectorParams(
                    index=models.SparseIndexParams(on_disk=False)
                )
            },
        )
        await _ensure_payload_indexes(
            self.client,
            self.collection,
            existing_schema={},
            exact_match_index=self.exact_match_index,
        )

    # --- writes ----------------------------------------------------------

    @store_call("upsert")
    async def upsert_chunks(self, chunks: Sequence[ChunkRecord]) -> None:
        if not chunks:
            return
        await self.client.upsert(
            collection_name=self.collection,
            points=[_to_point(c) for c in chunks],
            wait=True,
        )

    @store_call("delete")
    async def delete_documents(self, doc_ids: Sequence[Any]) -> None:
        if doc_ids:
            await self.delete_where(AnyOf(DOC_ID, tuple(doc_ids)))

    @store_call("delete")
    async def delete_where(self, filter: Filter) -> None:
        await self.client.delete(
            collection_name=self.collection,
            points_selector=models.FilterSelector(filter=_condition_filter(filter)),
            wait=True,
        )

    @store_call("delete")
    async def delete_chunks(self, ids: Sequence[ChunkId]) -> None:
        if not ids:
            return
        await self.client.delete(
            collection_name=self.collection,
            points_selector=models.PointIdsList(points=list(ids)),
            wait=True,
        )

    @store_call("update_payloads")
    async def update_payloads(self, updates: Sequence[PayloadUpdate]) -> None:
        if not updates:
            return
        operations: list[models.UpdateOperation] = []
        for update in updates:
            selector: dict[str, Any] = (
                {"points": list(update.ids)}
                if update.ids is not None
                else {"filter": to_qdrant_filter(update.filter)}
            )
            operations.append(
                models.SetPayloadOperation(
                    set_payload=models.SetPayload(payload=update.changes, **selector)
                )
            )
        await self.client.batch_update_points(
            collection_name=self.collection, update_operations=operations, wait=True
        )

    # --- reads -----------------------------------------------------------

    @store_call("get_chunks")
    async def get_chunks(
        self,
        ids: Sequence[ChunkId],
        *,
        with_vectors: bool = False,
        fields: Sequence[str] | None = None,
    ) -> list[ChunkRecord]:
        if not ids:
            return []
        points = await self.client.retrieve(
            collection_name=self.collection,
            ids=list(ids),
            with_payload=_with_payload(fields),
            with_vectors=with_vectors,
        )
        return [_from_point(p) for p in points]

    @store_call("list_chunks")
    async def list_chunks(
        self,
        filter: Filter | None = None,
        cursor: ChunkId | None = None,
        limit: int = 100,
        *,
        with_vectors: bool = False,
        fields: Sequence[str] | None = None,
    ) -> ChunkPage:
        # scroll pages by id, so the order is stable across calls.
        points, next_offset = await self.client.scroll(
            collection_name=self.collection,
            scroll_filter=_chunk_filter(filter),
            offset=cursor,
            limit=limit,
            with_payload=_with_payload(fields),
            with_vectors=with_vectors,
        )
        return ChunkPage(
            chunks=[_from_point(p) for p in points],
            next_cursor=(
                next_offset
                if next_offset is None or isinstance(next_offset, int | str)
                else str(next_offset)
            ),
        )

    async def iter_chunks(
        self,
        filter: Filter | None = None,
        *,
        fields: Sequence[str] | None = None,
        with_vectors: bool = False,
        batch_size: int = 1024,
    ) -> AsyncGenerator[list[ChunkRecord], None]:
        """Every matching chunk, one ``scroll`` page of ``batch_size`` per
        batch (``list_chunks`` paging). Each page reads the latest points,
        and scroll pages by id, so no point is yielded twice."""
        cursor: ChunkId | None = None
        while True:
            page = await self.list_chunks(
                filter,
                cursor,
                batch_size,
                with_vectors=with_vectors,
                fields=fields,
            )
            if page.chunks:
                yield page.chunks
            cursor = page.next_cursor
            if cursor is None:
                return

    @store_call("count")
    async def count(self, filter: Filter | None = None, *, exact: bool = True) -> int:
        result = await self.client.count(
            collection_name=self.collection,
            count_filter=_chunk_filter(filter),
            exact=exact,
        )
        return result.count

    # --- search ----------------------------------------------------------

    async def _query(self, request: SearchRequest, **kwargs: Any) -> SearchResult:
        if request.group_by_document:
            response = await self.client.query_points_groups(
                collection_name=self.collection,
                group_by=DOC_ID,
                group_size=request.group_size,
                limit=request.limit,
                score_threshold=request.score_threshold,
                with_payload=True,
                with_vectors=False,
                **kwargs,
            )
            # Keyed by (doc_type, doc_id): doc_id is not unique across types.
            groups = {
                (
                    (g.hits[0].payload or {}).get(DOC_TYPE) if g.hits else None,
                    g.id,
                ): [_hit(p) for p in g.hits]
                for g in response.groups
            }
            return SearchResult(
                hits=[h for hits in groups.values() for h in hits], groups=groups
            )
        response = await self.client.query_points(
            collection_name=self.collection,
            limit=request.limit,
            score_threshold=request.score_threshold,
            with_payload=True,
            with_vectors=False,
            **kwargs,
        )
        return SearchResult(hits=[_hit(p) for p in response.points])

    async def _per_type(
        self,
        request: SearchRequest,
        run: Callable[[SearchRequest, Filter | None], Awaitable[SearchResult]],
        image_filter: Filter | None = None,
    ) -> SearchResult:
        """Run ``run`` once, or once per type for a grouped multi-type request.

        ``query_points_groups`` groups on one payload field, so a grouped request
        whose filter allows two or more ``doc_type`` values runs one grouped
        query per type, concurrently, merged by score (ADR-047 §13).
        """
        types = _doc_types_of(request.filter) if request.group_by_document else None
        if types is None:
            return await run(request, image_filter)

        async def one(doc_type: Any) -> SearchResult:
            part = replace(request, filter=_with_doc_type(request.filter, doc_type))
            return await run(part, _with_doc_type(image_filter, doc_type))

        return _merge_groups(await anyio.amap(one, types), request.limit)

    @store_call("search", search_kind="dense")
    async def search_dense(
        self, vector: Sequence[float], request: SearchRequest
    ) -> SearchResult:
        return await self._per_type(
            request,
            lambda r, _: self._query(
                r, query=list(vector), using=DENSE, query_filter=_chunk_filter(r.filter)
            ),
        )

    @store_call("search", search_kind="keyword")
    async def search_keyword(
        self, sparse: SparseVector, request: SearchRequest
    ) -> SearchResult:
        return await self._per_type(
            request,
            lambda r, _: self._query(
                r,
                query=models.SparseVector(
                    indices=list(sparse.indices), values=list(sparse.values)
                ),
                using=SPARSE,
                query_filter=_chunk_filter(r.filter),
            ),
        )

    @store_call("search", search_kind="hybrid")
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
        self._require(fusion)
        depth = prefetch_limit or request.limit * 2

        async def run(
            request: SearchRequest, image_filter: Filter | None
        ) -> SearchResult:
            return await self._hybrid_once(
                request,
                dense,
                sparse,
                fusion,
                k,
                image,
                image_filter,
                image_score_threshold,
                depth,
            )

        return await self._per_type(request, run, image_filter)

    async def _hybrid_once(
        self,
        request: SearchRequest,
        dense: Sequence[float] | None,
        sparse: SparseVector,
        fusion: Fusion,
        k: int,
        image: Sequence[float] | None,
        image_filter: Filter | None,
        image_score_threshold: float | None,
        depth: int,
    ) -> SearchResult:
        text_filter = _chunk_filter(request.filter)
        prefetches = [
            models.Prefetch(
                query=models.SparseVector(
                    indices=list(sparse.indices), values=list(sparse.values)
                ),
                using=SPARSE,
                limit=depth,
                filter=text_filter,
            )
        ]
        if dense is not None:
            prefetches.insert(
                0,
                models.Prefetch(
                    query=list(dense), using=DENSE, limit=depth, filter=text_filter
                ),
            )
        if image is not None:
            prefetches.append(
                models.Prefetch(
                    query=list(image),
                    using=IMAGE,
                    limit=depth,
                    filter=_chunk_filter(image_filter),
                    score_threshold=image_score_threshold,
                )
            )
        query: models.RrfQuery | models.FusionQuery = (
            models.RrfQuery(rrf=models.Rrf(k=k))
            if fusion is Fusion.RRF
            else models.FusionQuery(fusion=models.Fusion.DBSF)
        )
        return await self._query(
            request,
            prefetch=prefetches,
            query=query,
            query_filter=models.Filter(must_not=[_HIDE_MARKERS]),
        )

    @store_call("search", search_kind="exact")
    async def search_exact(
        self,
        query: str,
        request: SearchRequest,
        cursor: ChunkId | None = None,
        *,
        fields: Sequence[str] | None = None,
    ) -> ChunkPage:
        if request.group_by_document:
            raise ValueError("search_exact does not group; the caller dedups the pages")
        match = Or((Phrase("excerpt", query), TextMatch("file_path", query)))
        node = match if request.filter is None else And((request.filter, match))
        return await self.list_chunks(
            node, cursor=cursor, limit=request.limit, fields=fields
        )

    # --- metadata and stats ----------------------------------------------

    async def get_collection_metadata(self) -> dict[str, Any] | None:
        points = await self.client.retrieve(
            collection_name=self.collection, ids=[SENTINEL_POINT_ID], with_payload=True
        )
        payload = (points[0].payload or {}) if points else {}
        if EMBEDDING_IDENTITY not in payload:
            return None
        return {
            "embedding_identity": payload.get(EMBEDDING_IDENTITY),
            "chunking_config": payload.get(CHUNKING_CONFIG),
        }

    async def set_collection_metadata(self, metadata: dict[str, Any]) -> None:
        # The marker's dense slot is sized from the store's dimension, or from
        # ``metadata["dimension"]`` for a store built without one.
        dimension = self.dense_dimension or metadata.get("dimension")
        if not dimension:
            raise ValueError("set_collection_metadata needs the dense dimension")
        await self.client.upsert(
            collection_name=self.collection,
            points=[
                models.PointStruct(
                    id=SENTINEL_POINT_ID,
                    vector={
                        # Cosine is undefined for the zero vector.
                        DENSE: [1e-9] + [0.0] * (int(dimension) - 1),
                        SPARSE: models.SparseVector(indices=[], values=[]),
                    },
                    payload={
                        EMBEDDING_IDENTITY: metadata.get("embedding_identity"),
                        CHUNKING_CONFIG: metadata.get("chunking_config"),
                        IS_SENTINEL: True,
                    },
                )
            ],
            wait=True,
        )

    async def stats(self) -> StoreStats:
        info = await self.client.get_collection(self.collection)
        markers = await self.client.retrieve(
            collection_name=self.collection,
            ids=list(MARKER_POINT_IDS),
            with_payload=False,
            with_vectors=False,
        )
        return StoreStats(
            chunks=max((info.points_count or 0) - len(markers), 0),
            extra={
                # Raw figures, marker points included, for the "Qdrant
                # vectors" drift gauges (``vectors_count`` is often None).
                "points_count": info.points_count or 0,
                "vectors_count": getattr(info, "vectors_count", None),
                "indexed_vectors_count": info.indexed_vectors_count,
                "segments_count": info.segments_count,
                "status": str(info.status),
            },
        )


__all__ = [
    "MARKER_POINT_IDS",
    "QDRANT_CAPABILITIES",
    "QdrantVectorStore",
    "to_qdrant_filter",
]
