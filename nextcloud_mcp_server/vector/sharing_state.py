"""Tenant-wide content dedup + observed-access ACL state for the vector index.

A file shared across users (directly, or via a group folder shared to a group)
has one Nextcloud ``fileid`` and one ``etag`` for everyone, and chunk point IDs
are user-agnostic (``uuid5(tenant_id, doc_id, chunk_index)`` — see
``vector/payload_keys.py``). So two users indexing the same file produce the
*same* points. The per-user freshness gate (filtered by ``user_id``) nonetheless
made them re-parse + re-embed the identical content on every scan (note 386945,
finding #5). This module lets the pipeline detect "already indexed by someone in
this tenant" and skip the expensive work.

Visibility is handled by an *observed-access* model rather than push-enumeration
of share/group-folder grants (which the server cannot read without admin creds —
group membership and the GroupFolders API are admin-only, and WebDAV PROPFIND
carries no ACL). The per-user scanner crawl is itself the access oracle: a tagged
file appears in a user's ``find_files_by_tag`` REPORT **iff** that user can read
it. So each point carries ``acl_principals`` — the set of ``user:<uid>`` whose
scanner has observed (hence can access) the file. The search filter ORs a
``MatchAny(acl_principals, ["user:<me>"])`` branch, and ``_verify_files`` (the
verify-on-read gate) re-checks each result against the user's tagged REPORT, so
an over-broad principal match can never leak content.

All point IDs are user-agnostic, so deletion must *release one user* (drop their
principal) and only remove the points when the principal set empties — otherwise
one user untagging a shared file would evict it for everyone still reading it.
"""

from __future__ import annotations

import logging
import time
from typing import TYPE_CHECKING, Any

from qdrant_client.models import FieldCondition, Filter, MatchValue

if TYPE_CHECKING:
    from nextcloud_mcp_server.vector.folder_ancestors import FileIdResolver
    from nextcloud_mcp_server.vector.scan_snapshot import IndexSnapshot

from nextcloud_mcp_server.config import get_settings
from nextcloud_mcp_server.vector import payload_keys
from nextcloud_mcp_server.vector.collection_metadata import build_embedding_identity
from nextcloud_mcp_server.vector.placeholder import get_placeholder_filter
from nextcloud_mcp_server.vector.qdrant_client import get_qdrant_client

logger = logging.getLogger(__name__)

ACL_PRINCIPALS_KEY = "acl_principals"


def user_principal(user_id: str) -> str:
    """The ``acl_principals`` entry representing a single user's read access."""
    return f"user:{user_id}"


def file_title_from_path(file_path: str) -> str:
    """Human-facing title for an indexed file: its Nextcloud filename.

    We deliberately favour the filename over any embedded document title (e.g. a
    PDF's ``/Title`` metadata), which frequently disagrees with how the user
    named the file in Nextcloud and is confusing in the search/viz UI.
    """
    return file_path.rstrip("/").rsplit("/", 1)[-1] or file_path


def _document_filter(doc_id: str, doc_type: str, *, real_only: bool) -> Filter:
    """Match every chunk of one document; optionally exclude placeholder points."""
    must: list = [
        FieldCondition(key="doc_id", match=MatchValue(value=doc_id)),
        FieldCondition(key="doc_type", match=MatchValue(value=doc_type)),
    ]
    if real_only:
        must.append(get_placeholder_filter())
    return Filter(must=must)


async def find_indexed_content(
    doc_id: str,
    doc_type: str,
    etag: str,
    embedding_identity: str,
    index_mode: str = payload_keys.INDEX_MODE_HYBRID,
    image_identity: str | None = None,
    snapshot: IndexSnapshot | None = None,
) -> dict | None:
    """Return a real point's payload if this exact content is already indexed.

    Looks tenant-wide (no ``user_id`` filter) for a non-placeholder point with
    the given ``doc_id``/``doc_type``/``etag``. The match is gated on
    ``embedding_identity`` in Python (not the Qdrant filter, to avoid requiring an
    index on that field): since point IDs are model-agnostic, a model switch
    overwrites the same points, so all live points for a doc share one identity —
    a mismatch means the existing vectors were produced by a different model and
    must be re-embedded, so we report "not indexed".

    ``index_mode`` applies the monotonic keyword→hybrid rule so a mixed collection
    never re-embeds in a loop: a **hybrid** claim against an existing **keyword**
    (sparse-only) point reports "not indexed" so the doc is reprocessed and gains
    a dense vector (upgrade); a **keyword** claim against an existing **hybrid**
    point is a hit (hybrid ⊇ keyword — never downgrade/strip the dense vector
    while any user holds the hybrid tag). Same-mode is a hit as before.

    ``image_identity`` (ADR-042 §3) is the image model the document's points
    must carry, or None when the document takes no part in that rule. Every
    point of an in-scope document carries it, written or skipped, so whichever
    matching point the ``limit=1`` lookup below returns can be compared.

    ``snapshot`` (local mode, GH #1941) answers the lookup from the scanner's
    one-pass read instead of a per-document scroll.

    Returns the payload dict (including ``acl_principals``) on a hit, else None.
    """
    if not etag:
        return None
    if snapshot is not None and snapshot.answers(doc_type):
        found = snapshot.real_by_etag.get((doc_id, etag))
    else:
        qdrant_client = await get_qdrant_client()
        settings = get_settings()
        points, _ = await qdrant_client.scroll(
            collection_name=settings.get_collection_name(),
            scroll_filter=Filter(
                must=[
                    FieldCondition(key="doc_id", match=MatchValue(value=doc_id)),
                    FieldCondition(key="doc_type", match=MatchValue(value=doc_type)),
                    FieldCondition(key="etag", match=MatchValue(value=etag)),
                    get_placeholder_filter(),
                ]
            ),
            limit=1,
            with_payload=True,
            with_vectors=False,
        )
        found = (points[0].payload or {}) if points else None
    if found is None:
        return None
    payload = dict(found)
    if payload.get(payload_keys.EMBEDDING_IDENTITY) != embedding_identity:
        # Existing vectors were produced by a different embedding model — a
        # re-embed is required, so this content is not reusable as-is.
        return None
    if (
        image_identity is not None
        and payload.get(payload_keys.IMAGE_EMBEDDING_IDENTITY) != image_identity
    ):
        # No image point yet (feature just enabled) or one from another image
        # model: re-embed once.
        return None
    # Monotonic keyword→hybrid upgrade: a hybrid claim cannot reuse sparse-only
    # keyword points (they lack the dense vector), so force a reprocess. Every
    # other combination reuses the existing points (same mode, or a keyword claim
    # against hybrid points — hybrid satisfies keyword). Existing points written
    # before INDEX_MODE existed have no key; treat them as hybrid (the prior
    # dense+sparse default) so a hybrid claim still dedups against them.
    existing_mode = payload.get(payload_keys.INDEX_MODE, payload_keys.INDEX_MODE_HYBRID)
    if (
        index_mode == payload_keys.INDEX_MODE_HYBRID
        and existing_mode == payload_keys.INDEX_MODE_KEYWORD
    ):
        return None
    return payload


async def existing_principals(doc_id: str, doc_type: str) -> list[str]:
    """Return the ``acl_principals`` already recorded for a document (or []).

    Used when re-indexing after a content change (etag differs, so the dedup
    race-guard misses and the points are overwritten): seeding the new points
    with the prior principal set preserves visibility for readers who had
    already claimed the file, instead of resetting it to just the indexer.
    """
    qdrant_client = await get_qdrant_client()
    settings = get_settings()
    points, _ = await qdrant_client.scroll(
        collection_name=settings.get_collection_name(),
        scroll_filter=_document_filter(doc_id, doc_type, real_only=True),
        limit=1,
        with_payload=True,
        with_vectors=False,
    )
    if not points:
        return []
    return _recorded_readers(dict(points[0].payload or {}))


def _recorded_readers(payload: dict) -> list[str]:
    """The readers a real point records: its ``acl_principals``.

    Points written before ``acl_principals`` existed carry only the indexer's
    ``user_id``; that user is their one reader, so a re-index or a claim keeps
    them instead of silently dropping them from the set.
    """
    principals = list(payload.get(ACL_PRINCIPALS_KEY) or [])
    if not principals and payload.get("user_id"):
        principals = [user_principal(str(payload["user_id"]))]
    return principals


# Text doc types whose ids are instance-global AND can be visible to more than
# one user: a Deck card on a shared board, a note in a shared folder mounted
# inside a user's Notes folder (its id is the Nextcloud fileid), a Collectives
# page (also a fileid, readable by every member of the collective). Their chunk and
# placeholder point ids are user-agnostic, so they take the tenant-wide version
# check below instead of the per-user one. News items and mail messages are not
# listed: their ids are per-user database rows (each user's feed subscription
# and mail account stores its own copy), so two users never share one.
SHARED_TEXT_DOC_TYPES = frozenset({"deck_card", "note", "collective_page"})

# Outcomes of ``claim_shared_version``.
VERSION_CLAIMED = "claimed"
VERSION_IN_FLIGHT = "in_flight"
VERSION_NEEDS_INDEX = "needs_index"


async def _shared_document_state(
    doc_id: str, doc_type: str
) -> tuple[dict | None, dict | None]:
    """Tenant-wide ``(real point payload, placeholder payload)`` for a document.

    No ``user_id`` filter: the points are shared by every reader, so whoever
    indexed or queued the document last is irrelevant to whether it is current.
    """
    qdrant_client = await get_qdrant_client()
    collection = get_settings().get_collection_name()
    real_points, _ = await qdrant_client.scroll(
        collection_name=collection,
        scroll_filter=_document_filter(doc_id, doc_type, real_only=True),
        limit=1,
        with_payload=True,
        with_vectors=False,
    )
    placeholder_points, _ = await qdrant_client.scroll(
        collection_name=collection,
        scroll_filter=Filter(
            must=[
                FieldCondition(key="doc_id", match=MatchValue(value=doc_id)),
                FieldCondition(key="doc_type", match=MatchValue(value=doc_type)),
                FieldCondition(key="is_placeholder", match=MatchValue(value=True)),
            ]
        ),
        limit=1,
        with_payload=True,
        with_vectors=False,
    )
    real = dict(real_points[0].payload or {}) if real_points else None
    placeholder = (
        dict(placeholder_points[0].payload or {}) if placeholder_points else None
    )
    return real, placeholder


# Upper bound on the chunks read to confirm a document's text is complete. A
# Deck card or note longer than this is re-embedded on every lastModified bump,
# which is the behaviour before content hashes existed.
_MAX_CHUNKS_CHECKED = 256


async def _text_unchanged(doc_id: str, doc_type: str, content_hash: str) -> bool:
    """Whether every chunk of the document was embedded from ``content_hash``.

    One real point carrying the hash is not enough: an index run that failed
    between upsert batches, or a prune that did not finish, leaves chunks of
    another version (or gaps) beside it. The document counts as unchanged only
    when chunk indexes ``0..total_chunks-1`` are all present, each with this
    hash and the current embedding model, and nothing else is. Filters only on
    indexed fields; the comparison runs here. Any lookup error counts as
    "changed", so the document is embedded again.
    """
    try:
        qdrant_client = await get_qdrant_client()
        points, next_offset = await qdrant_client.scroll(
            collection_name=get_settings().get_collection_name(),
            scroll_filter=_document_filter(doc_id, doc_type, real_only=True),
            limit=_MAX_CHUNKS_CHECKED,
            with_payload=[
                payload_keys.CONTENT_HASH,
                payload_keys.EMBEDDING_IDENTITY,
                "chunk_index",
                "total_chunks",
            ],
            with_vectors=False,
        )
    except Exception as exc:  # noqa: BLE001 — degrade to "embed it again"
        logger.warning(
            "Chunk lookup failed for %s_%s (%s); embedding it again",
            doc_type,
            doc_id,
            exc,
            exc_info=True,
        )
        return False
    if next_offset is not None:
        logger.debug(
            "%s_%s has more than %d chunks; embedding it again",
            doc_type,
            doc_id,
            _MAX_CHUNKS_CHECKED,
        )
        return False
    if not points:
        return False
    identity = build_embedding_identity(get_settings())
    payloads = [dict(p.payload or {}) for p in points]
    total = payloads[0].get("total_chunks")
    return (
        isinstance(total, int)
        and all(
            p.get(payload_keys.CONTENT_HASH) == content_hash
            and p.get(payload_keys.EMBEDDING_IDENTITY) == identity
            and p.get("total_chunks") == total
            for p in payloads
        )
        and sorted(p.get("chunk_index", -1) for p in payloads) == list(range(total))
    )


async def _refresh_claimed(
    doc_id: str,
    doc_type: str,
    user_id: str,
    real: dict,
    refresh: dict[str, Any],
    modified_at: int | None,
) -> None:
    """Bring a claimed document's payload up to date without embedding it.

    Writes, in one ``set_payload`` on every real chunk, the ``refresh`` fields
    that differ from the stored payload, ``modified_at`` when given, and
    ``user_id``'s principal when it is missing. Writes nothing in the steady
    state. A failure is logged and left to the next scan, which retries.
    """
    update = {k: v for k, v in refresh.items() if real.get(k) != v}
    if modified_at is not None:
        update["modified_at"] = modified_at
    # Read-modify-write, as add_principal did before: two readers claiming at
    # the same moment can drop one principal, which that reader's next scan
    # adds back.
    readers = _recorded_readers(real)
    if user_principal(user_id) not in readers:
        update[ACL_PRINCIPALS_KEY] = sorted(set(readers) | {user_principal(user_id)})
    if not update:
        return
    try:
        qdrant_client = await get_qdrant_client()
        await qdrant_client.set_payload(
            collection_name=get_settings().get_collection_name(),
            payload=update,
            points=_document_filter(doc_id, doc_type, real_only=True),
            wait=True,
        )
    except Exception as exc:  # noqa: BLE001 — non-fatal; next scan retries
        logger.warning(
            "Failed to update %s on %s_%s for user:%s (%s); the next scan retries",
            sorted(update),
            doc_type,
            doc_id,
            user_id,
            exc,
            exc_info=True,
        )
        return
    logger.debug(
        "Updated %s on %s_%s without embedding it again",
        sorted(update),
        doc_type,
        doc_id,
    )


async def claim_shared_version(
    doc_id: str,
    doc_type: str,
    user_id: str,
    modified_at: int,
    *,
    stale_after: float | None = None,
    now: float | None = None,
    content_hash: str | None = None,
    refresh: dict[str, Any] | None = None,
) -> str:
    """Tenant-wide freshness check for a shared text document (Deck card, note).

    The per-user check (``query_document_metadata`` filtered on ``user_id``)
    cannot work for these types: their points are user-agnostic, so a reader
    whose scan finds the document indexed under another user's ``user_id``
    re-queued it and took the stamp over, and the other reader then did the
    same — the document was embedded again on every scan.

    ``content_hash`` is the hash of the text the caller would embed
    (``text_content.content_hash``). Moving a Deck card gives every card in the
    target list a new ``lastModified`` with the same text, so a newer
    ``modified_at`` alone does not mean the document changed: when the stored
    points carry this hash on every chunk, the document is claimed and the new
    ``modified_at`` is stored instead of embedding it again. Points written
    before the hash existed carry none and take the ``modified_at`` rule.

    ``refresh`` holds payload fields that can change without the text changing
    (a card's ``board_id``/``stack_id``/``stack_title``/``duedate``). On a claim,
    those that differ from the stored payload are rewritten in place.

    Returns:
        ``VERSION_CLAIMED`` when a real point already covers ``modified_at``
        (or carries ``content_hash`` on every chunk) under the current
        embedding model. ``user_id`` is added to the point's
        ``acl_principals`` (a no-op when already present) so the document
        stays searchable for them without embedding it again.

        ``VERSION_IN_FLIGHT`` when a placeholder for this version (or newer),
        younger than ``stale_after`` seconds, shows someone already queued it.

        ``VERSION_NEEDS_INDEX`` otherwise, including when the lookup fails
        (same fail-open behaviour as the per-user check).

    ``stale_after=None`` ignores placeholders (the processor's race guard
    only claims).
    """
    try:
        real, placeholder = await _shared_document_state(doc_id, doc_type)
    except Exception as exc:  # noqa: BLE001 — degrade to "index it"
        logger.warning(
            "Shared version lookup failed for %s_%s (%s); queuing for indexing",
            doc_type,
            doc_id,
            exc,
        )
        return VERSION_NEEDS_INDEX

    if real is not None and real.get(
        payload_keys.EMBEDDING_IDENTITY
    ) == build_embedding_identity(get_settings()):
        fresh = real.get("modified_at", 0) >= modified_at
        if fresh or (
            content_hash is not None
            and real.get(payload_keys.CONTENT_HASH) == content_hash
            and await _text_unchanged(doc_id, doc_type, content_hash)
        ):
            await _refresh_claimed(
                doc_id,
                doc_type,
                user_id,
                real,
                refresh or {},
                # Same text under a newer lastModified: record the new time so
                # the next scan takes the cheap branch above.
                None if fresh else modified_at,
            )
            return VERSION_CLAIMED

    if (
        stale_after is not None
        and placeholder is not None
        and placeholder.get("modified_at", 0) >= modified_at
    ):
        current = time.time() if now is None else now
        if current - placeholder.get("queued_at", 0) <= stale_after:
            return VERSION_IN_FLIGHT
        logger.debug("Stale placeholder for %s_%s; requeuing", doc_type, doc_id)
    return VERSION_NEEDS_INDEX


async def add_principal(
    doc_id: str,
    doc_type: str,
    user_id: str,
    current_principals: list[str] | None,
) -> bool:
    """Record that ``user_id`` can read this document (observed-access ACL).

    No-op (returns False) when the user's principal is already present — so the
    steady state of a repeat scan writes nothing. Otherwise unions the principal
    onto every real chunk of the document via a single ``set_payload`` and
    returns True. Concurrent adds race to a last-writer-wins union; a dropped
    add is re-applied on the losing user's next scan, and verify-on-read gates
    correctness in the meantime.
    """
    principal = user_principal(user_id)
    existing = current_principals or []
    if principal in existing:
        return False
    new_principals = sorted(set(existing) | {principal})
    qdrant_client = await get_qdrant_client()
    settings = get_settings()
    await qdrant_client.set_payload(
        collection_name=settings.get_collection_name(),
        payload={ACL_PRINCIPALS_KEY: new_principals},
        points=_document_filter(doc_id, doc_type, real_only=True),
        wait=True,
    )
    logger.debug(
        "Granted read principal %s on %s_%s (now %d principal(s))",
        principal,
        doc_type,
        doc_id,
        len(new_principals),
    )
    return True


async def reconcile_document_path(
    doc_id: str,
    doc_type: str,
    stored_path: str | None,
    current_path: str,
    *,
    caller_user_id: str | None = None,
    owner_id: str | None = None,
) -> bool:
    """Refresh ``file_path``/``title`` on a renamed/moved file's existing points.

    A rename in Nextcloud keeps the ``fileid`` (our ``doc_id``) but changes the
    path while leaving content — hence ``etag`` and ``mtime`` — untouched, so
    both the dedup claim and the scanner's freshness gate skip re-embedding and
    the stored payload keeps the OLD path and OLD filename-derived title. This
    rewrites ``file_path`` and the derived ``title`` on every real chunk via a
    single metadata-only ``set_payload`` (no re-fetch, no re-embed).

    Owner-gating (ADR-033 Phase 1): a file visible to more than one user is
    mounted at a *different* path per user, but the deduped point set stores a
    single scalar ``file_path``. Without gating, every reader's scan rewrites the
    scalar to their own mount path, so it flips back and forth once per user per
    pass (write amplification + a non-deterministic path that breaks the
    ``path_prefix`` filter). We therefore pin the scalar to the **indexer of
    record** (``owner_id``): the write is only issued when the caller *is* the
    canonical owner (a genuine owner-side rename), when the stored path is empty
    (legacy/placeholder backfill), or when ``owner_id`` is unknown (legacy points
    predating ``owner_id`` — single-owner, so no thrash to guard against). A
    non-owner reader observing a divergent path is now a no-op; their per-user
    display path is served relationally (ADR-033 Phase 2).

    Returns False (no write attempted) when the path is unchanged/empty or the
    owner-gate suppresses a non-owner's divergent path. When a write is issued it
    returns True; that write is itself a Qdrant-side no-op if no real chunks exist
    yet (e.g. only a placeholder), which the callers tolerate. A legacy point with
    no stored ``file_path`` is treated as changed, backfilling both fields.
    """
    if not current_path or stored_path == current_path:
        return False
    # Owner-gate: suppress a non-owner reader's divergent path so the scalar stays
    # pinned to the owner's path. ``owner_id is None`` (legacy point) and an empty
    # ``stored_path`` (nothing to thrash) fall through to the old always-reconcile
    # behaviour so genuine renames and backfills are never missed.
    if (
        owner_id is not None
        and stored_path
        and caller_user_id is not None
        and caller_user_id != owner_id
    ):
        logger.debug(
            "Skipping path reconcile for %s_%s: caller user:%s is not the owner "
            "(user:%s); keeping owner-pinned path %r (reader path %r served "
            "relationally)",
            doc_type,
            doc_id,
            caller_user_id,
            owner_id,
            stored_path,
            current_path,
        )
        return False
    qdrant_client = await get_qdrant_client()
    settings = get_settings()
    await qdrant_client.set_payload(
        collection_name=settings.get_collection_name(),
        payload={
            "file_path": current_path,
            "title": file_title_from_path(current_path),
        },
        points=_document_filter(doc_id, doc_type, real_only=True),
        wait=True,
    )
    logger.info(
        "Reconciled path for %s_%s after rename/move: %r -> %r",
        doc_type,
        doc_id,
        stored_path,
        current_path,
    )
    return True


async def set_folder_ancestors(
    doc_id: str,
    doc_type: str,
    ancestors: list[str],
) -> None:
    """Write ``folder_ancestors`` on every real chunk of a document.

    A metadata-only ``set_payload`` (no re-fetch, no re-embed), mirroring
    ``reconcile_document_path``. Used by the lazy owner-scoped backfill in
    ``claim_existing_index`` to populate the ADR-033 Phase 3 folder-scope key on
    documents indexed before it shipped.
    """
    qdrant_client = await get_qdrant_client()
    settings = get_settings()
    await qdrant_client.set_payload(
        collection_name=settings.get_collection_name(),
        payload={payload_keys.FOLDER_ANCESTORS: ancestors},
        points=_document_filter(doc_id, doc_type, real_only=True),
        wait=True,
    )


async def claim_existing_index(
    doc_id: str,
    doc_type: str,
    etag: str,
    user_id: str,
    index_mode: str = payload_keys.INDEX_MODE_HYBRID,
    current_path: str | None = None,
    webdav: FileIdResolver | None = None,
    folder_ancestor_cache: dict[str, str | None] | None = None,
    image_identity: str | None = None,
    snapshot: IndexSnapshot | None = None,
) -> bool:
    """Tenant-wide dedup claim: skip reprocessing if content is already indexed.

    Returns True when a non-placeholder point for this exact content (fileid +
    etag + current embedding model) already exists for some user in the tenant —
    in which case ``user_id`` is added to ``acl_principals`` (so the file remains
    searchable for them) and the caller should skip fetch/parse/embed. Returns
    False when nothing reusable exists and the document must be processed.

    When ``current_path`` is given (files), a dedup hit also reconciles a stale
    ``file_path``/``title`` on the existing points: identical content (etag) at a
    new path means the file was renamed/moved, which the dedup would otherwise
    silently skip. Reuses the payload already fetched here, so it adds no extra
    Qdrant round-trip in the steady (unchanged-path) state.

    Fail-safe: a Qdrant error during the lookup degrades to False (process the
    document normally) rather than aborting the scan — the dedup is an
    optimisation, never a correctness gate. A failure to record the principal
    after a confirmed hit is non-fatal (logged, not raised): verify-on-read still
    gates access and the user's next scan re-claims it.
    """
    # Must match what the chunk-point WRITER stamps (processor.py) via the shared
    # helper so the dedup comparison agrees (Deck #509). The identity is the
    # embedding model; the keyword-vs-hybrid mode is applied separately by
    # ``index_mode`` (monotonic keyword→hybrid — see find_indexed_content).
    embedding_identity = build_embedding_identity(get_settings())
    try:
        existing = await find_indexed_content(
            doc_id,
            doc_type,
            etag,
            embedding_identity,
            index_mode,
            image_identity,
            snapshot=snapshot,
        )
    except Exception as exc:  # noqa: BLE001 — degrade to "process normally"
        logger.warning(
            "Dedup lookup failed for %s_%s (%s); processing without dedup",
            doc_type,
            doc_id,
            exc,
        )
        return False
    if existing is None:
        return False
    if current_path:
        try:
            await reconcile_document_path(
                doc_id,
                doc_type,
                existing.get("file_path"),
                current_path,
                caller_user_id=user_id,
                owner_id=existing.get("owner_id"),
            )
        except Exception as exc:  # noqa: BLE001 — non-fatal; retried next scan
            logger.warning(
                "Path reconcile failed for %s_%s (%s); next scan retries",
                doc_type,
                doc_id,
                exc,
            )

    # ADR-033 Phase 3: lazily backfill folder_ancestors on a dedup hit for
    # documents indexed before the key shipped. Owner-scoped and gated on the key
    # being absent, so it (a) runs at most once per document, (b) uses the owner's
    # canonical path (never a reader's mount prefix), keeping the ancestor set
    # user-agnostic and bounded, and (c) reuses the payload already fetched here —
    # no extra scroll, no re-embed. Best-effort: a failure leaves the doc on the
    # file_path MatchText fallback until the next owner scan.
    #
    # The gate treats a stored empty list the same as an absent key, so a
    # root-level file (no ancestor folders -> ancestor_dir_paths returns []) or a
    # doc whose earlier resolution failed re-enters this branch on every owner
    # scan. That is intentional and cheap: for the root-level case
    # resolve_folder_ancestors returns [] immediately with no PROPFIND, and for
    # the resolution-failure case the retry is exactly what lets it self-heal once
    # WebDAV recovers. Distinguishing "resolved-but-empty" from "unresolved" would
    # trade that self-healing for a marginal saving on a no-op.
    if (
        webdav is not None
        and current_path
        and not (existing.get(payload_keys.FOLDER_ANCESTORS) or [])
        and existing.get("owner_id") in (None, user_id)
    ):
        try:
            from nextcloud_mcp_server.vector.folder_ancestors import (  # noqa: PLC0415
                resolve_folder_ancestors,
            )

            ancestors = await resolve_folder_ancestors(
                webdav, current_path, cache=folder_ancestor_cache
            )
            if ancestors:
                await set_folder_ancestors(doc_id, doc_type, ancestors)
                logger.debug(
                    "Backfilled %d folder ancestor(s) for %s_%s",
                    len(ancestors),
                    doc_type,
                    doc_id,
                )
        except Exception as exc:  # noqa: BLE001 — non-fatal; owner's next scan retries
            logger.debug(
                "Folder-ancestor backfill failed for %s_%s (%s); "
                "search uses file_path fallback",
                doc_type,
                doc_id,
                exc,
            )

    try:
        await add_principal(doc_id, doc_type, user_id, existing.get(ACL_PRINCIPALS_KEY))
    except Exception as exc:  # noqa: BLE001 — non-fatal; recovered on next scan
        logger.warning(
            "Failed to grant read principal user:%s on %s_%s (%s); "
            "verify-on-read and the next scan will reconcile",
            user_id,
            doc_type,
            doc_id,
            exc,
        )
    return True


async def release_document_for_user(
    doc_id: str,
    doc_type: str,
    user_id: str,
) -> None:
    """Drop ``user_id``'s access to a document; delete points only when orphaned.

    Replaces a blind per-document delete. Because point IDs are user-agnostic, a
    shared document has one point set referenced by multiple principals; removing
    one user must not evict it for the others. Removes the user's principal and
    deletes the points only once no principal remains.

    Legacy points written before ``acl_principals`` existed have no principal
    set; for those we preserve the original behaviour (delete by
    ``user_id``/``doc_id``/``doc_type``) so a single-owner delete still works.
    """
    qdrant_client = await get_qdrant_client()
    settings = get_settings()
    collection = settings.get_collection_name()

    # ADR-033 Phase 2: drop this reader's per-user display-path row (hygiene). A
    # stale row is harmless — a released doc no longer surfaces to the user, so
    # it is never joined — but cleaning it up keeps the table bounded. Best-effort
    # and lazily imported to avoid a vector→DB import at module load.
    try:
        from nextcloud_mcp_server.vector.document_path_store import (  # noqa: PLC0415
            DocumentPathStore,
        )

        await (await DocumentPathStore.shared()).delete(
            user_id=user_id, doc_id=doc_id, doc_type=doc_type
        )
    except Exception as exc:  # noqa: BLE001 — display-only cleanup; non-fatal
        logger.debug(
            "Per-user path-row cleanup failed for %s_%s user:%s (%s)",
            doc_type,
            doc_id,
            user_id,
            exc,
        )

    points, _ = await qdrant_client.scroll(
        collection_name=collection,
        scroll_filter=_document_filter(doc_id, doc_type, real_only=True),
        limit=1,
        with_payload=True,
        with_vectors=False,
    )
    principals = (
        (dict(points[0].payload or {}).get(ACL_PRINCIPALS_KEY)) if points else None
    )

    if not principals:
        # No real points, or legacy points without a principal set: fall back to
        # the original per-user delete (also clears this user's placeholder).
        await qdrant_client.delete(
            collection_name=collection,
            points_selector=Filter(
                must=[
                    FieldCondition(key="user_id", match=MatchValue(value=user_id)),
                    FieldCondition(key="doc_id", match=MatchValue(value=doc_id)),
                    FieldCondition(key="doc_type", match=MatchValue(value=doc_type)),
                ]
            ),
        )
        return

    remaining = sorted(p for p in principals if p != user_principal(user_id))
    if not remaining:
        # Last reader released — remove every point (real + placeholder).
        await qdrant_client.delete(
            collection_name=collection,
            points_selector=_document_filter(doc_id, doc_type, real_only=False),
        )
        logger.info(
            "Released last principal for %s_%s — document removed from index",
            doc_type,
            doc_id,
        )
    else:
        update: dict = {ACL_PRINCIPALS_KEY: remaining}
        stamped = dict(points[0].payload or {}).get("user_id")
        if doc_type in SHARED_TEXT_DOC_TYPES and stamped == user_id:
            # The leaver is the indexer stamp, which the search filter's
            # ``user_id`` branch matches on its own. Hand the stamp to a reader
            # who remains, so the card or note stops matching the leaver's
            # searches. Files keep theirs: ``owner_id`` pins their path.
            heir = remaining[0].removeprefix("user:")
            update.update({"user_id": heir, "owner_id": heir})
        await qdrant_client.set_payload(
            collection_name=collection,
            payload=update,
            points=_document_filter(doc_id, doc_type, real_only=True),
            wait=True,
        )
        logger.info(
            "Released principal %s for %s_%s — %d reader(s) remain",
            user_principal(user_id),
            doc_type,
            doc_id,
            len(remaining),
        )
