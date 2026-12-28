# ADR-047: A vector store protocol, with Qdrant and Lance behind it

## Status

Proposed — 2026-12-28. Part 1a (this protocol and the Qdrant store) is
implemented by Deck card #2692. Reference key, as in ADR-043: `#N` is a Deck
card, `PR #N` a GitHub pull request in this repo.

The work is split in dependency order:

- **Part 1a**: the protocol, the Qdrant store, the conformance suite,
  `VECTOR_BACKEND` and the import-boundary test. No caller moves yet.
- **Part 1b**: the search path uses the protocol; `SearchAlgorithm` drops the
  Qdrant types; search surfaces map `UnsupportedByStore` to a client error.
- **Part 1c**: the write paths use the protocol, single-change payload writes
  are batched, and the client factory (`vector/qdrant_client.py`) moves into
  `vector/store/qdrant/`. The boundary test's not-yet-migrated list ends empty.
- **Part 2**: a Lance store (tables on S3-compatible storage or a local
  folder), its settings, commit method and maintenance. This ADR is updated
  with the results of the gate spike (#2690).
- **Part 3**: a command that copies an index between the stores, a startup
  guard and a write pause.

## Context

The search index lives in Qdrant only, and about two dozen modules call the
Qdrant client directly with Qdrant types (`Filter`, `ScoredPoint`,
`Prefetch`, `set_payload`, ...). Self-hosters asked to keep the index in
object storage they already run, without a Qdrant service. That needs the
index behind one interface in the server's own terms, so that a second store
can serve it and nothing depends on one hosting platform or storage provider.

## Decision

### 1. The protocol

`nextcloud_mcp_server/vector/store/` defines, without importing any store
library (`tests/unit/test_core_import_boundary.py` checks it):

- **Records**: `ChunkRecord` (id, payload, optional dense, sparse and image
  vectors), `SparseVector`, `ChunkPage` (one page and its cursor).
- **A filter tree**: `Eq`, `AnyOf`, `Range` (numeric or datetime), `TextMatch`
  (every word, whole words, any order), `Phrase` (consecutive whole words),
  `IsEmpty` (missing, null or empty list), `And`, `Or`, `Not`.
- **Search**: `SearchRequest` (filter, limit, optional `score_threshold`,
  optional `group_by_document` with a `group_size`), `SearchHit`,
  `SearchResult` (hits, and per-document groups when grouped).
- **Writes**: `PayloadUpdate` (changes, selected by ids or by a filter).
- **`VectorStore`**: `ensure_ready`, `upsert_chunks`, `get_chunks`,
  `list_chunks` (stable order by id, cursor paging), `count`,
  `delete_documents`, `delete_where`, `update_payloads` (a batch),
  `search_dense`, `search_keyword`, `search_hybrid` (fusion and `k`, optional
  image ranking with its own `image_score_threshold`), `search_exact`,
  `get_collection_metadata` / `set_collection_metadata`, and `stats`.

Every write takes a batch. In Lance each call is one table version, so one
call per sync batch or per set of share-state changes, not one per document.

### 2. Negation semantics

`Not(x)` is true for a row where the field `x` tests is missing or null. That
is what Qdrant's `must_not` does today, and text chunks rely on it: they carry
no `vector_kind`, and every text read excludes images with
`Not(Eq("vector_kind", "image"))`. In SQL, `field != value` drops null rows,
so a SQL store (Lance) must generate the null-safe form
`field IS NULL OR field != value`. The conformance suite asserts that text
rows without `vector_kind` stay in the result.

### 3. Thresholds and grouping

`score_threshold` applies to the score a method returns: the cosine score for
dense search, the fused score for hybrid search. The image cosine floor
(`IMAGE_SEARCH_SCORE_THRESHOLD`, ADR-042) is the separate
`image_score_threshold` on the image ranking. `group_by_document` groups on
`doc_id` and counts documents, not chunks, against `limit`.

### 4. Capabilities

Each store declares `Capabilities`:

| Capability | Qdrant | Lance (Part 2, planned) |
| --- | --- | --- |
| `keyword_ranking` | `sparse_bm25` | `full_text` |
| `fusions` | `{rrf, dbsf}` | `{rrf}` |
| `image_vectors` | yes | yes (not yet tested) |
| `grouping` | `native` | `client` |
| `read_after_write` | `immediate` | `after_refresh` |

An operation a store does not support raises `UnsupportedByStore`, whose
message names the operation and the store. Search surfaces turn it into a
client error, never an empty result (Part 1b).

### 5. Where Qdrant lives

`vector/store/qdrant/` holds the only Qdrant implementation. When Part 1c is
done it holds the only imports of `qdrant_client` (the package, or the
server's client factory module) in `nextcloud_mcp_server/`, with the
historical Alembic migration excepted.
`tests/unit/test_vector_store_import_boundary.py` enforces it, with a list of
modules not yet migrated that may only shrink. The Qdrant store maps the
protocol onto exactly today's calls, so Qdrant behaviour with the default
configuration does not change.

### 6. Settings

`VECTOR_BACKEND` selects the store: `qdrant` (default). Any other value fails
at startup with a message naming the setting, until Part 2 adds `lance`.
Every `QDRANT_*` setting keeps working unchanged.

## Generalisation table

How each Qdrant call or filter the server uses maps onto Lance, and why.

| Current call or filter | Lance | Decision and reason |
| --- | --- | --- |
| `upsert` | `merge_insert` on id | Fits; batched, because each call is a table version. |
| `retrieve` by ids | scan with `id IN (...)` and a scalar index | Fits; a scalar index keeps it a lookup. |
| `scroll` with offset | ordered scan with `id > cursor` | Fits but slower; the protocol pages by id so both stores give a stable order. |
| `count` | `count_rows(filter)` | Fits directly. |
| `delete` by filter | `delete(predicate)` | Fits; one version per call, so callers batch. |
| `set_payload` | `update(where, values)` | Fits only when batched, hence `update_payloads` takes a batch. |
| dense `query_points` | `nearest` with `prefilter=True` | Fits; narrow access filters use an exact scan (`use_index=False`) below a threshold measured by #2690, because an approximate index can miss rows under a narrow prefilter without saying so. |
| `score_threshold` (dense, fused, image floor) | distance filter on the result | Fits; applied in the store, the fused one after our own fusion. |
| `query_points_groups` by `doc_id` | no grouping | Slower fallback: over-fetch and group in our code (`grouping=client`). |
| BM25 sparse vectors, several languages (`BM25_LANGUAGES`) | no sparse index; one language per full-text index | `keyword_ranking=full_text`; the sparse vector is still stored so a move keeps it. The ranking choice waits for #2690. |
| prefetch with RRF | not built in | Slower fallback: RRF in our code with the same `k`, so rankings match. |
| DBSF | not built in | `UnsupportedByStore` on Lance: DBSF normalises score distributions in a store-specific way, so a client-side copy would only pretend to be the same. RRF is the default. |
| `must_not` (negation) | `!=` drops null rows | Fits with the null-safe form (§2). |
| `MatchPhrase` on `excerpt` | `PhraseQuery` on an index with `with_position=True`, `stem=False`, `remove_stop_words=False` | Fits; whole-word matching as today ("art" does not match "party"), and it finds rows added after the index was built. |
| `MatchText` on `file_path` | full-text match with every word required | Fits; the same rule as Qdrant's word match. |
| `MatchAny`, `Range`, equals, `IsEmpty` | SQL predicates (`IN`, array-has-any, comparisons, `IS NULL` or empty list) | Fits; plain predicates. |
| image vector (ADR-042), added lazily | nullable column at table creation, or `add_columns` | Fits (`image_vectors`); not yet tested on Lance. |
| payload indexes | scalar BTREE / BITMAP / LABEL_LIST, FTS index | Fits; each Qdrant payload index has a Lance counterpart. |
| reads that must see the latest write (`wait=True`) | a reader sees a new version only after it refreshes | `read_after_write=after_refresh`; the Lance store resolves the latest version before each search, so deletions and permission changes apply to the next search. |
| collection info for metrics | different stats | `stats` is store-specific; Qdrant-only metrics are left out on Lance. |

If Part 2 finds that a row cannot be met, this ADR says so and why; the
protocol is not forced to cover it.

## Consequences

- One conformance suite (`tests/unit/vector/store/test_store_conformance.py`)
  runs against every store, parametrised by store; Part 2 adds Lance as a
  second parameter and asserts its capability differences rather than
  skipping them.
- Until Parts 1b and 1c land, most modules still call Qdrant directly; the
  boundary test's list makes that debt visible and stops it from growing.
- Batched payload writes change call shapes in the write paths (Part 1c), not
  the final payloads.
