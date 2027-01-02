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
- **Part 1c**: the write paths use the protocol and single-change payload
  writes are batched.
- **Part 1d** (#2726): the client factory moves from `vector/qdrant_client.py`
  into `vector/store/qdrant/client.py`, the counts, gauges and billing meter
  use the protocol, and the boundary test's not-yet-migrated list is empty
  (§5).
- **Part 2**: a Lance store (tables on S3-compatible storage or a local
  folder), its settings, commit method and maintenance. This ADR is updated
  with the results of the gate spike (#2690).
- **Part 3** (#2699): the server reports which store it uses, in the status
  endpoint `GET /internal/vector-store/status` (behind
  `VECTOR_STORE_STATUS_TOKEN`) and in its usage events, as
  `metadata.vector_backend` on `chunks_stored` and `chunks_ingested`. Moving an
  index between the stores is not part of this server (§10).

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
  `list_chunks` (stable order by id, cursor paging),
  `count(filter=None, *, exact=True)`,
  `delete_documents`, `delete_where`, `delete_chunks` (by id),
  `update_payloads` (a batch),
  `search_dense`, `search_keyword`, `search_hybrid` (fusion and `k`, optional
  image ranking with its own `image_score_threshold`), `search_exact`,
  `get_collection_metadata` / `set_collection_metadata`, and `stats`.

`count` takes `exact`: with `exact=False` a store may answer with an
estimate where that is cheaper. Qdrant forwards it to its own `count`; Lance
always counts exactly (`count_rows`). The periodic gauges count with
`exact=False`; the dead-letter gauge and the daily `chunks_stored` billing
meter count with `exact=True` (`vector/status_counts.py` holds the one set of
counts).

Every write takes a batch. In Lance each call is one table version, so one
call per sync batch or per set of share-state changes, not one per document.

### 2. Negation semantics

`Not(x)` is true for a row where the field `x` tests is missing or null. That
is what Qdrant's `must_not` does today, and text chunks rely on it: they carry
no `vector_kind`, and every text read excludes images with
`Not(Eq("vector_kind", "image"))`. In SQL, `field != value` drops null rows,
so a SQL store (Lance) must generate a null-safe form. Lance writes one of
two forms:

- **Plain form**, for a `Not` whose direct child is an `Eq` or `AnyOf` on a
  non-list typed column (scalar or text):
  `` (`col` IS NULL OR `col` NOT IN (<literals>)) ``, with the literals `Eq`
  writes (JSON text on scalar columns, plain text on text columns). A `Not`
  over an `AnyOf` with no values is `TRUE`. With one field tested, the null
  guard has the same truth table as the general form (null: kept; a listed
  value: dropped; any other value: kept) and is never NULL itself. Unlike
  `COALESCE(...)`, a BTREE answers it whole, so `count_rows` and the search
  prefilter read no column data for it; the image exclusion of every text
  read takes this form.
- **General form**, for every other `Not` (a list column's `array_has`, `And`,
  `Or`, `Not`, `Range`, `IsEmpty`, `TextMatch`, `Phrase`):
  `NOT COALESCE(<inner>, FALSE)`. An inner result that is unknown because a
  field is null counts as "no match", so the negation keeps the row. This is
  right for any inner filter, nested `And`, `Or` and `Not` included; a guard
  such as `field IS NULL OR ...` for every field below the `Not` is not, as
  it keeps a row that matches through another field. The rule applies at any
  depth: in `Not(Not(Eq(...)))` the outer `Not` takes this form and the inner
  one the plain form.

The conformance suite asserts
that text rows without `vector_kind` stay in the result, checks negations of
several conditions and double negations on rows that lack some fields, and
compares generated filter trees on Qdrant and Lance.

### 3. Thresholds and grouping

`score_threshold` applies to the score a method returns: the cosine score for
dense search, the fused score for hybrid search. The image cosine floor
(`IMAGE_SEARCH_SCORE_THRESHOLD`, ADR-042) is the separate
`image_score_threshold` on the image ranking. `group_by_document` groups on
`(doc_type, doc_id)` and counts documents, not chunks, against `limit`
(see §13).

### 4. Capabilities

Each store declares `Capabilities`:

| Capability | Qdrant | Lance (local folder) |
| --- | --- | --- |
| `keyword_ranking` | `sparse_bm25` | `full_text` |
| `fusions` | `{rrf, dbsf}` | `{rrf}` |
| `image_vectors` | yes | yes (stored, a move keeps them) |
| `image_search` | yes | no |
| `grouping` | `native` | `client` |
| `read_after_write` | `immediate` | `after_refresh` |
| `upsert_batch_rows` | 100 | `LANCE_WRITE_BATCH_MAX_ROWS` (1000) |

`upsert_batch_rows` is how many chunks one `upsert_chunks` call should hold.
The processor splits a document's chunks into calls of that size and never
names a store; a store that does not set it gets 100. Each Lance call is at
least one commit, which takes seconds on object storage, so Lance asks for
large calls: a document of N chunks needs ceil(N / 1000) upsert commits.

`image_search` says whether the store searches image vectors, separate from
storing them. The hybrid image ranking and the image search readiness in the
status endpoint require it (`factory.image_search_ready()`), so a default
hybrid search on Lance stays text-only and never raises.

An operation a store does not support raises `UnsupportedByStore`, whose
message names the operation and the store. Search surfaces turn it into a
client error, never an empty result (Part 1b).

### 5. Where Qdrant lives

`vector/store/qdrant/` holds the only Qdrant implementation and, since Part
1d, the only imports of `qdrant_client` in `nextcloud_mcp_server/`, with the
historical Alembic migration excepted.
`tests/unit/test_vector_store_import_boundary.py` enforces it; its list of
modules not yet migrated is empty.

The client factory lives in `vector/store/qdrant/client.py`
(`get_qdrant_client`): the shared client, the dense width check, collection
creation, the legacy `doc_id` backfill (one `batch_update_points` call per
scroll page, one set-payload operation per distinct value, `wait=True`) and
the image-vector provisioning. `QdrantVectorStore.ensure_ready` creates every
missing payload index of `_PAYLOAD_INDEX_FIELDS` (and the `excerpt` text index
when exact-match indexing is on) on a new or an existing collection; the
startup init calls it on every start, after the backfill, inside the
transient-error retry, so the API server and the ingest worker both repair a
dropped index. The "Qdrant vectors" gauges read the raw `vectors_count` or
`points_count` that the Qdrant store adds to `stats().extra`, so their value
is unchanged. The Qdrant store maps the
protocol onto exactly today's calls, so Qdrant behaviour with the default
configuration does not change.

### 6. Settings

`VECTOR_BACKEND` selects the store: `qdrant` (default) or `lance`. Any other
value fails at startup with a message naming the setting. Every `QDRANT_*`
setting keeps working unchanged. The `LANCE_*` settings are listed in
`docs/configuration.md`; they give a warning when set with `qdrant`.
`LANCE_PAYLOAD_REWRITE_MAX_ROWS` (default 1,000, `0` = off) chooses how a
payload update writes an indexed field: see *Payload updates and the
indexes* in §11.

### 8. Part 2: Lance on a local folder

`vector/store/lance/` implements the protocol on [Lance](https://lancedb.github.io/lance/)
(`pylance>=15.0.0,<16`, the `lance` extra, imported only by the factory when
`VECTOR_BACKEND=lance`). This part covers a local folder only:
`LANCE_TABLE_URI` is a local path or a `file://` URI; `s3://` follows below
(conditional writes, or the Postgres commit store without them).

**Table and schema.** One table per collection at
`<LANCE_TABLE_URI>/<collection>.lance`. Columns:

- `id`: the chunk id, encoded so that ints and strings round-trip with their
  type and sort as on Qdrant (ints numerically, before strings);
- `dense`: nullable fixed-size vector; `sparse_indices` / `sparse_values`,
  kept so that a move keeps them; `image`: nullable fixed-size vector, created
  when the image model is confirmed (ADR-042) or added with `add_columns` to
  an older table;
- one typed column per filtered field (`TYPED_FIELDS` in
  `vector/store/lance/store.py`): `doc_id`, `user_id`, `owner_id`, `doc_type`,
  `vector_kind`, `image_skipped_reason`, `image_only`, `image_pending`,
  `is_placeholder`, `dead_letter`, `chunk_index`, `chunk_start_offset`,
  `chunk_end_offset`, `modified_at`, `etag`, `index_mode`, `acl_principals`,
  `folder_ancestors`, `excerpt`, `file_path`, plus the payload backfill's
  `IsEmpty(key)` keys `processor_version`, `pipeline_tier` and
  `embedding_identity`. Scalar fields hold the JSON text of their value (so a
  type round-trips), list fields a list of JSON texts, `excerpt` and
  `file_path` plain text. A filter on any other field raises
  `UnsupportedByStore` naming it;
- `keyword` (below) and `payload`: the whole payload as canonical JSON,
  typed keys included with the JSON value the caller wrote, except `excerpt`,
  which lives only in its own column. The typed columns stay for filters and
  indexes, and every write that sets a typed field other than `excerpt` sets
  the same value in `payload` in the same commit, so the two always agree. A
  typed key set to `None` is null in its column and absent from `payload`.

**Why this layout.** A hit, `get_chunks` and `list_chunks` read only `id`,
`payload` and `excerpt` (about two dozen typed columns before), and a reader
asking for `fields` without `excerpt` skips that column. Keeping the text out
of `payload` means a change of access rights rewrites `payload` and
`acl_principals`, never the text.

**Payload format.** The creation commit also writes
`nextcloud_mcp.payload_format=json-without-excerpt-v1` in the schema metadata.
`ensure_ready` refuses an existing table whose key is missing or holds
another value, with a message naming the table, the key and the expected
value and asking to recreate the table; there is no migration. The metadata
write of `set_collection_metadata` copies every existing key, so the marker
survives it.

**Hits by row id.** The dense and keyword rankings return `id`, Lance's
`_rowid` and a score; hybrid search fuses by `id` and carries the row id
along. A row id is valid for one table version only, so the ranking and the
hit fetch run on the same opened dataset: one
`to_table(columns=["id", "payload", "excerpt"], filter="_rowid IN (...)")`
per ranking round (a grouped search fetches once per depth round). That scan
does not keep the order of the row ids, so the store puts the rows back in
rank order and drops a ranked row that is missing or whose `id` differs.

The collection metadata lives in the table's schema metadata, not in a marker
row, so no marker can appear in a read, a count, a search or `stats().chunks`.

**Commit method.** The creation commit writes
`nextcloud_mcp.commit_method=conditional` in the Arrow schema metadata. A
local folder commits with Lance's conditional put (`PutMode::Create`), so the
method is always `conditional` here. Before its first write the store reads
the key; when it is missing or holds another value, every write (upserts,
payload updates, the three deletes, the metadata write) is refused with a
message naming both values. Reads and searches still answer. The key and value
are one constant (`COMMIT_METHOD`) for the object-storage part to reuse.

**Primary key on `id`.** The `id` field carries the field metadata
`lance-schema:unenforced-primary-key` = `true`. Without it, two writers that
`merge_insert` the same new id from the same read version both insert it:
the id is then stored twice and Lance reports no error. With it, Lance
records the inserted keys and treats the second commit as a retryable
conflict; its replay on the newer version finds the row and updates it, so
every id stays unique. Lance reads the key from the dataset's schema, not
from the source rows, so `upsert_chunks` needs nothing else. `ensure_ready`
refuses an existing table whose `id` lacks the metadata, with a message that
names the key and the table; there is no migration, since no Lance table was
in use before the metadata was added.

**Placeholders in groups.** `placeholder.write_placeholder_points` writes the
placeholders of many documents with one `upsert_chunks` call (one commit on
Lance): new placeholder ids are inserted, existing ones replaced, as with one
call per document. `write_placeholder_point` stays for single documents.
Entries with the same placeholder id (the id leaves out the user, so one
document can appear twice) are sent as one row, the last entry winning; every
caller is covered. The scanner collects each document's placeholder and task
in one group per user and document type (the file pass and the mail scan
across mailboxes are one group each). A group is written at the first of: it
holds `VECTOR_SCAN_PLACEHOLDER_GROUP_SIZE` documents (default 100); its
oldest document has waited `VECTOR_SCAN_PLACEHOLDER_MAX_WAIT_SECONDS`
(default 5; a timer, so it also fires while the scan waits for Nextcloud);
the scan is about to queue another task such as a delete; the document-type
scan ends normally. Its tasks are queued in their original order only after
the write returns, and groups are written one at a time, so the queue's order
is unchanged and a placeholder is stored before its task is queued. A failed
write queues none of its group's tasks and leaves the document-type scan
(earlier groups stay queued). A failed send of a group's task also leaves
the scan with that error, even when the timer was writing the group, and no
later group is written or queued. A scan that raises or is cancelled drops its
unwritten group, and the next scan finds those documents again.

**Batched writes.** Each store has one batching writer per process
(`vector/store/lance/writer.py`). The write calls (`upsert_chunks`,
`delete_documents`, `delete_where`, `delete_chunks`, `update_payloads`,
`set_collection_metadata`) check their input before they queue it: reserved
keys and the `payload` key, unknown filter nodes, untyped fields, and the
recorded commit method (read once per store). A call that fails its check
raises at once and never joins a batch, so one caller's bad input fails no
other caller. Operations that arrive while a commit runs wait and share the
next batch, of at most `LANCE_WRITE_BATCH_MAX_ROWS` rows
(chunks for an upsert, ids for an id-selected delete or update, 1 for a
filter-selected operation or a metadata write); a single larger operation is
a batch of its own and is not split. One batch commits at a time per store.
The writer is driven by its callers: a caller that finds no commit running
commits the queue in a worker thread and wakes the others, and no background
task outlives a call. `ensure_ready` runs outside the batches but alone. The
writer uses only Lance's own write calls and dataset versions.

**Writes that may wait.** An ingest worker runs each document job inside a
context (`vector/write_pacing.py`, `document_in_flight()`) that marks its
store writes as "may wait" and counts the job as in flight in this process.
The store copies the marker into each queued operation; no protocol method
changes and Qdrant ignores it. Every other write (the scanner's
placeholders, the API server, sharing and payload updates, the
`vector-store` commands) is unmarked and commits as before: at once when no
commit runs, else in the next batch. A batch whose queued operations are all
marked commits as soon as one of these holds: its rows reach
`LANCE_WRITE_MIN_ROWS`; its oldest operation has waited
`LANCE_WRITE_MAX_WAIT` since it arrived (a running commit included); or every
document in flight in this process is already queued, so no other write is
on its way (a lone document commits at once). An unmarked operation, or a
caller cancelled while its operation waits, ends the wait at once; the
cancelled operation is still committed. The writer stays caller-driven: the
caller that would drive waits on the deadline or until a new operation or a
finished commit wakes it, then checks again; it also re-checks at least every
0.25 s, because a document that leaves flight without a write, or starts to
wait for a prepare slot, wakes no one. `LANCE_WRITE_MAX_WAIT=0` is the
old behaviour. Each batch is traced as a `vector_store.lance.batch` span of
its own, linked from every document's `vector_store.lance.commit_wait`: see
[Vector Store Spans](observability.md#vector-store-spans).
`LANCE_WRITE_QUEUE_MAX_ROWS` bounds the queued rows: a marked
operation that would exceed it waits before it is queued until a commit
frees room; a single larger operation is admitted alone into an empty queue,
and unmarked operations are never held back, so the scanner never waits
behind an import. Documents held back still hold their built points, so the
memory of waiting writes is bounded by the queue limit plus the job
concurrency times one document's points (about 31 KB per row with a
768-dimension vector, see `docs/configuration.md`). A document's job still
returns only after every one of its writes returned, so nothing is marked
indexed while its rows wait; a crash while rows wait leaves the job in
`doing`, and the re-run's `merge_insert` on `id` writes each row once.

**Time in `doing`.** Writes that may wait lengthen an ingest job's time in
`doing`, which the time-in-`doing` backstop (`INGEST_DOING_MAX_SECONDS`)
counts, waiting included. A live job's time in `doing` has three parts: its
preparation (bounded by the parse and OCR timeouts, plus fetch and
embedding); at most one wait for room in the writer's queue; and two commits
(upsert and combined delete), queued together and each with at most
`LANCE_WRITE_RETRY_TIMEOUT_SECONDS` of conflict retries. A document that fits
in one upsert call normally waits for one batch, so for at most one wait of
`LANCE_WRITE_MAX_WAIT` (Deck card #2921). A document larger than the batch
cap still waits for two batches or more: its upserts above the cap form
batches of their own, and its delete joins the batch of its last upsert or
the next one. The startup check below keeps its 2 × `LANCE_WRITE_MAX_WAIT`
for that reason: it bounds the common case of a large document, not only the
one-batch case. `INGEST_PREPARE_SLOTS` limits the documents of a process
that prepare at once; the slot is taken before a job's first fetch and store
write and released before its store writes (a document that claims an
existing index releases it before its placeholder delete), and a job waiting for it does not
count as in flight. A job that gets no slot within
`INGEST_PREPARE_WAIT_SECONDS` raises `PrepareBusy`, which the retry strategy
turns into a retry on the job's own queue after 30 s plus up to 30 s of
jitter, as for a pending batch OCR job: the job leaves `doing` and is logged
as deferred. So the prepare wait is part of the time in `doing` only up to
`INGEST_PREPARE_WAIT_SECONDS`, and startup refuses settings where that wait
(with `INGEST_PREPARE_SLOTS` set) plus 2 × `LANCE_WRITE_MAX_WAIT` exceeds half
of `INGEST_DOING_MAX_SECONDS`. The worker heartbeat continues while a job
waits, so the heartbeat sweep does not fire, and the backstop and its query
are unchanged: a job really stuck under a live worker is still reclaimed.
Procrastinate 3.11's `RetryDecision` cannot change a job's arguments, so a
deferral cannot be counted in the task: each deferral advances the job's
attempt count, which the transient-retry cap also reads. That is accepted,
because the default wait makes deferrals rare.

**Failures.** A failed commit group fails its operations and every operation
of the later groups, without replaying any of them, when the error concerns
the store (`is_store_error` in `store.py`): any `OSError` (storage, network
and IO errors, and a commit conflict whose retries are spent),
`TimeoutError`, `CommitConflictError`, the commit store's
`VersionStoreError` and `ClaimLost` (an unknown claim outcome included), the
table-level `CommitMethodMismatch`, `PayloadFormatMismatch`,
`PrimaryKeyMissing` and `WriteRaceError`, and any `BaseException` that is not
an `Exception`. Splitting could not isolate a bad operation there, and the
queue retries the jobs. An upsert group failing with any other error is split
in halves, committed in order, down to single operations, so only the
operations that fail alone get the error. The extra commits of one batch are
capped (`SPLIT_MAX_EXTRA_COMMITS`, 16, enough to isolate one bad operation
among 256); once the cap is reached the operations not yet committed fail
with the group's first error, and a store error during a split fails the
rest with that error. The replay is safe because a `merge_insert` on `id`
gives the same rows when applied again, even when the failed commit landed.
Delete, update and metadata groups are not split: a read-derived update is
not always the same when applied again. After a split the later groups still
commit in order, and a later operation that must keep its order with a
failed one (same id or `doc_id`) fails with that operation's error.

**What batching each part adds.** A document write is at most two commits
(one upsert, one combined cleanup delete). Upkeep during imports compacts
small fragments and updates the indexes, which keeps each commit's reads
bounded (§11). Writes that may wait collect the writes of many documents in
one commit on purpose, bound the queue's memory, and keep one bad document
from failing its batch-mates.

**One document per id.** A chunk id belongs to one `doc_id` for good and never
moves to another document. This holds for chunk, placeholder, dead-letter and
image ids, which are all derived from the document's id. It is a rule of the
protocol, and the writer's order rules rely on it.

**Order.** A batch gives the same rows as applying its operations one by one
in arrival order. An upsert names its ids and their `doc_id`s; a delete or
payload update by ids names only ids; `delete_documents`, and a `delete_where`
or filter-selected update whose filter is a top-level `Eq`/`AnyOf` on
`doc_id` (alone or in an `And`), name only documents. The scope key is
`doc_id` alone. Operations that share an id or a `doc_id` keep their order. An
operation that names only ids and one that names only documents keep their
order too, because the store cannot see whether they overlap, unless an
upsert of the same batch shows the ids' `doc_id` and that `doc_id` is not one
the other names. An upsert is never a barrier. A barrier is an operation
that can span documents: any other `delete_where`, a filter-selected payload
update without a document scope, and `set_collection_metadata`. Nothing
crosses a barrier in either direction. Other operations may be merged and
reordered within a batch. A filter's SQL is built against the table version
at which its group is applied, not when it is queued, which matters for
`TextMatch` and `Phrase` (an id list from a read).

**Commits per batch.** The writer orders a batch into groups of one kind
(upserts, deletes, payload updates, a metadata write): each operation joins
the first group of its kind after the last group holding an operation it must
follow. A group of upserts is one `merge_insert`, a group of deletes one
`delete` of the OR of their predicates, so upserts and deletes on disjoint
documents never need a commit per operation. Documents indexed at the same
time share their commits: all the upserts, then all the cleanup deletes (see
below). Payload
updates commit once per id-selected group of one field set and once per group
of filter-selected updates.

**Two commits per document write.** A store that states
`Capabilities.combined_cleanup_delete` (Lance) provides
`write_document(upserts, cleanup)`, and the document write calls it without
checking: the flag is that contract. It writes a document with one call that
queues its upserts and one cleanup delete together (Deck cards #2825 and
#2921), so at most two commits, normally in one writer batch:

1. The upserts of all of the document's points, the image point included:
   one op when they fit in `upsert_batch_rows`, else one op per slice.
2. One delete, queued right behind them, whose filter is an `Or`
   of the clauses due: this user's placeholder of the document (always), the
   image point (`doc_id`, `doc_type = file`, `vector_kind = image`) when the
   write had no image vector for an image file while image vectors are on,
   the chunks with `chunk_index >= kept_chunks` when `kept_chunks > 0`, and,
   for a file with an etag, the document's dead-letter marker of either kind,
   terminal or counting (`dead_letter` is set only on markers). These are the
   rows the separate placeholder, image point, prune and marker deletes
   removed; the marker's own delete was a third commit even when no marker
   existed. Deletes of a document (release) still clear the marker
   separately. Every column is BTREE-indexed, so the delete reads the indexes,
   not the table: with up-to-date indexes and a warm session, its reads do
   not grow with the row count (`test_lance_store.py`).

The upsert goes first. `Writer.submit_many` admits the document's ops as
one (their rows summed against `LANCE_WRITE_QUEUE_MAX_ROWS`; alone they are
always admitted into an empty queue) and appends them with no other caller's
op in between. Callers that may wait are admitted in arrival order: while one
waits for room, later ones wait behind it even when they would fit, so a large
document is not overtaken again and again; ops that may not wait go in at
once, and a caller cancelled while it waits gives up its place. The delete
names its upserts (`Op.follows`): `_commit_groups` does not commit it when
any of them failed, in the same batch or an earlier one (an upsert above the
batch cap forms a batch of its own), after `_split_upsert` failed its half,
or after a store error stopped the batch; it fails with that error. When the
document's last upsert fills a batch, `take_batch` takes the delete with it,
one row over `LANCE_WRITE_BATCH_MAX_ROWS`; an upsert above the cap still
forms a batch alone. Two versions of one document written at once can no
longer interleave ("upsert A, upsert B, delete A, delete B" lost B's chunks
from A's count on): each version's ops are adjacent and `plan` keeps one
document's ops in order, so the version queued last wins, whole. A stale
version queued last still wins, as before. A failed upsert raises and deletes
nothing. A crash or
a failed delete in between leaves old rows next to new ones, never a
document without rows. A failed delete is logged and metered as a failed
delete, and does not fail the document. The leftovers are removed later as
before: stale chunks and a stale image point by the next index of the
document, a placeholder by the next successful index or dedup claim, or by
the startup sweep of another instance's placeholders.

The call is skipped only when no clause is due. With today's task data that
never happens, since nothing tells whether a placeholder was written: a
delete that matches no row still makes a new table version (pylance 15.0.0),
so a skip would save a commit but cannot be proven safe without a read.

`doc_scope` of an `Or` is the union of its children's scopes when every
child has one, and `None` (a barrier) otherwise. The combined delete is
therefore scoped to its document: it keeps arrival order against that
document's upserts, a scanner placeholder upsert for it and id-deletes of an
unknown document, while the combined deletes of different documents share
one delete group, and so one `ds.delete` commit.

Lance's `merge_insert(...).when_not_matched_by_source_delete(...)` could
make the write one commit, but it reads the whole key column on every call;
on tables of millions of rows that cost grows with the table, so it was
rejected. Qdrant does not state the capability and keeps its four calls
(placeholder delete, upserts, image point delete, prune): its writes are not
commits, so there is nothing to save, and its order stays as tested. The
scanner's placeholder writes are counted in
`mcp_vector_placeholder_writes_total{store}`, one per call that reached the
store, so commits per indexed file can be told apart from them.

**Filter-selected updates in groups.** Adjacent filter-selected updates, in
the order the writer applies them, form a group. The fields a filter reads
are the `field`s of all its nodes, through `And`, `Or` and `Not`. An update
starts a new group when its filter reads a field an earlier update of the
group changes, or when it changes a field a filter of the group reads; an
update that changes a field its own filter reads is alone in its group. A
group is read at one version with one scan, whatever the number of its
filters: the scan's filter is the `OR` of the group's filters, and each
filter is also a boolean column of the same scan (a NULL there means no
match), next to `id`, `payload` and the typed columns the group changes.
`TextMatch` and `Phrase` still run their own full-text query first. It applies the updates in order per row in memory (a row gets an update
only when it matches that update's filter), and writes them with one
matched-only `merge_insert("id")`. The boundaries make one group equal to
applying its updates one by one. Example, with invented values: update 1
sets `colour` to `blue` where `colour` is `red`, update 2 sets `colour` to
`red` where `colour` is `green`. Applied one by one, a `green` row ends
`red`; a pass that matched both filters at once and was repeated would turn
it `blue`, so the two updates go in different groups. Since `payload` holds
the typed keys, a change of any key other than `excerpt`, typed or not, is a
read-modify-write of `payload` under these rules (`conflict_retries(0)`, a
new read after a conflict, the race check), id-selected or filter-selected.
The read takes `id`, `payload` and the typed columns the group's filters read
or it changes, never `excerpt` or a vector; the write is a matched-only
`merge_insert("id")` of `id`, `payload` and the changed typed columns. For
rows the `id` index covers, Lance patches those columns into the existing
fragments and leaves the `excerpt` and vector files as they are; rows added
since the index was last updated are rewritten whole (pylance 15.0.0). Only a change
of `excerpt` alone writes no read-derived value: by ids it is a
`merge_insert` of `id` and `excerpt`, by filter a single `update(where=...)`,
both with Lance's own retries. An id-selected update never joins a group
across a filter group.

**Race check.** A concurrent commit that does not conflict (for example a
new chunk of a matching document) is rebased by Lance, and the group would
miss its rows. After a group's commit the dataset handle holds the new
version; when that is not the read version + 1, another commit landed in
between. The group then runs again on the latest version: it computes its
filters again and writes only the rows that do not hold its values yet
(typed columns and JSON keys equal), with `conflict_retries(0)`. It repeats
until a commit lands directly on its read version or no row is left. The
group boundaries make a repeated round give the same rows as one pass.
Conflict rounds and race rounds of one group count against the one limit
`LANCE_WRITE_CONFLICT_ROUNDS`; past it the group's callers get an error.

**Tests with several writers.** `tests/unit/vector/store/test_lance_multiprocess.py`
starts writer processes of a `multiprocessing` spawn context, each with its
own store on one table, on a local folder and on moto's S3 server run in the
test process. moto 5.2.x checks `If-None-Match: *` and then writes with no
lock in between, so two interleaved requests could both create the same
manifest; the test wraps moto's WSGI app in a lock that handles one request
at a time and checks that no two requests overlapped. One scenario writes
each process's own documents and its own JSON key on shared chunks; the
other inserts the same new ids from every process at once.

**Acknowledgement.** A caller returns only after every commit that holds its
operation has succeeded. A failed commit raises its error to every caller of
that commit and of every later group of the batch; those operations are
dropped and no later commit applies them. Callers committed earlier in the
batch return normally, and the writer goes on with the next batch. An error
that is not an `Exception` (a Rust panic reaching Python as pyo3's
`PanicException`) reaches the callers as a `RuntimeError` caused by it. It never
retries a batch; a caller's own retry is the only repeat, and deletes stay
idempotent. Cancelling a waiting caller does not take its operation out of
the writer: a committing or queued operation is committed all the same, in
its place: a caller that drives the queue hands it over only to a caller
still waiting for a queued operation, and otherwise commits until the queue
is empty.

**Commit conflicts.** The writer's lock serialises the writes of one process
only; other processes commit to the same table. pylance's
`conflict_retries(n)` keeps a call's source rows and replays them on the
latest version after a retryable conflict, so a value computed from an
earlier read would overwrite another process's newer one. Every Lance call
that writes values computed from an earlier read therefore runs with
`conflict_retries(0)`: the `payload` JSON merge of an id-selected update and
the matched-only `merge_insert` of a filter-selected update that sets a JSON
key (its rows and their `payload` come from a read). After a conflict the
store opens the latest version, reads the rows again, computes the values
and the filter's SQL again (including the id lists of `TextMatch` and
`Phrase`) and commits anew. One update step makes at most
`LANCE_WRITE_CONFLICT_ROUNDS` commits (default 5); the last conflict is then
raised to the step's callers as a failed commit (the acknowledgement rule
above), and no later commit applies it. Calls that write no read-derived
values keep Lance's own retries: upserts on the primary key, deletes, an
id-selected update of typed columns only, and a filter-selected update of
typed columns only, which stays one `update(where=...)`. Each of these calls
passes `retry_timeout` = `LANCE_WRITE_RETRY_TIMEOUT_SECONDS` (default 120 s;
Lance's own default is 30 s) and keeps Lance's default `conflict_retries`
(10). Lance makes at least one attempt and starts no new one once that time
is spent: with commits of about 5 s on a slow commit store, 30 s allowed
only about three attempts against a busy writer and failed with "Too many
concurrent writers"; 120 s allows the full ten. The `conflict_retries(0)`
calls above do not take it.

**Latency bound.** With the defaults, an operation waits at most for the
commit in flight plus its own batch's commits. A document of N chunks needs
ceil(N / 1000) upsert commits plus its placeholder delete; at 3 s per commit
on object storage, a document of up to 10,000 chunks needs about 36 s of store
writes (11 commits plus the one in flight), which leaves the rest of a minute
for embedding. A larger document, or a store busy with other documents'
batches, can exceed it. Embedding time is not part of the bound. Under
contention from other processes, one write call that keeps Lance's own
retries gives up after `LANCE_WRITE_RETRY_TIMEOUT_SECONDS` (default 120 s),
the attempt in flight then finishing first.

**Commits per group.** `upsert_chunks` is one `merge_insert` on `id` (one
version), each delete one `delete(predicate)` (idempotent; it writes a deletion vector, which
a later compaction removes). `update_payloads` commits once per distinct set
of changed fields among its id-selected updates (one matched-only
`merge_insert` whose source holds `id` and those columns, so no other column
is nulled and a concurrent rewrite of text or vectors is kept), plus once per
filter-selected update (`update(values, where=filter)`, values written as SQL
literals; lists as `make_array` of JSON texts, quotes doubled). Neither
inserts a row. Order rule: one call gives the same rows as applying its
updates one by one, so a later update of a row always wins. An id-selected
update joins the latest earlier group of its field set only when no step
after that group could touch the same rows (a filter-selected update, or
another group holding one of its ids); otherwise it starts a new group.
Steps run in the order they were created. A changed key outside the typed
columns is merged into the row's `payload` JSON by a read and a matched-only
write while the writer's batch commits, so no write of the same process is
lost in between. Only writes go through the writer, one batch at a time per
store; reads and
searches open the latest table version on their own and neither wait for a
write nor block one. Nothing in this part overwrites or
removes data files.

**Keyword column.** Lance has no sparse index, so the keyword column holds
each term id of the chunk's BM25 sparse vector as a whitespace token,
repeated by its count in the chunk, under a full-text index with the
`whitespace` tokenizer and no stemming, stop words or lower-casing. Stemming
and stop words stay ours (`BM25_LANGUAGES`). Repeating by count ranks like
Qdrant; storing each term once ranked a few points lower. The counts are
recovered from the sparse vector with the encoder's `k`, `b` and `avg_len`
(read from the BM25 provider; `ensure_ready` fails when they cannot be read,
never falling back to defaults). When two words hash to one term id FastEmbed
keeps one weight, so the recovered counts are slightly off: each is rounded
to the nearest whole number with a minimum of 1, and the write never fails.
Query tokens are built the same way, so a repeated query word counts more.

**Search method.** Before a dense ranking the store counts the rows the
user filter allows (no `IS NOT NULL` on the vector column, which would read
the whole column; a row without a vector never matches, because the flat KNN
skips null distances and the index holds no such row). Then:

- No IVF index on the vector column (always so for a table of at most
  `LANCE_EXACT_SCAN_MAX_ROWS` live rows, which gets no index): exact scan.
- An index, and more than `LANCE_EXACT_SCAN_MAX_ROWS` allowed rows: the index
  with `prefilter=True` and `minimum_nprobes=LANCE_NPROBES`.
- An index, at most `LANCE_EXACT_SCAN_MAX_ROWS` allowed rows (a narrow
  filter), and the vector index fits the index cache: the index with
  `minimum_nprobes` set to the built index's partition count (every
  partition), with the re-rank of `LANCE_SEARCH_CANDIDATES` as for wide
  filters. This holds for `LANCE_NPROBES=auto` and for an explicit value.
- A narrow filter, and the index does not fit: exact scan.

The index *fits* when its estimated cache count is at most
`LANCE_INDEX_CACHE_SIZE_BYTES`, the whole cap, with no headroom. The estimate
comes from `index_stats`, which the store reads anyway for the partition
count, summed over the index segments: per partition twice the PQ codebook
(2^nbits × dimension × 4 bytes) plus 64 KiB, and per indexed row its PQ code
plus an 8-byte row id. pylance 15.0.0 counts about 36 KB per partition on top
of codebook and codes, so the estimate is never below Lance's count; a unit
test checks it against `session.index_cache_size_bytes()` after
`prewarm_index` (at most 1.5 times it). Stats that cannot be read, or that
lack a field (an IVF_FLAT index has no PQ codebook), count as not fitting.
The estimate is cached with the partition count per index name and segment
UUIDs, so a search makes no extra read and a rebuilt index is estimated
afresh; the first estimate of each index logs one INFO line with the
estimate, the cap and the narrow-filter method. The choice never depends on
what the cache holds at the moment, so concurrent searches choose alike.

Why: under a narrow prefilter Lance 15 searches `minimum_nprobes` partitions
and goes on only while it has fewer than k allowed rows, so a partial probe
stops at k hits and misses the user's rows in the partitions it skipped. An
exact scan is correct but on object storage costs one read per allowed
vector. Probing every partition is correct too (rows not yet indexed are
scored on the fly) and fast, but only while every partition stays in the
cache; an index larger than the cache is evicted in part and read again.

Measured on 2026-12-31 with server 0.311.0 and pylance 15.0.0, the table on
B2 object storage through a storage gateway with `LANCE_COMMIT=postgres`, a
pod of 2 CPU and a 4 GiB limit, 1 million public Wikipedia chunks of 1024
dimensions, IVF_PQ `auto` (256 partitions, 52 searched for wide filters),
warm hybrid search, 4 searches at once, a user with about 500 chunks
(target: median ≤ 3 s, p95 ≤ 10 s, max ≤ 20 s):

| Method, index cache | Hybrid median / p95 / max | Vector recall@10 |
|---|---|---|
| Exact scan, 512 MB | median 5.46 s | 1.0 |
| Exact scan, 2 GB | median 4.07 s | 1.0 |
| Exact scan, 2 GB, during a bulk load | 3.89 / 7.87 / 8.34 s | 1.0 |
| All 256 partitions, 512 MB, during a bulk load | 16.3 / 16.9 / 17.2 s (12 searches) | 0.992 |
| All 256 partitions, 768 MB, during a bulk load | 1.16 / 2.70 / 3.38 s (120 searches) | 0.998 |
| All 256 partitions, 2 GB, during a bulk load | 0.85 / 1.19 / 1.65 s | 0.999 |

The all-partition runs used 40 re-rank candidates and ran from another pod
during a bulk load, so their times are pessimistic. With 2 GB the preload
loaded all four indexes (Lance counted 1,481 MB); with 512 MB only the vector
index loaded and the full-text indexes were read from storage; with 768 MB
two of the text indexes did not preload, and searches were still fast. The
estimate for this index is about 690 MB (657 MiB), so the all-partition path turns fast
between 512 MB and 768 MB, in line with the rule: the default 512 MiB keeps
the exact scan for this table, and a cache of 768 MB or more switches it.
Not measured: caches between 512 MB and 768 MB (the exact switching point),
table sizes other than 1 million, and the all-partition path without a
concurrent bulk load.

**Index builds.** The indexes of a table with rows are built by the command
`nextcloud-mcp-server vector-store build-index [--only vector|text]`, a
short-lived process of its own: a vector index build at one million rows
peaked at 3.2 GB, more than the server has. It opens the existing table
directly (no `ensure_ready`, no embedding provider, no BM25 service, no
preload, never creating a table), reads the dense width from the table,
checks the primary key and the commit method (resolved as the server
resolves it, so a `postgres` table opens through the commit store; it never
declares, registers or retires a table id, and a `postgres` table without a
version store fails naming `LANCE_VERSION_STORE_DSN`), builds the missing scalar and
full-text indexes, then rebuilds the vector index through
`LanceVectorStore.build_vector_index` from the `LANCE_VECTOR_INDEX_*`
settings (default `IVF_PQ`). Exit codes: 0 built, 1 failed, 2 invalid usage
or settings.

- *Server start.* `ensure_ready` builds the scalar and full-text indexes
  only on a table with no rows (a new table, one another server created
  first, or an existing empty one). On a table with rows that lacks any, it
  builds none and logs one warning naming the command and the missing
  columns; searches scan meanwhile. The server builds the vector index only
  in the upkeep, when it is missing on a bounded table (§11).
- *Small tables.* Before the vector build the command counts the rows with a
  dense vector; it needs the larger of the partition count the build uses
  and, for a `PQ` type, `2 ** num_bits`. Below that the vector index is
  skipped with a warning: exit 0 without `--only`, exit 1 with
  `--only vector`. The decision comes from the count, not from a Lance error.
- *Concurrent commits.* The command takes no lock a server's write waits on;
  Lance rebases its index commit. Over an append, a delete or an update
  (`merge_insert`) the index lands and the rows it does not cover are
  scanned, so rows written during the build are found. Another index commit
  of the same name is a retryable conflict; a compaction (rewrite) can be
  retryable or incompatible; an overwrite or restore is incompatible. On a
  commit conflict the command reopens the latest version and builds the
  vector index again, up to 3 attempts in all (the text indexes keep their
  own retry), then exits 1 saying the build lost to a concurrent change. An
  index commit is atomic, so a failed build leaves the previous index.
  A running server opens the latest version per call and uses the new index
  on its next search.

**Index defaults (provisional).** Until a quantization benchmark decides the
final index type and compression: `LANCE_VECTOR_INDEX_PARTITIONS=auto` is the
power of two nearest to rows / 3072 at build time, within 16 and 1024 (32 for
about 100,000 rows, 256 for about a million, 1024 from about 5 million); PQ uses the largest divisor of
the dimension at most dimension / 8 as sub-vectors (128 for 1024
dimensions); `LANCE_NPROBES=auto` is ceil(partitions / 5) of the built index
(read from the index, not the setting), at least 1; and
`LANCE_SEARCH_CANDIDATES` is 40. For about 100,000 chunks of 1024 dimensions
(32 partitions, 7 searched, 40 candidates) recall@10 was 0.993. Explicit
positive integers keep working, with no cap.

The cap was 4096 until Deck card #2936. At 10 million chunks (2026-12-31, 1024
dimensions, S3-compatible storage, one pod with 7 to 8 CPUs and 13 GiB) the
4096-partition build hung in every run with Lance's default read threads, and
Lance counts that index as about 10 GB of cache, against about 3.6 GB with
1024. With 1024 partitions and `auto` nprobes (205), recall@10 was 0.98 to
0.985 over all documents and 0.98 for a user with 1% of the chunks; warm
searches with a 4 GB cache, 4 at once, took a median of 1.71 s (p95 3.00 s)
for vector search and 1.80 s (p95 3.20 s) for hybrid search. The training
sample falls from 262,144 to 65,536 row reads. Recall and search time with
4096 partitions and a cache that holds them were not measured, so the gain or
loss against 4096 is unknown; the work per search stays about the same
fraction of the table, since nprobes follows the partition count. The growth
rule stops at 1024, and a table built with more partitions is not rebuilt,
since `auto` never reaches twice its count.

**Exact search, hybrid, grouping.** `excerpt` has a positional full-text index
without stemming or stop-word removal and is matched with `PhraseQuery`;
`file_path` requires every word. RRF is computed in our code with the same
`k`; DBSF raises `UnsupportedByStore`. Grouping by `doc_id` over-fetches in our
code. Images are stored but not searched: a hybrid search with an image
vector raises `UnsupportedByStore("search_hybrid(image)", "lance")`.

**Known scale limits.** `list_chunks` (and so every page of `search_exact`)
asks Lance's scanner for the rows in `id` order and at most `limit + 1` of them
(one extra row tells whether a next page exists), so a page no longer costs
memory in proportion to the matching rows. A `Phrase` or `TextMatch` filter
still runs its full-text query first and becomes an `id IN (...)` list of
every hit: the list, the SQL text and the filter evaluation all grow linearly
with the number of matches, so a phrase matching a large share of a table of
hundreds of thousands of chunks makes every such search slow. So in
`list_chunks` (and `search_exact`'s pages) a `Phrase` / `TextMatch`, or an `Or`
whose children are all `Phrase` / `TextMatch`, that is the whole filter or a
direct child of the top-level `And` runs as Lance's own full-text query, with
the rest of the filter as `filter`. A single `Phrase` / `TextMatch` runs in one
scan. An `Or` runs one scan per child, each with a single-leaf query
(`PhraseQuery` or `MatchQuery`) and the same filter, cursor, `prefilter=True`,
`order_by=["id"]` and `limit + 1`; the id-sorted results are merged in our
code, duplicate ids dropped, and the first `limit + 1` rows form the page. So
an `Or` costs one scan per child (two for `search_exact`'s phrase-or-path
match), and still builds no id list. Every scan passes
`disable_scoring_autoprojection=True`, since it reads rows, not `_score`. The
id list stays only for full-text nodes nested deeper (under `Not`, or an `Or`
that mixes other nodes).

The per-child scans work around a Lance fault seen on pylance 15.0.0: a
compound full-text query (`BooleanQuery`, `BoostQuery`) with `prefilter=True`
shares one prefilter stream across its leaves, so it returns too few rows, and
different rows from run to run, when the filter mixes a part an index can
answer (a bitmap or BTREE equality) with one it cannot (any `COALESCE(...)`,
such as the general `Not` form of §2, or `length(...)`), and the scan has
`order_by` or some fragment is not yet in the full-text index. `_list` always
sets `order_by`, so a fully indexed table is affected too. A single-leaf query
is not. The fix is upstream in
[lance-format/lance#11258](https://github.com/lance-format/lance/pull/11258),
backported to `release/v15.0` in
[#12191](https://github.com/lance-format/lance/pull/12191) and in the 16.0.0
release candidates; no stable pylance release we can pin has it yet. Until
then `_full_text_query` refuses an `Or`, so no `BooleanQuery` is built. Once a
stable pylance release with the fix (a 15.x backport or 16+) is pinned, `_list`
returns to one `BooleanQuery` scan, guarded by the exact-search and
single-leaf tests in `tests/unit/vector/store/test_lance_exact_per_leaf.py`. We
do not move to a beta or release candidate for it.

The image exclusion no longer contains `COALESCE` (the plain form of §2), so
the access filter without shared roots, path or date filters is answered from
indexes alone. Other filters still mix indexed and non-indexed parts: the
general `Not` form (a `Not` on a list column or over `And`/`Or`/`Not`), a
`Range` (`TRY_CAST(... AS DOUBLE)`), `IsEmpty` on a list column
(`array_length(...) = 0`, used by the shared-roots branch of the ownership
filter) and full-text nodes. The per-child scans stay for them, and the guard
tests use a list-column `Not` to keep the mix.

### 9. Part 2b: Lance on S3-compatible storage

**Settings.** `LANCE_TABLE_URI` accepts `s3://bucket/prefix`. `LANCE_ENDPOINT`,
`LANCE_REGION`, `LANCE_ACCESS_KEY_ID` / `LANCE_SECRET_ACCESS_KEY` (both or
neither), `LANCE_PATH_STYLE` and `LANCE_S3_UNSIGNED_PAYLOAD` reach Lance
through one function, `lance_settings.storage_options`, and the probe's
boto3 client is built from the same settings. Without `LANCE_*` keys, login is
left to the AWS default credential chain (web identity, renewed by Lance).
That chain reads `AWS_ACCESS_KEY_ID` / `AWS_SECRET_ACCESS_KEY` first, so those
set without `LANCE_*` keys stop startup: a key meant for another service is
never used for the index by accident.

**Probe and commit method.** pylance 15.0.0 uses its conditional-put commit
handler for `s3://` and does no check of its own. The probe writes
`<table uri>/_probe/<uuid4>` with `put_object(IfNoneMatch="*")` and creates it
again. Outcomes: the second create refused with 412 → *honours*
(`conditional`); accepted → *ignores*; 501 on either → *not supported*; any
other answer (409, other 4xx/5xx, timeout, network or login error) →
*unclear*. Only *honours* lets startup go on; *unclear* stops it without
choosing a method or creating a table. `LANCE_COMMIT=conditional` always
probes, `auto` probes only before creating a table; an existing table follows
its recorded method (`_check_writable`). The probe deletes only its own random
key. *Ignores* and *not supported* select `postgres` under `auto` when a
version store is set (below).

**Postgres commit store** (`LANCE_COMMIT=postgres`, `commit_store.py`). A
Lance namespace with `managed_versioning=True`; on a `postgres` table `_ds()`
and the creation open the table through it (`namespace_client`, `table_id`,
the shared session), so every read, search and commit of the batching writer
goes through it, with no change to the writer.

- *Claim and copy.* pylance 15.0.0 stages the manifest at
  `<final>-<uuid>` and calls `create_table_version`. The namespace inserts
  `(table id, version)` with that path and size (`lance_table_versions`,
  unique), then copies only the recorded staging manifest to the final path
  and points the row at it. A writer whose claim lost raises; Lance takes any
  error as a conflict and retries at a later version. Staging manifests are
  never deleted here (cleanup belongs to maintenance).
- *Unknown outcome.* An error during or after the claim's commit is resolved
  by reading the row again (bounded tries): our path → success; another path
  → conflict; no row → claim again; lookups keep failing → raise. A write
  reported as failed may thus be committed: every store write is repeatable
  (`merge_insert` on the primary key, deletes by predicate, metadata
  replacement).
- *Reader repair.* `describe_table_version`/`list_table_versions` never
  hand Lance a staging path (Deck card #2823): a row that still names one (a
  writer between claim and repoint, or one that crashed there) has its
  recorded staging manifest copied to the final path when that is missing or
  of another size, and the row is repointed, only where it still names that
  staging path; the answer is the final path. A row that already names a
  `.manifest` path costs no storage request. Lance would otherwise finalize
  the staging manifest itself and log a warning that the external manifest
  index could not be updated (`put_if_exists` is not supported for
  namespace stores). When the copy fails, the row is returned as stored and
  Lance copies it itself, as before. After an open the store still repairs
  the latest row (`repair_latest`).
- *Table identity.* `lance_tables` holds one unretired random table id per
  location, written into the schema metadata (`nextcloud_mcp.table_id`);
  version rows are keyed by it, never by location (Lance assumes one
  incarnation owns a prefix). A mismatch between schema and registry stops
  startup. A registered location is retired (rows kept) and gets a new id
  only when its newest recorded manifest is missing (one `HEAD` first) and
  a complete `ListObjectsV2` of `_versions/` (continuation tokens followed,
  default page size, never a version listing) finds nothing; one with any
  manifest is never retired. A listing or lookup that cannot finish raises
  `StorageListingInconclusive` and changes nothing, so startup fails and a
  restart retries it. A location with no live row whose folder records the
  most recently retired id, and whose newest manifest exists, is restored by
  one conditional `UPDATE ... SET retired_at = NULL` and logged at WARNING;
  any other case stops startup, and the message names the retired id and
  that statement.
- *PgBouncer.* psycopg, a small pool, connections in autocommit,
  `prepare_threshold=None`, no advisory lock, `LISTEN` or `SET`: it works
  through PgBouncer in transaction mode. A single-statement read
  (`live_table_id`, `has_versions`, a row, the version list,
  `describe_table_version`) is one round trip, with no `BEGIN` or `COMMIT`.
  A single-statement write (the claim's `INSERT`, the repoint's `UPDATE`,
  `register`, `retire`) is atomic on its own and is one round trip too; work
  of several statements (`batch_delete_table_versions`, `check_tables`) runs
  in an explicit `BEGIN` ... `COMMIT`.
- *Round trips of one commit.* `create_table_version` makes one database
  round trip for the claim, one storage copy of the staging manifest, and
  one conditional `UPDATE ... WHERE table_id = ? AND version = ? AND
  manifest_path = <staging>`: `complete()` made the copy itself, so it
  neither reads the row again nor checks the final manifest's size. An
  `UPDATE` that matches no row means a reader completed the commit first
  (reader repair below) and is a success. `repair_latest` and the read-side
  completion keep their checks (row read, size check, a copy only when the
  final manifest is missing or of another size).
- *Evidence.* The gate spike ran this design on pylance 15.0.0 and
  PostgreSQL 18.7, on a local folder and on S3-compatible storage without
  conditional writes through PgBouncer in transaction mode: competing
  writers, a lost connection after the claim, a crash between claim and copy
  and a stalled writer lost no commit and made no duplicate; a control
  without the unique claim lost commits.
- *Upgrade blocker.* The pylance 17.0.0 betas refuse `cleanup_old_versions`
  on a namespace-managed table, so the pin stays `pylance>=15.0.0,<16`.

**Missing table.** A table is missing only when Lance reports
`DatasetNotFound`, which it raises only for an object-store `NotFound` on the
manifest. pylance 15.0.0 surfaces it as a `ValueError` whose message starts
`Dataset at path … was not found` (`is_dataset_not_found`, checked against a
real missing table in `test_lance_startup.py`). Every other error opening the
table propagates and creates nothing. The table is created with
`mode="create"`: when two servers create it at once, the conditional put of
version 1 lets one win, and the other opens the existing table. Index
creation conflicts between two creators are retried (each conflict means the
other made progress).

**Existing tables.** A `dense` or `image` width that differs from the
configured model stops startup naming both sizes. Scalar and full-text indexes
that `ensure_ready` would create but that are missing are created at start
under the write lock; the vector index stays a separate build.

**Session and caches.** The store creates one `lance.Session` for its lifetime
and passes it to every `lance.dataset(...)` open, so index and metadata caches
survive between calls. Each call still opens the latest committed version, so
a version written by another process is seen on the next read, and reads take
no lock. The caches are bounded by `LANCE_INDEX_CACHE_SIZE_BYTES` (512 MiB) and
`LANCE_METADATA_CACHE_SIZE_BYTES` (64 MiB), well below pylance's 6 GiB and
1 GiB, for a 1 GiB pod. 512 MiB keeps every vector partition and the
full-text indexes of about 100,000 chunks. The cap is Lance's count, not the
real memory: pylance 15 adds the PQ codebook (1 MiB for 1024 dimensions) to
every cached partition, about 2.5 MB per partition in total. Measured for
about 100,000 chunks of 1024 dimensions, the indexes take about 190 MB of real
memory and the process about 540 MB after the preload and about 620 MB after
150 searches. Tables above about 100,000 chunks were not tested; a table of
about a million chunks does not fit a 1 GiB pod. After the preload the store
logs the cap and `session.index_cache_size_bytes()` at INFO, and a WARNING
naming `LANCE_INDEX_CACHE_SIZE_BYTES` at 90% of the cap. An index larger than the index cache is evicted in
part and read again from storage; per `prewarm_index`'s docstring, preloading
such an index only wastes I/O. The request counts of a search on a reused
session against a fresh open are measured by `test_lance_s3.py`, a unit test
against moto 5.2.7 in server mode (which honours `If-None-Match: *` with 412),
with `io_stats_snapshot()`: on a 50-row table without a vector index, a
5-nearest search made 4 read requests on the reused session and 5 on a fresh
open. The same test runs the real probe, creates and writes the table, and
reopens it from a second store under `auto` (no probe, recorded method).

**Candidates.** `LANCE_SEARCH_CANDIDATES` (default 40) controls
`refine_factor` of pylance 15.0.0's `nearest` on an indexed search: the index
returns `refine_factor * k` candidates, with `refine_factor =
max(1, ceil(candidates / k))`, that are re-ranked with full vectors. So a
`k` as large as the setting still gets `refine_factor=1`: its results carry
exact distances, not the approximate ones of the compressed index. Without a
re-rank, an earlier IVF_PQ benchmark lost recall (recall@10 fell from 1.0 at
`refine_factor=10` to 0.844 at 1). `0` turns the re-rank off and passes no
`refine_factor`.

**`last_vector_query`** is removed: tests read the `nearest` argument by
patching the scan call.

**Preload.** After `ensure_ready`, store creation calls `prewarm_index` in a
fixed priority order, whatever order `describe_indices()` gives: the dense
vector index when one exists, `keyword` (both used by every hybrid search),
`excerpt` (with positions) and `file_path` (both used only by `search_exact`).
It warms only the indexes the size-based cache rule of §13 accepts, the same
rule and the same estimates as the index watcher: a skipped index gets one
WARNING, counts in `vector_store_index_warmups_total{result="skipped_too_large"}`
and has its identity recorded, so the watcher does not evaluate it again until
it changes. It is never prewarmed, so neither the attempt nor the memory a
failed load keeps is paid, and searches still read it from storage on use.
Each call has its own `try`: a failure is logged at WARNING with the column,
kind, error class and first line, and the next index is still loaded; one
line names the loaded, the skipped and the failed indexes.
The scalar `BTREE` indexes of filter columns are not preloaded and load pages
on first use. `prewarm_index` blocks and
cannot be cancelled, so it runs in its own thread and the wait is bounded by
`LANCE_PRELOAD_TIMEOUT_SECONDS` (120): on the limit or an error the store logs
it and becomes usable with a cold cache; a late end or error is only logged.
The preload fills the same bounded session, so it stays within the cache
limit. Only the API server preloads: the `worker` start opens the store, so
its errors stop the worker, but skips the preload, because the ingest worker
only writes and never searches. It runs in the background: the lifespan opens
the store, so its errors stop startup, then starts the preload and goes on,
so the server answers `/health/live` and requests (with a cold cache) while
it runs. `/health/ready` reads the store's in-memory `preload_state` (no store
call) and answers 503 with `checks.lance_preload = "pending"` until the
preload ends: `done` (every index loaded), `partial` (some loaded, some
failed or skipped), `failed` (none loaded) or `timed_out`, each of them ready; Qdrant
readiness is unchanged.

**Metrics** (`observability/metrics.py`, no tenant, user, collection or
document labels): `mcp_vector_store_commits_total{store, result}` per Lance
commit attempt, not per store call: `success`, `failed`, or `conflict`
for an attempt of a read-derived write (§8 "Commit conflicts") that failed
with a commit conflict, once per attempt, retried rounds included. Calls
that keep Lance's own retries report no conflict: pylance 15.0.0 retries
those inside the call, so such a commit that returns counts as `success`;
`mcp_vector_store_commit_duration_seconds{store}` per Lance commit,
`mcp_vector_store_commit_operations{store}` (the number of store operations
in each Lance commit; buckets from 1 to 2000), and
`mcp_vector_store_search_duration_seconds{store, kind}` with `kind` one of
`dense`, `keyword`, `hybrid`, `exact`. The Lance store exports them; Qdrant
exports no commit metrics.


### 7. Part 1b: the search path on the protocol

- **Neutral factory.** Callers get their store from
  `vector.store.factory.get_vector_store()`, which picks the store for
  `VECTOR_BACKEND` and imports it inside the function, so importing
  `vector.store` and the factory still loads no store library. Image
  readiness is `vector.store.factory.image_vector_ready()`. Tests put a fake
  or in-memory store in place with `set_vector_store_override`. The boundary
  test fails when a module outside `vector/store/` imports
  `vector.store.qdrant` (not-yet-migrated modules aside), so a caller cannot
  bind itself to Qdrant through the store package either.
- **Neutral filters for images and placeholders.**
  `payload_keys.exclude_image_points()` (`Not(Eq("vector_kind", "image"))`)
  and `payload_keys.placeholder_filter()` (`Eq("is_placeholder", False)`).
  `vector/placeholder.py` derives its Qdrant forms from them with
  `to_qdrant_filter` until Part 1c moves its callers. The image-exclusion
  guard treats the protocol reads (`list_chunks`, `count`, `search_*`) called
  outside `vector/store/` as reads, so it keeps failing closed for migrated
  callers.
- **`search_exact` pages with a cursor.** It returns an id-ordered
  `ChunkPage` of matching chunks (`request.limit` per page, a `next_cursor`
  until the last page) and does no grouping: `group_by_document` is refused.
  The caller (`search/exact.py`) keeps its loop, its document and chunk caps,
  its `truncated` flag and its first-chunk-per-document rule. Phrase matching
  stays behind `search_exact`, so a full-text store can map it to a phrase
  query.
- **`fields` projection.** `list_chunks`, `get_chunks` and `search_exact`
  take an optional `fields`; only those payload keys come back (Qdrant:
  `with_payload=[...]`), and the full payload without it.
- **The store hides its marker points.** The collection-metadata point and
  the doc_id-backfill marker are not chunks. The Qdrant store drops them by
  point id (`must_not` with `HasIdCondition`) in `list_chunks`, `count`,
  `search_exact` and every search, and `stats().chunks` leaves them out. Not
  by payload filter: `is_sentinel` has no payload index, the backfill marker
  has no such field, and Qdrant's strict mode answers HTTP 400 to a filter
  on an unindexed field. Only `get_collection_metadata` /
  `set_collection_metadata` (and the backfill code) see them.
- **`UnsupportedByStore` is a client error.** Every search surface reports it
  instead of returning an empty result or a generic failure: the MCP tool
  `nc_semantic_search` raises an `MCPError` naming the operation and the
  store, the REST search endpoints answer 422 with
  `{"error": "unsupported_by_store", "operation": ..., "store": ...}`, and
  every other caller of a search algorithm lets it propagate.

### 10. Moving an index is not the server's job

The server reads and writes the one store its settings name. It has no command
that copies an index, no notion of a move in progress, no write pause and no
startup check for one. An earlier version of this ADR planned those as Part 3.

Whoever operates the server moves an index from outside, the way a collection
is moved between two Qdrant clusters: create the target, copy, verify, change
the settings, restart the server, and delete the source only after the server
answers from the target.

- **The settings change only after the copy is verified.** With an empty or
  missing target the server does what it does on a first start: it creates the
  table or collection and indexes everything again.
- **The table format stays defined here.** A copy tool imports
  `vector/store/` as a library, at the version of the server that will read
  the target, and does not write the format a second time. Columns, id encoding
  and keyword tokens can then not drift apart.
- **Changes made during a copy** are left to the scanner, which compares the
  index with Nextcloud after the restart. This is expected, not yet tested for
  every kind of change. The operator's move must test it before it is used.

### 11. Maintenance: compaction, index updates and version cleanup

`vector-store maintain` and the in-process schedule run the same code
(`vector/store/lance/maintenance.py`).

- **Order.** Open the table (a `postgres` table completes a claimed version
  whose manifest was not copied yet; a failure stops the run before anything
  is removed), `compact_files(materialize_deletions_threshold=0)`,
  `optimize_indices()`, on a `postgres` table the removal of the version rows
  older than `LANCE_VERSION_RETENTION` (never the latest), then
  `cleanup_old_versions` for the versions older than the same cut-off. The threshold of
  0 rewrites a fragment with a single deleted row; with Lance's default (10%)
  the deleted text stays in the data file. Rows go before files: a crash in
  between leaves every listed version openable, and the next run removes the
  files. In the other order the store would list versions that can no longer
  be opened.
- **One index segment.** Every index update, in the daily run and in the
  upkeep, passes `num_indices_to_merge` above any possible count, so the new
  rows and all segments of an index become one segment, without retraining.
  By default pylance 15.0.0 mostly adds a vector index segment per update, and it
  does not compact fragments that belong to different segments together: each
  update then left a small file and a segment behind for good, and a search
  reads every segment. Measured on a local disk with 1,024 dimensions, 6,000
  rows and 12 rounds of 400 more: 13 files and 13 segments without the merge,
  2 files and 1 segment with it, at the same total update time. The merge
  rewrites the vector index (about 128 bytes per row with `IVF_PQ`); at
  200,000 rows an update took 0.3 s instead of 0.1 s.
- **One cut-off per run.** The cut-off (now minus `LANCE_VERSION_RETENTION`)
  is taken once, before the version rows are removed. Each
  `cleanup_old_versions` call gets `older_than` = now minus that cut-off, because
  Lance counts `older_than` back from the moment of the call. Otherwise a
  version that passes the retention age between the two steps would lose its
  files while its row stays, and since `versions()` lists only the manifests
  still in storage, no later run would remove that row. Row removal also drops
  rows below the oldest version storage still lists (rows left over from
  earlier runs), never the latest.
- **No `delete_unverified`.** Files of a write that never committed are
  removed only by Lance's own 7-day rule, on every kind of table; there is
  no fence or write pause.
- **`failed_deletes`.** pylance 15 does not raise when the storage refuses a
  delete; it counts it. A count above 0 calls the cleanup again, up to 3
  calls with a short backoff, then the run fails and records no success.
  Two cleanups at once are harmless: a file that is already gone counts as
  removed. A step that fails with a retryable commit conflict (compaction or
  an index update against a concurrent write) is repeated up to 3 times.
- **Claim.** One run per table at a time across processes: a row in the
  server's database, 15 minutes long, renewed every minute by the running
  process and released when the run ends. A run that finds a valid claim is
  skipped. Statements run in short transactions without session state, so
  they work through PgBouncer in transaction mode. A claim that expires too
  early lets two runs overlap, which is harmless for the reasons above.
- **Second due check.** A scheduled run reads the last success again after it
  takes the claim and stops (skipped) when another replica finished a run
  meanwhile. The command does not check.
- **Write lock only for the upkeep's last compaction attempt.** The daily run
  never holds the batching writer: writes keep committing, and a write that
  conflicts with a compaction is retried by Lance's own conflict retries, or
  fails with an error to its caller. Its compaction has no row budget, so a
  hold could not be bounded. Only the upkeep during imports (§11, *Conflicts*)
  holds this process's writer, for its compaction's last attempt only.
- **Read retry.** A read that opened a version whose files the cleanup has
  just removed fails with Lance's "not found" error. On a quiet table the
  version just replaced can already be older than the retention. Such a read
  or search opens the latest version and tries once more; a second failure
  is raised. Only Lance's "not found" on a data, deletion or index file
  triggers the retry, not a permission, network or other error.
- **Upgrade blocker.** The pylance 17.0.0 betas refuse `cleanup_old_versions`
  on a namespace-managed table, so the pin stays below 16.
- **Memory.** `optimize_indices` in pylance 15.0.0 adds new rows to the
  existing indexes without retraining by default; its work is split into
  tasks bounded by `max_rows_per_task`. The in-process run uses the memory of
  the process it runs in (the worker, or the API server). To move it to a
  separate job with its own memory limit, set `LANCE_MAINTENANCE_INTERVAL=0`
  and run `vector-store maintain` from an external scheduler.
- **Build phase of the command.** `vector-store maintain` calls
  `maintain(..., build_indexes=True)`; the in-process schedule never does.
  Outside the command, only the upkeep builds, and only a missing vector
  index up to its own cap (see *Vector index build* under the upkeep). The
  phase runs after
  the four steps and the recorded success, still under the claim, so a build
  that fails or is killed (memory, the job's deadline) leaves the maintenance
  done; an index commits atomically (`replace=True`), so the previous index
  stays, and files of an uncommitted build go by the 7-day rule. On the table
  version after the steps: a table of at most `LANCE_EXACT_SCAN_MAX_ROWS`
  rows gets no vector index (searches scan it). Otherwise the reason is
  `missing` (no dense IVF index) or `growth` (`auto` partitions, and
  `auto_partitions(rows)` at least 2× the built index's partition count);
  else nothing is built and new rows join through `optimize_indices`. A
  fixed partition count never rebuilds on growth, and the 4096 cap of `auto`
  ends the growth rebuilds. Above `LANCE_INDEX_BUILD_MAX_ROWS` (default
  1,000,000; 0 = off) nothing is built and one WARNING names `vector-store
  build-index` and the setting; the exit code stays 0. Then the training
  check of `build-index` (a shortfall is logged at INFO), then the vector
  build with its 3 attempts on a commit conflict, then the missing scalar
  and full-text indexes under the same limit, also after a failed vector
  build. A failed build logs one ERROR line and the command exits 1 with a
  message that maintenance succeeded. Each successful build logs one INFO
  line (kind, reason, rows, partitions, seconds); the job has no metrics
  endpoint, so these lines are counted in the log store.
- **I/O buffer of the commands.** `vector-store maintain` and
  `vector-store build-index` set `LANCE_DEFAULT_IO_BUFFER_SIZE` to 256 MiB in
  their own process when the operator has not set it, before the table is
  opened: Lance reads the variable once per process, at its first read, and
  its 2 GiB default is what scans and compaction use. With the 2 GiB default
  a vector build at 300,000 rows was killed at a 1536Mi limit; with 256 MiB a
  build at one million rows (a vector-only table) peaked at about 0.9 GB.
  The one process that runs the in-process schedule and the upkeep (the
  worker with `INGEST_QUEUE=postgres`, otherwise the API server) sets the
  same default at its start, before it opens a Lance table, and logs the
  value in effect. The variable is process-wide, so that process's searches
  and its in-process daily run use the smaller buffer too. Other processes
  keep Lance's default.
- **Read threads of the commands.** The two commands also set
  `LANCE_IO_THREADS=8` when it is unset, before the first Lance read, and log
  the value in effect. With Lance's default (64 parallel reads on object
  storage) and 4096 partitions the vector build at 10 million chunks hung in
  4 runs of 4: every thread waiting on a lock, almost no traffic, no error.
  With 8 it finished in 4 of 4. This is a workaround; the cause is not known
  (failed connections under 503 SlowDown throttling are suspected, on one run
  of each kind). Lance 15.0.0 reads the variable on every call
  (`io_parallelism()` in `lance-io`), so setting it in the server or worker
  would also limit their searches, which one run at 1 million chunks showed
  slower (vector median 1.09 s against 0.76 s); they keep Lance's default. An
  operator value is kept; one that is not a positive integer is a usage error
  (exit 2), since Lance would panic on it or clamp 0 to 1.
- **Stall watchdog of the commands.** A build blocked inside Lance raises
  nothing, so the CLI's exception handling never sees it. Both commands run
  a watchdog thread (`nextcloud_mcp_server/build_watchdog.py`) from before
  the first Lance read to the end of the command. It samples
  `time.process_time()` (all threads, Lance's included) at a tenth of the
  timeout, at most 30 s, and counts as progress either CPU time over the
  whole trailing window of `LANCE_INDEX_BUILD_STALL_TIMEOUT` (default `15m`,
  `0` off) of at least 5% of one core on average, or an `IndexProgress`
  event in that window (`build_vector_index` passes a `progress_callback` to
  `create_index`). It compares the window's first sample with now, never two
  neighbouring samples: the hung build used 0.3 to 1% of one core from
  background threads, and such growth must not count. Lance's events alone
  cannot tell slow from hung (the sample read reports nothing and `shuffle`
  only its start and end), hence the CPU rule. After a full window without
  progress it logs one ERROR line (command, last stage, window, CPU share,
  threshold, setting), flushes the log handlers and ends the process with
  exit code 1 through `os._exit`, since the main thread is blocked in Rust.
  The previous index stays (the commit is atomic), the build's uncommitted
  files go by the 7-day rule, and `maintain`'s claim lapses with its renewer
  thread. The CPU use of a healthy build waiting on throttled reads is not
  measured; the ERROR line shows the share so an operator can raise the
  timeout.
- **Upkeep during imports.** A large first import commits many small
  batches, and until the daily run every new row stays out of the scalar and
  full-text indexes, so each commit and search reads more fragments. The
  upkeep (`maintenance.upkeep`) keeps this bounded:
  - *Trigger.* After a batch commits, the writer only sets a flag. A runner
    task, started by `maintenance.in_background` in the process that runs the
    schedule (never in the `vector-store` commands, never with Qdrant), reads
    the table state at most once a minute: the number of fragments with fewer
    than 50,000 live rows, and the unindexed rows (live rows minus the lowest
    `num_rows_indexed` over the scalar and full-text indexes). This is one
    manifest read (fragment metadata and `describe_indices()`), with no data or
    index file read. An upkeep starts when either value reaches its threshold
    (`LANCE_UPKEEP_SMALL_FRAGMENTS`, `LANCE_UPKEEP_UNINDEXED_ROWS`) and none
    started in this process within `LANCE_UPKEEP_MIN_INTERVAL` (`0` turns the
    upkeep off). The upkeep's own commits do not go through the writer, so
    they never trigger it. Requests while an upkeep runs are dropped.
    The *settled trigger* covers an import that ends below both thresholds,
    when no later commit would start a check. Every commit of this process
    arms it and records its time, also during a run; a compaction start
    disarms it. On the runner's 1 s poll, once no batch of this process has
    committed for `LANCE_UPKEEP_SETTLE` (default `60s`), one manifest read
    starts an upkeep when the table misses at least
    `LANCE_UPKEEP_SETTLED_UNINDEXED_ROWS` (default 2,000) rows, else disarms
    until the next commit. Either setting at `0`, or
    `LANCE_UPKEEP_MIN_INTERVAL=0`, turns it off. It does not wait for the
    interval after a threshold upkeep (the import usually ends within it, and
    the worker would be gone first), but two settled upkeeps are at least the
    interval apart; a held-back run stays armed and checks again once the
    interval has passed. Any compaction run (threshold or settled) that did
    not finish leaves it armed, while it is on: after a threshold run it
    fires once quiet, after a settled run once the interval has passed. It
    sets `last_start`, so
    the next threshold upkeep keeps the interval. N sits above what one
    changed document (about 18 chunks on average, a few hundred for a large
    one) or one small payload update (at most
    `LANCE_PAYLOAD_REWRITE_MAX_ROWS`, #2937) leaves unindexed, and well below
    the 7,895 unindexed rows measured at about 1 s median search (dev,
    0.315.0, 2027-01-01); the range below that is not measured. In a worker,
    `LANCE_UPKEEP_SETTLE` must stay well below the 300 s scale-down cooldown:
    at or above it the trigger never fires. A cut-off run leaves nothing
    half-applied, and the daily job remains the backstop. The result line
    names the trigger (`trigger=threshold|settled|build`).
  - *Bounds.* A compaction of the small fragments only (larger ones are
    excluded), reading at most 200,000 source rows under a hard budget with
    Lance's default deletion threshold. The target fragment size is the same
    bound, because with a hard budget Lance drops a whole task whose rows
    exceed it. Then `optimize_indices()` without retraining, with
    `max_rows_per_task` bounded. The upkeep never removes a version or a
    version row, never builds an index and records no maintenance success;
    the next daily run removes the versions it committed and materialises
    the deletions.
  - *Claim.* The upkeep takes the table's maintenance claim with an owner
    starting `upkeep:`. A held claim skips it (`skipped`), and the next
    request after the minimum interval tries again. `maintain()` (the command
    and the schedule) waits for an upkeep's claim, polling every 5 seconds for
    up to one claim length, instead of skipping. It still skips at once on
    another `maintain()` run's claim.
  - *Conflicts.* The steps run in a worker thread. On pylance 15.0.0 a
    compaction planned before a write committed loses to a delete or a matched
    update (`merge_insert` of an existing id) of a row in a fragment it
    rewrites, a retryable commit conflict, but not to an append. During an
    import this process's own writes made every attempt lose. So the
    compaction's first 2 attempts run beside the writes, and its last (3rd)
    attempt runs inside this store's `Writer.exclusive`: no batch of this
    process commits while it reads, rewrites and commits. The runner takes the
    writer's `anyio.Lock` on the event loop that drives the writer (the
    worker's own loop, through `anyio.from_thread.run`); the writer refuses a
    hold from another loop's thread. Writes submitted meanwhile wait in the
    queue, within the waiting and size limits of §8, and commit after it in
    their order; a caller cancelled while waiting still has its write
    committed. A running Lance compaction cannot be stopped from Python, so
    the hold is bounded by its source rows: `UPKEEP_HOLD_MAX_SOURCE_ROWS`
    (200,000, as the unheld attempts) as `max_source_rows` and
    `target_rows_per_fragment` with the hard budget. A write committed by
    another process (API server, scanner, a second worker) during the held
    attempt still makes it lose: the upkeep ends with a WARNING (`conflict`),
    nothing is half-applied, and no write of either process fails.
    `optimize_indices` does not conflict with deletes, matched updates or
    appends on pylance 15.0.0 (on rows in indexed and unindexed fragments),
    so the index update is never held, keeps its own 3 attempts, and runs
    also after a lost compaction (the result stays `conflict`). Object storage
    and the `postgres` commit store use the same conflict resolver; they were
    not tried. A conflict is what the store's one check
    (`store.is_commit_conflict`, also used by `maintenance` and `build`)
    recognises: a retryable `CommitConflictError`, Lance's commit conflict
    texts, and the `OSError` "Too many concurrent writers" that pylance raises
    once a call's own conflict retries are spent. On dev, `compact_files` and
    `optimize_indices` both raised the last during imports; it is repeated as
    a conflict, never counted `failed`.
  - *Hold length.* The held attempt alone at its 200,000-row bound took
    about 7 s (6.8 s) on a local disk with pylance 15.0.0
    (`scripts/measure_upkeep_memory.py`, `held_seconds`); an unheld attempt
    on object storage took 10 to 16 s on dev. Documents already wait behind
    the parse gate during the upkeep, and both are far below
    `INGEST_DOING_MAX_SECONDS` (1800 s by default). A hold longer than
    60 seconds (`UPKEEP_HOLD_WARN_SECONDS`) logs a WARNING. After the held
    attempt, one INFO line reports `hold_seconds`, `rows_compacted` and
    `writes_waited`, and the histogram
    `mcp_vector_store_upkeep_write_hold_seconds{store}` records the seconds.
  - *Parse gate.* No upkeep runs while a PDF is parsed in the same process.
    The runner closes the parse gate (`document_processors/_isolation.py`),
    so new parses and page slices wait before they ask for a slot. It then
    takes every token of the event loop's parse limiter and waits until no
    parse thread is live. The count is kept in the thread that owns the parse
    subprocess, so a parse whose caller was cancelled still counts. Only then
    does it take the claim. A parse waits at the gate and the limiter before
    its timeout starts, so waiting never fails it with `timeout`. When the
    gate cannot be held within 60 seconds, the runner gives the tokens back,
    reopens the gate, takes no claim and counts `busy`. After 3 `busy`
    results in a row, the next attempt waits without that bound. The gate
    stops new parses, so only the running and queued ones, each ending within
    the parse timeout, can delay it. The gate and the tokens are released as
    soon as the upkeep ends. Documents that wait meanwhile stay in `doing`,
    so an upkeep must stay well below `INGEST_DOING_MAX_SECONDS`; one that
    holds the gate longer than 10 minutes logs a WARNING.
  - *Shutdown.* When `in_background` exits, the runner starts no further
    step, releases its own `upkeep:` claim, reopens the gate and returns,
    without waiting for a Lance step still running in its thread. The daily
    run of another process can take the claim at once. A step still running
    in the exiting process may overlap that run's first step, and Lance's
    retryable commit conflict then fails one of them, which is repeated. A
    process killed without a shutdown leaves its claim until it expires.
  - *Measured memory and length.* `scripts/measure_upkeep_memory.py` builds
    a synthetic local table with the store's schema, a text column and its
    scalar and full-text indexes created empty. It appends 200,000 rows in
    200 fragments of 1,000 rows, then runs one upkeep in a child process with
    the 256 MiB buffer. With pylance 15.0.0 on a local disk, the child peaked
    at about 1.0 GB RSS (999 MB) and took about 5 s, process start included.
    The same child at 300 rows peaked at about 0.64 GB, which is the
    interpreter and its imports. So the upkeep at its 200,000-row bound adds
    about 0.36 GB, below the 1 GB the bound allows, and the bound stays at
    200,000. On object storage the run takes longer, and it adds the same
    memory.
  - *Vector index build.* The upkeep also builds a missing vector index. It
    is a step of the upkeep in the process that runs the upkeep (today the
    worker with `INGEST_QUEUE=postgres`, otherwise the API server; later any
    process that takes over the upkeep), with no dependency on ingest jobs,
    the ingest queue or `INGEST_QUEUE`: the commit hook and the process start
    trigger the runner's check, and only the check decides.
    - *Trigger.* At each check the runner reads, from the same manifest, the
      live row count and whether an IVF index on `dense` exists. A build is
      wanted when the table has more than `LANCE_EXACT_SCAN_MAX_ROWS` live
      rows and no vector index (`missing`). It starts at that check, without
      `LANCE_UPKEEP_MIN_INTERVAL` or the fragment and unindexed-row
      thresholds. The upkeep never builds for `growth`: an existing index is
      left to the daily job. The runner asks for one check when it starts,
      so a restarted process repeats a build that was cut off.
    - *Order and claim.* When an upkeep is due as well, the order is
      compaction, index update, then the build, all under one `upkeep:`
      claim. The build goes through `build_vector` with the store's
      settings (3 attempts on a commit conflict), so `auto` partitions and
      the sample rate match the command.
    - *Parse gate.* The gate applies only where the process parses PDFs.
      `UpkeepRunner(parse_gate=...)` says so; with it on (today wherever the
      runner runs, since the worker and the API server with the in-memory
      queue parse PDFs) the runner holds the gate around the whole upkeep,
      build included, and `busy` means no build until the next check. With
      it off the runner never touches the gate and never gives `busy`. The
      build step itself does not use the gate.
    - *No write hold.* The build never runs inside the writer's hold. A
      vector index commits on top of a concurrent delete, append or update;
      only a compaction can make it lose. A build that loses all 3 attempts
      ends the upkeep as `conflict`; any other error as `failed`, with one
      ERROR line.
    - *Cap.* `LANCE_UPKEEP_VECTOR_BUILD_MAX_ROWS` (`0` = the upkeep never
      builds) caps the table the upkeep builds on. Unset, it is 50,000 where
      the API server runs the upkeep (no `INGEST_QUEUE=postgres`) and
      200,000 elsewhere (see *Memory*); an explicit value wins in both. Above it one
      WARNING per process names the daily `vector-store maintain` (up to
      `LANCE_INDEX_BUILD_MAX_ROWS`) and `vector-store build-index` beyond
      that. A table too small to train logs one INFO line per process and is
      checked again later.
    - *Back-off.* Before a build the upkeep records its start in
      `lance_vector_builds` (server database), with the upkeep run that
      started it as owner; every end (done, conflict, failed, or a
      cancellation at shutdown, recorded in a shielded step) is recorded
      with its result, and a run ends only a start it owns. A start with no
      end, or a failure, less than an hour old (`VECTOR_BUILD_RETRY_SECONDS`)
      stops another upkeep build, so a process killed during a build (for
      example for memory) or a build that keeps failing does not loop. A
      conflict, and a build cancelled at scale to zero, are repeated at the
      next check or start; the daily job is the backstop. The runner checks
      the back-off and the training shortfall before it takes the parse gate
      or the claim, so a build that will not run stops no PDF parse, and the
      build checks again under the claim.
    - *Metrics and logs.* `mcp_vector_store_vector_index_missing{store}` is 1
      above the threshold with no vector index (set at each check and after
      the daily run), and `mcp_vector_store_vector_builds_total{store,result}`
      counts `done`, `conflict`, `failed`, `too_large`, `shortfall` and
      `backoff`. The first check that finds the index missing logs one INFO
      line. Build lines carry `source=upkeep` (the command's `source=command`):
      `Lance index build done: kind=vector reason=missing source=upkeep
      rows=… partitions=… seconds=…`.
    - *Time.* The index should exist within 10 minutes of the table passing
      the threshold with no index, once the process that runs the upkeep is
      up: at most 60 s to the next check, at most 60 s at the gate (where
      there is one), and the build (74 s at about 17,000 rows of 1,024
      dimensions with 16 partitions; a few minutes at the cap). `busy`
      results while PDFs are parsed, a back-off, and a process that stops
      first do not count against it.
    - *Early training.* An index built just above `LANCE_EXACT_SCAN_MAX_ROWS`
      has 16 partitions and is trained on those rows; new rows join through
      `optimize_indices` without retraining, and the daily job's growth rule
      retrains it once `auto` gives 32 partitions (above 73,728 rows). The
      upkeep does not retrain. Measured with IVF_PQ, 16 partitions, 4 probes
      and 40 re-ranked candidates over 200 queries against an exact scan,
      Recall@20 was 0.878 trained on 1,100 rows, 0.893 on 4,400, 0.902 on
      8,800 and 0.911 on all rows: early training costs about 3 points.
    - *Memory.* `scripts/measure_upkeep_memory.py --vector-build` builds
      the default `IVF_PQ` index (`auto` partitions: 64 at this size) on a
      synthetic local table with the store's schema, 1,024 dimensions and
      200,000 rows, in a child process with the 256 MiB buffer. With pylance
      15.0.0 on a local disk the child peaked at about 1.49 GB RSS (1,495 MB)
      and took about 30 s (the build alone about 27 s), process start
      included. That is within the worker's 2.5Gi limit, but above the API
      server's 1Gi limit and above 0.9 GB, so the default cap is 50,000 rows
      where the API server runs the upkeep and 200,000 elsewhere. On object
      storage the build takes longer.
    - *Stall.* The upkeep's build calls the same `create_index` as the
      commands, so the hang seen at 10 million chunks is possible here too.
      Its builds are much smaller: at most 200,000 rows (64 partitions, a
      4,096-row sample, 64 times fewer reads than the build that hung), and
      no hang was seen at these sizes (not measured as a rate). The
      consequence would be worse: the stuck thread stays inside the renewer,
      which keeps renewing the table's claim, and `UpkeepRunner.running`
      stays set, so every later upkeep and the daily `maintain` skip the
      table as "claim held" without an error. The process serves searches,
      so no watchdog may end it, and it keeps Lance's default read threads.
      A follow-up card is to stop the renewer of a stalled upkeep build,
      record the build as failed (back-off) and release the claim, leaving
      the stuck thread behind.
  - *Metrics.* `mcp_vector_store_fragments` and
    `mcp_vector_store_unindexed_rows` (set at each check and after the daily
    run), and `mcp_vector_store_upkeep_runs_total{result}` with `done`,
    `skipped`, `busy`, `conflict` or `failed`, and
    `mcp_vector_store_upkeep_write_hold_seconds` (see *Hold length*). Each
    upkeep logs one INFO line with the fragments, rows compacted and
    unindexed rows before and after, the gate wait, `hold_seconds` (`-`
    without a held attempt) and its duration.

- **Key-index refresh during imports** (Deck card #2909). The writer's
  commits slowed as rows stayed out of the indexes between upkeeps:
  `merge_insert("id")` reads every row the `id` index does not cover, and a
  cleanup delete scans the unindexed rows for each predicate column whose
  BTREE is behind.
  - *Which indexes.* `maintenance.WRITE_PATH_INDEX_COLUMNS` names the
    write-path indexes: the BTREE on `id` and those on every column the write
    path's delete predicates name (`doc_id`, `doc_type`, `user_id`,
    `is_placeholder`, `vector_kind`, `chunk_index`, `dead_letter`). They are
    found by column through `describe_indices()`; a column with no BTREE is
    skipped. Full-text, LABEL_LIST and vector indexes are never refreshed
    here. A unit test derives the columns of every delete predicate through
    `filter_fields` and fails when one gains a column the list lacks.
  - *What runs.* One `optimize_indices(index_names=…,
    num_indices_to_merge=MERGE_ALL_SEGMENTS)`: no compaction, no version
    cleanup, no build, no maintenance success recorded. Each refreshed BTREE
    stays one segment.
  - *Trigger.* The `id` index's unindexed rows (live rows minus its
    `num_rows_indexed`, one manifest read), checked by the `UpkeepRunner` at
    most every `KEY_INDEX_CHECK_SECONDS` (10 s) after a commit notification,
    separately from the upkeep's 60-second check. A refresh starts at
    `LANCE_KEY_INDEX_UNINDEXED_ROWS` (default 2,000; `0` turns it off).
    Rows rather than files or commits, since a stale index costs in
    proportion to the rows it misses. The default is the owner's starting
    value, checked against the benchmark below.
  - *Who.* The runner, in a worker thread, never inside `Writer.exclusive`
    (a named BTREE update did not conflict with upserts or deletes in either
    commit order on pylance 15.0.0). The runner never runs a refresh and an
    upkeep at the same time; when both are due the upkeep goes first, since
    its index update covers the write-path indexes.
  - *Conflicts.* A named update does conflict (retryably) with
    `compact_files` and a full `optimize_indices`, in both orders. So a
    refresh takes the table's claim with an `upkeep:` owner (`maintain()`
    waits for it as for an upkeep), skips at once when the claim is held,
    and after a commit conflict tries once more, then ends `conflict` until
    the next trigger. It never fails a write.
  - *Cost.* Measured locally (pylance 15.0.0, small synthetic tables): with
    the `id` and `doc_id` indexes current an upsert read 12-14 objects and a
    `doc_id` delete 8-11; without them both grew from about 66 to about 158
    reads as unindexed files went from 10 to 40. A `cleanup_selection`-shaped
    delete needed about 210 reads until `doc_type` and `chunk_index` were
    refreshed too (22 after). A refresh's request count stayed constant (62)
    as the table grew, but its bytes grow with the table (a BTREE update
    rewrites the index): about 0.2 MB at 10,000 indexed rows and 4 MB at
    300,000. Alternatives: `use_index(False)` on the upsert (about 65 reads,
    but a full `id` column scan that grows with the table, and nothing for
    deletes) and look-up-then-append (same cost, and it gives up the atomic
    upsert) were rejected; combining `use_index(False)` with the refresh was
    decided against.
  - *Benchmark.* `scripts/measure_key_index_refresh.py` compares five ways
    (`today`; `no_index`, `use_index(False)` on the upsert;
    `lookup_append`, look the ids up, delete the existing ones, append;
    `refresh`, the key-index refresh before each measurement;
    `refresh_no_index`, `use_index(False)` while the `id` index misses fewer
    than `--threshold` rows, the refresh after) for one upsert of an
    existing document (4 rows) and one `cleanup_selection`-shaped delete, as
    unindexed files grow (5, 20, 40 files of 20 rows), at 2,000 and 20,000
    rows. It runs on a local folder, an `s3://` URI or `--moto`, with
    storage options from the environment only, in a new folder per run whose
    keys it removes at the end (with boto3 on `s3://`, page by page, so no
    folder marker stays behind). On `s3://` it passes a no-op `commit_lock`
    to every `lance.write_dataset` and `lance.dataset`, so Lance commits with
    a plain `PUT` instead of `If-None-Match: *` (which some object storage
    answers with 501). That is safe only because the script is the single
    writer of each new table in its own folder; the store does not do this.
    It reports MB read and MB written as separate columns; in the two tables
    below the refresh's MB is read plus written together.
    Reads per operation (pylance 15.0.0, Python 3.14):

    | storage | rows | files | today upsert / delete | `no_index` | `lookup_append` | `refresh` | `refresh_no_index` | refresh's own reads / MB / s |
    |---|---:|---:|---|---|---|---|---|---|
    | local | 2,000 | 5 | 29 / 30 | 19 / 30 | 29 / 30 | 14 / 24 | 19 / 30 | 73 / 0.19 / 0.19 |
    | local | 2,000 | 40 | 140 / 140 | 130 / 140 | 177 / 140 | 18 / 25 | 18 / 24 | 257 / 0.38 / 0.33 |
    | local | 20,000 | 5 | 36 / 41 | 20 / 40 | 31 / 40 | 21 / 25 | 20 / 41 | 83 / 0.97 / 0.23 |
    | local | 20,000 | 40 | 147 / 151 | 131 / 150 | 179 / 151 | 25 / 27 | 25 / 27 | 258 / 1.17 / 0.41 |

    With `--moto` (in-process S3 server, `--ways today,no_index,refresh`,
    `--steps 5,40`; Lance counts fewer, larger reads on S3), reads / seconds
    per operation:

    | rows | files | today upsert / delete | `no_index` | `refresh` | refresh's own reads / MB / s |
    |---:|---:|---|---|---|---|
    | 2,000 | 5 | 11 / 18 (0.35 / 0.43 s) | 9 / 18 | 6 / 13 (0.22 / 0.42 s) | 43 / 0.29 / 1.19 |
    | 2,000 | 40 | 49 / 55 (1.45 / 1.60 s) | 47 / 55 | 8 / 13 (0.37 / 0.42 s) | 231 / 1.24 / 6.78 |
    | 20,000 | 5 | 19 / 20 (0.48 / 0.49 s) | 9 / 20 | 14 / 15 (0.64 / 0.45 s) | 48 / 1.26 / 1.46 |
    | 20,000 | 40 | 57 / 57 (1.42 / 1.41 s) | 47 / 57 | 16 / 17 (0.81 / 0.55 s) | 236 / 2.22 / 7.20 |

    At the 2,000-row default (local, `--steps 5,40,100 --rows-per-file 20`,
    so 100 unindexed files hold 2,000 rows; `--threshold 1000`, so
    `refresh_no_index` refreshes once, at 100 files, over all 2,000 rows),
    reads per operation and the refresh's own cost:

    | rows | files | today upsert / delete | `no_index` | `lookup_append` | `refresh` | `refresh_no_index` | refresh of 2,000 rows: reads / MB read / MB written / s |
    |---:|---:|---|---|---|---|---|---|
    | 2,000 | 100 | 320 / 320 | 310 / 320 | 417 / 320 | 18 / 26 | 18 / 25 | 1,134 / 0.60 / 0.20 / 0.16 |
    | 20,000 | 100 | 327 / 330 | 311 / 331 | 419 / 331 | 25 / 27 | 25 / 27 | 1,144 / 0.99 / 0.60 / 0.18 |

    A stale upsert plus delete at 2,000 unindexed rows costs about 640-660
    reads, against about 45-52 with the indexes current, so a refresh of
    those 2,000 rows (about 1,140 reads, under 1 MB each way) pays for itself
    in reads after about two documents (in seconds it takes longer, see the
    object-storage result below). The refresh's reads grow with the rows it
    adds (73 at 100 rows, about 420 at 700, about 700 at 1,200, about 1,140
    at 2,000), its bytes with the table.

    The full default run (five ways, three steps, two sizes) took over ten
    minutes on moto, whose requests are slower than local files; on real
    object storage `--steps` and `--ways` keep it short.

    Reading: without the refresh, both operations grow by about 3 reads per
    unindexed file, whichever upsert is used: `use_index(False)` saves
    about 15 reads on the upsert and nothing on the delete (with real-size
    vectors it also avoids the full-row reads, see the object-storage result
    below), and
    `lookup_append` costs more than today. With the refresh both stay flat
    (14-27 reads) at both sizes. A refresh costs about as many reads as 2-4
    stale operations save at 40 files, and its bytes grow with the table
    (0.4 MB at 2,000 rows, 1.2 MB at 20,000), not with the rows it adds.
    In an import the writer commits about one upsert and one delete per
    document, so a refresh every 2,000 unindexed rows (about 40-100 writer
    commits at the import's batch sizes) saves far more reads than it
    costs, and at 10 s checks it runs far less often than the commits it
    speeds up. On moto a stale upsert plus delete cost about 3 s at 40 files
    against under 1 s with the refresh, and a refresh of 40 files' rows cost
    about 7 s. On real object storage the gain in seconds is smaller (about
    2 s per upsert plus delete), so a refresh pays for itself in seconds
    after about four such pairs of commits (object-storage result below).
    The unit test `test_reads_stay_bounded_once_the_refresh_has_run` holds
    the same property through the store's writer: 8-17 reads with the
    refresh, 50-95 at 40 files without it.
  - *Two commits per document.* A single commit per document is still not
    available (`when_not_matched_by_source_delete` reads the whole key column,
    see §8). The document's second wait goes instead: its upserts and its
    cleanup delete are queued together so they land in one writer batch.
    That one-wait document write ships separately (Deck card #2921).
  - *Object-storage result.* The owner ran the script from a pod on the
    dev cluster against the dev object storage, through the storage
    gateway. The 2,000-row default stays.

    Run A, the script as it is (16-dimensional vectors), `--sizes
    2000,20000 --steps 5,20,40 --rows-per-file 50 --ways
    today,no_index,refresh`, one measurement each. Reads for upsert /
    delete:

    | rows | unindexed rows | today | `no_index` | `refresh` | refresh's own reads / s |
    |---:|---:|---|---|---|---|
    | 2,000 | 250 | 11 / 18 | 9 / 18 | 6 / 13 | 43 / 7.8 |
    | 2,000 | 1,000 | 29 / 35 | 27 / 35 | 8 / 13 | 111 / 7.1 |
    | 2,000 | 2,000 | 51 / 57 | 49 / 57 | 9 / 13 | 142 / 10.4 |
    | 20,000 | 250 | 19 / 20 | 9 / 20 | 14 / 15 | 48 / 7.1 |
    | 20,000 | 1,000 | 37 / 37 | 27 / 37 | 16 / 17 | 116 / 15.2 |
    | 20,000 | 2,000 | 59 / 59 | 49 / 59 | 17 / 16 | 149 / 12.4 |

    The seconds per operation in run A (about 1.4 to 4.6, one outlier of
    18) are not usable for a comparison: single measurements, and other
    traffic was running during the first part.

    Run B, vectors of real size (a copy of the script with `DIM = 1024`),
    `--sizes 2000 --steps 4,5,6,7,8 --rows-per-file 500`, so 2,000 to 4,000
    unindexed rows in few files, as the batched writer leaves them. No other
    heavy traffic on the tenant. The `refresh` way refreshes before each
    measurement.

    | | today | `no_index` | `refresh` |
    |---|---:|---:|---:|
    | upsert MB read, at 2,000 → 4,000 unindexed rows | 8.75 → 17.39 | 0.37 → 0.73 | 0.22 → 0.32 |
    | upsert reads | 18 → 40 | 16 → 37 | 6 → 14 |
    | delete reads | 25 → 45 | 25 → 45 | 13 → 13 |
    | upsert s, median of 5 | 3.6 | 3.1 | 3.2 |
    | delete s, median of 5 | 3.1 | 2.7 | 2.4 |
    | upsert plus delete s, median of 5 | 7.5 | 5.7 | 5.3 |

    The refresh itself took 7.8 s (median, 7.2 to 9.2) with 32 to 57 reads.

    Reading:
    - *Cause confirmed.* Today an upsert reads every unindexed row
      completely, about 4.3 KB per row at 1,024 dimensions, so its MB grow
      in step with the unindexed rows. With the refresh it stays below
      0.4 MB.
    - *In seconds the gain at 2,000 to 4,000 rows is modest:* about 2 s per
      upsert plus delete. A refresh pays for itself after about four such
      pairs of commits, not two. Most of a commit's time here is a fixed
      cost that no index changes.
    - *`no_index` also avoids the full-row reads*, which small vectors
      hide, and was about as fast as `refresh` here. It still scans the
      whole `id` column, which grows with the table, and does nothing for
      the delete. That is why the refresh stays the choice.
    - *Not shown by this run:* the effect on a whole import, and tables
      above 20,000 rows. The import is the post-deploy check of this
      change.
  - *Metrics.* `mcp_vector_store_key_index_refresh_total{result}` (`done`,
    `skipped`, `conflict`, `failed`) and
    `mcp_vector_store_key_index_refresh_seconds`; one INFO line per refresh
    with the rows indexed and the seconds, no tenant data.

- **Payload updates and the indexes** (Deck card #2937). A share, an
  unshare, a rename or a move reaches the store as a `PayloadUpdate`, which
  `_update_ids` / `_update_filters` write as a matched-only
  `merge_insert("id")` carrying only `id`, the changed typed columns and
  `payload`.
  - *The Lance rule.* On pylance 15.0.0 (Lance tag `v15.0.0`, commit
    `0134628a`) such a partial-schema merge on the indexed `id` patches the
    columns in place (`Operation::Update` with `fields_modified`), and
    `rewritten_physical_columns`
    (`rust/lance-table/src/transaction/index_maintenance.rs`) then withdraws
    every updated fragment from each index over a modified column. One changed
    row takes its whole fragment (up to 50,000 rows) out of the
    `acl_principals` LABEL_LIST index; a rename or move does the same to the
    `file_path` INVERTED index and the `folder_ancestors` LABEL_LIST index.
    Searches then scan those fragments until the upkeep, and a missing
    `file_path` fragment makes the full-text prefilter fault
    (lance-format/lance#11258, §9) more frequent. No index depends on
    `payload` itself. How large this is for a folder move, which rewrites
    every document below the folder, was not measured.
  - *Options compared.*
    - A, a full named update of the list index after each share: 59 s and a
      2.0 GB process peak at 1 million rows (20 fragments of 50,000, object
      storage, 2027-01-01).
    - B, delta segments (`num_indices_to_merge=0`): 10 s for one missing
      fragment, but 68 s once 8 shared documents (145 rows) touched 13 of 20
      fragments (owner's test, same setup, one run each, 2027-01-01). Its cost
      follows the fragments, not the documents, so it does not bound a share.
    - C, smaller fragments (a lower `target_rows_per_fragment`): fewer rows
      leave the index per share, but every search and commit opens more files,
      and shares spread over the table are still not bounded. Not measured.
    - D, rewrite whole rows: the owner's direct `merge_insert` of full rows of
      50 documents (989 rows, 10 MB) took 7 s plus 4 s to read them and left
      1,024 rows unindexed; search stayed at 0.82 s (vector) and 0.54 s
      (hybrid) before any index update, against 7.0 s / 7.8 s with 550,000
      rows missing after in-place shares (same setup, 2027-01-01).
  - *Chosen: D for small steps.* `MergeInsertBuilder.write_mode("rewrite_rows")`
    (pylance 15.0.0, `python/python/lance/_dataset/merge_insert.py`) deletes
    the matched rows and writes them whole into a new fragment, also for a
    partial-schema source: Lance fills in the columns the source lacks, so the
    store still sends only `id`, the changed typed columns and `payload` and
    never reads text or vectors. A row rewrite only adds deletions to the old
    fragments, which keep their index coverage; the indexes miss only the new
    fragment's rows, which the key-index refresh and the upkeep index as any
    new rows. `LanceVectorStore._payload_write_mode` uses it for a step that
    changes an indexed field (`INDEXED_PAYLOAD_FIELDS`, every typed column)
    and writes at most `LANCE_PAYLOAD_REWRITE_MAX_ROWS` rows (default 1,000
    at first, 5,000 since Deck card #2978, which also splits larger steps
    into pieces, below; `0` = never, the earlier behaviour). Larger steps keep `auto`, the
    in-place patch, since rewriting their text and vectors costs too much
    (Deck card #2796); so does a step of unindexed fields only and the
    `excerpt`-only `_update_where`. The unit tests in
    `tests/unit/vector/store/test_lance_payload_rewrite.py` show on a local
    three-fragment table that a rewrite of one row per fragment leaves the
    `acl_principals` index missing exactly those rows (the in-place patch:
    every row), that the rows keep their `excerpt`, vectors and other
    columns, that a rename and a small move leave `file_path` and
    `folder_ancestors` missing only the rewritten rows, and that a removed
    reader stops finding the document at once on both paths.
  - *Switching point.* 1,000 rows is a start value (Q-5 A), about the size
    the owner measured (989 rows). `scripts/measure_payload_rewrite.py`
    measures in-place against `rewrite_rows` for each step size through
    `update_payloads`: on a local folder, `s3://` (storage options from the
    environment only) or `--moto`, with a new folder per run that is removed
    at the end, and row and fragment counts as parameters. A small run
    (2027-01-01, pylance 15.0.0, Python 3.14, 5 fragments of 2,000 rows,
    16-dimension vectors, chunks spread evenly over the fragments, search =
    median of 5 filtered vector searches before any index update; peak RSS
    is the process's, monotonic over the run):

    | storage | way | rows/step | missing acl / folder / path | write s | reads | MB read / written | peak RSS MB | search s |
    |---|---|---:|---|---:|---:|---|---:|---:|
    | local | in place | 4 | 8,000 / 0 / 0 | 0.02 | 40 | 0.50 / 0.35 | 723 | 0.010 |
    | local | `rewrite_rows` | 4 | 4 / 4 / 4 | 0.04 | 60 | 1.27 / 0.08 | 726 | 0.013 |
    | local | in place | 400 | 10,000 / 0 / 0 | 0.03 | 47 | 1.59 / 0.42 | 737 | 0.011 |
    | local | `rewrite_rows` | 400 | 400 / 400 / 400 | 0.04 | 62 | 1.78 / 0.17 | 737 | 0.010 |
    | local | in place | 2,000 | 10,000 / 0 / 0 | 0.07 | 47 | 1.59 / 0.45 | 745 | 0.011 |
    | local | `rewrite_rows` | 2,000 | 2,000 / 2,000 / 2,000 | 0.05 | 62 | 1.78 / 0.42 | 747 | 0.011 |
    | moto | in place | 4 | 8,000 / 0 / 0 | 0.25 | 35 | 0.82 / 0.35 | 822 | 0.155 |
    | moto | `rewrite_rows` | 4 | 4 / 4 / 4 | 0.28 | 40 | 1.68 / 0.08 | 843 | 0.118 |
    | moto | in place | 400 | 10,000 / 0 / 0 | 0.28 | 38 | 2.13 / 0.42 | 874 | 0.192 |
    | moto | `rewrite_rows` | 400 | 400 / 400 / 400 | 0.38 | 43 | 2.17 / 0.17 | 882 | 0.147 |
    | moto | in place | 2,000 | 10,000 / 0 / 0 | 0.41 | 38 | 2.14 / 0.45 | 923 | 0.210 |
    | moto | `rewrite_rows` | 2,000 | 2,000 / 2,000 / 2,000 | 0.33 | 43 | 2.17 / 0.42 | 927 | 0.123 |

    At this size a rewrite costs about as much as the in-place patch (a few
    more reads, fewer MB written), and the in-place patch takes out of the
    `acl_principals` index every fragment it touched. The rewrite's missing
    rows show in all three indexes, since the new fragment is in none of them
    yet; the in-place patch leaves the indexes of unchanged columns alone.
    These tables are too small to show where the rewrite's text and vector
    copy starts to cost more than the index loss, so they do not move the
    switching point; the 1-million-row run on object storage (50,000-row
    fragments, a 2 GB cache, 1,000 shared documents) is a post-deploy check.
  - *Conflicts.* The rewrite keeps `conflict_retries(0)`, the re-read after a
    conflict in `_read_derived` and the race check of `_update_filters`, and
    stays matched-only, so a row deleted meanwhile is not created again.
    A unit test commits a second write (a payload update of another field,
    an update of the same field, an upsert of the same chunks with new text,
    a delete) between the step's read and its commit, on both paths: the
    step's commit conflicts, it reads again, both changes are kept, the
    deleted row does not come back, and a repeat of the step undoes nothing.
  - *Split by rows (Deck card #2978).* The post-deploy check of the rewrite
    found that a scanner flush (256 documents, 6 to 9 chunks each: 1,700 to
    2,200 rows) always exceeded the 1,000-row limit and took the in-place
    path, so the first flush took every fragment out of the `acl_principals`
    index and vector search took 42.9 s median while sharing (dev, server
    0.316.0, pylance 15.0.0, 1 million chunks in 20 fragments of 50,000
    rows, object storage, 2 GB index cache, 4 searches at once, one run,
    without the upkeep runner, 2027-01-01). With a limit of 5,000 in the same
    setup the index missed only the changed rows and searches stayed at or
    below 0.57 / 2.07 s (vector, median / p95) and 0.75 / 2.52 s (hybrid).
    Since then `LanceVectorStore` splits every step that changes an indexed
    field, after it knows the rows to write (`_update_ids`,
    `_update_filters`), into pieces of at most `LANCE_PAYLOAD_REWRITE_MAX_ROWS`
    rows (`_pieces`), each one matched-only `merge_insert("id")` with
    `write_mode("rewrite_rows")` and `conflict_retries(0)`, one Lance commit
    that deletes and writes its rows at once (`_write_piece`). The split
    lives in the store, not in `PayloadBuffer`: the buffer counts documents,
    and the batched writer may merge several flushes into one step.
    - Pieces are filled with whole documents (`doc_type`, `doc_id`), in that
      order; a document that fits the limit is never split. A document above
      the limit gets pieces of its own, each of at most the limit, in `id`
      order, so the indexes miss only its rows, never a whole fragment.
    - Upper bound: a step that needs more than `PAYLOAD_PIECES_MAX` = 10
      pieces is patched in place as one commit and asks for the list-index
      update, as large steps did before. A piece took 80 to 130 s at 1
      million chunks (same setup), so 10 pieces already take about 15
      minutes, against about 200 s for the in-place step plus its index
      update. The 10 is a judgement, not a measurement; the sweep below
      (at 1,000 / 2,000 / 5,000 / 10,000 rows per piece) is to check it.
    - `0` keeps the old behaviour (every step in place), and so do steps of
      unindexed fields only and the `excerpt`-only `_update_where`.
    - Default 5,000 (Q-1 A): one commit for a typical flush, and the only
      value measured at scale that met the search target.
    - Conflicts and races: all pieces of a step commit before the next step
      starts. After a commit conflict on any piece the pieces before it stay
      committed; the step reads again at the latest version, skips the rows
      that already hold their values (`_update_ids` now skips them too, as
      `_update_filters` did) and commits the rest. After each piece the
      handle must be at `read_version + pieces committed`; another version
      means another commit landed in between (Lance rebased onto it), and
      since the later pieces hold values read before it, the step reads
      again before writing them. A filter group also reads again after its
      last piece then (a row that commit added may match). Conflict and race
      rounds count against the one `LANCE_WRITE_CONFLICT_ROUNDS` limit per
      step. Pieces stay matched-only, so a row another writer deleted
      between pieces is not created again.
    - Failure halfway: when a piece fails, the pieces before it stay
      committed with values computed from the re-read, and the error reaches
      the callers as before (`_commit_groups`). `PayloadBuffer.flush` logs
      it and the next scan buffers the documents again; its re-read computes
      the same values, so the repeat writes only the rest and undoes nothing.
    - Window between pieces: until the last piece of a step commits, the
      chunks of a document split over several pieces may hold the old
      reader list for the length of one piece. Verify-on-read (ADR-019)
      still blocks a removed reader in that window; the `acl_principals`
      filter only narrows the candidates.
    - Metrics: each piece is one Lance commit in
      `mcp_vector_store_commits_total`, the commit duration and its own
      `vector_store.lance.commit` span, with `vector_store.rows` (the piece's
      rows) and `vector_store.commit.piece` (its number, from 1).
    - I/O buffer of the scanning process: the API server gets the 256 MiB
      `LANCE_DEFAULT_IO_BUFFER_SIZE` default at its start when it runs the
      vector sync scans, also with `INGEST_QUEUE=postgres`
      (`maintenance.default_io_buffer_here`); an operator's value is kept and
      the value in effect is logged. Searches met the target with that buffer
      (Benchmarks, 1 million chunks, code of 0.314.0, 2 CPU / 4 GiB pod, B2,
      4 searches at once, 2026-12-31). `LANCE_IO_THREADS` stays unset there
      (Q-4 A): Lance reads it on every call, so it would also slow searches.
    - Memory of one step (owner, same setup as above, 2027-01-01, one run
      each): 256 documents in place 3.2 GB / 98 s; rewrite 4.8 GB / 82 s
      (next to searches); 32 documents rewrite 4.0 GB / 26 s; 256 documents
      rewrite with the 256 MiB buffer 2.5 GB / 127 s, with 8 read threads as
      well 1.8 GB / 100 s. One pod that searched on the incomplete index
      while sharing reached 12.4 GB; the cause is not known. Budget for this
      card (Q-2): a sharing step adds at most 2.5 GB over the same process's
      search-only peak at 1 million chunks; 0.5 GiB is the target of a later
      read-less write. Reading of the pylance 15.0.0 docstrings (not
      confirmed by a run): a partial-schema `rewrite_rows` gives up the `id`
      index probe and joins against a scan of the target's keys, which would
      make a piece's memory and time follow the table, not the piece.
      `scripts/measure_payload_rewrite.py` now runs each configuration in a
      child process of its own (its peak RSS is that child's), takes
      `--piece-rows`, `--io-buffer` and `--io-threads`, and reports per step
      the pieces, the seconds of the flush re-read, the step's scan and the
      pieces' `merge_insert`, and from `analyze_plan_report` on an
      uncommitted copy of each piece the target rows read, the fragments
      read, whether an index was used and the bytes written. Its unit test
      (local folder, 3 fragments of 40 rows, 3 pieces of 4 rows, pylance
      15.0.0, 2027-01-01) reads all 120 target rows for every piece, so on
      that tiny table the join does scan the target's keys whatever the
      piece's size. This supports the docstring reading but does not measure
      it at scale. `--search-missing N` reports the peak RSS and median of 4
      parallel filtered vector searches while the indexes miss `N` rows,
      alone and during one sharing step, each in its own child process.
      Local sweep, one run each, 2027-01-02: pylance 15.0.0, Python 3.14, a
      2 CPU / 4 GiB agent pod, local disk, 5 fragments of 4,000 rows (20,000
      in all), 16-dimension vectors, one step of 10,000 chunks spread over
      the table, 256 MiB I/O buffer, default read threads. "Step s" includes
      the uncommitted `analyze_plan_report` copy of each piece.

      | rows/piece | pieces | step s | reads | MB read / written | target rows read | fragments read | merge s | peak RSS MB |
      |---:|---:|---:|---:|---|---:|---:|---:|---:|
      | 1,000 | 10 | 1.83 | 833 | 53.6 / 4.9 | 200,000 | 95 | 0.60 | 817 |
      | 2,000 | 5 | 1.16 | 392 | 25.6 / 3.8 | 100,000 | 35 | 0.34 | 799 |
      | 5,000 | 2 | 1.10 | 172 | 10.2 / 3.3 | 40,000 | 11 | 0.19 | 771 |
      | 10,000 | 1 | 1.16 | 101 | 5.2 / 3.2 | 20,000 | 5 | 0.23 | 800 |

      Every piece reads all 20,000 target rows, whatever its size, and no
      index is used, so the reads grow with the number of pieces, not with
      the rows changed. This is the join scan of the docstring reading, and
      it is the reason for the follow-up of Q-3. It supports fewer, larger
      pieces and does not contradict the 5,000 default. The peak RSS does not
      differ at this size. The re-read column (33 to 51 s) is an artifact of
      the script's synthetic chunks, which lack `is_placeholder`, so the
      re-read falls back to one read per document. It is not a store cost.
      The sweep on `--moto`, the search mode and any run at 1 million chunks
      have not been made yet. The 10-piece bound is still a judgement. Until they do, no
      number here is a measured default, and the cause of the 12.4 GB stays
      unknown.
  - *One list-index update after a large change.* A step that took the
    in-place path and changed `acl_principals` or `folder_ancestors` asks the
    `UpkeepRunner` (`maintenance.request_list_index_update`) for one
    `optimize_indices(index_names=…, num_indices_to_merge=MERGE_ALL_SEGMENTS)`
    of those LABEL_LIST indexes (Q-6 A: a large change touches most fragments
    anyway, where append and merge cost about the same, and it leaves one
    segment). Requests that arrive before it starts are merged into one
    update. It follows the key-index refresh's rules (the shared
    `_claimed_index_update`): the `upkeep:` claim, skip when it is held, one
    retry after a conflict, never fail a write, one run of the runner at a
    time, and it also runs when `LANCE_UPKEEP_MIN_INTERVAL` is `0`. When an
    upkeep runs first and does its full index update, that covers the
    request (and a pending key-index refresh), which is then dropped; a
    build-only upkeep run (`compact=False`, the vector build alone) calls no
    `optimize_indices` and keeps both requests. After a skipped, conflicted
    or failed update, or when no store is open yet, the columns are kept and
    the update is tried again after `KEY_INDEX_CHECK_SECONDS` (10 s, the
    key-index check's wait), so a held claim or a lasting error does not
    cause a retry on every step. Metrics: `mcp_vector_store_list_index_update_total`
    (`done`, `skipped`, `conflict`, `failed`) and
    `mcp_vector_store_list_index_update_seconds`. `file_path` stays with the
    upkeep: whether a named update works for its INVERTED index on pylance
    15.0.0 was not read to the end. There is no delta-segment filter-index
    refresh and no setting for one.

### 12. Lance's own log lines

pylance installs a Rust logger at `import lance` whose line format cannot be
set (`[<timestamp> <LEVEL> <target>] <message>`). The Lance package
(`vector/store/lance/__init__.py`) calls
`observability.lance_logs.install()` before its first `import lance`: Lance's
log file (`LANCE_LOG_FILE`) is pointed at a pipe for that import only, and
its lines come through the process's Python logging, in its `LOG_FORMAT`
(the server, the ingest worker and the `vector-store` commands, which set
logging up with `setup_logging` too). A line's level maps
`ERROR`/`WARN`/`INFO` to the same and `DEBUG`/`TRACE` to `DEBUG`; its
logger name is `lance.` plus the Rust target with `::` as `.` (for example
`lance.lance_table.io.commit.external_manifest`). A line that does not
parse is logged at WARNING on `lance`. Find them in Loki with
`{...} | json | name =~ "lance.*"`.

- `LANCE_LOG` (the level filter, default `warn`) works as before.
- An operator who sets `LANCE_LOG_FILE` turns this off: Lance writes to that
  file in its own format. Without `/proc/self/fd` (not Linux) Lance writes to
  stderr as before.
- A slow log handler never blocks Lance: a reader thread keeps a bounded
  queue and drops the oldest lines when it is full; the count is logged as
  one WARNING from time to time. On a normal exit (SIGTERM, `sys.exit`, an
  unhandled exception) the pipe is drained before logging shuts down; a
  process killed with SIGKILL or by the OOM killer loses the lines not read
  yet.

### 13. Several document types in one query

`/api/v1/search`, `/api/v1/vector-viz/search` and `nc_semantic_search` used to
call `search_algo.search` once per requested `doc_type`, one after the other,
then sort the merged list by score and cut it. Each type's results carried
RRF scores computed within that type's own ranking, so the best hit of every
type scored about `1/(k+1)` and the merge interleaved the types by rank: a
type with few or weakly matching documents still got a top slot.

Now every caller makes one call with the list (`doc_types=[...]`). The shared
filter builder (`build_base_filter_conditions`) emits `Eq("doc_type", t)` for
one type and `AnyOf("doc_type", types)` for two or more; empty strings are
dropped. The type filter is part of the store query, before ranking, so
nothing outside the requested types is returned, and results are ranked once,
across all requested types, by relevance only, the same as `doc_types=None`.
No slot is reserved for any type. Dense-only (cosine) scores were already
comparable across types, so dense rankings change little; hybrid (RRF)
rankings change the most. The MCP tool's consent narrowing turns
`doc_types=None` into a list of allowed types, so it takes this path too.

- **Budgets.** With one query the over-fetch budget of `/api/v1/search` is the
  page depth (`unreranked_budget = limit + offset`) for every request; the
  per-type 2x cap is gone. `vector_search` fetches its depth once, not per
  type.
- **Exact search** with several types is one query too. It keeps its stable
  `(doc_type, title, id)` order and `offset` paging, and `total_found` counts
  every match.
- **Grouping key.** `doc_id` is not unique across types (a note 42 and a file
  42 share it), so `group_by_document` groups on `(doc_type, doc_id)`, and
  `SearchResult.groups` is keyed by that pair. Lance groups client-side on the
  pair. Qdrant's `query_points_groups` groups on one payload field, so a
  grouped request whose filter holds a top-level `AnyOf("doc_type", ...)` of
  two or more types runs one grouped query per type, concurrently (an anyio
  task group), merged by each group's best score and cut to `limit`. An
  ungrouped request is a single query. A grouped request with no type filter
  still groups on `doc_id` on Qdrant.
- **Parallel rankings on one version (Lance).** In `_search_hybrid` the dense
  ranking of one `fused(depth)` call runs in one extra thread while the
  keyword ranking runs in the search's worker thread, both on the same
  `LanceDataset` object (one `self._ds()` open, so both report the same
  `ds.version` and a row id means one row). The extra thread cannot be
  cancelled, so it is always joined first; when either ranking raises, the
  search raises that exception and never returns a fusion of one ranking. The
  `_run` retry on a removed file still covers the whole search. Each search
  uses at most one extra thread; concurrent searches stay bounded by anyio's
  worker thread limit.
- **Allowed-row count cache (Lance).** `_dense_ranking` still counts the rows
  the filter allows (it caps `k` and chooses between an exact scan and the
  index), but through a bounded LRU of 256 entries keyed by
  `(table version, filter SQL)`. A depth doubling in `_finish` and a repeated
  search on the same version reuse the count; a new commit is a new version
  and therefore a new key, so the cache never serves a stale count.
- **Rankings without `id` (Lance).** `_dense_ranking` and `_keyword_ranking`
  request only `_distance` / `_score` with `with_row_id=True` (and
  `disable_scoring_autoprojection=True`). Fusion keys on the row id, which is
  valid because both rankings use the same `ds`; ties are ordered by row id.
  `_hits` reads `id` once, for the final hits only, so a fused result holds
  each row once.
- **Index watcher (Lance, API server only).** Startup preload alone left the
  first search after an index build or update (done by another process) to
  load the new index. The process that preloads now also starts one daemon
  thread that runs a cycle every `LANCE_INDEX_WATCH_SECONDS` (default 60, `0`
  turns it off; the ingest worker, `preload=False`, never starts it). A cycle
  opens the latest version, reads `describe_indices()` and compares each
  preload index's identity (name plus segment UUIDs) with the one last warmed.
  A new or changed index that the size-based cache rule accepts is warmed
  with `prewarm_index`, one at a time in `_PRELOAD_ORDER`, and a vector index also fills the partition cache. This
  works the same for a full build and an index update, from any process and
  with either commit method. One INFO line names the indexes loaded; the
  counter `vector_store_index_warmups_total{store, result}` counts `done`,
  `failed` and `skipped_too_large`. A failure is logged at WARNING (column,
  kind, error class, first line) and is retried only when the index changes
  again. The watcher never changes `preload_state` and does not repeat the
  90% cache WARNING of the startup preload. The startup preload holds one
  warm-up lock for its whole run; a cycle that finds it taken does nothing, so
  the watcher never warms an index next to a preload that is still running
  (readiness and `preload_state` are unchanged).
- **Size-based cache rule.** One function (`_plan_warmups`) decides for the
  startup preload and the watcher. It walks the current preload indexes (same
  version) in priority order, the vector index, `keyword`, `excerpt`,
  `file_path`, and keeps the sum of the estimates accepted so far. An index is
  accepted when its estimate plus that sum is at most
  `LANCE_INDEX_CACHE_SIZE_BYTES`; otherwise it is skipped and its estimate is
  not added. An index of unknown size is accepted, adds nothing, and an INFO
  line says its size was unknown. In the watcher the unchanged indexes count
  at their place in the order, and a changed index is warmed only when it is
  accepted, so a vector index that fits on its own is never skipped because
  of the text indexes. The cache's current fill plays no part: the LRU also
  holds replaced index versions and pushes them out as the new index loads,
  so a cache full of them never stops a warm-up. A skipped index gets one
  WARNING naming it (column and kind), its estimate, the sum before it and the
  setting with its value, and is not tried again until it changes. The skip is
  not corrected while the process runs: a ratio is measured only when an index
  is warmed (accepted, Q-1).
- **The measure.** One estimate per index, the same in both paths.
  - Vector index: `estimate_index_cache_bytes` from the index stats, the
    estimate the narrow-filter rule uses (cached per index name and segment
    UUIDs). For 10 million chunks (1,024 partitions, 1,024 dimensions, 128
    sub-vectors) it gives about 3.5 GB, against 3.4 GB counted by Lance in the
    2026-12-31 benchmark. When the stats cannot be read or lack a field (an
    IVF_FLAT index), the disk-size rule below applies with
    `lance_settings.DEFAULT_VECTOR_INDEX_CACHE_RATIO` (8); a failed read never
    fails the preload.
  - Full-text indexes: the on-disk size from `describe_indices()`
    (`total_size_bytes`, or the sum of the segments' `size_bytes`) times the
    cache growth per on-disk byte this process measured when it warmed an
    index of the same field, never below 1, else
    `lance_settings.DEFAULT_TEXT_INDEX_CACHE_RATIO` (3, decided with Q-1). With
    no size, the growth last measured for that field; with neither, the index
    is warmed with the INFO line above. Measured ratios live in memory only.
  - The defaults come from one index per fresh process (2026-12-31, server
    0.311.0, pylance 15.0.0, 9 GB cache, one segment per index; Lance's index
    cache growth over `total_size_bytes`): full-text indexes 5.0 to 5.5 at
    10,000 chunks, 2.6 to 2.8 at 1 million, 1.9 to 2.1 at 10 million; the
    vector index 15 at 10,000 and 5.0 at 1 million (not measured at 10
    million in this setup). The earlier single default of 8 over-estimated the
    text indexes 3 to 4 times from 1 million chunks up, so at 1 million chunks
    with a 2 GB cap it skipped `excerpt` although all four indexes fit.
  - Cost of the text default 3: at 10 million chunks with a 10 GB cap it
    skips `excerpt` (vector, `keyword` and `file_path` about 6.2 GB plus about
    5.3 GB) although Lance counted all four at about 9 GB, so `exact` searches
    read `excerpt` from storage; hybrid search is not affected. At 10,000
    chunks it is too low, by a few MB per index. Worked out from the
    per-index table, not measured as a whole run: at 10 million chunks with a
    4 GB cap the vector index loads and `keyword` and `excerpt` are skipped;
    `file_path` lands near the cap.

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
| BM25 sparse vectors, several languages (`BM25_LANGUAGES`) | no sparse index; one language per full-text index | `keyword_ranking=full_text` on a keyword column of term-id tokens repeated by their recovered counts (§8); the sparse vector is still stored so a move keeps it. |
| prefetch with RRF | not built in | Slower fallback: RRF in our code with the same `k`, so rankings match. |
| DBSF | not built in | `UnsupportedByStore` on Lance: DBSF normalises score distributions in a store-specific way, so a client-side copy would only pretend to be the same. RRF is the default. |
| `must_not` (negation) | `!=` drops null rows | Fits with the null-safe form (§2). |
| `MatchPhrase` on `excerpt` | `PhraseQuery` on an index with `with_position=True`, `stem=False`, `remove_stop_words=False` | Fits; whole-word matching as today ("art" does not match "party"), and it finds rows added after the index was built. |
| `MatchText` on `file_path` | full-text match with every word required | Fits; the same rule as Qdrant's word match. |
| `MatchAny`, `Range`, equals, `IsEmpty` | SQL predicates (`IN`, array-has-any, comparisons, `IS NULL` or empty list) | Fits; plain predicates. |
| image vector (ADR-042), added lazily | nullable column at table creation, or `add_columns` | Fits (`image_vectors`): stored and read back; not searched on Lance (`image_search=False`). |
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
