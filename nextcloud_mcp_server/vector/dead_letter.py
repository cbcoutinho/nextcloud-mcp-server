"""Content-addressed dead-letter markers for terminally-failed documents.

A document that fails its terminal extraction tier (a hard parse failure with no
higher tier to escalate to — e.g. the ``structured`` tier timing out while OCR is
disabled) must not be retried forever. The per-user placeholder ``status="failed"``
mark cannot stop the loop on its own: placeholder point IDs are user-agnostic
(``uuid5("file:<doc_id>:placeholder")``) but the scanner's freshness gate filters
by ``user_id``, so for a file visible to *several* users the single shared
placeholder's ``user_id`` is overwritten by whoever scanned last and every other
user's scan sees "no record → re-queue", re-burning the (failing) parse on a loop.

This module records a **durable, content-addressed, user-agnostic** dead-letter
marker instead. One marker point per document (a distinct deterministic ID, kept
separate from the in-flight placeholder), carrying the ``etag`` and an escalation
``tiers_sig`` (see ``document_processors.escalation.escalation_tiers_signature``).
The scanner consults it tenant-wide — for every user — and skips re-queuing while
BOTH still match, so the document is attempted once per content-version and never
loops. A content change (new ``etag``) or a config change that adds an escalation
tier (e.g. enabling OCR — new ``tiers_sig``) makes the marker stale and the
document retryable again.

The same marker point also tracks *non-terminal* failures (GH #1345). A parse
failure at the deepest tier is terminal on its first attempt, but an embedding /
Qdrant / transport failure is transient-until-proven-otherwise: parking a document
on the first one would drop every in-flight document during a backend outage. So
``record_index_failure`` counts **consecutive** such failures per content-version
in the marker's ``attempts`` field and only flips ``dead_letter`` to True once
``VECTOR_SYNC_MAX_INDEX_FAILURES`` is reached. Below that threshold the marker is
a *soft* one: ``dead_letter=False``, invisible to ``is_dead_lettered``, so the
scanner keeps retrying. A successful index (or a delete) clears the marker, which
is what makes the count consecutive rather than cumulative.

The marker carries ``is_placeholder=True`` so the existing search exclusion
(``get_placeholder_filter``) keeps it out of user-facing results with no extra
filter, plus ``dead_letter`` (True once terminal) so the orphan-placeholder sweep
and the scanner can tell it apart from a volatile in-flight placeholder. The sweep
keys off the *presence* of that field, not its value, so a soft marker is not
swept away mid-count.

Mirrors the fail-safe philosophy of ``sharing_state``: a Qdrant error never aborts
ingest — a failed lookup degrades to "process normally", a failed write is logged,
not raised.

TODO(deck-349): a marker for a file that is dead-lettered and *then* deleted from
Nextcloud can be orphaned. The processor's delete path clears it, but the
scanner's grace-period deletion tracking only sees a file via its real indexed
points (filtered by ``user_id``); a dead-lettered file has only this
user-agnostic marker, so its disappearance enqueues no delete task and the marker
is never reached. Not a correctness issue (search excludes ``is_placeholder=True``
and the etag check means a stale marker never blocks new content), but it
accumulates. A dedicated marker sweep or a TTL payload field would close it —
tracked as a follow-up, not done here.
"""

import logging
import time
import uuid
from collections.abc import Sequence
from typing import TYPE_CHECKING, Any

from nextcloud_mcp_server.config import get_settings
from nextcloud_mcp_server.providers import get_provider
from nextcloud_mcp_server.vector import payload_keys
from nextcloud_mcp_server.vector.store import (
    AnyOf,
    ChunkRecord,
    Eq,
    Filter,
    SparseVector,
    all_of,
)
from nextcloud_mcp_server.vector.store.factory import get_vector_store
from nextcloud_mcp_server.vector.store.spans import delete_purpose, step_span

if TYPE_CHECKING:
    from nextcloud_mcp_server.vector.scan_snapshot import IndexSnapshot

logger = logging.getLogger(__name__)

# Payload flag distinguishing a durable dead-letter marker from an in-flight
# placeholder (both carry is_placeholder=True to inherit the search exclusion).
# True only when the failure is TERMINAL; a soft (still-counting) marker sets it
# False, so every existing consumer that filters on ``dead_letter=True`` -- the
# scanner's is_dead_lettered lookup and the dead-lettered-documents gauge --
# keeps counting only genuinely parked documents, with no new payload index.
DEAD_LETTER_KEY = "dead_letter"

# Consecutive-failure counter carried on the marker (GH #1345).
ATTEMPTS_KEY = "attempts"

# Revision of the parse that wrote a terminal marker (Deck #2723). Bumped when a
# parse change can turn an ``error``/``oom`` dead letter into a success: from
# revision 1 every parse runs in a new process (a memory failure no longer
# carries over to the next document) and a MuPDF allocation failure is reported
# as ``oom``. A terminal ``error``/``oom`` marker written by an older parse
# (``parse_rev`` missing or lower) no longer holds, so the scanner tries that
# document once more; the next ``mark_dead_letter`` overwrites the marker in
# place with the current revision, or ``clear_dead_letter`` removes it on
# success. Bumping it re-drives those reasons only: unlike a ``tiers_sig``
# change, it leaves every other dead letter parked.
PARSE_REV_KEY = "parse_rev"
PARSE_REV = 1
# The parse failure reasons a parse revision can fix. Others (``timeout``,
# ``oversize``, ``unsupported_type``, ``worker_died``, index failures, ...) are
# not re-driven by a revision bump.
_PARSE_REV_REASONS = frozenset({"error", "oom"})


def _generate_dead_letter_id(doc_type: str, doc_id: str) -> str:
    """Deterministic, user-agnostic point ID for a document's dead-letter marker.

    Distinct from the in-flight placeholder ID (``…:placeholder``) so the two can
    coexist briefly and never collide; one marker per ``(doc_type, doc_id)``, so
    a re-failure upserts in place rather than accumulating.
    """
    return str(uuid.uuid5(uuid.NAMESPACE_DNS, f"{doc_type}:{doc_id}:deadletter"))


def _dead_letter_filter(doc_id: str, doc_type: str) -> Filter:
    """Match the dead-letter marker for one document (tenant-wide, no user_id).

    Matches only a TERMINAL marker (``dead_letter=True``); a soft counting marker
    is deliberately invisible here so ``is_dead_lettered`` keeps returning False
    while retries are still wanted. Use ``_generate_dead_letter_id`` to reach a
    marker of either kind.

    Includes ``is_placeholder=True`` (redundant with ``dead_letter=True``, which
    nothing else sets) to inherit the search exclusion. Note both fields must be
    payload-indexed: Qdrant strict mode requires an index for *every* condition
    in a filter, so ``dead_letter`` carries its own index (registered in
    ``qdrant_client._PAYLOAD_INDEX_FIELDS``) — without it this scroll 400s and
    ``is_dead_lettered`` fail-opens, re-queuing the document forever.
    """
    return all_of(
        Eq("doc_id", doc_id),
        Eq("doc_type", doc_type),
        Eq("is_placeholder", True),
        Eq(DEAD_LETTER_KEY, True),
    )


def dead_letter_selection(doc_id: str, doc_type: str) -> Filter:
    """Match one document's marker of EITHER kind, terminal or soft counting
    (unlike ``_dead_letter_filter``). Only markers carry ``dead_letter``, so
    the document's placeholders and chunks, and other documents' rows, never
    match. Used in a combined cleanup delete (ADR-047 §8), where the marker
    goes in the same commit as the placeholder and the stale chunks."""
    return all_of(
        Eq("doc_id", doc_id),
        Eq("doc_type", doc_type),
        Eq("is_placeholder", True),
        AnyOf(DEAD_LETTER_KEY, (True, False)),
    )


async def _upsert_marker(
    doc_id: str,
    doc_type: str,
    etag: str,
    tiers_sig: str,
    reason: str,
    *,
    terminal: bool,
    attempts: int,
    file_path: str | None,
    image_skipped_reason: str | None = None,
    parse_rev: int | None = None,
) -> None:
    """Write the (soft or terminal) marker point. Fail-safe: never raises."""
    try:
        store = await get_vector_store()
        # Match the collection's dense slot, which is always sized from the
        # embedding provider (mirrors placeholder.py / collection creation).
        dimension = get_provider().get_dimension()

        payload: dict[str, Any] = {
            "doc_id": doc_id,
            "doc_type": doc_type,
            "is_placeholder": True,
            DEAD_LETTER_KEY: terminal,
            ATTEMPTS_KEY: attempts,
            "etag": etag,
            "tiers_sig": tiers_sig,
            "reason": reason,
            "failed_at": int(time.time()),
        }
        if doc_type == "file" and file_path:
            payload["file_path"] = file_path
        if image_skipped_reason is not None:
            payload[payload_keys.IMAGE_SKIPPED_REASON] = image_skipped_reason
        if parse_rev is not None:
            payload[PARSE_REV_KEY] = parse_rev

        marker = ChunkRecord(
            id=_generate_dead_letter_id(doc_type, doc_id),
            payload=payload,
            dense=(0.0,) * dimension,
            sparse=SparseVector((), ()),
        )
        await store.upsert_chunks([marker])
    except Exception as e:
        logger.warning(
            "Failed to write dead-letter marker for %s_%s: %s", doc_type, doc_id, e
        )
        # Don't raise — dead-lettering is best-effort; a miss just retries.


async def mark_dead_letter(
    doc_id: str,
    doc_type: str,
    etag: str,
    tiers_sig: str,
    reason: str,
    *,
    file_path: str | None = None,
    image_skipped_reason: str | None = None,
) -> None:
    """Upsert a durable dead-letter marker for a terminally-failed document.

    Keyed by content (``etag``) + escalation config (``tiers_sig``); the scanner
    skips re-queuing while both match. ``reason`` is the parse failure reason
    (``timeout`` | ``oom`` | ``worker_died`` | ``interrupted`` | ``error``).
    Fail-safe: a Qdrant
    error is logged, not raised — a missed mark just means the document is
    retried (the bounded prior behaviour), never a crash.

    Terminal on the first call: a hard parse failure at the deepest available
    tier defeats a retry by construction. Repeatable *index* failures go through
    :func:`record_index_failure` instead, which parks the document only after a
    threshold. Overwrites any soft marker that path had left behind.
    """
    await _upsert_marker(
        doc_id,
        doc_type,
        etag,
        tiers_sig,
        reason,
        terminal=True,
        attempts=1,
        file_path=file_path,
        image_skipped_reason=image_skipped_reason,
        parse_rev=PARSE_REV,
    )
    logger.info(
        "Dead-lettered %s_%s (reason=%s, etag=%s)",
        doc_type,
        doc_id,
        reason,
        etag,
    )


async def record_index_failure(
    doc_id: str,
    doc_type: str,
    etag: str,
    tiers_sig: str,
    reason: str,
    *,
    file_path: str | None = None,
) -> bool:
    """Count one failed index attempt; dead-letter once the limit is reached.

    The GH #1345 path. Unlike a parse failure, an embed/Qdrant/transport failure
    is assumed transient at first — parking on the first one would drop every
    in-flight document during a backend outage. So the count is kept on the
    marker and the document is parked only at
    ``VECTOR_SYNC_MAX_INDEX_FAILURES``; below that the marker stays soft and the
    scanner keeps re-queuing, exactly as it did before this existed.

    The count is *consecutive*: a successful index or a delete clears the marker
    (``clear_dead_letter``), and a marker whose ``etag``/``tiers_sig`` no longer
    match is treated as a fresh start — new content deserves its own budget
    rather than inheriting the previous version's.

    Returns True when this failure parked the document (so the caller can record
    the dead-letter metric), False while it is still being retried. Fail-safe: a
    Qdrant read error counts the attempt as the first, which at worst delays
    parking — it never parks a document early.

    **A Qdrant outage cannot park anything**, and that is load-bearing rather
    than incidental: the counter lives in the very store whose availability it
    is judging, so while Qdrant is down both the read and the write here fail
    and the count cannot advance. Were it kept anywhere else, an outage longer
    than ``limit × VECTOR_SYNC_SCAN_INTERVAL`` would park every in-flight
    document, and they would stay parked until their etag changed — i.e. never,
    for a static corpus. Pinned by
    ``test_a_qdrant_outage_cannot_park_anything``; do not "fix" the swallowed
    errors into a fallback that keeps counting.

    Note the asymmetry: a *Qdrant* fault self-protects this way, but a sustained
    **embedding-backend** outage does not — Qdrant stays healthy, so the count
    advances normally and documents park after ``limit`` rounds. A failure that
    is genuinely per-document (an oversize payload, a chunk the backend always
    rejects) is exactly what parking is for; a backend-wide outage is not.
    Distinguishing them needs cross-document state this function does not have.

    The read-then-write is deliberately NOT compare-and-swap. Two concurrent
    failures for the same document can both read ``attempts=N`` and both write
    ``N+1``, undercounting by one — and that is reachable in normal operation,
    since a file shared by N users produces N tasks for the same ``doc_id``. The
    write is also last-write-wins on a deterministic point ID, so a straggling
    task holding a stale pre-terminal count can overwrite an already-terminal
    marker back to ``dead_letter=False`` shortly after it parked. Both land in
    the same safe direction — parking is delayed by a round, never triggered
    early — and the straggler's own next round re-parks it. Qdrant offers no
    payload-level CAS to close either with, and trading a lost round for that
    machinery is not worth it.

    Those two are delays. A third hazard was NOT, and is worth naming because it
    is the one that actually bit: the count only accumulates while nothing else
    clears the marker mid-round. ``_index_document`` used to call
    ``clear_dead_letter`` *before* its final Qdrant upsert, so a persistently
    failing upsert deleted its own count every round — ``attempts`` was rewritten
    to 1 forever and the document could never park. The clear now runs only after
    the upsert succeeds. Any future caller of ``clear_dead_letter`` on a path that
    can still fail afterwards reintroduces that bug.
    """
    settings = get_settings()
    limit = settings.vector_sync_max_index_failures

    previous = 0
    try:
        store = await get_vector_store()
        # Fetch by deterministic point ID rather than via ``_dead_letter_filter``:
        # that filter matches terminal markers only, and a lookup by ID needs no
        # payload index at all.
        points = await store.get_chunks([_generate_dead_letter_id(doc_type, doc_id)])
        if points:
            payload = dict(points[0].payload or {})
            if payload.get("etag") == etag and payload.get("tiers_sig") == tiers_sig:
                stored = payload.get(ATTEMPTS_KEY)
                # A marker written before this field existed counts as one prior
                # attempt rather than zero — it only ever recorded a failure.
                previous = stored if isinstance(stored, int) else 1
    except Exception as e:
        logger.warning(
            "Index-failure lookup failed for %s_%s (%s); counting as the first",
            doc_type,
            doc_id,
            e,
        )

    attempts = previous + 1
    terminal = attempts >= limit
    await _upsert_marker(
        doc_id,
        doc_type,
        etag,
        tiers_sig,
        reason,
        terminal=terminal,
        attempts=attempts,
        file_path=file_path,
    )
    if terminal:
        logger.warning(
            "Dead-lettered %s_%s after %s consecutive index failures "
            "(reason=%s, etag=%s); it will not be re-queued until its content or "
            "the escalation-tier set changes",
            doc_type,
            doc_id,
            attempts,
            reason,
            etag,
        )
    else:
        logger.info(
            "Index failure %s/%s for %s_%s (reason=%s); will retry",
            attempts,
            limit,
            doc_type,
            doc_id,
            reason,
        )
    return terminal


async def is_dead_lettered(
    doc_id: str,
    doc_type: str,
    etag: str,
    tiers_sig: str,
    snapshot: "IndexSnapshot | None" = None,
) -> bool:
    """Whether this exact content is currently dead-lettered (skip re-queuing).

    Returns True only when a marker exists for ``(doc_id, doc_type)`` whose stored
    ``etag`` AND ``tiers_sig`` both match the current values — so a content change
    or a new escalation tier (e.g. OCR enabled) makes the document retryable
    again. An empty ``etag`` is never dead-lettered (we cannot content-address it).
    Fail-safe: a Qdrant error degrades to False (process normally), mirroring
    ``sharing_state.claim_existing_index``. ``snapshot`` (local mode, GH #1941)
    answers from the scanner's one-pass read instead of a scroll.
    """
    if not etag:
        return False
    if snapshot is not None and snapshot.answers(doc_type):
        payload = snapshot.dead_letters.get(doc_id)
    else:
        try:
            store = await get_vector_store()
            page = await store.list_chunks(
                _dead_letter_filter(doc_id, doc_type), limit=1
            )
            points = page.chunks
        except Exception as e:
            logger.warning(
                "Dead-letter lookup failed for %s_%s (%s); processing normally",
                doc_type,
                doc_id,
                e,
            )
            return False
        payload = (points[0].payload or {}) if points else None
    if payload is None:
        return False
    if _stale_parse_rev(payload):
        return False
    return payload.get("etag") == etag and payload.get("tiers_sig") == tiers_sig


def _stale_parse_rev(payload: dict[str, Any]) -> bool:
    """Whether a terminal marker predates the current parse (see ``PARSE_REV``).

    Only ``error``/``oom`` markers go stale. Such a marker still sits in Qdrant
    with ``dead_letter=True`` until it is rewritten, so the dead-lettered gauge
    (``metrics_publisher.count_dead_lettered``) keeps counting it until the
    document's retry overwrites or clears it. That lag is accepted: the gauge
    filters on ``dead_letter`` alone, and checking ``parse_rev`` there would need
    a new payload index for a one-off drain.
    """
    if payload.get("reason") not in _PARSE_REV_REASONS:
        return False
    rev = payload.get(PARSE_REV_KEY)
    return not isinstance(rev, int) or rev < PARSE_REV


REDRIVE_BATCH_SIZE = 256
REDRIVE_SAMPLE_SIZE = 20

# Synthetic reason a failed placeholder is counted under: it carries no
# ``reason`` of its own (Deck card #2826).
PLACEHOLDER_FAILED_REASON = "placeholder_failed"


class RedriveError(Exception):
    """A store error interrupted a clear; the counts are what it did before."""

    def __init__(
        self,
        message: str,
        *,
        matched: int,
        deleted: int,
        by_reason: dict[str, dict[str, int]] | None = None,
        dry_run: bool = True,
    ) -> None:
        super().__init__(message)
        self.matched = matched
        self.deleted = deleted
        self.by_reason = by_reason or {}
        self.dry_run = dry_run


def _redrive_matches(
    payload: dict[str, Any],
    *,
    reason: str | None,
    failed_after: int | None,
    failed_before: int | None,
    path_prefix: str | None,
) -> bool:
    """Apply the filters that have no payload index (and so cannot go to Qdrant)."""
    if reason is not None and payload.get("reason") != reason:
        return False
    if failed_after is not None or failed_before is not None:
        failed_at = payload.get("failed_at")
        if not isinstance(failed_at, int) or isinstance(failed_at, bool):
            return False
        if failed_after is not None and failed_at < failed_after:
            return False
        if failed_before is not None and failed_at > failed_before:
            return False
    if path_prefix is not None:
        file_path = payload.get("file_path")
        if not isinstance(file_path, str) or not file_path.startswith(path_prefix):
            return False
    return True


def _failure_reason(payload: dict[str, Any]) -> str | None:
    """The reason a placeholder-flagged point counts under, or None to skip it.

    A terminal marker counts under its own ``reason``; a failed placeholder
    (``status == "failed"`` and no ``dead_letter`` key) under
    :data:`PLACEHOLDER_FAILED_REASON`. A soft marker and a pending or
    processing placeholder are not failure state and return None.
    """
    if DEAD_LETTER_KEY in payload:
        if payload.get(DEAD_LETTER_KEY) is not True:
            return None
        return str(payload.get("reason") or "unknown")
    if payload.get("status") == "failed":
        return PLACEHOLDER_FAILED_REASON
    return None


async def _delete_terminal_markers(store: Any, markers: dict[str, list[Any]]) -> None:
    """Delete terminal markers by doc_id, re-checking ``dead_letter`` at delete.

    Grouped by ``doc_type``. Every field in the filter is indexed, so a marker a
    concurrent failure rewrote to soft after the scroll is left in place.
    """
    for doc_type, doc_ids in markers.items():
        await store.delete_where(
            all_of(
                AnyOf("doc_id", tuple(doc_ids)),
                Eq("doc_type", doc_type),
                Eq("is_placeholder", True),
                Eq(DEAD_LETTER_KEY, True),
            )
        )


async def clear_failed_documents(
    *,
    dry_run: bool = True,
    reasons: Sequence[str] | None = None,
    failed_after: int | None = None,
    failed_before: int | None = None,
    doc_type: str | None = None,
    path_prefix: str | None = None,
    batch_size: int = REDRIVE_BATCH_SIZE,
) -> dict[str, Any]:
    """Clear the failure state matching every given filter (Deck #523, #2826).

    Failure state is two kinds of points, both with ``is_placeholder=True``:

    * a TERMINAL dead-letter marker (``dead_letter=True``), counted under its
      ``reason``. A soft marker is still counting failures and is never touched;
    * a failed placeholder (``status == "failed"``, no ``dead_letter`` key),
      counted under :data:`PLACEHOLDER_FAILED_REASON`. It has no ``failed_at``,
      so a time-window filter never matches one.

    With its failure state gone, the next scan re-queues the document through
    the normal freshness gate. Nothing is enqueued here, and indexed chunks
    (``is_placeholder=False``) are never selected.

    ``reasons`` keeps only failure state whose reason is in the list (None:
    every reason). ``doc_type`` is exact, ``failed_after``/``failed_before``
    inclusive bounds on ``failed_at`` and ``path_prefix`` a prefix of
    ``file_path``. Only indexed fields go to the store filter; ``status`` and
    ``reason`` are checked on each scrolled page.

    Markers are deleted with a filter that re-checks ``dead_letter=True``;
    failed placeholders by id (``status`` has no index, so it cannot be
    re-checked at delete time; the worst case of a race is one more indexing
    attempt). ``delete_where`` reports no count, so ``cleared`` counts every
    matched marker: a marker rewritten to soft in that race survives but is
    still counted. Repeating a call is harmless: a second run finds nothing.

    NOT fail-open: a store error raises :class:`RedriveError` with the counts
    so far, so a partial run is never reported as complete.
    """
    reason_set = frozenset(reasons) if reasons is not None else None
    want_placeholders = reason_set is None or PLACEHOLDER_FAILED_REASON in reason_set
    conditions = [Eq("is_placeholder", True)]
    if not want_placeholders:
        # Only markers can match: let the store narrow to terminal ones.
        conditions.append(Eq(DEAD_LETTER_KEY, True))
    if doc_type is not None:
        conditions.append(Eq("doc_type", doc_type))
    scroll_filter = all_of(*conditions)

    by_reason: dict[str, dict[str, int]] = {}
    matched = 0
    cleared = 0
    sample: list[dict[str, str]] = []
    cursor: Any = None
    try:
        store = await get_vector_store()
        while True:
            page = await store.list_chunks(
                scroll_filter, cursor=cursor, limit=batch_size
            )
            cursor = page.next_cursor
            markers: dict[str, list[Any]] = {}
            placeholder_ids: list[Any] = []
            page_reasons: list[str] = []
            for point in page.chunks:
                payload = dict(point.payload or {})
                if payload.get("is_placeholder") is not True:
                    continue
                reason = _failure_reason(payload)
                if reason is None:
                    continue
                if reason_set is not None and reason not in reason_set:
                    continue
                if not _redrive_matches(
                    payload,
                    reason=None,
                    failed_after=failed_after,
                    failed_before=failed_before,
                    path_prefix=path_prefix,
                ):
                    continue
                if (
                    reason != PLACEHOLDER_FAILED_REASON
                    and payload.get("doc_id") is None
                ):
                    # A marker always carries a doc_id; skip a malformed one
                    # rather than put None into the AnyOf delete filter.
                    continue
                if reason == PLACEHOLDER_FAILED_REASON:
                    placeholder_ids.append(point.id)
                else:
                    markers.setdefault(str(payload.get("doc_type", "")), []).append(
                        payload.get("doc_id")
                    )
                page_reasons.append(reason)
                counts = by_reason.setdefault(reason, {"matched": 0, "cleared": 0})
                counts["matched"] += 1
                matched += 1
                if len(sample) < REDRIVE_SAMPLE_SIZE:
                    sample.append(
                        {
                            "doc_type": str(payload.get("doc_type", "")),
                            "doc_id": str(payload.get("doc_id", "")),
                        }
                    )
            # Deleting this page's points before the next page is safe: the
            # cursor is a point ID in a stable id order, not a position, so
            # removing already-read points does not skip any unread ones.
            if not dry_run and page_reasons:
                if markers:
                    await _delete_terminal_markers(store, markers)
                if placeholder_ids:
                    await store.delete_chunks(placeholder_ids)
                for reason in page_reasons:
                    by_reason[reason]["cleared"] += 1
                cleared += len(page_reasons)
            if cursor is None:
                break
    except Exception as e:
        raise RedriveError(
            f"failure-state clear interrupted after clearing {cleared} record(s): {e}",
            matched=matched,
            deleted=cleared,
            by_reason=by_reason,
            dry_run=dry_run,
        ) from e

    return {
        "dry_run": dry_run,
        "matched": matched,
        "cleared": cleared,
        "by_reason": by_reason,
        "sample": sample,
    }


async def redrive_dead_letters(
    *,
    dry_run: bool = True,
    reason: str | None = None,
    failed_after: int | None = None,
    failed_before: int | None = None,
    doc_type: str | None = None,
    path_prefix: str | None = None,
    batch_size: int = REDRIVE_BATCH_SIZE,
) -> dict[str, Any]:
    """The admin re-drive (Deck #523) on top of :func:`clear_failed_documents`.

    ``reason`` is one reason (None: every reason, failed placeholders
    included; ``placeholder_failed`` selects them). The result keeps #523's
    keys ``{dry_run, matched, deleted, sample}`` and adds ``by_reason``.
    """
    result = await clear_failed_documents(
        dry_run=dry_run,
        reasons=[reason] if reason is not None else None,
        failed_after=failed_after,
        failed_before=failed_before,
        doc_type=doc_type,
        path_prefix=path_prefix,
        batch_size=batch_size,
    )
    return {
        "dry_run": result["dry_run"],
        "matched": result["matched"],
        "deleted": result["cleared"],
        "sample": result["sample"],
        "by_reason": result["by_reason"],
    }


@step_span("clear_dead_letter")
async def clear_dead_letter(doc_id: str, doc_type: str) -> None:
    """Delete a document's dead-letter marker (on successful index / release).

    Clears BOTH kinds — a terminal marker and a soft counting one. Deleting by
    deterministic point ID rather than by ``_dead_letter_filter`` is what makes
    that true (the filter matches ``dead_letter=True`` only); it is also cheaper,
    and needs no payload index. This is what makes ``record_index_failure``'s
    count consecutive: one success resets the budget.

    Idempotent and fail-safe: deleting a non-existent marker is a Qdrant no-op,
    and an error is logged rather than raised so it never breaks the indexing
    path that calls it.
    """
    try:
        store = await get_vector_store()
        with delete_purpose("marker"):
            await store.delete_chunks([_generate_dead_letter_id(doc_type, doc_id)])
        logger.debug("Cleared dead-letter marker for %s_%s", doc_type, doc_id)
    except Exception as e:
        logger.warning(
            "Failed to clear dead-letter marker for %s_%s: %s", doc_type, doc_id, e
        )
