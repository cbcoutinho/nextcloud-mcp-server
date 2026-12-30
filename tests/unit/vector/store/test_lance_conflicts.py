"""Read-derived payload updates on Lance never replay a stale read
(ADR-047 §8 "Commit conflicts").

A second writer commits between the store's read and its commit:
``_before_commit`` runs in the commit thread after the step's read version
was opened, so the store's commit conflicts with it. All data is invented.
"""

import json

import lance
import pyarrow as pa
import pytest
from lance.dataset import MergeInsertBuilder
from prometheus_client import REGISTRY

from nextcloud_mcp_server.observability import metrics
from nextcloud_mcp_server.vector.store import (
    And,
    ChunkRecord,
    Eq,
    Not,
    Or,
    PayloadUpdate,
    SparseVector,
)
from nextcloud_mcp_server.vector.store.lance import Bm25Params, LanceVectorStore
from nextcloud_mcp_server.vector.store.lance.store import (
    CommitConflictError,
    WriteRaceError,
    _joins,
    encode_id,
    filter_fields,
    is_commit_conflict,
)

pytestmark = pytest.mark.unit

DIM = 4
PARAMS = Bm25Params(k=1.2, b=0.75, avg_len=256.0)
CONFLICT = {"store": "lance", "result": "conflict"}


def _chunk(i: int, doc: str) -> ChunkRecord:
    return ChunkRecord(
        id=i,
        payload={"doc_id": doc, "user_id": "alice", "excerpt": f"text {i}"},
        dense=(1.0, float(i), 0.0, 0.0),
        sparse=SparseVector((i,), (1.0,)),
    )


@pytest.fixture
async def store(tmp_path):
    s = LanceVectorStore(
        str(tmp_path),
        "chunks",
        dense_dimension=DIM,
        image_dimension=DIM,
        bm25_params=PARAMS,
    )
    await s.ensure_ready()
    await s.upsert_chunks([_chunk(1, "doc-a"), _chunk(2, "doc-a")])
    return s


def _sample(name: str, **labels) -> float:
    return REGISTRY.get_sample_value(name, labels) or 0.0


class OtherWriter:
    """Before the store's first ``rounds`` update commits, another writer
    adds its own JSON key to chunk 1 and commits."""

    def __init__(self, store: LanceVectorStore, rounds: int = 1):
        self.uri = store.uri
        self.left = rounds
        self.writes = 0
        store._before_commit = self  # type: ignore[method-assign]

    def __call__(self, kind: str, operations: int) -> None:
        if kind != "update" or self.left == 0:
            return
        self.left -= 1
        self.writes += 1
        ds = lance.dataset(self.uri)
        row = ds.to_table(
            columns=["id", "payload"], filter=f"id = '{encode_id(1)}'"
        ).to_pylist()[0]
        payload = json.loads(row["payload"] or "{}")
        payload[f"other_{self.writes}"] = self.writes
        table = pa.table(
            {"id": [row["id"]], "payload": [json.dumps(payload)]},
            schema=pa.schema([ds.schema.field("id"), ds.schema.field("payload")]),
        )
        ds.merge_insert("id").when_matched_update_all().execute(table)


async def _payload(store, i: int) -> dict:
    [chunk] = await store.get_chunks([i])
    return dict(chunk.payload)


@pytest.mark.parametrize(
    "update",
    [
        PayloadUpdate(changes={"mine": "x"}, ids=(1, 2)),
        PayloadUpdate(changes={"mine": "x"}, filter=Eq("doc_id", "doc-a")),
    ],
    ids=["id-selected", "filter-selected"],
)
async def test_a_conflict_reads_again_instead_of_replaying(store, update):
    other = OtherWriter(store)
    before = _sample("mcp_vector_store_commits_total", **CONFLICT)
    await store.update_payloads([update])
    assert other.writes == 1
    payload = await _payload(store, 1)
    # The other commit's key survives: the values were computed again.
    assert payload["other_1"] == 1
    assert payload["mine"] == "x"
    assert (await _payload(store, 2))["mine"] == "x"
    assert _sample("mcp_vector_store_commits_total", **CONFLICT) - before == 1


async def test_the_conflict_is_raised_after_the_limit(store):
    store.write_conflict_rounds = 3
    other = OtherWriter(store, rounds=100)
    before = _sample("mcp_vector_store_commits_total", **CONFLICT)
    with pytest.raises(OSError):
        await store.update_payloads(
            [PayloadUpdate(changes={"mine": "x"}, filter=Eq("doc_id", "doc-a"))]
        )
    assert other.writes == 3
    # One count per conflicting attempt, labels store and result only.
    assert _sample("mcp_vector_store_commits_total", **CONFLICT) - before == 3
    assert metrics.vector_store_commits_total._labelnames == ("store", "result")
    # Nothing of the failed update is applied by a later commit.
    other.left = 0
    await store.update_payloads([PayloadUpdate(changes={"later": 1}, ids=(2,))])
    assert "mine" not in await _payload(store, 1)
    assert "mine" not in await _payload(store, 2)


@pytest.mark.parametrize(
    "update",
    [
        PayloadUpdate(changes={"user_id": "bob"}, ids=(1, 2)),
        PayloadUpdate(changes={"user_id": "bob"}, filter=Eq("doc_id", "doc-a")),
    ],
    ids=["id-selected", "filter-selected"],
)
async def test_typed_only_updates_are_read_derived(store, update, monkeypatch):
    """``payload`` holds typed keys too: a typed-only update reads it, runs
    with ``conflict_retries(0)`` and recomputes after a conflict, so the
    other commit's untyped key survives."""
    retries: list[int] = []
    original = MergeInsertBuilder.conflict_retries

    def spy(self, n):
        retries.append(n)
        return original(self, n)

    monkeypatch.setattr(MergeInsertBuilder, "conflict_retries", spy)
    other = OtherWriter(store)
    before = _sample("mcp_vector_store_commits_total", **CONFLICT)
    await store.update_payloads([update])
    assert other.writes == 1
    assert retries and set(retries) == {0}
    assert _sample("mcp_vector_store_commits_total", **CONFLICT) - before == 1
    payload = await _payload(store, 1)
    assert payload["user_id"] == "bob"
    assert payload["other_1"] == 1
    stored = lance.dataset(store.uri).to_table(columns=["payload"]).to_pylist()
    assert all(json.loads(r["payload"])["user_id"] == "bob" for r in stored)


async def test_excerpt_only_updates_keep_lances_own_retries(store):
    other = OtherWriter(store)
    before = _sample("mcp_vector_store_commits_total", **CONFLICT)
    await store.update_payloads(
        [PayloadUpdate(changes={"excerpt": "new"}, filter=Eq("doc_id", "doc-a"))]
    )
    assert other.writes == 1
    assert _sample("mcp_vector_store_commits_total", **CONFLICT) == before
    assert (await _payload(store, 1))["excerpt"] == "new"
    assert (await _payload(store, 1))["other_1"] == 1


def test_conflict_errors_are_told_apart():
    assert is_commit_conflict(
        OSError("Too many concurrent writers. Attempted 0 retries.")
    )
    assert is_commit_conflict(CommitConflictError("preempted"))
    assert not is_commit_conflict(CommitConflictError("no", retryable=False))
    assert not is_commit_conflict(OSError("disk full"))
    assert not is_commit_conflict(ValueError("Too many concurrent writers"))
    # Lance's commit conflict texts, retryable and incompatible.
    assert is_commit_conflict(
        OSError("Retryable commit conflict for version 5: preempted by Delete")
    )
    assert is_commit_conflict(OSError("Commit conflict for version 5: Rewrite"))


def test_one_conflict_check_for_store_maintenance_and_build():
    from nextcloud_mcp_server.vector.store.lance import build, maintenance

    assert build.is_commit_conflict is is_commit_conflict
    spent = OSError("Too many concurrent writers. Attempted 5 times.")
    for check in (build.is_commit_conflict, maintenance.is_commit_conflict):
        assert check(spent)
        assert check(CommitConflictError("preempted"))
        assert not check(CommitConflictError("no", retryable=False))
        assert not check(OSError("disk full"))


# --- filter-selected updates in groups -------------------------------------


def _group_sizes(updates: list[PayloadUpdate]) -> list[int]:
    sizes: list[list[PayloadUpdate]] = []
    for update in updates:
        if sizes and _joins(sizes[-1], update):
            sizes[-1].append(update)
        else:
            sizes.append([update])
    return [len(g) for g in sizes]


def test_group_boundaries_follow_the_fields_filters_read():
    on_doc = PayloadUpdate(changes={"mine": 1}, filter=Eq("doc_id", "d1"))
    # Its filter reads ``user_id``, which the group already changes.
    sets_user = PayloadUpdate(changes={"user_id": "bob"}, filter=Eq("doc_id", "d2"))
    reads_user = PayloadUpdate(
        changes={"mine": 2},
        filter=And((Eq("doc_id", "d3"), Not(Eq("user_id", "bob")))),
    )
    assert _group_sizes([on_doc, sets_user]) == [2]
    assert _group_sizes([on_doc, sets_user, reads_user]) == [2, 1]
    # It changes ``doc_id``, which a filter of the group reads (in an Or).
    in_or = PayloadUpdate(
        changes={"mine": 3}, filter=Or((Eq("doc_id", "d4"), Eq("doc_type", "note")))
    )
    sets_type = PayloadUpdate(changes={"doc_type": "file"}, filter=Eq("user_id", "x"))
    assert _group_sizes([in_or, sets_type]) == [1, 1]
    # It changes a field its own filter reads: alone in its group.
    own = PayloadUpdate(changes={"doc_type": "b"}, filter=Eq("doc_type", "a"))
    assert _group_sizes([on_doc, own, on_doc]) == [1, 1, 1]
    assert filter_fields(reads_user.filter) == {"doc_id", "user_id"}


async def test_many_filter_updates_share_few_commits(tmp_path):
    s = LanceVectorStore(
        str(tmp_path),
        "chunks",
        dense_dimension=DIM,
        image_dimension=DIM,
        bm25_params=PARAMS,
    )
    await s.ensure_ready()
    await s.upsert_chunks([_chunk(i, f"doc-{i}") for i in range(1, 257)])
    commits: list[str] = []
    s._before_commit = lambda kind, n: commits.append(kind)  # type: ignore[method-assign]
    await s.update_payloads(
        [
            PayloadUpdate(
                changes={"mine": i, "etag": f"e{i}"}, filter=Eq("doc_id", f"doc-{i}")
            )
            for i in range(1, 257)
        ]
    )
    assert len(commits) <= 4
    chunks = await s.get_chunks(list(range(1, 257)))
    assert {c.id: (c.payload["mine"], c.payload["etag"]) for c in chunks} == {
        i: (i, f"e{i}") for i in range(1, 257)
    }


async def test_a_filter_group_is_read_with_one_scan(store, monkeypatch):
    """The number of table scans of a group does not grow with its filters."""
    await store.upsert_chunks([_chunk(i, f"doc-{i}") for i in range(3, 67)])
    scans: list[object] = []
    to_table = lance.LanceDataset.to_table

    def counted(self, *args, **kwargs):
        scans.append(kwargs.get("filter"))
        return to_table(self, *args, **kwargs)

    monkeypatch.setattr(lance.LanceDataset, "to_table", counted)
    await store.update_payloads(
        [
            PayloadUpdate(changes={"mine": i}, filter=Eq("doc_id", f"doc-{i}"))
            for i in range(3, 67)
        ]
    )
    assert len(scans) == 1
    monkeypatch.undo()
    for i in range(3, 67):
        assert (await _payload(store, i))["mine"] == i


async def test_a_null_filter_value_is_no_match(store):
    """``owner_id`` is unset, so ``owner_id = ...`` is NULL for the rows the
    other filter of the group matches: those rows get only that update."""
    await store.update_payloads(
        [
            PayloadUpdate(changes={"first": 1}, filter=Eq("owner_id", "bob")),
            PayloadUpdate(changes={"second": 2}, filter=Eq("doc_id", "doc-a")),
        ]
    )
    for i in (1, 2):
        payload = await _payload(store, i)
        assert payload["second"] == 2
        assert "first" not in payload


async def test_a_filter_on_a_changed_field_is_applied_in_its_own_pass(store):
    # Typed field ``doc_type``, invented values: update 1 sets a -> b, update 2 c -> a.
    await store.update_payloads([PayloadUpdate(changes={"doc_type": "c"}, ids=(1,))])
    other = OtherWriter(store)
    updates = [
        PayloadUpdate(changes={"doc_type": "b", "seen": 1}, filter=Eq("doc_type", "a")),
        PayloadUpdate(changes={"doc_type": "a", "seen": 2}, filter=Eq("doc_type", "c")),
    ]
    assert _group_sizes(updates) == [1, 1]
    await store.update_payloads(updates)
    assert other.writes == 1
    payload = await _payload(store, 1)
    assert payload["doc_type"] == "a" and payload["seen"] == 2
    assert payload["other_1"] == 1


# --- the race check ---------------------------------------------------------


class Inserter:
    """Before each of the store's first ``rounds`` update commits, a second
    store instance on the same table inserts a new chunk of ``doc-a``."""

    def __init__(self, store: LanceVectorStore, second, rounds: int):
        self.second = second
        self.left = rounds
        self.added: list[int] = []
        store._before_commit = self  # type: ignore[method-assign]

    def __call__(self, kind: str, operations: int) -> None:
        if kind != "update" or self.left == 0:
            return
        self.left -= 1
        new = 10 + len(self.added)
        self.added.append(new)
        self.second._upsert([_chunk(new, "doc-a")])


@pytest.fixture
async def second(store, tmp_path):
    s = LanceVectorStore(
        str(tmp_path),
        "chunks",
        dense_dimension=DIM,
        image_dimension=DIM,
        bm25_params=PARAMS,
    )
    await s.ensure_ready()
    return s


async def test_a_chunk_written_during_the_group_gets_the_update(store, second):
    # One write between the read and the commit, one more in the repeat.
    inserter = Inserter(store, second, rounds=2)
    await store.update_payloads(
        [
            PayloadUpdate(
                changes={"mine": "x", "doc_type": "note"},
                filter=Eq("doc_id", "doc-a"),
            ),
            PayloadUpdate(changes={"etag": "e-1"}, filter=Eq("doc_id", "doc-b")),
        ]
    )
    assert inserter.added == [10, 11]
    rows = {
        r["id"]: r
        for r in lance.dataset(store.uri)
        .to_table(columns=["id", "payload", "doc_type"])
        .to_pylist()
    }
    for i in (1, 2, 10, 11):
        assert (await _payload(store, i))["mine"] == "x"
        # The typed key is in both the typed column and the payload column.
        row = rows[encode_id(i)]
        assert json.loads(row["doc_type"]) == "note"
        assert json.loads(row["payload"])["doc_type"] == "note"


async def test_the_race_check_gives_up_after_the_limit(store, second):
    store.write_conflict_rounds = 3
    inserter = Inserter(store, second, rounds=100)
    update = PayloadUpdate(changes={"mine": "x"}, filter=Eq("doc_id", "doc-a"))
    with pytest.raises(WriteRaceError, match="LANCE_WRITE_CONFLICT_ROUNDS"):
        await store.update_payloads([update, update])
    assert len(inserter.added) == 3
    # A later commit does not apply the group to the rows it left.
    inserter.left = 0
    await store.update_payloads([PayloadUpdate(changes={"later": 1}, ids=(1,))])
    assert "mine" not in await _payload(store, inserter.added[-1])
