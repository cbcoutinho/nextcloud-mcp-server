"""Coalescing bursts of webhook saves to one Collectives page (Deck card #2239).

The ingress answers ``queued`` at once and sends one ``collective_page`` task
per page once the window has passed with no further event for it. A window of
``0`` sends one task per write.
"""

import logging

import anyio
import httpx2
import pytest
from starlette.applications import Starlette
from starlette.routing import Route

from nextcloud_mcp_server.config import Settings
from nextcloud_mcp_server.vector import webhook_coalescer, webhook_receiver
from nextcloud_mcp_server.vector.scanner import DocumentTask
from nextcloud_mcp_server.vector.webhook_coalescer import WebhookCoalescer

pytestmark = pytest.mark.unit

_SECRET = "testsecret"
_WINDOW = 0.2


def _page_event(page_id: int, time: int, collective_id: int | None = None) -> dict:
    collective: dict = {"source": "collectives"}
    if collective_id is not None:
        collective["id"] = collective_id
    return {
        "user": {"uid": "alice", "displayName": "Alice"},
        "time": time,
        "event": {
            "class": "OCP\\Files\\Events\\Node\\NodeWrittenEvent",
            "node": {
                "id": page_id,
                "path": "/alice/files/Collectives/Field Guide/Tide tables.md",
            },
            "collective": collective,
        },
    }


class _Recorder:
    """A TaskProducer that records what it is sent."""

    def __init__(self) -> None:
        self.sent: list[DocumentTask] = []

    async def send(self, task: DocumentTask, /) -> None:
        self.sent.append(task)


@pytest.fixture
def receiver_env(monkeypatch):
    def configure(window: float):
        settings = Settings(
            webhook_secret=_SECRET, vector_sync_webhook_coalesce_seconds=window
        )
        monkeypatch.setattr(webhook_receiver, "get_settings", lambda: settings)
        monkeypatch.setattr(
            webhook_coalescer, "_coalescer", WebhookCoalescer(window), raising=True
        )
        monkeypatch.setattr(
            webhook_receiver,
            "get_webhook_coalescer",
            lambda: webhook_coalescer._coalescer,
        )
        recorder = _Recorder()
        app = Starlette(
            routes=[
                Route(
                    "/webhooks/nextcloud",
                    webhook_receiver.handle_nextcloud_webhook,
                    methods=["POST"],
                )
            ]
        )
        app.state.task_producer = recorder
        client = httpx2.AsyncClient(
            transport=httpx2.ASGITransport(app=app),
            base_url="http://mcp",
            headers={"Authorization": f"Bearer {_SECRET}"},
        )
        return client, recorder

    return configure


async def test_burst_for_one_page_sends_one_task(receiver_env, monkeypatch):
    client, recorder = receiver_env(_WINDOW)
    async with anyio.create_task_group() as tg:
        monkeypatch.setattr(webhook_receiver, "_background_task_group", lambda: tg)
        async with client:
            for i, collective_id in enumerate([7, None, None, None]):
                resp = await client.post(
                    "/webhooks/nextcloud",
                    json=_page_event(901, 1000 + i, collective_id),
                )
                assert resp.status_code == 200
                assert resp.json() == {
                    "status": "queued",
                    "doc_type": "collective_page",
                    "doc_id": "901",
                    "operation": "index",
                }
            # Answered at once; nothing has gone to the queue yet.
            assert recorder.sent == []

    assert len(recorder.sent) == 1
    task = recorder.sent[0]
    assert (task.doc_type, task.doc_id, task.modified_at) == (
        "collective_page",
        "901",
        1003,
    )
    # The collective id from the first event survives the later ones.
    assert task.metadata == {"collective_id": 7}


async def test_window_zero_sends_one_task_per_write(receiver_env, monkeypatch):
    client, recorder = receiver_env(0)
    async with anyio.create_task_group() as tg:
        monkeypatch.setattr(webhook_receiver, "_background_task_group", lambda: tg)
        async with client:
            for i in range(3):
                resp = await client.post(
                    "/webhooks/nextcloud", json=_page_event(901, 1000 + i)
                )
                assert resp.json()["status"] == "queued"

    assert [t.modified_at for t in recorder.sent] == [1000, 1001, 1002]


async def test_distinct_pages_are_coalesced_separately():
    recorder = _Recorder()
    coalescer = WebhookCoalescer(_WINDOW)

    def task(doc_id: str, t: int) -> DocumentTask:
        return DocumentTask(
            user_id="alice",
            doc_id=doc_id,
            doc_type="collective_page",
            operation="index",
            modified_at=t,
        )

    async with anyio.create_task_group() as tg:
        for t in range(3):
            coalescer.submit(task("1", t), recorder, tg)
            coalescer.submit(task("2", t), recorder, tg)
        assert coalescer.pending == 2

    assert sorted((t.doc_id, t.modified_at) for t in recorder.sent) == [
        ("1", 2),
        ("2", 2),
    ]
    assert coalescer.pending == 0


async def test_event_inside_the_window_moves_the_trailing_edge():
    recorder = _Recorder()
    coalescer = WebhookCoalescer(_WINDOW)
    page = DocumentTask(
        user_id="alice",
        doc_id="1",
        doc_type="collective_page",
        operation="index",
        modified_at=1,
    )

    async with anyio.create_task_group() as tg:
        coalescer.submit(page, recorder, tg)
        await anyio.sleep(_WINDOW * 0.6)
        coalescer.submit(page, recorder, tg)
        await anyio.sleep(_WINDOW * 0.6)
        # Past the first deadline, but the second event pushed it out.
        assert recorder.sent == []

    assert len(recorder.sent) == 1


def test_only_collective_page_index_tasks_are_coalesced():
    coalescer = WebhookCoalescer(5)

    def task(doc_type: str, operation: str = "index") -> DocumentTask:
        return DocumentTask(
            user_id="a",
            doc_id="1",
            doc_type=doc_type,
            operation=operation,
            modified_at=0,
        )

    assert coalescer.applies_to(task("collective_page"))
    assert not coalescer.applies_to(task("note"))
    assert not coalescer.applies_to(task("file"))
    assert not coalescer.applies_to(task("collective_page", "delete"))
    assert not WebhookCoalescer(0).applies_to(task("collective_page"))


async def test_failed_send_is_logged_and_dropped(caplog):
    class _Broken:
        async def send(self, task, /):
            raise RuntimeError("queue closed")

    coalescer = WebhookCoalescer(0.01)
    page = DocumentTask(
        user_id="a",
        doc_id="1",
        doc_type="collective_page",
        operation="index",
        modified_at=0,
    )

    with caplog.at_level(logging.WARNING, logger=webhook_coalescer.logger.name):
        async with anyio.create_task_group() as tg:
            coalescer.submit(page, _Broken(), tg)

    assert coalescer.pending == 0
    assert "Dropping coalesced webhook task collective_page_1" in caplog.text
