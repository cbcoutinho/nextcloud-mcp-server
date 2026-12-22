"""Parse Nextcloud webhook payloads into DocumentTask objects.

Maps Nextcloud webhook events to vector-sync DocumentTasks. The handler at
``/webhooks/nextcloud`` calls :func:`extract_document_task` and forwards any
non-None result to the same processor send-stream the scanner uses.

Covers the doc types vector sync actually indexes through file events: notes
(markdown under a user's Notes folder), Collectives pages (markdown events
Astrolabe marks with ``event.collective``), tagged files (``doc_type="file"``),
Deck cards, and SystemTag assign/unassign events. Doc types with no index —
calendar objects, Tables rows, Forms submissions — fall through to ``None``;
Astrolabe no longer ships presets that deliver them.

See ADR-010 for the design and ``webhook-testing-findings.md`` for real
captured payloads.
"""

import logging
import re

from nextcloud_client.log_safety import describe_file

from nextcloud_mcp_server.vector.scanner import DocumentTask

logger = logging.getLogger(__name__)

_FILE_EVENT_CREATED = "OCP\\Files\\Events\\Node\\NodeCreatedEvent"
_FILE_EVENT_WRITTEN = "OCP\\Files\\Events\\Node\\NodeWrittenEvent"
_FILE_EVENT_BEFORE_DELETED = "OCP\\Files\\Events\\Node\\BeforeNodeDeletedEvent"
_FILE_EVENT_RENAMED = "OCP\\Files\\Events\\Node\\NodeRenamedEvent"

# Astrolabe's ``collectives_sync`` preset marks an event whose node (or rename
# target) lives on a Collectives mount with ``event.collective.source`` set to
# this literal, and adds ``event.collective.id`` when it can read it.
_COLLECTIVES_MARKER = "collectives"

_DECK_EVENT_CARD_CREATED = "OCA\\Deck\\Event\\CardCreatedEvent"
_DECK_EVENT_CARD_UPDATED = "OCA\\Deck\\Event\\CardUpdatedEvent"
_DECK_EVENT_CARD_DELETED = "OCA\\Deck\\Event\\CardDeletedEvent"
_DECK_EVENT_BOARD_UPDATED = "OCA\\Deck\\Event\\BoardUpdatedEvent"

# System-tag assign/unassign. A single event class covers both directions; the
# payload's ``eventType`` distinguishes them. Webhook-deliverable on NC 32+
# (MapperEvent gained ``getWebhookSerializable()`` in 32.0.0).
_SYSTEMTAG_EVENT_MAPPER = "OCP\\SystemTag\\MapperEvent"

_DECK_CARD_EVENTS = frozenset(
    {
        _DECK_EVENT_CARD_CREATED,
        _DECK_EVENT_CARD_UPDATED,
        _DECK_EVENT_CARD_DELETED,
    }
)

# Matches paths inside any user's Notes folder ending in .md, e.g.
# "/admin/files/Notes/Sub/Note.md" or "/alice/files/Notes/foo.md".
_NOTES_PATH_RE = re.compile(r"^/[^/]+/files/Notes/.+\.md$")

# The webhook payload carries no mime type, so the suffix is the only signal:
# map settings.indexable_mime_types (what scanner._discover_tagged_files
# enqueues) to suffixes. A listed type missing here is still indexed, just by
# the polling scanner instead of on the webhook.
_SUFFIX_BY_MIME = {
    "application/pdf": ".pdf",
    "application/vnd.openxmlformats-officedocument.wordprocessingml.document": ".docx",
    "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet": ".xlsx",
    "application/vnd.openxmlformats-officedocument.presentationml.presentation": ".pptx",
    "application/msword": ".doc",
    "application/vnd.ms-excel": ".xls",
    "application/vnd.ms-outlook": ".msg",
    "application/vnd.ms-powerpoint": ".ppt",
    "application/vnd.oasis.opendocument.text": ".odt",
    "application/vnd.oasis.opendocument.spreadsheet": ".ods",
    "application/vnd.oasis.opendocument.presentation": ".odp",
    # Plain text, Markdown and CSV are deliberately left to the polling
    # scanner: the Text app saves .md files on every few keystrokes, and each
    # write here would queue a tagged-file discovery. The one exception is a
    # Collectives page: an event Astrolabe marks as coming from a Collectives
    # mount becomes a ``collective_page`` task (see _parse_collective_page),
    # and the ingress coalesces a burst of saves to one page into a single
    # task (VECTOR_SYNC_WEBHOOK_COALESCE_SECONDS).
}


def _indexable_suffixes() -> tuple[str, ...]:
    """File suffixes for the currently indexable MIME types."""
    from nextcloud_mcp_server.config import get_settings  # noqa: PLC0415

    return tuple(
        _SUFFIX_BY_MIME[m]
        for m in get_settings().indexable_mime_types
        if m in _SUFFIX_BY_MIME
    )


def extract_document_task(payload: dict) -> DocumentTask | None:
    """Convert a Nextcloud webhook payload into a DocumentTask.

    Returns None for any event we don't (yet) handle, or any event whose
    target isn't a markdown file under a user's Notes folder. Callers should
    treat None as "ignored" — not an error.
    """
    # The payload is user-controlled: anything Nextcloud (or a caller holding the
    # webhook secret) sends. Never raise out of here -- a malformed payload is
    # "ignored", exactly like an unsupported event.
    try:
        event = payload["event"]
        event_class = event["class"]
        user_id = payload["user"]["uid"]
        time = int(payload.get("time", 0) or 0)  # inf -> OverflowError
    except (KeyError, TypeError, ValueError, OverflowError):
        logger.debug("Webhook payload has missing or malformed envelope fields")
        return None
    if not isinstance(user_id, str) or not user_id:
        logger.debug("Webhook payload has no usable user uid")
        return None
    if not isinstance(event_class, str):
        logger.debug("Webhook payload has a non-string event class")
        return None

    try:
        return _dispatch(event_class, event, user_id, time)
    except (AttributeError, TypeError, ValueError):
        # A body of the wrong shape: ``node``/``card`` not an object, a
        # non-string path. The parsers below do no I/O, so these can only come
        # from the payload; exc_info keeps a genuine parser regression visible.
        logger.warning(
            "Webhook %r has a malformed event body", event_class, exc_info=True
        )
        return None


def _dispatch(
    event_class: str, event: dict, user_id: str, time: int
) -> DocumentTask | None:
    if event_class in (
        _FILE_EVENT_CREATED,
        _FILE_EVENT_WRITTEN,
        _FILE_EVENT_RENAMED,
    ) and _has_collectives_marker(event):
        page = _parse_collective_page(event_class, event, user_id, time)
        if page is not None or event_class == _FILE_EVENT_RENAMED:
            return page
        # A marked Created/Written that is not a page (an attachment, a
        # folder, a non-Markdown file) is handled like any other file event.

    if event_class in (
        _FILE_EVENT_CREATED,
        _FILE_EVENT_WRITTEN,
        _FILE_EVENT_BEFORE_DELETED,
    ):
        return _parse_file_event(event_class, event, user_id, time)

    if event_class in _DECK_CARD_EVENTS or event_class == _DECK_EVENT_BOARD_UPDATED:
        return _parse_deck_event(event_class, event, user_id, time)

    if event_class == _SYSTEMTAG_EVENT_MAPPER:
        return _parse_tag_event(event, user_id, time)

    logger.debug("Ignoring webhook for unsupported event: %s", event_class)
    return None


def _has_collectives_marker(event: dict) -> bool:
    """Whether Astrolabe marked the event as coming from a Collectives mount."""
    collective = event.get("collective")
    return (
        isinstance(collective, dict) and collective.get("source") == _COLLECTIVES_MARKER
    )


def _collective_id(event: dict) -> int | None:
    """The collective id Astrolabe read from the mount, when it is usable.

    Astrolabe omits the key when it cannot read the id; anything other than a
    positive integer is treated the same way and left to the processor.
    """
    value = event["collective"].get("id")
    if isinstance(value, bool) or not isinstance(value, int) or value <= 0:
        return None
    return value


def _is_page_path(path: str) -> bool:
    """A Markdown file outside any ``.attachments.<id>`` folder."""
    if not path.lower().endswith(".md"):
        return False
    return not any(part.startswith(".attachments.") for part in path.split("/"))


def _parse_collective_page(
    event_class: str, event: dict, user_id: str, time: int
) -> DocumentTask | None:
    """Turn a marked Created/Written/Renamed event into a ``collective_page`` task.

    The page id is the fileid of the page's Markdown file: ``node.id``, or
    ``target.id`` for a rename. The task is indexed for the user Astrolabe
    resolved (the member who edited the page); other members get their access
    recorded by the scanner, as for any shared-text document.
    """
    key = "target" if event_class == _FILE_EVENT_RENAMED else "node"
    node = event.get(key) or {}
    path = node.get("path", "")
    node_id = node.get("id")
    if not isinstance(path, str) or not _is_page_path(path):
        return None
    if isinstance(node_id, bool) or not isinstance(node_id, int | str) or node_id == "":
        logger.warning(
            "Webhook %s for a Collectives page is missing %s.id; "
            "falling back to scanner",
            event_class,
            key,
        )
        return None

    collective_id = _collective_id(event)
    return DocumentTask(
        user_id=user_id,
        doc_id=str(node_id),
        doc_type="collective_page",
        operation="index",
        modified_at=time,
        metadata=(
            {"collective_id": collective_id} if collective_id is not None else None
        ),
    )


def _parse_file_event(
    event_class: str, event: dict, user_id: str, time: int
) -> DocumentTask | None:
    node = event.get("node") or {}
    path = node.get("path", "")
    node_id = node.get("id")

    is_note = bool(_NOTES_PATH_RE.match(path))
    is_indexable_file = path.lower().endswith(_indexable_suffixes())
    if not is_note and not is_indexable_file:
        # A folder, or a file type vector sync never indexes.
        return None

    if node_id is None:
        # BeforeNodeDeletedEvent should still carry node.id; if it doesn't
        # we can't address the Qdrant points to delete. Skip rather than
        # guess — the polling scanner will catch up via its grace period.
        logger.warning(
            "Webhook %s for %s missing node.id; falling back to scanner",
            event_class,
            describe_file(None, path),
        )
        return None

    operation = "delete" if event_class == _FILE_EVENT_BEFORE_DELETED else "index"

    if is_note:
        return DocumentTask(
            user_id=user_id,
            doc_id=str(node_id),
            doc_type="note",
            operation=operation,
            modified_at=time,
        )

    # A regular file. Unlike notes, a file is only indexed when it carries an
    # index tag (directly or by living under a tagged folder), which the payload
    # can't tell us — so an index goes out as a reconcile task exactly like a tag
    # event: file_path=None makes the processor resolve current tag membership
    # and either index it (filling path/etag/mode) or release it.
    # ponytail: one tagged-file discovery per write of an indexable file. Add a
    # short-TTL discovery memo (or an ingest-side dedup window) if bulk imports
    # make that expensive.
    return DocumentTask(
        user_id=user_id,
        doc_id=str(node_id),
        doc_type="file",
        operation=operation,
        modified_at=time,
        file_path=None,
    )


def _parse_tag_event(event: dict, user_id: str, time: int) -> DocumentTask | None:
    """Convert a SystemTag ``MapperEvent`` (assign/unassign) into a reconcile task.

    The NC 32+ payload (``getWebhookSerializable``) carries only ``objectType``,
    ``objectId`` (a fileid) and ``tagIds`` — not the tag *name*, the file path,
    or whether our ``vector-index`` tag specifically changed. So we can't decide
    index-vs-delete here. Emit a file task with ``file_path=None``; the processor
    resolves the file's *current* ``vector-index`` membership and indexes or
    deletes accordingly (see ``processor._reconcile_tag_event``). Both assign and
    unassign collapse to the same reconcile, which also makes "an unrelated tag
    changed" a cheap no-op.
    """
    object_type = event.get("objectType")
    object_id = event.get("objectId")

    # Only file tags drive vector sync; NC tags other object types too
    # (comments, etc.). ``objectId`` of 0/"" is malformed — skip.
    if object_type != "files" or not object_id:
        return None

    return DocumentTask(
        user_id=user_id,
        doc_id=str(object_id),
        doc_type="file",
        # Reconciled in the processor; may be flipped to "delete" if the file is
        # no longer a tagged PDF. file_path=None is the "needs reconcile" signal.
        operation="index",
        modified_at=time,
        file_path=None,
    )


def _parse_deck_event(
    event_class: str, event: dict, user_id: str, time: int
) -> DocumentTask | None:
    # BoardUpdatedEvent carries only ``boardId`` — there's no card identifier to
    # index. Log delivery so we can confirm webhook arrival in the receiver
    # logs, and let the polling scanner reconcile the affected cards.
    if event_class == _DECK_EVENT_BOARD_UPDATED:
        board_id = event.get("boardId")
        logger.info(
            "Deck board %s updated; polling scanner will reconcile cards",
            board_id,
        )
        return None

    card = event.get("card") or {}
    card_id = card.get("id")
    stack_id = card.get("stackId")

    if card_id is None:
        # Without an id we can't address Qdrant points; the polling scanner
        # will pick the change up on its next pass.
        logger.warning(
            "Webhook %s missing card.id; falling back to scanner",
            event_class,
        )
        return None

    operation = "delete" if event_class == _DECK_EVENT_CARD_DELETED else "index"

    # board_id is not part of the Card payload — processor.py falls back to
    # iterating boards/stacks if it's missing, so we pass stack_id only.
    metadata = {"stack_id": stack_id} if stack_id is not None else None

    return DocumentTask(
        user_id=user_id,
        doc_id=str(card_id),
        doc_type="deck_card",
        operation=operation,
        modified_at=time,
        metadata=metadata,
    )
