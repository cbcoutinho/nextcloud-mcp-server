"""Per-item processors, in-place transitions and their approvals (ADR-046)."""

from types import SimpleNamespace

import anyio
import pytest
from mcp.server.mcpserver.exceptions import ToolError

from nextcloud_mcp_server.apps import approvals
from nextcloud_mcp_server.auth import storage
from nextcloud_mcp_server.auth.storage import RefreshTokenStorage
from nextcloud_mcp_server.baskets import bulk, store
from nextcloud_mcp_server.baskets.models import BasketItem
from nextcloud_mcp_server.baskets.workflow import (
    PROCESSORS,
    WORKFLOWS,
    ItemResult,
    Processor,
    State,
    Transition,
    Workflow,
    WorkflowError,
)
from nextcloud_mcp_server.server import tag_exclusion

pytestmark = pytest.mark.unit


def _client(name: str, uid: str | None = None):
    async def nothing():
        return None

    return SimpleNamespace(
        username=name,
        close=nothing,
        webdav=SimpleNamespace(
            _ensure_principal_id=nothing,
            _principal_discovered=True,
            _principal_or_username=lambda: uid or name,
        ),
    )


@pytest.fixture
async def nc(tmp_path, monkeypatch):
    shared = RefreshTokenStorage(db_path=str(tmp_path / "server.db"))
    await shared.initialize()
    monkeypatch.setattr(storage, "_shared_instance", shared)
    monkeypatch.setattr(store, "_uids", {})
    monkeypatch.setattr(store, "_BEAT_SECONDS", 0.01)
    return _client("u")


def _register(monkeypatch, run_item, *, prepare=None, in_place=False) -> None:
    monkeypatch.setitem(
        PROCESSORS, "p", Processor("p", "P", run_item=run_item, prepare=prepare)
    )
    states = (
        State("a", "A", editable=True),
        State("r", "R"),
        State("b", "B"),
        State("c", "C", final=True),
    )
    go = Transition("go", "Go", ("a",), "b", "p", "r", in_place=in_place)
    finish = Transition("finish", "Finish", ("b",), "c", needs_clean_run=True)
    monkeypatch.setitem(
        WORKFLOWS,
        "w",
        Workflow("w", "W", "", states, "a", (go, finish)),
    )


async def _ok(_nc, item, shared):
    return ItemResult("ok")


async def _filled(nc, items: int = 3) -> int:
    made = await store.create_basket(nc, "w", "B", {})
    added = [BasketItem(doc_type="file", doc_id=str(i)) for i in range(items)]
    await store.change_items(nc, "w", made.basket_id, added, [])
    return made.basket_id


async def _go(nc, basket_id: int, **kwargs):
    """Take the basket through ``go`` to the end."""

    async def background():
        return nc

    async with anyio.create_task_group() as tg:
        await store.transition(nc, background, tg, "w", basket_id, "go", {}, **kwargs)
    return await store.read_basket(nc, "w", basket_id)


async def _run(nc, items: int = 3, **kwargs):
    return await _go(nc, await _filled(nc, items), **kwargs)


async def test_each_item_keeps_its_result_and_one_error_fails_only_itself(
    nc, monkeypatch
):
    async def prepare(_nc, basket, options):
        return f"{len(basket.items)} items"

    async def run_item(_nc, item, shared):
        if item.doc_id == "1":
            raise RuntimeError("boom")
        return ItemResult("ok", data={"seen": shared})

    _register(monkeypatch, run_item, prepare=prepare)
    basket = await _run(nc)
    assert basket.state == "b"
    assert [i.data for i in basket.items] == [
        {"seen": "3 items"},
        {},
        {"seen": "3 items"},
    ]
    assert basket.runs[0].counts == {"ok": 2, "failed": 1}
    assert [f["doc_id"] for f in basket.runs[0].failures] == ["1"]
    assert basket.runs[0].done == 3


async def test_a_workflow_error_stops_the_run_and_the_basket_goes_back(nc, monkeypatch):
    async def run_item(_nc, item, shared):
        raise WorkflowError("no model configured")

    _register(monkeypatch, run_item)
    basket = await _run(nc)
    assert basket.state == "a"
    assert basket.runs[0].state == "failed"
    assert "no model configured" in basket.runs[0].message


async def test_an_in_place_transition_needs_an_approval(nc, monkeypatch):
    _register(monkeypatch, _ok, in_place=True)
    basket_id = await _filled(nc)
    # The task group wraps the refusal.
    with pytest.raises(ExceptionGroup) as refused:
        await _go(nc, basket_id)
    assert refused.group_contains(WorkflowError, match="must approve")
    assert (await store.read_basket(nc, "w", basket_id)).state == "a"
    assert (await _go(nc, basket_id, approved=True)).state == "b"


async def test_a_run_in_which_everything_failed_is_a_failed_run(nc, monkeypatch):
    async def run_item(_nc, item, shared):
        return ItemResult("failed", "cannot open it")

    _register(monkeypatch, run_item)
    basket = await _run(nc)
    assert (basket.state, basket.runs[0].state) == ("a", "failed")
    assert "cannot open it" in basket.runs[0].message


async def test_failed_items_must_be_acknowledged_before_the_last_step(nc, monkeypatch):
    async def run_item(_nc, item, shared):
        return ItemResult("failed" if item.doc_id == "1" else "ok")

    _register(monkeypatch, run_item)
    basket_id = await _filled(nc)
    await _go(nc, basket_id)
    finish = (await store.get_basket(nc, "w", basket_id)).transitions[0]
    assert finish.failures_to_acknowledge == 1
    with pytest.raises(WorkflowError, match="acknowledge"):
        await store.transition(nc, None, None, "w", basket_id, "finish", {})
    done = await store.transition(
        nc, None, None, "w", basket_id, "finish", {}, acknowledge_failures=True
    )
    assert done.basket.state == "c"
    assert done.basket.history[-1].note == "acknowledged 1 failed items"


async def test_cancel_finishes_the_item_at_hand_and_goes_back(nc, monkeypatch):
    started, seen = anyio.Event(), []

    async def run_item(_nc, item, shared):
        seen.append(item.doc_id)
        started.set()
        await anyio.sleep(0.2)
        return ItemResult("ok", data={"done": True})

    _register(monkeypatch, run_item)
    basket_id = await _filled(nc, 50)

    async def background():
        return nc

    async with anyio.create_task_group() as tg:
        await store.transition(nc, background, tg, "w", basket_id, "go", {})
        await started.wait()
        await store.cancel_run(nc, "w", basket_id)
    basket = await store.read_basket(nc, "w", basket_id)
    assert (basket.state, basket.runs[0].state) == ("a", "cancelled")
    assert 0 < len(seen) < 50
    assert {i.doc_id for i in basket.items if i.data} == set(seen)
    with pytest.raises(WorkflowError, match="nothing is running"):
        await store.cancel_run(nc, "w", basket_id)


async def test_a_run_whose_server_stopped_is_ended_and_can_start_again(nc, monkeypatch):
    _register(monkeypatch, _ok)
    basket_id = await _filled(nc)

    async def background():
        return nc

    # A task group that never starts anything: the server that went away.
    gone = SimpleNamespace(start_soon=lambda *a: None)
    await store.transition(nc, background, gone, "w", basket_id, "go", {})
    assert (await store.read_basket(nc, "w", basket_id)).state == "r"
    monkeypatch.setattr(store, "_STALE_SECONDS", -2)
    basket = await store.read_basket(nc, "w", basket_id)
    assert (basket.state, basket.runs[0].state) == ("a", "failed")
    assert "server stopped" in basket.runs[0].message
    # A late worker of the ended run changes nothing.
    await store._run(nc, ("u", "w"), basket_id, 1)
    assert (await store.read_basket(nc, "w", basket_id)).runs[0].state == "failed"
    monkeypatch.setattr(store, "_STALE_SECONDS", 90)
    assert (await _go(nc, basket_id)).state == "b"


async def test_a_basket_is_its_owners_by_uid_not_login_name(nc, monkeypatch):
    _register(monkeypatch, _ok)
    basket_id = await _filled(nc)
    other, same = _client("other"), _client("u@example.org", uid="u")
    with pytest.raises(store.BasketNotFound):
        await store.get_basket(other, "w", basket_id)
    with pytest.raises(store.BasketNotFound):
        await store.cancel_run(other, "w", basket_id)
    assert (await store.list_baskets(other, "w")).baskets == []
    # Nor does another workflow's plugin see it.
    with pytest.raises(store.BasketNotFound):
        await store.get_basket(nc, "other", basket_id)
    assert (await store.get_basket(same, "w", basket_id)).items_total == 3


async def test_changes_at_the_same_time_are_all_kept(nc, monkeypatch):
    _register(monkeypatch, _ok)
    basket_id = await _filled(nc, 0)

    async def add(i: int) -> None:
        item = BasketItem(doc_type="file", doc_id=str(i))
        await store.change_items(nc, "w", basket_id, [item], [], query=f"q{i}")

    async with anyio.create_task_group() as tg:
        for i in range(4):
            tg.start_soon(add, i)
    basket = await store.read_basket(nc, "w", basket_id)
    assert {i.doc_id for i in basket.items} == set("0123")
    assert len(basket.queries) == 4


async def test_a_page_of_items_keeps_the_order_they_were_added(nc, monkeypatch):
    _register(monkeypatch, _ok)
    basket_id = await _filled(nc, 250)
    page = await store.get_basket(nc, "w", basket_id, offset=200, limit=100)
    assert page.items_total == 250
    assert [i.doc_id for i in page.basket.items] == [str(i) for i in range(200, 250)]


async def test_only_a_finished_basket_can_be_archived(nc, monkeypatch):
    _register(monkeypatch, _ok)
    basket_id = await _filled(nc)
    with pytest.raises(WorkflowError, match="finished"):
        await store.archive_basket(nc, "w", basket_id)
    await _go(nc, basket_id)
    await store.transition(nc, None, None, "w", basket_id, "finish", {})
    await store.archive_basket(nc, "w", basket_id)
    assert (await store.list_baskets(nc, "w")).baskets == []
    assert (await store.list_baskets(nc, "w", True)).baskets[0].archived
    await store.archive_basket(nc, "w", basket_id, False)
    assert len((await store.list_baskets(nc, "w")).baskets) == 1


async def test_without_a_lasting_database_baskets_say_so(nc, monkeypatch):
    _register(monkeypatch, _ok)
    monkeypatch.setattr(store, "is_ephemeral_token_db", lambda path: True)
    with pytest.raises(WorkflowError, match="TOKEN_STORAGE_DB"):
        await store.list_baskets(nc, "w")


async def test_a_folder_is_added_once_and_up_to_the_limit(nc, monkeypatch):
    _register(monkeypatch, _ok)
    basket_id = await _filled(nc, 0)
    rows = [
        {"path": f"in/{name}", "file_id": n, "content_type": kind}
        for n, (name, kind) in enumerate(
            [
                ("a.txt", "text/plain"),
                ("b.txt", "text/plain"),
                ("sub/c.txt", "text/plain"),
                ("secret.txt", "text/plain"),
                ("sub", "httpd/unix-directory"),
            ]
        )
    ]

    async def find(scope, **_):
        return rows

    async def policy(_):
        return SimpleNamespace(permits=lambda path: "secret" not in path)

    nc.webdav.search_files_all = find
    monkeypatch.setattr(tag_exclusion, "get_file_access_policy", policy)
    got = await bulk.add_folder(nc, "w", basket_id, "/in", recursive=False)
    assert [i.path for i in got.basket.items] == ["/in/a.txt", "/in/b.txt"]
    monkeypatch.setattr(bulk, "MAX_ITEMS", 2)
    got = await bulk.add_folder(nc, "w", basket_id, "in")
    assert (got.added, got.duplicates, got.left_out) == (0, 2, 1)


def test_a_processor_is_either_per_item_or_for_the_whole_set():
    with pytest.raises(ValueError, match="either run or run_item"):
        Processor("p", "P")


async def test_an_approval_works_once(nc):
    token = await approvals.mint("u", "tool", "changes")
    assert await approvals.redeem(token, "u", "tool") == "changes"
    with pytest.raises(approvals.ApprovalExpired):
        await approvals.redeem(token, "u", "tool")


@pytest.mark.parametrize(("user", "tool"), [("other", "tool"), ("u", "other")])
async def test_an_approval_is_for_one_user_and_tool(nc, user, tool):
    token = await approvals.mint("u", "tool", "changes")
    with pytest.raises(approvals.ApprovalExpired):
        await approvals.redeem(token, user, tool)


async def test_an_approval_expires(nc, monkeypatch):
    monkeypatch.setattr(approvals, "_TTL_SECONDS", -1)
    token = await approvals.mint("u", "tool", "changes")
    with pytest.raises(approvals.ApprovalExpired):
        await approvals.redeem(token, "u", "tool")


async def test_a_client_that_cannot_show_the_page_is_refused(nc, monkeypatch):
    async def get_client(ctx):
        return nc

    monkeypatch.setattr(approvals, "get_client", get_client)
    monkeypatch.setattr(approvals, "client_supports_apps", lambda ctx: ctx == "page")

    async def change(ctx, approval: str) -> str:
        return approval

    tool = approvals.require_approval(change)
    token = await approvals.mint("u", "change", "changes")
    with pytest.raises(ToolError, match="only from the page"):
        await tool("a model", token)
    assert await tool("page", token) == "changes"


async def test_every_run_shows_its_own_failures(nc, monkeypatch):
    async def run_item(_nc, item, shared):
        return ItemResult("failed", "cannot open it")

    _register(monkeypatch, run_item)
    monkeypatch.setattr(store, "MAX_FAILURES_SHOWN", 2)
    basket_id = await _filled(nc)
    await _go(nc, basket_id)
    await _go(nc, basket_id)
    runs = (await store.get_basket(nc, "w", basket_id)).basket.runs
    assert [len(r.failures) for r in runs] == [2, 2]
