"""Coalesce bursts of webhook saves to one Collectives page.

Collectives (through the Text editor or a desktop client) writes a page's
Markdown file every few keystrokes, and each write arrives as a webhook. The
ingress answers ``queued`` at once but holds ``collective_page`` tasks here,
keyed by ``(doc_type, doc_id)``, and sends one task once
``VECTOR_SYNC_WEBHOOK_COALESCE_SECONDS`` have passed with no further event for
that key (trailing edge). The task sent carries the latest ``modified_at`` and
the most recent user, and keeps a collective id seen on any event in the burst.

The coalescer sits in front of the task producer, so it behaves the same with
``INGEST_QUEUE=memory`` and ``postgres``. Held tasks live in process memory: a
restart inside the window loses them, and the scanner indexes the page later.
"""

from __future__ import annotations

import logging
import math
from collections.abc import Callable
from dataclasses import dataclass, replace

import anyio
from anyio.abc import TaskGroup

from nextcloud_mcp_server.vector.collective_content import COLLECTIVE_ID_KEY
from nextcloud_mcp_server.vector.queue.ports import TaskProducer
from nextcloud_mcp_server.vector.scanner import DocumentTask

logger = logging.getLogger(__name__)

#: Doc types whose webhook tasks are coalesced.
COALESCED_DOC_TYPES = frozenset({"collective_page"})

#: How long one send to the producer may take before the held task is dropped
#: (the scanner catches the page later).
_SEND_TIMEOUT_SECONDS = 10.0


@dataclass
class _Held:
    task: DocumentTask
    producer: TaskProducer
    deadline: float


def _merge(held: DocumentTask, new: DocumentTask) -> DocumentTask:
    """The newest event wins, but a known collective id is never lost."""
    collective_id = (new.metadata or {}).get(COLLECTIVE_ID_KEY) or (
        held.metadata or {}
    ).get(COLLECTIVE_ID_KEY)
    metadata = dict(new.metadata or {})
    if collective_id is not None:
        metadata[COLLECTIVE_ID_KEY] = collective_id
    return replace(
        new,
        modified_at=max(held.modified_at, new.modified_at),
        metadata=metadata or None,
    )


class WebhookCoalescer:
    """Trailing-edge debounce of webhook tasks per ``(doc_type, doc_id)``."""

    def __init__(
        self,
        window_seconds: float,
        *,
        clock: Callable[[], float] = anyio.current_time,
    ) -> None:
        self.window_seconds = window_seconds
        self._clock = clock
        self._held: dict[tuple[str, str], _Held] = {}

    def applies_to(self, task: DocumentTask) -> bool:
        return (
            self.window_seconds > 0
            and task.doc_type in COALESCED_DOC_TYPES
            and task.operation == "index"
        )

    @property
    def pending(self) -> int:
        """Keys currently held (for tests and diagnostics)."""
        return len(self._held)

    def submit(
        self, task: DocumentTask, producer: TaskProducer, task_group: TaskGroup
    ) -> None:
        """Hold ``task``; the first event for a key starts its flusher."""
        key = (task.doc_type, task.doc_id)
        deadline = self._clock() + self.window_seconds
        held = self._held.get(key)
        if held is not None:
            held.task = _merge(held.task, task)
            held.producer = producer
            held.deadline = deadline
            return
        self._held[key] = _Held(task=task, producer=producer, deadline=deadline)
        task_group.start_soon(self._flush_when_quiet, key)

    async def _flush_when_quiet(self, key: tuple[str, str]) -> None:
        while True:
            held = self._held[key]
            remaining = held.deadline - self._clock()
            if remaining <= 0:
                break
            await anyio.sleep(remaining)
        del self._held[key]
        try:
            with anyio.fail_after(_SEND_TIMEOUT_SECONDS):
                await held.producer.send(held.task)
        except Exception:
            logger.warning(
                "Dropping coalesced webhook task %s_%s; the scanner will index it",
                held.task.doc_type,
                held.task.doc_id,
                exc_info=True,
            )
            return
        logger.info(
            "Webhook flushed coalesced %s_%s for user %s",
            held.task.doc_type,
            held.task.doc_id,
            held.task.user_id,
        )


_coalescer: WebhookCoalescer | None = None


def get_webhook_coalescer() -> WebhookCoalescer:
    """The process-wide coalescer, sized from the current settings."""
    global _coalescer
    from nextcloud_mcp_server.config import get_settings  # noqa: PLC0415

    window = float(get_settings().vector_sync_webhook_coalesce_seconds)
    # A changed window (settings reloaded, as in tests) gets a new instance;
    # flushers already running finish on the old one.
    if _coalescer is None or not math.isclose(_coalescer.window_seconds, window):
        _coalescer = WebhookCoalescer(window)
    return _coalescer
