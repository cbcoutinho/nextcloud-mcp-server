"""Unit tests for verify-on-read (ADR-019)."""

from types import SimpleNamespace
from unittest.mock import AsyncMock

import anyio
import httpx2
import pytest
from httpx2 import HTTPStatusError
from qdrant_client.models import ScoredPoint

from nextcloud_mcp_server.search import exact, verification
from nextcloud_mcp_server.search.algorithms import (
    SearchResult,
    build_search_result_from_point,
)
from nextcloud_mcp_server.search.verification import (
    _verify_deck_cards,
    _verify_files,
    _verify_mail_messages,
    _verify_news_items,
    _verify_notes,
    get_supported_doc_types,
    verify_search_results,
)
from nextcloud_mcp_server.vector.mail_content import MAIL_SCAN_MAX_PER_MAILBOX
from nextcloud_mcp_server.vector.scanner import INDEXED_DOC_TYPES
from tests.unit._collectives_policy_fakes import (
    COLLECTIVE_PATH,
    HOLIDAY_PLAN,
    NO_AI_TAG,
    ONBOARDING,
    PROJECTS_README,
    ROADMAP,
    holiday_plan,
    install_collectives,
    not_found,
    onboarding,
    page,
    projects,
    set_tag_settings,
)

# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


def _sem(slots: int = 20) -> anyio.Semaphore:
    return anyio.Semaphore(slots)


def _make_result(
    doc_id: int | str,
    doc_type: str = "note",
    chunk_index: int = 0,
    score: float = 0.9,
    metadata: dict | None = None,
    user_id: str | None = None,
    owner_id: str | None = None,
) -> SearchResult:
    # Mirror the producer-side stringification (scanner writes str(note["id"])
    # etc. into Qdrant payloads). Tests pass int literals for readability;
    # the SearchResult contract is ``id: str``.
    return SearchResult(
        id=str(doc_id),
        doc_type=doc_type,
        title=f"{doc_type}_{doc_id}",
        excerpt="...",
        score=score,
        chunk_index=chunk_index,
        metadata=metadata,
        user_id=user_id,
        owner_id=owner_id,
    )


def _http_error(status_code: int) -> HTTPStatusError:
    request = httpx2.Request("GET", "http://test.local/x")
    response = httpx2.Response(status_code=status_code, request=request)
    return HTTPStatusError(f"{status_code}", request=request, response=response)


def _notes_only_client(notes_client, *, shared_ids=()) -> SimpleNamespace:
    """A client whose Files tree holds only ``shared_ids`` (none by default)."""
    webdav = SimpleNamespace(
        file_accessible_by_id=AsyncMock(side_effect=lambda i: i in shared_ids)
    )
    return SimpleNamespace(notes=notes_client, webdav=webdav, username="alice")


# ---------------------------------------------------------------------------
# Registry shape
# ---------------------------------------------------------------------------


@pytest.mark.unit
def test_supported_doc_types_covers_indexed_types():
    """ADR-019 CI guard: every doc_type indexed by the scanner has a verifier.

    `INDEXED_DOC_TYPES` is the single source of truth in `vector/scanner.py`;
    this test fails if a new indexed type is added without a registered
    verifier in `search/verification.py`.
    """
    assert get_supported_doc_types() >= INDEXED_DOC_TYPES


# ---------------------------------------------------------------------------
# Note verifier
# ---------------------------------------------------------------------------


@pytest.mark.unit
async def test_verify_notes_200_keeps_all(mocker):
    notes_client = SimpleNamespace(
        get_note=mocker.AsyncMock(return_value={"id": 1, "content": "x"})
    )
    client = _notes_only_client(notes_client)

    result = await _verify_notes(
        client, [_make_result(1), _make_result(2), _make_result(3)], _sem()
    )

    assert result == {"1", "2", "3"}
    assert notes_client.get_note.await_count == 3


@pytest.mark.unit
async def test_verify_notes_404_drops(mocker):
    notes_client = SimpleNamespace(
        get_note=mocker.AsyncMock(side_effect=_http_error(404))
    )
    client = _notes_only_client(notes_client)

    result = await _verify_notes(client, [_make_result(42)], _sem())

    assert result == set()


@pytest.mark.unit
async def test_verify_notes_404_kept_when_shared_outside_notes_folder(mocker):
    """A note shared with the user but mounted outside their Notes folder (e.g.
    under /Deck) 404s in the Notes API yet is readable via Files (#1667)."""
    notes_client = SimpleNamespace(
        get_note=mocker.AsyncMock(side_effect=_http_error(404))
    )
    client = _notes_only_client(notes_client, shared_ids={42})

    result = await _verify_notes(client, [_make_result(42), _make_result(7)], _sem())

    assert result == {"42"}


@pytest.mark.unit
async def test_verify_notes_404_files_check_error_keeps(mocker):
    """A failing Files check fails open, like every other transient error."""
    notes_client = SimpleNamespace(
        get_note=mocker.AsyncMock(side_effect=_http_error(404))
    )
    client = _notes_only_client(notes_client)
    client.webdav.file_accessible_by_id.side_effect = _http_error(503)

    result = await _verify_notes(client, [_make_result(42)], _sem())

    assert result == {"42"}


@pytest.mark.unit
async def test_verify_notes_403_drops(mocker):
    notes_client = SimpleNamespace(
        get_note=mocker.AsyncMock(side_effect=_http_error(403))
    )
    # Reachable via Files, yet dropped: only a 404 triggers the shared-note
    # fallback, matching nc_notes_get_note.
    client = _notes_only_client(notes_client, shared_ids={42})

    result = await _verify_notes(client, [_make_result(42)], _sem())

    assert result == set()
    client.webdav.file_accessible_by_id.assert_not_awaited()


@pytest.mark.unit
async def test_verify_notes_transient_5xx_keeps(mocker):
    """Transient errors must NOT silently shrink results."""
    notes_client = SimpleNamespace(
        get_note=mocker.AsyncMock(side_effect=_http_error(503))
    )
    client = _notes_only_client(notes_client)

    result = await _verify_notes(client, [_make_result(42)], _sem())

    assert result == {"42"}


@pytest.mark.unit
async def test_verify_notes_429_keeps_as_transient(mocker):
    """HTTP 429 (rate-limit) is transient, NOT a definitive 403/404 drop.

    Locks in that ``_is_definitive_404_or_403`` returns False for 429 so a
    future refactor cannot accidentally treat rate-limit responses as
    permanent revocations and shrink result pages on every Nextcloud hiccup.
    """
    notes_client = SimpleNamespace(
        get_note=mocker.AsyncMock(side_effect=_http_error(429))
    )
    client = _notes_only_client(notes_client)

    result = await _verify_notes(client, [_make_result(42)], _sem())

    assert result == {"42"}


@pytest.mark.unit
async def test_verify_notes_unexpected_exception_keeps(mocker):
    notes_client = SimpleNamespace(
        get_note=mocker.AsyncMock(side_effect=RuntimeError("boom"))
    )
    client = _notes_only_client(notes_client)

    result = await _verify_notes(client, [_make_result(7)], _sem())

    assert result == {"7"}


@pytest.mark.unit
async def test_verify_notes_non_numeric_id_keeps(mocker):
    """Non-numeric note id must not surface as a generic 'unexpected error'.

    The defensive int() guard runs before the network call and produces a
    type-specific log line; result is kept (fail-open).
    """
    notes_client = SimpleNamespace(
        get_note=mocker.AsyncMock(side_effect=AssertionError("must not be called"))
    )
    client = _notes_only_client(notes_client)

    result = await _verify_notes(client, [_make_result("not-a-number")], _sem())

    assert result == {"not-a-number"}
    notes_client.get_note.assert_not_awaited()


@pytest.mark.unit
async def test_verify_notes_mixed_outcomes(mocker):
    """Mix of accessible, deleted, and transient — only deleted is dropped."""

    async def side_effect(note_id):
        if note_id == 1:
            return {"id": 1}
        if note_id == 2:
            raise _http_error(404)  # deleted
        if note_id == 3:
            raise _http_error(500)  # transient → keep
        raise AssertionError(f"unexpected id {note_id}")

    notes_client = SimpleNamespace(get_note=mocker.AsyncMock(side_effect=side_effect))
    client = _notes_only_client(notes_client)

    result = await _verify_notes(
        client, [_make_result(1), _make_result(2), _make_result(3)], _sem()
    )

    assert result == {"1", "3"}


@pytest.mark.unit
async def test_verify_notes_string_doc_id_matches_production(mocker):
    """Notes are stored with string doc_ids in production (scanner.py:241).

    The verifier must parse the string to int for the API call but
    preserve the original string in the accessible set so eviction
    receives the same type that was indexed in Qdrant. Without this
    contract, a `MatchValue(value=42)` eviction filter would not match
    a payload stored as `"42"`.
    """
    notes_client = SimpleNamespace(
        get_note=mocker.AsyncMock(return_value={"id": 42, "content": "x"})
    )
    client = _notes_only_client(notes_client)

    result = await _verify_notes(client, [_make_result("42", doc_type="note")], _sem())

    # Original string id is preserved (not coerced to int 42).
    assert result == {"42"}
    # The API call still uses the int form internally.
    notes_client.get_note.assert_awaited_once_with(42)


# ---------------------------------------------------------------------------
# Mail verifier (per-id, mirrors the note verifier)
# ---------------------------------------------------------------------------


def _mail_result(doc_id, mailbox_id=10):
    """A mail_message SearchResult carrying mailbox_id in its metadata."""
    return _make_result(
        doc_id, doc_type="mail_message", metadata={"mailbox_id": mailbox_id}
    )


@pytest.mark.unit
async def test_verify_mail_batches_one_list_per_mailbox(mocker):
    """The verifier lists each mailbox once (DB cache, not per-message IMAP)."""
    list_messages = mocker.AsyncMock(
        return_value=[{"databaseId": 10}, {"databaseId": 30}]
    )
    mail_client = SimpleNamespace(list_messages=list_messages)
    client = SimpleNamespace(mail=mail_client, username="alice")

    result = await _verify_mail_messages(
        client,
        [_mail_result(10), _mail_result(20), _mail_result(30)],  # all mailbox 10
        _sem(),
    )
    # 10 and 30 present; 20 absent (deleted/aged out) -> dropped.
    assert result == {"10", "30"}
    # One DB-cached list call for the single mailbox, not one per result — and
    # it must be the *same* window the scanner indexes (same limit, same
    # singleton view), or the verifier evicts messages the scanner just indexed.
    list_messages.assert_awaited_once_with(
        10, limit=MAIL_SCAN_MAX_PER_MAILBOX, search_filter=None, view="singleton"
    )


@pytest.mark.unit
async def test_verify_mail_404_drops_mailbox(mocker):
    mail_client = SimpleNamespace(
        list_messages=mocker.AsyncMock(side_effect=_http_error(404))
    )
    client = SimpleNamespace(mail=mail_client, username="alice")

    result = await _verify_mail_messages(client, [_mail_result(42)], _sem())
    assert result == set()


@pytest.mark.unit
async def test_verify_mail_403_drops_mailbox(mocker):
    mail_client = SimpleNamespace(
        list_messages=mocker.AsyncMock(side_effect=_http_error(403))
    )
    client = SimpleNamespace(mail=mail_client, username="alice")

    result = await _verify_mail_messages(client, [_mail_result(42)], _sem())
    assert result == set()


@pytest.mark.unit
async def test_verify_mail_transient_5xx_keeps(mocker):
    mail_client = SimpleNamespace(
        list_messages=mocker.AsyncMock(side_effect=_http_error(503))
    )
    client = SimpleNamespace(mail=mail_client, username="alice")

    result = await _verify_mail_messages(client, [_mail_result(42)], _sem())
    assert result == {"42"}


@pytest.mark.unit
async def test_verify_mail_missing_mailbox_id_keeps(mocker):
    """A result without a usable mailbox_id is kept without any network call."""
    list_messages = mocker.AsyncMock()
    mail_client = SimpleNamespace(list_messages=list_messages)
    client = SimpleNamespace(mail=mail_client, username="alice")

    result = await _verify_mail_messages(
        client, [_make_result(42, doc_type="mail_message")], _sem()
    )
    assert result == {"42"}
    list_messages.assert_not_awaited()


@pytest.mark.unit
async def test_verify_mail_non_numeric_mailbox_id_keeps(mocker):
    """A non-numeric mailbox_id in metadata is kept without a list call."""
    list_messages = mocker.AsyncMock()
    mail_client = SimpleNamespace(list_messages=list_messages)
    client = SimpleNamespace(mail=mail_client, username="alice")

    result = await _verify_mail_messages(
        client,
        [_make_result(42, doc_type="mail_message", metadata={"mailbox_id": "bad"})],
        _sem(),
    )
    assert result == {"42"}
    list_messages.assert_not_awaited()


@pytest.mark.unit
async def test_verify_mail_non_numeric_id_kept_when_mailbox_listed(mocker):
    """A malformed doc_id can't match the numeric listing, so it's kept."""
    mail_client = SimpleNamespace(
        list_messages=mocker.AsyncMock(return_value=[{"databaseId": 99}])
    )
    client = SimpleNamespace(mail=mail_client, username="alice")

    result = await _verify_mail_messages(client, [_mail_result("not-a-number")], _sem())
    assert result == {"not-a-number"}


@pytest.mark.unit
async def test_verify_mail_partitions_distinct_mailboxes(mocker):
    """Results in different mailboxes each get their own list call."""

    # Signature must match what list_index_window actually calls with: a stale
    # stub raises TypeError, which the verifier's fail-open branch swallows, and
    # the test then passes without exercising partitioning at all.
    async def list_messages(mailbox_id, *, limit, search_filter, view):
        return {10: [{"databaseId": 1}], 20: [{"databaseId": 2}]}[mailbox_id]

    mail_client = SimpleNamespace(
        list_messages=mocker.AsyncMock(side_effect=list_messages)
    )
    client = SimpleNamespace(mail=mail_client, username="alice")

    result = await _verify_mail_messages(
        client,
        [
            _mail_result(1, mailbox_id=10),
            _mail_result(2, mailbox_id=20),
            # Absent from mailbox 10's listing. This is what makes the test
            # load-bearing: the real path drops it, whereas the fail-open branch
            # (which a stub whose signature has drifted from list_index_window
            # would silently take, via TypeError) would keep it.
            _mail_result(3, mailbox_id=10),
        ],
        _sem(),
    )
    assert result == {"1", "2"}
    assert mail_client.list_messages.await_count == 2


# ---------------------------------------------------------------------------
# News batch verifier
# ---------------------------------------------------------------------------


@pytest.mark.unit
async def test_verify_news_items_intersects_with_fetched_set(mocker):
    """News verifier does ONE fetch and intersects, regardless of how many ids."""
    news_client = SimpleNamespace(
        get_items=mocker.AsyncMock(return_value=[{"id": 10}, {"id": 20}, {"id": 30}])
    )
    client = SimpleNamespace(news=news_client, username="alice")

    result = await _verify_news_items(
        client,
        [
            _make_result(10, doc_type="news_item"),
            _make_result(20, doc_type="news_item"),
            _make_result(99, doc_type="news_item"),
        ],
        _sem(),
    )

    assert result == {"10", "20"}
    assert news_client.get_items.await_count == 1


@pytest.mark.unit
async def test_verify_news_items_api_404_drops_all(mocker):
    news_client = SimpleNamespace(
        get_items=mocker.AsyncMock(side_effect=_http_error(404))
    )
    client = SimpleNamespace(news=news_client, username="alice")

    result = await _verify_news_items(
        client,
        [
            _make_result(1, doc_type="news_item"),
            _make_result(2, doc_type="news_item"),
            _make_result(3, doc_type="news_item"),
        ],
        _sem(),
    )

    assert result == set()


@pytest.mark.unit
async def test_verify_news_items_api_403_drops_all(mocker):
    """News API 403 (e.g. user lost access to the app) drops all items."""
    news_client = SimpleNamespace(
        get_items=mocker.AsyncMock(side_effect=_http_error(403))
    )
    client = SimpleNamespace(news=news_client, username="alice")

    result = await _verify_news_items(
        client,
        [
            _make_result(1, doc_type="news_item"),
            _make_result(2, doc_type="news_item"),
            _make_result(3, doc_type="news_item"),
        ],
        _sem(),
    )

    assert result == set()


@pytest.mark.unit
async def test_verify_news_items_transient_keeps_all(mocker):
    news_client = SimpleNamespace(
        get_items=mocker.AsyncMock(side_effect=_http_error(502))
    )
    client = SimpleNamespace(news=news_client, username="alice")

    result = await _verify_news_items(
        client,
        [
            _make_result(1, doc_type="news_item"),
            _make_result(2, doc_type="news_item"),
            _make_result(3, doc_type="news_item"),
        ],
        _sem(),
    )

    assert result == {"1", "2", "3"}


@pytest.mark.unit
async def test_verify_news_items_429_keeps_as_transient(mocker):
    """HTTP 429 from get_items must NOT collapse the batch (transient)."""
    news_client = SimpleNamespace(
        get_items=mocker.AsyncMock(side_effect=_http_error(429))
    )
    client = SimpleNamespace(news=news_client, username="alice")

    result = await _verify_news_items(
        client,
        [
            _make_result(1, doc_type="news_item"),
            _make_result(2, doc_type="news_item"),
            _make_result(3, doc_type="news_item"),
        ],
        _sem(),
    )

    assert result == {"1", "2", "3"}


@pytest.mark.unit
async def test_verify_news_items_unexpected_exception_keeps_all(mocker):
    """A non-HTTP exception from get_items must keep all results (fail open).

    Covers the catch-all ``except Exception`` branch that exists so a bug
    in the News client (or an httpx2 connection error) cannot silently shrink
    the result set.
    """
    news_client = SimpleNamespace(
        get_items=mocker.AsyncMock(side_effect=RuntimeError("news client boom"))
    )
    client = SimpleNamespace(news=news_client, username="alice")

    result = await _verify_news_items(
        client,
        [
            _make_result(1, doc_type="news_item"),
            _make_result(2, doc_type="news_item"),
        ],
        _sem(),
    )

    assert result == {"1", "2"}


@pytest.mark.unit
async def test_verify_news_items_non_numeric_id_keeps_only_bad_item(mocker):
    """A non-numeric doc_id is fail-open per item, not per batch.

    The intersection logic in `_verify_news_items` tries `int(d)` for each
    incoming doc_id; a single non-numeric value (e.g. ``"abc"``) is now
    caught per-item — only that one id is preserved unverified, while
    valid numeric ids are still checked against the API response. Mirrors
    the per-item shape of the notes/files/deck verifiers (one bad id does
    not poison adjacent verifications).
    """
    news_client = SimpleNamespace(
        get_items=mocker.AsyncMock(return_value=[{"id": 10}, {"id": 20}])
    )
    client = SimpleNamespace(news=news_client, username="alice")

    doc_ids: list[int | str] = [10, 20, "abc"]
    result = await _verify_news_items(
        client,
        [_make_result(d, doc_type="news_item") for d in doc_ids],
        _sem(),
    )

    # 10 and 20 are verified present; "abc" is unverifiable so kept fail-open.
    assert result == {"10", "20", "abc"}


@pytest.mark.unit
async def test_verify_news_items_drops_missing_when_other_id_is_non_numeric(
    mocker,
):
    """A non-numeric doc_id no longer rescues a definitively-missing id.

    Regression for the per-item fail-open: previously a single non-numeric
    doc_id triggered batch-wide fail-open, so a definitively-missing id
    (20 below) escaped eviction. With per-item handling, only "abc" is
    kept; 20 is correctly dropped.
    """
    news_client = SimpleNamespace(get_items=mocker.AsyncMock(return_value=[{"id": 10}]))
    client = SimpleNamespace(news=news_client, username="alice")

    doc_ids: list[int | str] = [10, 20, "abc"]
    result = await _verify_news_items(
        client,
        [_make_result(d, doc_type="news_item") for d in doc_ids],
        _sem(),
    )

    # 10 verified present, 20 verified missing (dropped), "abc" unverifiable.
    assert result == {"10", "abc"}


@pytest.mark.unit
async def test_verify_news_items_malformed_api_response_keeps_all(mocker):
    """A malformed API response (non-numeric server id) fails open per batch.

    Distinct from a non-numeric *stored* doc_id: when the News API itself
    returns garbage, we cannot build present_ids at all, so every requested
    doc_id is preserved (transient — eviction will retry on next query).
    """
    news_client = SimpleNamespace(
        get_items=mocker.AsyncMock(return_value=[{"id": "not-an-int"}, {"id": 20}])
    )
    client = SimpleNamespace(news=news_client, username="alice")

    doc_ids: list[int | str] = [10, 20]
    result = await _verify_news_items(
        client,
        [_make_result(d, doc_type="news_item") for d in doc_ids],
        _sem(),
    )

    # Batch fail-open: API broken, every requested id preserved.
    assert result == {"10", "20"}


# ---------------------------------------------------------------------------
# File verifier
# ---------------------------------------------------------------------------


def _patch_excluded(mocker, paths: set[str] | None = None, *, side_effect=None):
    """Patch the lazily-imported EXCLUDED_TAGS lookup used by _verify_files."""
    if side_effect is not None:
        mock = mocker.AsyncMock(side_effect=side_effect)
    else:
        mock = mocker.AsyncMock(return_value=paths if paths is not None else set())
    return mocker.patch(
        "nextcloud_mcp_server.server.tag_exclusion.get_excluded_file_paths", mock
    )


def _tagged_file(file_id, path, content_type="application/pdf"):
    """A directly-tagged file row, as get_files_by_tag returns it."""
    return {"id": file_id, "path": path, "content_type": content_type}


def _tagged_folder(path):
    return {"id": 1, "path": path, "is_directory": True, "content_type": ""}


def _tree_row(file_id, path, content_type="application/pdf"):
    """A find_files_by_ids row: user-relative path, no leading slash."""
    return {"file_id": file_id, "path": path, "content_type": content_type}


def _file_client(
    mocker,
    *,
    tagged=None,
    in_tree=None,
    find_side_effect=None,
    username="alice",
):
    """A client whose tag REPORT returns ``tagged`` (for every index tag) and
    whose SEARCH-by-fileid returns ``in_tree``."""
    if find_side_effect is not None:
        by_tag = mocker.AsyncMock(side_effect=find_side_effect)
    else:
        by_tag = mocker.AsyncMock(return_value=tagged if tagged is not None else [])
    return SimpleNamespace(
        webdav=SimpleNamespace(
            get_tag_by_name=mocker.AsyncMock(
                side_effect=lambda name: {"id": 9, "name": name}
            ),
            get_files_by_tag=by_tag,
            find_files_by_ids=mocker.AsyncMock(return_value=in_tree or []),
        ),
        username=username,
    )


@pytest.mark.unit
async def test_verify_files_tagged_is_kept(mocker):
    """A directly-tagged file is kept from the tag REPORT alone: no per-result
    lookup. Both index tags are queried (keyword-index is on by default)."""
    _patch_excluded(mocker)
    client = _file_client(mocker, tagged=[_tagged_file(100, "/Documents/foo.pdf")])

    result = await _verify_files(client, [_make_result(100, doc_type="file")], _sem())

    assert result == {"100"}
    names = [c.args[0] for c in client.webdav.get_tag_by_name.await_args_list]
    assert names == ["vector-index", "keyword-index"]
    client.webdav.find_files_by_ids.assert_not_awaited()


@pytest.mark.unit
async def test_verify_files_untagged_drops(mocker):
    """A file removed from the index tags is dropped even though it may still
    exist and be readable by the user."""
    _patch_excluded(mocker)
    client = _file_client(mocker, tagged=[_tagged_file(100, "/Documents/foo.pdf")])

    result = await _verify_files(
        client,
        [_make_result(100, doc_type="file"), _make_result(200, doc_type="file")],
        _sem(),
    )

    # 100 is still tagged → kept; 200 was untagged → dropped.
    assert result == {"100"}


@pytest.mark.unit
async def test_verify_files_under_tagged_folder_is_kept(mocker):
    """A file inheriting the tag from an ancestor folder is kept, found by one
    batched SEARCH-by-fileid over just the results — never a folder walk."""
    _patch_excluded(mocker)
    client = _file_client(
        mocker,
        tagged=[_tagged_folder("/Cases")],
        in_tree=[
            _tree_row(300, "Cases/2026/a.pdf"),
            _tree_row(400, "Elsewhere/b.pdf"),  # in the tree, not under a tag
            _tree_row(500, "Cases/c.mp4", content_type="video/mp4"),
        ],
    )

    result = await _verify_files(
        client,
        [_make_result(i, doc_type="file") for i in (300, 400, 500, 600)],
        _sem(),
    )

    # 400: not under a tagged folder; 500: not an indexable type; 600: not in
    # the user's tree (deleted/unshared).
    assert result == {"300"}
    client.webdav.find_files_by_ids.assert_awaited_once_with([300, 400, 500, 600])


@pytest.mark.unit
async def test_verify_files_row_without_fileid_is_skipped(mocker):
    """A SEARCH row missing its fileid is skipped, not a KeyError that would
    fail the whole page open: the other rows are still verified."""
    _patch_excluded(mocker)
    client = _file_client(
        mocker,
        tagged=[_tagged_folder("/Cases")],
        in_tree=[{"path": "Cases/x.pdf", "content_type": "application/pdf"}],
    )

    result = await _verify_files(
        client,
        [_make_result(300, doc_type="file"), _make_result(400, doc_type="file")],
        _sem(),
    )

    assert result == set()


@pytest.mark.unit
async def test_verify_files_folder_prefix_is_not_a_match(mocker):
    """`Cases` being tagged must not cover a sibling `Cases-old`."""
    _patch_excluded(mocker)
    client = _file_client(
        mocker,
        tagged=[_tagged_folder("/Cases")],
        in_tree=[_tree_row(300, "Cases-old/a.pdf")],
    )

    result = await _verify_files(client, [_make_result(300, doc_type="file")], _sem())

    assert result == set()


@pytest.mark.unit
async def test_verify_files_deleted_drops(mocker):
    """A deleted file is in no tag listing → dropped (caller evicts)."""
    _patch_excluded(mocker)
    client = _file_client(mocker, tagged=[])

    result = await _verify_files(client, [_make_result(123, doc_type="file")], _sem())

    assert result == set()


@pytest.mark.unit
async def test_verify_files_nothing_visible_skips_lookups(mocker):
    """With no tagged folders there is nothing to inherit, so no SEARCH; and
    with nothing visible the EXCLUDED_TAGS fan-out cannot change the outcome,
    so it is skipped. Malformed doc_ids are still kept (fail-open)."""
    excluded = _patch_excluded(mocker, {"Secret"})
    client = _file_client(mocker, tagged=[])

    result = await _verify_files(
        client,
        [
            _make_result(123, doc_type="file"),
            _make_result("not-a-file-id", doc_type="file"),
        ],
        _sem(),
    )

    assert result == {"not-a-file-id"}
    client.webdav.find_files_by_ids.assert_not_awaited()
    excluded.assert_not_awaited()


@pytest.mark.unit
async def test_verify_files_excluded_path_drops(mocker):
    """A tagged file under an EXCLUDED_TAGS folder must not surface — whether
    tagged directly or through a folder. Exclusion wins, parity with the
    scanner's defense-in-depth filter."""
    # get_excluded_file_paths returns slash-stripped (normalised) paths.
    _patch_excluded(mocker, {"Secret"})
    client = _file_client(
        mocker,
        tagged=[
            _tagged_file(100, "/Documents/foo.pdf"),
            _tagged_file(200, "/Secret/bar.pdf"),
            _tagged_folder("/Secret"),
        ],
        in_tree=[_tree_row(300, "Secret/baz.pdf")],
    )

    result = await _verify_files(
        client,
        [_make_result(i, doc_type="file") for i in (100, 200, 300)],
        _sem(),
    )

    assert result == {"100"}


@pytest.mark.unit
@pytest.mark.parametrize("tagged", ["directly", "through a folder"])
@pytest.mark.parametrize(
    "paths", [("Docs/a.pdf", "hr/a.pdf"), ("hr/a.pdf", "Docs/a.pdf")]
)
async def test_verify_files_any_excluded_path_drops(mocker, tagged, paths):
    """A file mounted at two paths is dropped when either is excluded."""
    _patch_excluded(mocker, {"hr"})
    item = (
        _tagged_file(100, "/Docs/a.pdf")
        if tagged == "directly"
        else _tagged_folder("/Docs")
    )
    client = _file_client(
        mocker, tagged=[item], in_tree=[_tree_row(100, p) for p in paths]
    )

    assert (
        await _verify_files(client, [_make_result(100, doc_type="file")], _sem())
        == set()
    )


@pytest.mark.unit
async def test_verify_files_path_lookup_failure_keeps_the_known_exclusion(mocker):
    _patch_excluded(mocker, {"hr"})
    client = _file_client(
        mocker,
        tagged=[_tagged_file(100, "/hr/a.pdf"), _tagged_file(200, "/Docs/b.pdf")],
    )
    client.webdav.find_files_by_ids.side_effect = RuntimeError("down")

    results = [_make_result(i, doc_type="file") for i in (100, 200)]
    assert await _verify_files(client, results, _sem()) == {"200"}


@pytest.mark.unit
async def test_verify_files_tag_fetch_failure_keeps_all(mocker):
    """If the tag REPORT itself fails, keep every file result (fail-open) —
    never silently shrink results on a backend blip.

    Unlike the per-access verifiers (notes/deck/news), where a definitive
    403/404 is the DROP signal, the file verifier fails open on *every* HTTP
    error — including 403/404. The whole result set hinges on one batch REPORT,
    so a disabled systemtags endpoint (commonly 403) must not nuke all file
    results; the next query re-verifies. 403 and 404 are pinned here alongside
    the transient 503/429 to lock that contract against regression.
    """
    _patch_excluded(mocker)
    for exc in (
        _http_error(403),
        _http_error(404),
        _http_error(503),
        _http_error(429),
        RuntimeError("dav blew up"),
    ):
        client = _file_client(mocker, find_side_effect=exc)
        result = await _verify_files(
            client,
            [_make_result(7, doc_type="file"), _make_result(8, doc_type="file")],
            _sem(),
        )
        assert result == {"7", "8"}, f"{exc!r} on the tag fetch must keep all results"


@pytest.mark.unit
async def test_verify_files_id_lookup_failure_keeps_all(mocker):
    """A failed SEARCH-by-fileid is a blip, not a denial: keep everything."""
    _patch_excluded(mocker)
    client = _file_client(mocker, tagged=[_tagged_folder("/Cases")])
    client.webdav.find_files_by_ids.side_effect = _http_error(503)

    result = await _verify_files(
        client,
        [_make_result(7, doc_type="file"), _make_result(8, doc_type="file")],
        _sem(),
    )

    assert result == {"7", "8"}


@pytest.mark.unit
async def test_verify_files_exclusion_lookup_failure_proceeds(mocker):
    """If the EXCLUDED_TAGS lookup fails, proceed without the exclusion filter
    rather than dropping legitimate tagged hits."""
    _patch_excluded(mocker, side_effect=RuntimeError("ocs down"))
    client = _file_client(mocker, tagged=[_tagged_file(100, "/Documents/foo.pdf")])

    result = await _verify_files(client, [_make_result(100, doc_type="file")], _sem())

    assert result == {"100"}


@pytest.mark.unit
async def test_verify_files_non_numeric_id_keeps(mocker):
    """A malformed (non-numeric) doc_id cannot be looked up by fileid, so it is
    kept (defense-in-depth, false-positive preferred)."""
    _patch_excluded(mocker)
    client = _file_client(mocker, tagged=[])

    result = await _verify_files(
        client, [_make_result("not-a-file-id", doc_type="file")], _sem()
    )

    assert result == {"not-a-file-id"}


# ---------------------------------------------------------------------------
# File verifier: Collectives tags (EXCLUDED_TAGS / ALLOWED_TAGS)
# ---------------------------------------------------------------------------


def _collectives_file_client(mocker, files: dict[int, str]):
    """A file client on which each of *files* ({id: path}) is index-tagged."""
    return _file_client(
        mocker, tagged=[_tagged_file(i, f"/{p}") for i, p in files.items()]
    )


@pytest.mark.unit
async def test_verify_files_drops_a_page_with_an_excluded_collectives_tag(mocker):
    """EXCLUDED_TAGS only: the file of a leaf page whose Collectives tags carry
    an excluded name is dropped and evicted; an untagged sibling page stays."""
    set_tag_settings(mocker, excluded="no-ai")
    _patch_excluded(mocker)
    install_collectives(mocker, [onboarding([NO_AI_TAG]), holiday_plan([])])
    evict = mocker.patch.object(verification, "delete_document_points", AsyncMock())
    client = _collectives_file_client(mocker, {100: ONBOARDING, 200: HOLIDAY_PLAN})

    kept, dropped = await verify_search_results(
        client,
        [_make_result(100, doc_type="file"), _make_result(200, doc_type="file")],
    )

    assert [r.id for r in kept] == ["200"]
    assert dropped == 1
    evict.assert_awaited_once_with("100", "file", "alice")


@pytest.mark.unit
async def test_verify_files_drops_a_subpage_of_an_excluded_page_folder(mocker):
    """A page with subpages (``<Page>/Readme.md``) covers its folder, so a
    subpage's file under ``<Page>/`` is dropped too."""
    set_tag_settings(mocker, excluded="no-ai")
    _patch_excluded(mocker)
    install_collectives(mocker, [projects([NO_AI_TAG]), holiday_plan([])])
    client = _collectives_file_client(
        mocker, {100: ROADMAP, 101: PROJECTS_README, 200: HOLIDAY_PLAN}
    )

    result = await _verify_files(
        client, [_make_result(i, doc_type="file") for i in (100, 101, 200)], _sem()
    )

    assert result == {"200"}


@pytest.mark.unit
async def test_verify_files_allowlist_withholds_collectives_page_without_eviction(
    mocker,
):
    """ALLOWED_TAGS set: a file of a page with an excluded Collectives tag is
    withheld by the allowlist check, not evicted, and the collectives are
    listed once for the whole search."""
    set_tag_settings(mocker, excluded="no-ai", allowed="ai-ok")
    collectives = install_collectives(
        mocker, [onboarding([NO_AI_TAG]), holiday_plan([])]
    )
    evict = mocker.patch.object(verification, "delete_document_points", AsyncMock())
    tags = {"vector-index": 1, "keyword-index": 2, "ai-ok": 3}
    files_by_tag = {
        1: [_tagged_file(100, f"/{ONBOARDING}"), _tagged_file(200, f"/{HOLIDAY_PLAN}")],
        2: [],
        # The system tag allows the whole collective folder.
        3: [{"id": 5, "path": f"/{COLLECTIVE_PATH}", "is_directory": True}],
    }
    client = SimpleNamespace(
        webdav=SimpleNamespace(
            get_tag_by_name=AsyncMock(
                side_effect=lambda name: (
                    {"id": tags[name], "name": name} if name in tags else None
                )
            ),
            get_files_by_tag=AsyncMock(side_effect=lambda tag_id: files_by_tag[tag_id]),
            find_files_by_ids=AsyncMock(
                return_value=[_tree_row(100, ONBOARDING), _tree_row(200, HOLIDAY_PLAN)]
            ),
        ),
        username="alice",
    )

    kept, dropped = await verify_search_results(
        client,
        [_make_result(100, doc_type="file"), _make_result(200, doc_type="file")],
    )

    assert [r.id for r in kept] == ["200"]
    assert dropped == 0
    evict.assert_not_called()
    assert collectives.get_collectives.await_count <= 1


@pytest.mark.unit
@pytest.mark.parametrize("error", [RuntimeError("collectives down"), not_found()])
async def test_verify_files_collectives_lookup_failure_keeps_system_tag_result(
    mocker, error
):
    """EXCLUDED_TAGS only: a failed Collectives lookup fails open, and a 404
    (no Collectives app) adds nothing; the system-tag exclusion still holds."""
    set_tag_settings(mocker, excluded="no-ai")
    _patch_excluded(mocker, {"Secret"})
    collectives = install_collectives(mocker, [onboarding([NO_AI_TAG])])
    collectives.get_collectives.side_effect = error
    client = _collectives_file_client(
        mocker, {100: ONBOARDING, 200: HOLIDAY_PLAN, 300: "Secret/a.pdf"}
    )

    result = await _verify_files(
        client, [_make_result(i, doc_type="file") for i in (100, 200, 300)], _sem()
    )

    assert result == {"100", "200"}
    collectives.get_collectives.assert_awaited_once()


@pytest.mark.unit
async def test_verify_files_policy_error_keeps_system_tag_result(mocker):
    """An exception escaping ``file_access_policy`` is logged, and the
    verifier keeps what the system tags alone would keep."""
    set_tag_settings(mocker, excluded="no-ai")
    _patch_excluded(mocker, {"Secret"})
    mocker.patch(
        "nextcloud_mcp_server.server.tag_exclusion.file_access_policy",
        AsyncMock(side_effect=RuntimeError("policy blew up")),
    )
    client = _collectives_file_client(mocker, {100: ONBOARDING, 300: "Secret/a.pdf"})

    result = await _verify_files(
        client, [_make_result(i, doc_type="file") for i in (100, 300)], _sem()
    )

    assert result == {"100"}


@pytest.mark.unit
async def test_verify_files_no_tag_settings_makes_no_collectives_request(mocker):
    """With neither EXCLUDED_TAGS nor ALLOWED_TAGS set, no Collectives call."""
    set_tag_settings(mocker)
    _patch_excluded(mocker)
    collectives = install_collectives(mocker, [onboarding([NO_AI_TAG])])
    client = _collectives_file_client(mocker, {100: ONBOARDING})

    result = await _verify_files(client, [_make_result(100, doc_type="file")], _sem())

    assert result == {"100"}
    collectives.get_collectives.assert_not_called()
    collectives.get_pages.assert_not_called()


# ---------------------------------------------------------------------------
# Deck card verifier
# ---------------------------------------------------------------------------


@pytest.mark.unit
async def test_verify_deck_cards_uses_metadata_fast_path(mocker):
    """Deck verifier reads board_id+stack_id from metadata, no Qdrant round-trip."""
    deck_client = SimpleNamespace(get_card=mocker.AsyncMock(return_value=object()))
    client = SimpleNamespace(deck=deck_client, username="alice")

    result = await _verify_deck_cards(
        client,
        [
            _make_result(
                42,
                doc_type="deck_card",
                metadata={"board_id": 1, "stack_id": 2},
            )
        ],
        _sem(),
    )

    assert result == {"42"}
    deck_client.get_card.assert_awaited_once_with(board_id=1, stack_id=2, card_id=42)


@pytest.mark.unit
async def test_verify_deck_cards_403_drops(mocker):
    """Board unshared with user → 403 from get_card → drop."""
    deck_client = SimpleNamespace(
        get_card=mocker.AsyncMock(side_effect=_http_error(403))
    )
    client = SimpleNamespace(deck=deck_client, username="alice")

    result = await _verify_deck_cards(
        client,
        [
            _make_result(
                42,
                doc_type="deck_card",
                metadata={"board_id": 1, "stack_id": 2},
            )
        ],
        _sem(),
    )

    assert result == set()


@pytest.mark.unit
async def test_verify_deck_cards_404_drops(mocker):
    """Card deleted from the board → 404 from get_card → drop."""
    deck_client = SimpleNamespace(
        get_card=mocker.AsyncMock(side_effect=_http_error(404))
    )
    client = SimpleNamespace(deck=deck_client, username="alice")

    result = await _verify_deck_cards(
        client,
        [
            _make_result(
                42,
                doc_type="deck_card",
                metadata={"board_id": 1, "stack_id": 2},
            )
        ],
        _sem(),
    )

    assert result == set()


@pytest.mark.unit
async def test_verify_deck_cards_transient_5xx_keeps(mocker):
    """Transient 5xx from get_card must NOT silently shrink results."""
    deck_client = SimpleNamespace(
        get_card=mocker.AsyncMock(side_effect=_http_error(502))
    )
    client = SimpleNamespace(deck=deck_client, username="alice")

    result = await _verify_deck_cards(
        client,
        [
            _make_result(
                42,
                doc_type="deck_card",
                metadata={"board_id": 1, "stack_id": 2},
            )
        ],
        _sem(),
    )

    assert result == {"42"}


@pytest.mark.unit
async def test_verify_deck_cards_429_keeps_as_transient(mocker):
    """HTTP 429 from get_card must NOT silently shrink result pages."""
    deck_client = SimpleNamespace(
        get_card=mocker.AsyncMock(side_effect=_http_error(429))
    )
    client = SimpleNamespace(deck=deck_client, username="alice")

    result = await _verify_deck_cards(
        client,
        [
            _make_result(
                42,
                doc_type="deck_card",
                metadata={"board_id": 1, "stack_id": 2},
            )
        ],
        _sem(),
    )

    assert result == {"42"}


@pytest.mark.unit
async def test_verify_deck_cards_unexpected_exception_keeps(mocker):
    """Non-HTTP exception from get_card → fail-open, keep result."""
    deck_client = SimpleNamespace(
        get_card=mocker.AsyncMock(side_effect=RuntimeError("deck client boom"))
    )
    client = SimpleNamespace(deck=deck_client, username="alice")

    result = await _verify_deck_cards(
        client,
        [
            _make_result(
                42,
                doc_type="deck_card",
                metadata={"board_id": 1, "stack_id": 2},
            )
        ],
        _sem(),
    )

    assert result == {"42"}


@pytest.mark.unit
async def test_verify_deck_cards_non_numeric_metadata_keeps(mocker):
    """Non-numeric board_id/stack_id/card_id must fail open before the API call.

    The hoisted ``int()`` casts in ``_verify_deck_cards`` produce a
    type-specific log line; the catch-all path must never run.
    """
    deck_client = SimpleNamespace(
        get_card=mocker.AsyncMock(side_effect=AssertionError("must not be called"))
    )
    client = SimpleNamespace(deck=deck_client, username="alice")

    # Non-numeric board_id
    result = await _verify_deck_cards(
        client,
        [
            _make_result(
                42,
                doc_type="deck_card",
                metadata={"board_id": "not-a-number", "stack_id": 2},
            )
        ],
        _sem(),
    )
    assert result == {"42"}

    # Non-numeric stack_id
    result = await _verify_deck_cards(
        client,
        [
            _make_result(
                43,
                doc_type="deck_card",
                metadata={"board_id": 1, "stack_id": "bad"},
            )
        ],
        _sem(),
    )
    assert result == {"43"}

    # Non-numeric card_id (doc_id itself)
    result = await _verify_deck_cards(
        client,
        [
            _make_result(
                "card-uuid",
                doc_type="deck_card",
                metadata={"board_id": 1, "stack_id": 2},
            )
        ],
        _sem(),
    )
    assert result == {"card-uuid"}

    deck_client.get_card.assert_not_awaited()


@pytest.mark.unit
async def test_verify_deck_cards_missing_metadata_keeps_unverified(mocker):
    """Legacy data without board_id/stack_id → keep, do NOT iterate or call API."""
    deck_client = SimpleNamespace(
        get_card=mocker.AsyncMock(side_effect=AssertionError("must not be called"))
    )
    client = SimpleNamespace(deck=deck_client, username="alice")

    # No metadata at all
    result = await _verify_deck_cards(
        client, [_make_result(42, doc_type="deck_card")], _sem()
    )
    assert result == {"42"}

    # Only board_id (stack_id missing)
    result = await _verify_deck_cards(
        client,
        [_make_result(43, doc_type="deck_card", metadata={"board_id": 1})],
        _sem(),
    )
    assert result == {"43"}

    # Only stack_id (board_id missing)
    result = await _verify_deck_cards(
        client,
        [_make_result(44, doc_type="deck_card", metadata={"stack_id": 2})],
        _sem(),
    )
    assert result == {"44"}

    deck_client.get_card.assert_not_awaited()


# ---------------------------------------------------------------------------
# Top-level verify_search_results
# ---------------------------------------------------------------------------


@pytest.mark.unit
async def test_verify_search_results_empty_input_passthrough():
    client = SimpleNamespace(username="alice")
    assert await verify_search_results(client, []) == ([], 0)


@pytest.mark.unit
async def test_verify_search_results_dedupes_chunks_per_document(mocker):
    """Two chunks of the same note → ONE call to the underlying verifier."""
    spy = mocker.AsyncMock(return_value={"1"})
    mocker.patch.dict(verification._VERIFIERS, {"note": spy}, clear=False)
    mocker.patch.object(verification, "delete_document_points", mocker.AsyncMock())

    results = [
        _make_result(1, doc_type="note", chunk_index=0),
        _make_result(1, doc_type="note", chunk_index=1),
        _make_result(1, doc_type="note", chunk_index=2),
    ]
    client = SimpleNamespace(username="alice")

    kept, dropped_count = await verify_search_results(client, results)

    assert len(kept) == 3  # all kept, all reference the same accessible doc
    assert dropped_count == 0
    spy.assert_awaited_once()
    # Verifier received exactly one SearchResult (the deduplicated representative)
    args, _kwargs = spy.call_args
    assert len(args[1]) == 1
    assert args[1][0].id == "1"
    # And a semaphore as the third arg
    assert isinstance(args[2], anyio.Semaphore)


@pytest.mark.unit
async def test_verify_search_results_drops_inaccessible_and_evicts(mocker):
    """Inline-fallback path (no eviction_task_group): evict completes before return.

    Notes are stored with string doc_ids in production (scanner.py:241
    ``doc_id = str(note["id"])``), so this test uses string ids end-to-end
    to exercise the actual production type — ``SearchResult.id``,
    ``_VERIFIERS["note"]`` return-set members, and
    ``delete_document_points`` arguments all stay as ``str``.
    """
    spy_evict = mocker.AsyncMock()
    mocker.patch.object(verification, "delete_document_points", spy_evict)

    # Verifier reports note "1" accessible, note "99" not
    note_verifier = mocker.AsyncMock(return_value={"1"})
    mocker.patch.dict(verification._VERIFIERS, {"note": note_verifier}, clear=False)

    results = [
        _make_result("1", doc_type="note"),
        _make_result("99", doc_type="note"),
    ]
    client = SimpleNamespace(username="alice")

    kept, dropped_count = await verify_search_results(client, results)

    assert [r.id for r in kept] == ["1"]
    assert dropped_count == 1
    spy_evict.assert_awaited_once_with("99", "note", "alice")


@pytest.mark.unit
async def test_verify_evicts_cross_user_file_under_querying_user_id(mocker):
    """A shared file the recipient can no longer access is evicted under the
    QUERYING user's id, never the owner's.

    This guards the cross-user eviction no-op: a point owned by alice
    (user_id=alice) surfaced to bob via accessible_owners and then found
    inaccessible must be evicted with user_id=bob — which deletes nothing of
    alice's (her points carry user_id=alice). So a recipient's revoked access
    can never delete the owner's index entries; bob's view self-heals via
    list_accessible_owners instead. A future change that evicted under the
    owner's id would corrupt the owner's index, and this test would catch it.
    """
    spy_evict = mocker.AsyncMock()
    mocker.patch.object(verification, "delete_document_points", spy_evict)
    _patch_excluded(mocker)

    # The shared file is no longer in bob's tree (share revoked → absent from
    # his tag REPORT), so the file verifier drops it.
    client = _file_client(mocker, tagged=[], username="bob")

    kept, dropped_count = await verify_search_results(
        client,
        [_make_result(777, doc_type="file", metadata={"path": "shared.txt"})],
    )

    assert kept == []
    assert dropped_count == 1
    spy_evict.assert_awaited_once_with("777", "file", "bob")


@pytest.mark.unit
async def test_verify_search_results_fire_and_forget_eviction(mocker):
    """When eviction_task_group is provided, eviction does not block the response.

    Validates the ADR-019 design: spawn evict() on the lifespan-owned task
    group via start_soon so the search response returns immediately. The
    eviction still runs (verified after the task group exits).
    """
    eviction_started = anyio.Event()
    eviction_may_complete = anyio.Event()
    eviction_completed = anyio.Event()

    async def slow_delete(doc_id, doc_type, user_id):
        eviction_started.set()
        await eviction_may_complete.wait()
        eviction_completed.set()

    mocker.patch.object(
        verification,
        "delete_document_points",
        mocker.AsyncMock(side_effect=slow_delete),
    )

    note_verifier = mocker.AsyncMock(return_value=set())  # both inaccessible
    mocker.patch.dict(verification._VERIFIERS, {"note": note_verifier}, clear=False)

    results = [_make_result(99, doc_type="note")]
    client = SimpleNamespace(username="alice")

    async with anyio.create_task_group() as tg:
        kept, dropped_count = await verify_search_results(
            client, results, eviction_task_group=tg
        )
        # 1. Search response was returned …
        assert kept == []
        assert dropped_count == 1
        # 2. … even though eviction has started but not finished.
        await eviction_started.wait()
        assert not eviction_completed.is_set()
        # 3. Now allow eviction to complete; the task group exit awaits it.
        eviction_may_complete.set()

    # After the task group exits, the eviction must have run.
    assert eviction_completed.is_set()


@pytest.mark.unit
async def test_verify_search_results_eviction_task_group_closed_is_ignored(
    mocker,
):
    """A closed eviction task group must not surface as a search error.

    Guards the race documented in `verification.py`: the lifespan task
    group can exit between the ``getattr()`` capture in
    ``server/semantic.py`` and the ``start_soon`` call here. Calling
    ``start_soon`` on a closed group raises ``RuntimeError``; the
    verifier must catch and log it (eviction is best-effort, the next
    query re-verifies). Without this guard the search response would
    fail.
    """
    spy_evict = mocker.AsyncMock()
    mocker.patch.object(verification, "delete_document_points", spy_evict)

    note_verifier = mocker.AsyncMock(return_value=set())  # 99 inaccessible
    mocker.patch.dict(verification._VERIFIERS, {"note": note_verifier}, clear=False)

    class ClosedTaskGroup:
        """Stand-in for an exited anyio.TaskGroup."""

        def __init__(self):
            self.start_soon_calls = 0

        def start_soon(self, *_args, **_kwargs):
            self.start_soon_calls += 1
            raise RuntimeError("This task group is not active")

    closed_tg = ClosedTaskGroup()

    results = [_make_result(99, doc_type="note")]
    client = SimpleNamespace(username="alice")

    # Must NOT raise even though start_soon raises RuntimeError.
    kept, dropped_count = await verify_search_results(
        client, results, eviction_task_group=closed_tg
    )

    assert kept == []
    assert dropped_count == 1
    assert closed_tg.start_soon_calls == 1
    # Inline fallback must NOT run when a (closed) task group was provided —
    # the guard is fire-and-forget, eviction is dropped on the floor.
    spy_evict.assert_not_awaited()


@pytest.mark.unit
async def test_verify_search_results_no_eviction_when_disabled(mocker):
    spy_evict = mocker.AsyncMock()
    mocker.patch.object(verification, "delete_document_points", spy_evict)

    note_verifier = mocker.AsyncMock(return_value=set())  # all inaccessible
    mocker.patch.dict(verification._VERIFIERS, {"note": note_verifier}, clear=False)

    results = [_make_result(7, doc_type="note")]
    client = SimpleNamespace(username="alice")

    kept, dropped_count = await verify_search_results(
        client, results, evict_on_missing=False
    )

    assert kept == []
    assert dropped_count == 1
    spy_evict.assert_not_awaited()


@pytest.mark.unit
async def test_verify_search_results_unknown_doc_type_keeps_own_only(mocker):
    """No verifier registered for doc_type → keep only the caller's own."""
    spy_evict = mocker.AsyncMock()
    mocker.patch.object(verification, "delete_document_points", spy_evict)
    # Ensure no verifier for "calendar"
    mocker.patch.dict(
        verification._VERIFIERS,
        {k: v for k, v in verification._VERIFIERS.items() if k != "calendar"},
        clear=True,
    )

    results = [
        _make_result(1, doc_type="calendar", user_id="alice"),
        _make_result(2, doc_type="calendar", user_id="bob"),
    ]
    client = SimpleNamespace(username="alice")

    kept, dropped_count = await verify_search_results(client, results)

    assert [r.id for r in kept] == ["1"]
    assert dropped_count == 0
    spy_evict.assert_not_awaited()


@pytest.mark.unit
async def test_verify_search_results_verifier_blowup_keeps_own_only(mocker):
    """A verifier crash keeps the caller's results and withholds the rest."""
    spy_evict = mocker.AsyncMock()
    mocker.patch.object(verification, "delete_document_points", spy_evict)
    note_verifier = mocker.AsyncMock(side_effect=RuntimeError("qdrant down"))
    mocker.patch.dict(verification._VERIFIERS, {"note": note_verifier}, clear=False)

    results = [
        _make_result(1, user_id="alice", owner_id="alice"),
        # Alice's document, first indexed by a user she shared it with.
        _make_result(2, user_id="bob", owner_id="alice"),
        _make_result(3, user_id="bob", owner_id="bob"),
        _make_result(4),  # owner unknown
    ]
    client = SimpleNamespace(username="alice")

    kept, dropped_count = await verify_search_results(client, results)

    assert [r.id for r in kept] == ["1", "2"]
    assert dropped_count == 0
    spy_evict.assert_not_awaited()


_DOC_METADATA = {
    "deck_card": {"board_id": 1, "stack_id": 2},
    "mail_message": {"mailbox_id": 10},
    "collective_page": {"collective_id": 5},
}


@pytest.mark.unit
@pytest.mark.parametrize("doc_type", sorted(get_supported_doc_types()))
@pytest.mark.parametrize(
    "error", [_http_error(503), _http_error(401), RuntimeError("connection reset")]
)
async def test_backend_error_withholds_other_users_documents(mocker, doc_type, error):
    """Nextcloud failing must not expose a candidate from another user's corpus,
    nor evict it. Covers every registered verifier."""
    spy_evict = mocker.AsyncMock()
    mocker.patch.object(verification, "delete_document_points", spy_evict)
    failing = mocker.AsyncMock(side_effect=error)
    client = SimpleNamespace(
        username="alice",
        notes=SimpleNamespace(get_note=failing),
        deck=SimpleNamespace(get_card=failing),
        news=SimpleNamespace(get_items=failing),
        collectives=SimpleNamespace(get_pages=failing),
        mail=SimpleNamespace(list_messages=failing),
        webdav=SimpleNamespace(
            get_tag_by_name=failing,
            get_files_by_tag=failing,
            find_files_by_ids=failing,
        ),
    )
    metadata = _DOC_METADATA.get(doc_type)
    results = [
        _make_result(1, doc_type, metadata=metadata, user_id="alice"),
        _make_result(2, doc_type, metadata=metadata, user_id="bob", owner_id="bob"),
    ]

    kept, dropped_count = await verify_search_results(client, results)

    assert failing.await_count >= 1
    assert [r.id for r in kept] == ["1"]
    assert dropped_count == 0
    spy_evict.assert_not_awaited()


@pytest.mark.unit
async def test_shared_note_files_check_error_withholds_other_users_note(mocker):
    """Notes API 404, then the Files fallback fails: still unverified."""
    spy_evict = mocker.AsyncMock()
    mocker.patch.object(verification, "delete_document_points", spy_evict)
    client = SimpleNamespace(
        username="alice",
        notes=SimpleNamespace(get_note=mocker.AsyncMock(side_effect=_http_error(404))),
        webdav=SimpleNamespace(
            file_accessible_by_id=mocker.AsyncMock(side_effect=_http_error(503))
        ),
    )
    results = [_make_result(1, user_id="alice"), _make_result(2, user_id="bob")]

    kept, _ = await verify_search_results(client, results)

    assert [r.id for r in kept] == ["1"]
    spy_evict.assert_not_awaited()


@pytest.mark.unit
def test_exact_search_fetches_the_ownership_fields():
    """Without them every result looks like someone else's when a check fails."""
    assert {"user_id", "owner_id"} <= set(exact._PAYLOAD)


@pytest.mark.unit
def test_search_result_carries_the_ownership_fields():
    point = ScoredPoint(
        id=1,
        version=1,
        score=0.5,
        payload={"doc_id": "7", "user_id": "bob", "owner_id": "carol"},
    )
    result = build_search_result_from_point(point)
    assert result is not None
    assert (result.user_id, result.owner_id) == ("bob", "carol")


@pytest.mark.unit
async def test_verify_search_results_preserves_order(mocker):
    """Order of original results must be preserved after filtering."""
    note_verifier = mocker.AsyncMock(return_value={"1", "3"})
    mocker.patch.dict(verification._VERIFIERS, {"note": note_verifier}, clear=False)
    mocker.patch.object(verification, "delete_document_points", mocker.AsyncMock())

    results = [
        _make_result(1, doc_type="note", score=0.9),
        _make_result(2, doc_type="note", score=0.8),
        _make_result(3, doc_type="note", score=0.7),
    ]
    client = SimpleNamespace(username="alice")

    kept, dropped_count = await verify_search_results(client, results)

    assert [r.id for r in kept] == ["1", "3"]
    assert dropped_count == 1


@pytest.mark.unit
async def test_verify_search_results_eviction_failure_does_not_propagate(mocker):
    """Eviction failures are logged, never raised — must not break search."""
    mocker.patch.object(
        verification,
        "delete_document_points",
        mocker.AsyncMock(side_effect=RuntimeError("qdrant down")),
    )
    note_verifier = mocker.AsyncMock(return_value=set())
    mocker.patch.dict(verification._VERIFIERS, {"note": note_verifier}, clear=False)

    client = SimpleNamespace(username="alice")
    # Should NOT raise
    kept, dropped_count = await verify_search_results(
        client, [_make_result(1, doc_type="note")]
    )
    assert kept == []
    assert dropped_count == 1


@pytest.mark.unit
async def test_verify_search_results_dispatches_per_doc_type_concurrently(mocker):
    """Mixed doc_types must be routed to their respective verifiers."""
    note_verifier = mocker.AsyncMock(return_value={"1"})
    file_verifier = mocker.AsyncMock(return_value={"500"})
    mocker.patch.dict(
        verification._VERIFIERS,
        {"note": note_verifier, "file": file_verifier},
        clear=False,
    )
    mocker.patch.object(verification, "delete_document_points", mocker.AsyncMock())

    results = [
        _make_result(1, doc_type="note"),
        _make_result(500, doc_type="file", metadata={"path": "a.txt"}),
        _make_result(999, doc_type="file", metadata={"path": "b.txt"}),  # to be dropped
    ]
    client = SimpleNamespace(username="alice")

    kept, dropped_count = await verify_search_results(client, results)

    assert {(r.id, r.doc_type) for r in kept} == {("1", "note"), ("500", "file")}
    assert dropped_count == 1
    note_verifier.assert_awaited_once()
    file_verifier.assert_awaited_once()


@pytest.mark.unit
async def test_verify_search_results_passes_semaphore_to_verifier(mocker):
    """The dispatcher must construct a Semaphore and pass it to verifiers."""
    captured: dict[str, anyio.Semaphore] = {}

    async def verifier(client, results, semaphore):
        captured["sem"] = semaphore
        return {r.id for r in results}

    mocker.patch.dict(verification._VERIFIERS, {"note": verifier}, clear=False)
    mocker.patch.object(verification, "delete_document_points", mocker.AsyncMock())

    client = SimpleNamespace(username="alice")
    await verify_search_results(client, [_make_result(1)], max_concurrent=5)

    assert isinstance(captured["sem"], anyio.Semaphore)


class _Peak:
    """An async call that records how many of it ran at once."""

    def __init__(self, result=None) -> None:
        self.running = self.peak = self.calls = 0
        self.result = result

    async def __call__(self, *_a, **_k):
        self.calls += 1
        self.running += 1
        self.peak = max(self.peak, self.running)
        await anyio.sleep(0.01)
        self.running -= 1
        return self.result


@pytest.mark.unit
@pytest.mark.parametrize("background", [False, True])
@pytest.mark.parametrize("all_readers", [False, True])
async def test_evictions_stay_within_max_concurrent(mocker, background, all_readers):
    async def drop_all(client, results, semaphore, *, outcome=None):
        if all_readers:
            outcome.denied.update(r.id for r in results)
        return set()

    evict = _Peak()
    if all_readers:
        doc_type = "collective_page"
        mocker.patch.object(verification, "_verify_collective_pages", drop_all)
        mocker.patch.object(verification, "evict_document_for_all_readers", evict)
    else:
        doc_type = "note"
        mocker.patch.object(verification, "delete_document_points", evict)
    mocker.patch.dict(verification._VERIFIERS, {doc_type: drop_all})
    results = [_make_result(i, doc_type=doc_type) for i in range(1, 9)]

    async with anyio.create_task_group() as tg:
        kept, dropped = await verify_search_results(
            SimpleNamespace(username="alice"),
            results,
            max_concurrent=2,
            eviction_task_group=tg if background else None,
        )
        # In the background, the response does not wait for the evictions.
        assert evict.calls == (0 if background else 8)

    assert (kept, dropped) == ([], 8)
    assert (evict.calls, evict.peak) == (8, 2)


@pytest.mark.unit
async def test_collective_tag_lists_are_fetched_within_the_semaphore(mocker):
    policy = SimpleNamespace(permits_page=lambda path, names: "no-ai" not in names)
    mocker.patch.object(
        verification, "collective_page_policy", AsyncMock(return_value=policy)
    )
    get_tags = _Peak([{"id": 7, "name": "ok"}])
    client = SimpleNamespace(
        username="alice",
        collectives=SimpleNamespace(
            get_pages=AsyncMock(side_effect=lambda c: [page(c, "Page", [7])]),
            get_tags=get_tags,
        ),
    )
    results = [
        _make_result(c, doc_type="collective_page", metadata={"collective_id": c})
        for c in range(1, 9)
    ]

    accessible = await verification._verify_collective_pages(client, results, _sem(2))

    assert accessible == {r.id for r in results}
    assert (get_tags.calls, get_tags.peak) == (8, 2)


# ---------------------------------------------------------------------------
# ADR-033 Phase 2 — per-user display-path override
# ---------------------------------------------------------------------------


class _StubPathStore:
    """Stands in for DocumentPathStore; returns a fixed {doc_id: path} map."""

    def __init__(self, paths: dict) -> None:
        self._paths = paths

    async def get_paths_for_user(self, user_id, doc_type, doc_ids):
        return self._paths


def _patch_store(mocker, stub_or_exc) -> None:
    target = "nextcloud_mcp_server.vector.document_path_store.DocumentPathStore.shared"
    if isinstance(stub_or_exc, Exception):
        mocker.patch(target, new=AsyncMock(side_effect=stub_or_exc))
    else:
        mocker.patch(target, new=AsyncMock(return_value=stub_or_exc))


async def test_apply_display_paths_overrides_file_with_user_path(mocker):
    # A shared file whose Qdrant scalar carries the OWNER's path; the reader gets
    # their own mount path substituted.
    r_file = _make_result(1, "file", metadata={"path": "/alice/doc.pdf"})
    r_file.title = "doc.pdf"
    r_note = _make_result(2, "note", metadata={"foo": "bar"})
    _patch_store(mocker, _StubPathStore({"1": "/bob/alice/doc.pdf"}))

    await verification._apply_user_display_paths("bob", [r_file, r_note])

    assert r_file.metadata["path"] == "/bob/alice/doc.pdf"
    assert r_file.title == "doc.pdf"  # basename recomputed from the reader's path
    # Non-file results are untouched.
    assert r_note.metadata == {"foo": "bar"}


async def test_apply_display_paths_keeps_scalar_when_no_row(mocker):
    r_file = _make_result(1, "file", metadata={"path": "/alice/doc.pdf"})
    _patch_store(mocker, _StubPathStore({}))  # no per-user row for this file

    await verification._apply_user_display_paths("bob", [r_file])

    assert r_file.metadata["path"] == "/alice/doc.pdf"  # unchanged fallback


async def test_apply_display_paths_best_effort_on_store_error(mocker):
    r_file = _make_result(1, "file", metadata={"path": "/alice/doc.pdf"})
    _patch_store(mocker, RuntimeError("db down"))

    # Must not raise — display-only override degrades to the stored scalar.
    await verification._apply_user_display_paths("bob", [r_file])

    assert r_file.metadata["path"] == "/alice/doc.pdf"


async def test_apply_display_paths_noop_without_file_results(mocker):
    # No file results -> the store is never consulted.
    shared = mocker.patch(
        "nextcloud_mcp_server.vector.document_path_store.DocumentPathStore.shared",
        new=AsyncMock(),
    )
    await verification._apply_user_display_paths("bob", [_make_result(1, "note")])
    shared.assert_not_awaited()


@pytest.mark.unit
async def test_verify_mail_applies_the_same_filter_the_scanner_indexed(mocker):
    """The verifier must use the scanner's window, filter included.

    Listing unfiltered here would be a *narrower* window for old tagged mail —
    it would drop and hard-evict messages the scanner legitimately indexed.
    """
    mocker.patch.object(
        verification, "mail_index_filter", new=AsyncMock(return_value="tags:7")
    )
    list_messages = mocker.AsyncMock(return_value=[{"databaseId": 10}])
    client = SimpleNamespace(
        mail=SimpleNamespace(list_messages=list_messages), username="alice"
    )

    result = await _verify_mail_messages(client, [_mail_result(10)], _sem())

    assert result == {"10"}
    list_messages.assert_awaited_once_with(
        10, limit=MAIL_SCAN_MAX_PER_MAILBOX, search_filter="tags:7", view="singleton"
    )


@pytest.mark.unit
async def test_verify_mail_keeps_results_when_the_filter_cannot_resolve(mocker):
    """Fail-open on resolution failure — and crucially, don't list unfiltered."""
    mocker.patch.object(
        verification,
        "mail_index_filter",
        new=AsyncMock(side_effect=RuntimeError("tags endpoint down")),
    )
    list_messages = mocker.AsyncMock(return_value=[])
    client = SimpleNamespace(
        mail=SimpleNamespace(list_messages=list_messages), username="alice"
    )

    result = await _verify_mail_messages(
        client, [_mail_result(10), _mail_result(20)], _sem()
    )

    assert result == {"10", "20"}
    list_messages.assert_not_awaited()
