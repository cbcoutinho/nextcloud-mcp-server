"""Exact search on Lance runs one full-text scan per ``Or`` leaf.

Workaround for lance-format/lance#11258 (pylance 15.0.0): a compound
``BooleanQuery`` with ``prefilter=True`` loses matches when the filter mixes a
part an index can answer with one it cannot (a ``NOT COALESCE(...)``, here a
``Not`` on a list field) and the scan has ``order_by`` or rows outside the
full-text index. The image exclusion no longer renders that way (ADR-047 §2),
so the filters below add a list-field ``Not`` that matches no row. These tests
hold on a fully and on a partly indexed table.

Every table lives in a pytest ``tmp_path``; all data is invented.
"""

import random

import lance
import pytest
from lance.query import BooleanQuery, MatchQuery, PhraseQuery

from nextcloud_mcp_server.search.access_filter import build_base_filter_conditions
from nextcloud_mcp_server.vector import payload_keys
from nextcloud_mcp_server.vector.store import (
    And,
    ChunkRecord,
    Eq,
    Not,
    Or,
    PayloadUpdate,
    Phrase,
    SearchRequest,
    SparseVector,
    TextMatch,
    all_of,
)
from nextcloud_mcp_server.vector.store.lance import Bm25Params, LanceVectorStore
from nextcloud_mcp_server.vector.store.lance.store import _full_text_query, encode_id

pytestmark = pytest.mark.unit

DIM = 4
PARAMS = Bm25Params(k=1.2, b=0.75, avg_len=256.0)
FRAGMENTS = 10
INDEXED_FRAGMENTS = 8
ROWS_PER_FRAGMENT = 240
_ADJ = ("calm", "windy", "foggy", "sunny", "rainy", "snowy")
_NOUN = ("ozone", "pollen", "humidity", "pressure", "salt")


def _store(path) -> LanceVectorStore:
    return LanceVectorStore(
        str(path),
        "chunks",
        dense_dimension=DIM,
        image_dimension=DIM,
        bm25_params=PARAMS,
    )


def _text_row(i: int) -> ChunkRecord:
    """A text chunk (no ``vector_kind``); every fifth one belongs to bob."""
    user = "bob" if i % 5 == 0 else "alice"
    return ChunkRecord(
        id=i,
        payload={
            "doc_id": f"d{i}",
            "doc_type": "file",
            "is_placeholder": False,
            "user_id": user,
            "excerpt": (
                f"{_ADJ[i % len(_ADJ)]} report on station{i} shows "
                f"{_NOUN[i % len(_NOUN)]} levels"
            ),
            "file_path": f"/Weather/{_NOUN[i % len(_NOUN)]}/s{i}.md",
            "etag": f"e{i}",
            "acl_principals": [f"user:{user}"],
        },
        dense=(1.0, float(i), 0.0, 0.0),
        sparse=SparseVector((i % 7,), (1.0,)),
    )


def _image_row(i: int) -> ChunkRecord:
    return ChunkRecord(
        id=payload_keys.image_point_id(f"d{i}"),
        payload={
            "doc_id": f"d{i}",
            "doc_type": "file",
            "is_placeholder": False,
            "user_id": "alice",
            "vector_kind": "image",
            "file_path": f"/Weather/{_NOUN[i % len(_NOUN)]}/s{i}.md",
            "etag": f"e{i}",
            "acl_principals": ["user:alice"],
        },
        image=(0.25, 0.5, 0.75, 1.0),
    )


def _fragment(f: int) -> list[ChunkRecord]:
    first = f * ROWS_PER_FRAGMENT
    rows = range(first, first + ROWS_PER_FRAGMENT)
    return [_text_row(i) for i in rows] + [_image_row(i) for i in rows if i % 4 == 0]


@pytest.fixture(params=["fully_indexed", "partly_indexed"])
async def table(request, tmp_path):
    """A store table of several fragments; ``partly_indexed`` adds the last
    fragments after ``optimize_indices()``, so the indexes miss them."""
    store = _store(tmp_path)
    await store.ensure_ready()
    late = request.param == "partly_indexed"
    indexed = INDEXED_FRAGMENTS if late else FRAGMENTS
    for f in range(indexed):
        await store.upsert_chunks(_fragment(f))
    store._ds().optimize.optimize_indices()
    for f in range(indexed, FRAGMENTS):
        await store.upsert_chunks(_fragment(f))
    if late:
        assert len(store._ds().get_fragments()) > indexed
    return store


# A list-field ``Not`` renders as ``NOT COALESCE(array_has(...), FALSE)``,
# which no index answers. No row holds this principal, so results stay as
# they are, but the filter keeps mixing indexed and non-indexed parts.
_NOT_COALESCE_PART = Not(Eq("acl_principals", "user:nobody"))


def _alice_filter():
    return all_of(*build_base_filter_conditions(user_id="alice"), _NOT_COALESCE_PART)


async def _plain_rows(store) -> list[ChunkRecord]:
    """Every row, by a plain scan with no filter."""
    page = await store.list_chunks(None, limit=100_000)
    assert page.next_cursor is None
    return page.chunks


def _visible_to_alice(chunk: ChunkRecord) -> bool:
    p = chunk.payload
    return p.get("user_id") == "alice" and p.get("vector_kind") != "image"


def _has_phrase(chunk: ChunkRecord, phrase: str) -> bool:
    words = (chunk.payload.get("excerpt") or "").split()
    want = phrase.split()
    return any(
        words[k : k + len(want)] == want for k in range(len(words) - len(want) + 1)
    )


# --- AC-1: every phrase finds its source chunk ---------------------------------


async def test_exact_search_finds_every_source_chunk(table):
    request = SearchRequest(filter=_alice_filter(), limit=50)
    alice = [
        i
        for i in range(FRAGMENTS * ROWS_PER_FRAGMENT)
        if i % 5 and i % 4  # alice's text rows; skip those with an image point
    ]
    late_first = INDEXED_FRAGMENTS * ROWS_PER_FRAGMENT
    sources = random.Random(11).sample(alice, 120)
    # Inside and outside the indexes (on the partly indexed table).
    assert any(i >= late_first for i in sources)
    assert any(i < late_first for i in sources)
    missing = []
    for i in sources:
        page = await table.search_exact(f"on station{i} shows", request)
        if i not in [c.id for c in page.chunks]:
            missing.append(i)
    assert missing == []


# --- AC-2: paging over phrase-only, path-only and both matches -----------------


async def test_exact_search_pages_every_match_once_in_id_order(tmp_path):
    store = _store(tmp_path)
    await store.ensure_ready()
    phrase_only = [_text_row(i) for i in range(100, 107)]
    path_only = [_text_row(i) for i in range(200, 206)]
    both = [_text_row(i) for i in range(300, 305)]
    for r in phrase_only + both:
        r.payload["excerpt"] = f"notes on the harbor lights {r.id}"
    for r in path_only + both:
        r.payload["file_path"] = f"/Trips/lights of harbor {r.id}.md"
    others = [_text_row(i) for i in range(400, 420)]
    for r in phrase_only + path_only + both + others:
        r.payload["user_id"] = "alice"
        r.payload["acl_principals"] = ["user:alice"]
    rows = phrase_only + path_only + both + others
    await store.upsert_chunks(rows[::2])
    store._ds().optimize.optimize_indices()
    await store.upsert_chunks(rows[1::2])

    request = SearchRequest(filter=_alice_filter(), limit=4)
    seen, cursors = [], []
    cursor = None
    while True:
        page = await store.search_exact("harbor lights", request, cursor=cursor)
        assert len(page.chunks) <= 4
        seen += [c.id for c in page.chunks]
        cursor = page.next_cursor
        cursors.append(cursor)
        if cursor is None:
            break
    expected = sorted((r.id for r in phrase_only + path_only + both), key=encode_id)
    assert seen == expected
    assert all(c is not None for c in cursors[:-1])
    assert len(cursors) == -(-len(expected) // 4)


# --- AC-3: no multi-leaf BooleanQuery with a filter ---------------------------


async def test_list_chunks_runs_no_boolean_query_with_a_filter(tmp_path, monkeypatch):
    store = _store(tmp_path)
    await store.ensure_ready()
    await store.upsert_chunks([_text_row(i) for i in range(1, 30)])
    scans = []
    original = lance.LanceDataset.scanner

    def spy(self, *args, **kwargs):
        scans.append(kwargs)
        return original(self, *args, **kwargs)

    monkeypatch.setattr(lance.LanceDataset, "scanner", spy)
    node = And(
        (
            Not(Eq("vector_kind", "image")),
            _NOT_COALESCE_PART,
            Eq("user_id", "alice"),
            Or((Phrase("excerpt", "report on"), TextMatch("file_path", "ozone"))),
        )
    )
    page = await store.list_chunks(node, limit=5)
    assert page.chunks
    full_text = [s for s in scans if s.get("full_text_query") is not None]
    assert len(full_text) == 2
    assert not any(isinstance(s["full_text_query"], BooleanQuery) for s in scans)
    for s in full_text:
        assert isinstance(s["full_text_query"], (PhraseQuery, MatchQuery))
        assert s["filter"] and "NOT COALESCE((array_has" in s["filter"]
        assert "(`vector_kind` IS NULL OR `vector_kind` NOT IN" in s["filter"]
        assert s["prefilter"] is True
        assert s["disable_scoring_autoprojection"] is True
        assert s["order_by"] == ["id"]
        assert s["limit"] == 6


# --- AC-4: the single-leaf paths stay complete --------------------------------


@pytest.mark.parametrize("table", ["partly_indexed"], indirect=True)
async def test_single_leaf_paths_match_a_plain_scan(table):
    rows = await _plain_rows(table)
    assert any(r.payload.get("vector_kind") is None for r in rows)
    visible = [r for r in rows if _visible_to_alice(r)]
    flt = _alice_filter()

    # _keyword_ranking, through search_keyword, with no limit cut.
    request = SearchRequest(filter=flt, limit=len(rows))
    hits = await table.search_keyword(SparseVector((3,), (1.0,)), request)
    # Each text row's only keyword token is id % 7 (see _text_row).
    assert {h.id for h in hits.hits} == {r.id for r in visible if r.id % 7 == 3}

    phrase = "foggy report"
    matching = {r.id for r in visible if _has_phrase(r, phrase)}
    assert matching
    text_filter = And((flt, Phrase("excerpt", phrase)))
    assert await table.count(text_filter) == len(matching)

    await table.update_payloads(
        [PayloadUpdate(changes={"etag": "touched"}, filter=text_filter)]
    )
    after = await _plain_rows(table)
    assert {r.id for r in after if r.payload.get("etag") == "touched"} == matching

    await table.delete_where(text_filter)
    left = {r.id for r in await _plain_rows(table)}
    assert left == {r.id for r in rows} - matching


# --- AC-9: _full_text_query builds single-leaf queries only -------------------


def test_full_text_query_refuses_an_or():
    node = Or((Phrase("excerpt", "a b"), TextMatch("file_path", "c")))
    with pytest.raises(TypeError, match="Or"):
        _full_text_query(node)
    assert isinstance(_full_text_query(Phrase("excerpt", "a b")), PhraseQuery)
    assert isinstance(_full_text_query(TextMatch("file_path", "c")), MatchQuery)


def test_phrase_helper_matches_whole_words():
    row = _text_row(12)
    assert _has_phrase(row, "on station12 shows")
    assert not _has_phrase(row, "on station1 shows")
