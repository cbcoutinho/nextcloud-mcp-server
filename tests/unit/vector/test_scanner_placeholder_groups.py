"""The scanner writes placeholders in groups (ADR-047 §8).

All documents here are invented. The fake store records each
``upsert_chunks`` call; the recording producer checks at each ``send`` that
the task's placeholder is already stored.
"""

import logging
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import anyio
import pytest

from nextcloud_mcp_server import config
from nextcloud_mcp_server.vector import placeholder as placeholder_mod
from nextcloud_mcp_server.vector import scanner
from nextcloud_mcp_server.vector.placeholder import (
    Placeholder,
    _generate_placeholder_id,
    write_placeholder_points,
)

from .test_scan_payload_batching import _patch_scan

USER = "invented-user"


class FakeStore:
    """Records each ``upsert_chunks`` call; optionally slow or failing."""

    def __init__(self, delay: float = 0.0, fail_on_call: int | None = None):
        self.delay = delay
        self.fail_on_call = fail_on_call
        self.calls: list[list] = []
        self.ids: set[str] = set()

    async def upsert_chunks(self, records) -> None:
        number = len(self.calls) + 1
        if self.delay:
            await anyio.sleep(self.delay)
        if number == self.fail_on_call:
            self.calls.append([])
            raise RuntimeError("invented store failure")
        self.calls.append(list(records))
        self.ids.update(r.id for r in records)


class RecordingProducer:
    """Records tasks; asserts each task's placeholder is already stored."""

    def __init__(self, store: FakeStore):
        self.store = store
        self.tasks: list = []

    async def send(self, task, /) -> None:
        if task.operation == "index":
            assert _generate_placeholder_id(task.doc_type, task.doc_id) in (
                self.store.ids
            ), f"task for {task.doc_id} queued before its placeholder"
        self.tasks.append(task)


def _use(mocker, store: FakeStore, **settings_overrides) -> None:
    mocker.patch.object(
        placeholder_mod, "get_vector_store", AsyncMock(return_value=store)
    )
    provider = MagicMock()
    provider.get_dimension.return_value = 4
    mocker.patch.object(placeholder_mod, "get_provider", return_value=provider)
    settings = config.get_settings()
    for name, value in settings_overrides.items():
        setattr(settings, name, value)
    mocker.patch.object(config, "get_settings", return_value=settings)
    mocker.patch.object(
        scanner, "_shared_text_needs_indexing", AsyncMock(return_value=True)
    )
    mocker.patch.object(scanner, "record_vector_sync_scan")


def _notes_client(notes, stall_after: int | None = None, stall: float = 0.0):
    async def get_all_notes(prune_before=None):
        for i, note in enumerate(notes):
            if i == stall_after:
                await anyio.sleep(stall)
            yield note

    return SimpleNamespace(notes=SimpleNamespace(get_all_notes=get_all_notes))


def _notes(n: int) -> list[dict]:
    return [
        {"id": 1000 + i, "title": f"Invented note {i:04d}", "modified": 1700000000 + i}
        for i in range(n)
    ]


async def _scan_notes(producer, nc_client, *, indexed=(), initial_sync=True):
    return await scanner.scan_notes(
        user_id=USER,
        send_stream=producer,
        nc_client=nc_client,
        initial_sync=initial_sync,
        scan_id=1,
        prune_before=None,
        indexed_doc_ids=set(indexed),
        grace_period=0.0,
        current_time=100.0,
    )


async def test_500_notes_are_written_in_few_calls_and_queued_in_order(mocker):
    store = FakeStore(delay=0.01)
    _use(mocker, store, vector_scan_placeholder_max_wait_seconds=60.0)
    producer = RecordingProducer(store)
    notes = _notes(500)

    assert await _scan_notes(producer, _notes_client(notes)) == 500

    assert len(store.calls) == 5
    assert [t.doc_id for t in producer.tasks] == [str(n["id"]) for n in notes]


async def test_seven_documents_are_one_write_at_the_end_of_the_scan(mocker):
    store = FakeStore()
    _use(mocker, store)
    producer = RecordingProducer(store)

    await _scan_notes(producer, _notes_client(_notes(7)))

    assert [len(c) for c in store.calls] == [7]
    assert len(producer.tasks) == 7


async def test_oldest_wait_writes_the_group_while_the_listing_stalls(mocker):
    store = FakeStore()
    _use(mocker, store, vector_scan_placeholder_max_wait_seconds=0.2)
    producer = RecordingProducer(store)
    seen_during_stall: list[tuple[int, int]] = []

    notes = _notes(4)
    real_client = _notes_client(notes, stall_after=3, stall=1.0)

    async def get_all_notes(prune_before=None):
        async for note in real_client.notes.get_all_notes(prune_before):
            if note is notes[3]:
                # The stall is over: record what was written meanwhile.
                seen_during_stall.append((len(store.calls), len(producer.tasks)))
            yield note

    nc_client = SimpleNamespace(notes=SimpleNamespace(get_all_notes=get_all_notes))

    await _scan_notes(producer, nc_client)

    assert seen_during_stall == [(1, 3)]
    assert [len(c) for c in store.calls] == [3, 1]


async def test_failed_second_group_queues_only_the_first(mocker):
    store = FakeStore(fail_on_call=2)
    _use(mocker, store, vector_scan_placeholder_group_size=3)
    producer = RecordingProducer(store)

    with pytest.raises(RuntimeError, match="invented store failure"):
        await _scan_notes(producer, _notes_client(_notes(8)))

    assert [t.doc_id for t in producer.tasks] == ["1000", "1001", "1002"]


async def test_failed_group_is_logged_by_the_notes_handler(mocker, caplog):
    store = FakeStore(fail_on_call=2)
    _use(mocker, store, vector_scan_placeholder_group_size=3)
    _patch_scan(mocker, [])
    # _patch_scan stubs the grouped write; this test needs the real one.
    mocker.patch.object(scanner, "write_placeholder_points", write_placeholder_points)
    mocker.patch.object(
        scanner, "_should_scan", side_effect=lambda app, *_a: app == "notes"
    )
    producer = RecordingProducer(store)
    nc_client = _notes_client(_notes(8))
    nc_client.webdav = MagicMock()

    with caplog.at_level(logging.WARNING, logger=scanner.logger.name):
        await scanner.scan_user_documents(USER, producer, nc_client, initial_sync=True)  # ty: ignore[invalid-argument-type]

    assert [t.doc_id for t in producer.tasks] == ["1000", "1001", "1002"]
    assert "Failed to scan notes" in caplog.text


async def test_cancelled_scan_drops_its_unwritten_group(mocker):
    store = FakeStore()
    _use(mocker, store, vector_scan_placeholder_max_wait_seconds=60.0)
    producer = RecordingProducer(store)

    with anyio.move_on_after(0.2):
        await _scan_notes(producer, _notes_client(_notes(3), stall_after=2, stall=5))

    assert store.calls == []
    assert producer.tasks == []


async def test_same_id_twice_is_one_record_carrying_the_later_entry(mocker):
    store = FakeStore()
    _use(mocker, store)

    await write_placeholder_points(
        [
            Placeholder(doc_id="42", doc_type="note", user_id="a", modified_at=1),
            Placeholder(doc_id="42", doc_type="note", user_id="b", modified_at=2),
        ]
    )

    [records] = store.calls
    assert len(records) == 1
    assert records[0].payload["modified_at"] == 2


async def test_document_listed_twice_queues_both_tasks(mocker):
    store = FakeStore()
    _use(mocker, store)
    producer = RecordingProducer(store)
    note = _notes(1)[0]

    await _scan_notes(producer, _notes_client([note, note]))

    assert [len(c) for c in store.calls] == [1]
    assert [t.doc_id for t in producer.tasks] == ["1000", "1000"]


async def test_group_is_queued_before_a_delete_task(mocker):
    store = FakeStore()
    _use(mocker, store, vector_scan_placeholder_max_wait_seconds=60.0)
    producer = RecordingProducer(store)
    gone = "999"
    mocker.patch.dict(scanner._potentially_deleted, {(USER, gone, "note"): 0.0})

    await _scan_notes(
        producer, _notes_client(_notes(2)), indexed=[gone], initial_sync=False
    )

    assert [(t.operation, t.doc_id) for t in producer.tasks] == [
        ("index", "1000"),
        ("index", "1001"),
        ("delete", gone),
    ]


def test_scanner_no_longer_calls_the_single_write():
    assert not hasattr(scanner, "write_placeholder_point")


@pytest.mark.parametrize(
    "name",
    [
        "VECTOR_SCAN_PLACEHOLDER_GROUP_SIZE",
        "VECTOR_SCAN_PLACEHOLDER_MAX_WAIT_SECONDS",
    ],
)
@pytest.mark.parametrize("value", [0, -1, "many"])
def test_non_positive_or_non_numeric_setting_stops_validation(name, value):
    with pytest.raises(ValueError, match=name):
        config.Settings(**{name.lower(): value})


def test_setting_defaults():
    settings = config.Settings()
    assert settings.vector_scan_placeholder_group_size == 100
    assert settings.vector_scan_placeholder_max_wait_seconds == pytest.approx(5.0)


def _entry(doc_id: str):
    return (
        Placeholder(doc_id=doc_id, doc_type="note", user_id=USER, modified_at=1),
        scanner.DocumentTask(
            user_id=USER,
            doc_id=doc_id,
            doc_type="note",
            operation="index",
            modified_at=1,
        ),
    )


class _GatedWrite:
    """The first write waits for ``release`` and fails; later ones record."""

    def __init__(self):
        self.started = anyio.Event()
        self.release = anyio.Event()
        self.written: list[list[str]] = []

    async def __call__(self, placeholders) -> None:
        if not self.started.is_set():
            self.started.set()
            await self.release.wait()
            raise RuntimeError("invented store failure")
        await anyio.sleep(0.05)  # a real write yields to the event loop
        self.written.append([p.doc_id for p in placeholders])


async def _wait_for_lock_waiter(group: scanner.PlaceholderGroup) -> None:
    for _ in range(100):
        if group._lock.statistics().tasks_waiting:
            return
        await anyio.sleep(0)
    raise AssertionError("no flush is waiting for the lock")


async def test_failed_timed_write_raises_the_store_error_not_a_cancellation(
    mocker,
):
    """The timer writes p1; the body adds p2 and ends; then p1's write fails."""
    write = _GatedWrite()
    mocker.patch.object(scanner, "write_placeholder_points", write)
    producer = MagicMock(tasks=[])
    producer.send = AsyncMock(side_effect=producer.tasks.append)
    reached_after_the_block = False

    async def release_once_exit_waits(group):
        await _wait_for_lock_waiter(group)
        write.release.set()

    with anyio.fail_after(5):
        async with anyio.create_task_group() as outer:
            with pytest.raises(RuntimeError, match="invented store failure"):
                async with scanner.PlaceholderGroup(
                    producer, size=10, max_wait=0.01
                ) as group:
                    await group.add(*_entry("1"))
                    await write.started.wait()
                    await group.add(*_entry("2"))
                    outer.start_soon(release_once_exit_waits, group)
            reached_after_the_block = True

    assert reached_after_the_block
    assert write.written == []
    assert producer.tasks == []


async def test_outside_cancellation_during_a_timed_write_stays_a_cancellation(
    mocker,
):
    write = _GatedWrite()
    mocker.patch.object(scanner, "write_placeholder_points", write)
    producer = MagicMock()
    producer.send = AsyncMock()

    with anyio.fail_after(5):
        with anyio.CancelScope() as outside:
            async with scanner.PlaceholderGroup(
                producer, size=10, max_wait=0.01
            ) as group:
                await group.add(*_entry("1"))
                await write.started.wait()
                outside.cancel()
                await anyio.sleep(1)
            pytest.fail("the cancellation did not leave the block")

    assert outside.cancelled_caught
    assert write.written == []
    producer.send.assert_not_awaited()


class _GatedOkWrite:
    """The first write waits for ``release`` and succeeds; all are recorded."""

    def __init__(self, gated: bool = True):
        self.started = anyio.Event()
        self.release = anyio.Event()
        if not gated:
            self.release.set()
        self.written: list[list[str]] = []

    async def __call__(self, placeholders) -> None:
        if not self.started.is_set():
            self.started.set()
            await self.release.wait()
        await anyio.sleep(0)
        self.written.append([p.doc_id for p in placeholders])


class _FirstSendFails:
    """A producer whose first ``send`` raises; later sends are recorded."""

    def __init__(self):
        self.calls = 0
        self.tasks: list = []

    async def send(self, task, /) -> None:
        self.calls += 1
        if self.calls == 1:
            raise RuntimeError("invented queue failure")
        self.tasks.append(task)


async def test_failed_timed_send_while_the_body_runs_raises_the_send_error(mocker):
    write = _GatedOkWrite(gated=False)
    mocker.patch.object(scanner, "write_placeholder_points", write)
    producer = _FirstSendFails()

    with anyio.fail_after(5):
        with pytest.raises(RuntimeError, match="invented queue failure"):
            async with scanner.PlaceholderGroup(
                producer, size=10, max_wait=0.01
            ) as group:
                await group.add(*_entry("1"))
                await anyio.sleep(1)
                await group.add(*_entry("2"))

    assert write.written == [["1"]]
    assert producer.tasks == []


async def _run_with_send_failing_while_exit_waits(mocker, *, newer: bool):
    write = _GatedOkWrite()
    mocker.patch.object(scanner, "write_placeholder_points", write)
    producer = _FirstSendFails()
    reached_after_the_block = False

    async def release_once_exit_waits(group):
        await _wait_for_lock_waiter(group)
        write.release.set()

    with anyio.fail_after(5):
        async with anyio.create_task_group() as outer:
            with pytest.raises(RuntimeError, match="invented queue failure"):
                async with scanner.PlaceholderGroup(
                    producer, size=10, max_wait=0.01
                ) as group:
                    await group.add(*_entry("1"))
                    await write.started.wait()
                    if newer:
                        await group.add(*_entry("2"))
                    outer.start_soon(release_once_exit_waits, group)
            reached_after_the_block = True

    assert reached_after_the_block
    return write, producer


async def test_failed_timed_send_while_exit_waits_raises_the_send_error(mocker):
    write, producer = await _run_with_send_failing_while_exit_waits(mocker, newer=False)
    assert write.written == [["1"]]
    assert producer.tasks == []


async def test_failed_timed_send_writes_and_queues_no_newer_group(mocker):
    write, producer = await _run_with_send_failing_while_exit_waits(mocker, newer=True)
    assert write.written == [["1"]]
    assert producer.tasks == []
