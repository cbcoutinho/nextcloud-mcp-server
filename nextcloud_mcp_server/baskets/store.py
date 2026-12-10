"""Baskets stored as ``/Baskets/<name>/basket.json`` in the user's files, and
the engine that moves them through their workflow (POC).

Mirrors the SAR case store (ADR-040): the id is the file id of
``basket.json``, writes are ETag-guarded read-modify-writes, retried on a
conflict. A transition with a processor runs it in the background with a
client that outlives the request; the basket shows the run's ``running`` state
until it ends.
"""

import dataclasses
import logging
import posixpath
from collections.abc import Callable
from datetime import datetime, timezone
from typing import Any

import anyio
from anyio.abc import TaskGroup
from httpx2 import HTTPStatusError
from nextcloud_client import NextcloudClient
from nextcloud_client.webdav import like_predicate

from nextcloud_mcp_server.baskets.models import (
    MAX_ITEMS,
    MAX_QUERIES,
    Basket,
    BasketEvent,
    BasketItem,
    BasketListResponse,
    BasketResponse,
    BasketRun,
    BasketSummary,
    TransitionInfo,
    WorkflowInfo,
)
from nextcloud_mcp_server.baskets.workflow import (
    PROCESSORS,
    WORKFLOWS,
    RunReport,
    Workflow,
    WorkflowError,
    check_fields,
    get_workflow,
)

logger = logging.getLogger(__name__)

ROOT = "/Baskets"
BASKET_FILE = "basket.json"
_WRITE_ATTEMPTS = 5
# shortcut: per-process lock per basket, as the SAR case store has; a database
# row if many replicas ever edit one basket at once.
_locks: dict[int, anyio.Lock] = {}
# (user, basket id) -> path: skips a WebDAV SEARCH per call. Per user, since a
# shared basket sits at a different path for each. A stale entry 404s and is
# resolved again.
# shortcut: unbounded per process; an LRU if a process serves many users.
_paths: dict[tuple[str, int], str] = {}
PAGE = 100


def _now() -> str:
    return datetime.now(timezone.utc).isoformat()


def _fields(fields: Any) -> list[dict[str, Any]]:
    return [dataclasses.asdict(f) for f in fields]


def workflow_info(w: Workflow) -> WorkflowInfo:
    return WorkflowInfo(
        id=w.id,
        title=w.title,
        description=w.description,
        initial=w.initial,
        states=[dataclasses.asdict(s) for s in w.states],
        transitions=[
            {k: v for k, v in dataclasses.asdict(t).items() if k != "confirm"}
            for t in w.transitions
        ],
        fields=_fields(w.fields),
    )


def _validate_name(name: str) -> str:
    name = name.strip()
    if not name or len(name) > 100 or "/" in name or name.startswith("."):
        raise WorkflowError("a basket name is 1-100 characters, without '/'")
    return name


async def _resolve(nc: NextcloudClient, basket_id: int) -> str:
    where = (
        "<d:eq><d:prop><oc:fileid/></d:prop>"
        f"<d:literal>{int(basket_id)}</d:literal></d:eq>"
    )
    found = await nc.webdav.search_files(
        scope="", where_conditions=where, properties=["fileid"], limit=1
    )
    if not found or posixpath.basename(found[0]["path"]) != BASKET_FILE:
        raise WorkflowError(f"no basket {basket_id}")
    return "/" + found[0]["path"].strip("/")


async def _load(nc: NextcloudClient, path: str) -> tuple[Basket, str | None]:
    content, _, etag = await nc.webdav.read_file(path)
    return Basket.model_validate_json(content), etag


async def _open(nc: NextcloudClient, basket_id: int) -> tuple[str, Basket, str | None]:
    """The basket's path, content and ETag, through the path cache."""
    key = (nc.username, basket_id)
    path = _paths.get(key)
    if path is not None:
        try:
            return (path, *await _load(nc, path))
        except HTTPStatusError as e:
            if e.response.status_code != 404:
                raise
            _paths.pop(key, None)
    path = await _resolve(nc, basket_id)
    _paths[key] = path
    return (path, *await _load(nc, path))


async def _mutate(
    nc: NextcloudClient, basket_id: int, change: Callable[[Basket], None]
) -> tuple[str, Basket]:
    """Apply ``change`` to a fresh copy and write it back, re-applying on a
    conflict. ``change`` raises WorkflowError to refuse."""
    async with _locks.setdefault(basket_id, anyio.Lock()):
        for _ in range(_WRITE_ATTEMPTS):
            path, basket, etag = await _open(nc, basket_id)
            change(basket)
            basket.updated_at = _now()
            result = await nc.webdav.write_file(
                path,
                basket.model_dump_json(indent=2).encode(),
                "application/json",
                if_match=etag,
            )
            if result["status_code"] not in (412, 423):
                return path, basket
            await anyio.sleep(0.1)
    raise WorkflowError("the basket is being changed by someone else; try again")


def response(
    basket_id: int, path: str, basket: Basket, offset: int = 0, limit: int = PAGE
) -> BasketResponse:
    w = get_workflow(basket.workflow)
    return BasketResponse(
        basket_id=basket_id,
        path=path,
        basket=basket.model_copy(
            update={"items": basket.items[offset : offset + limit]}
        ),
        items_total=len(basket.items),
        items_offset=offset,
        workflow=workflow_info(w),
        transitions=[
            TransitionInfo(
                id=t.id,
                label=t.label,
                target=t.target,
                processor=t.processor,
                confirm=t.confirm,
                options=_fields(PROCESSORS[t.processor].options) if t.processor else [],
            )
            for t in w.available(basket.state)
        ],
    )


async def create_basket(
    nc: NextcloudClient, name: str, workflow_id: str, data: dict[str, Any]
) -> BasketResponse:
    w = get_workflow(workflow_id)
    name = _validate_name(name)
    folder = f"{ROOT}/{name}"
    await nc.webdav.create_directory(ROOT)  # 405 when it exists: fine
    created = await nc.webdav.create_directory(folder)
    if created.get("status_code") == 405:
        raise WorkflowError(f"a basket named {name!r} already exists")
    now = _now()
    basket = Basket(
        name=name,
        workflow=w.id,
        state=w.initial,
        data=w.check_data(data),
        created_by=nc.username,
        created_at=now,
        updated_at=now,
    )
    path = f"{folder}/{BASKET_FILE}"
    await nc.webdav.write_file(
        path, basket.model_dump_json(indent=2).encode(), "application/json"
    )
    file_id = await nc.webdav.get_fileid(path)
    if file_id is None:
        raise WorkflowError(f"could not read back {path}")
    return response(int(file_id), path, basket)


async def list_baskets(nc: NextcloudClient) -> BasketListResponse:
    found = await nc.webdav.search_files(
        scope="",
        where_conditions=like_predicate("d:displayname", BASKET_FILE),
        properties=["fileid", "displayname"],
    )
    summaries: list[BasketSummary] = []
    for hit in found:
        if hit.get("name") != BASKET_FILE or hit.get("file_id") is None:
            continue
        try:
            basket, _ = await _load(nc, "/" + hit["path"].strip("/"))
            label = get_workflow(basket.workflow).state(basket.state).label
        except Exception:
            logger.warning("Skipping unreadable basket %s", hit["path"], exc_info=True)
            continue
        summaries.append(
            BasketSummary(
                basket_id=int(hit["file_id"]),
                name=basket.name,
                workflow=basket.workflow,
                state=basket.state,
                state_label=label,
                items=len(basket.items),
                updated_at=basket.updated_at,
            )
        )
    summaries.sort(key=lambda s: s.updated_at, reverse=True)
    return BasketListResponse(
        baskets=summaries, workflows=[workflow_info(w) for w in WORKFLOWS.values()]
    )


async def get_basket(
    nc: NextcloudClient, basket_id: int, offset: int = 0, limit: int = PAGE
) -> BasketResponse:
    path, basket, _ = await _open(nc, basket_id)
    return response(basket_id, path, basket, offset, limit)


def _require_editable(basket: Basket) -> None:
    state = get_workflow(basket.workflow).state(basket.state)
    if not state.editable:
        raise WorkflowError(
            f"the basket is {state.label.lower()}: it cannot change now"
        )


async def change_items(
    nc: NextcloudClient,
    basket_id: int,
    add: list[BasketItem],
    remove: list[tuple[str, str]],
    query: str | None = None,
    data: dict[str, Any] | None = None,
) -> BasketResponse:
    now = _now()

    def change(b: Basket) -> None:
        if add or remove or data is not None:
            _require_editable(b)
        gone = set(remove)
        b.items = [i for i in b.items if (i.doc_type, i.doc_id) not in gone]
        have = {(i.doc_type, i.doc_id) for i in b.items}
        for item in add:
            if (item.doc_type, item.doc_id) not in have:
                have.add((item.doc_type, item.doc_id))
                b.items.append(
                    item.model_copy(update={"added_by": nc.username, "added_at": now})
                )
        if len(b.items) > MAX_ITEMS:
            raise WorkflowError(f"a basket holds at most {MAX_ITEMS} items")
        if query and query not in b.queries:
            if len(b.queries) >= MAX_QUERIES:
                raise WorkflowError(f"a basket logs at most {MAX_QUERIES} searches")
            b.queries.append(query)
        if data is not None:
            b.data = get_workflow(b.workflow).check_data(data)

    path, basket = await _mutate(nc, basket_id, change)
    return response(basket_id, path, basket)


async def transition(
    nc: NextcloudClient,
    background: Callable[[], Any],
    task_group: TaskGroup | None,
    basket_id: int,
    transition_id: str,
    options: dict[str, Any],
) -> BasketResponse:
    """Take ``transition_id`` from the basket's state. One with a processor
    locks the basket in its running state and starts the run in the
    background; ``background()`` builds the run's long-lived client."""
    run_n: list[int] = []
    checked: list[dict[str, Any]] = []

    def change(b: Basket) -> None:
        w = get_workflow(b.workflow)
        t = w.transition(b.state, transition_id)
        event = BasketEvent(
            at=_now(),
            by=nc.username,
            transition=t.id,
            from_state=b.state,
            to_state=t.running or t.target,
        )
        if t.processor:
            if not b.items:
                raise WorkflowError("add at least one item first")
            if task_group is None:
                raise WorkflowError("background runs are not available on this server")
            checked[:] = [check_fields(PROCESSORS[t.processor].options, options)]
            n = len(b.runs) + 1
            run_n[:] = [n]
            b.runs.append(
                BasketRun(
                    n=n,
                    transition=t.id,
                    processor=t.processor,
                    from_state=b.state,
                    options=checked[0],
                    started_by=nc.username,
                    started_at=event.at,
                )
            )
        b.state = event.to_state
        b.history.append(event)

    # The run's client first: failing to get one must not leave the basket
    # locked in its running state.
    current = (await get_basket(nc, basket_id)).basket
    planned = get_workflow(current.workflow).transition(current.state, transition_id)
    client = await background() if planned.processor else None
    try:
        path, basket = await _mutate(nc, basket_id, change)
    except BaseException:
        if client is not None:
            await client.close()
        raise
    if client is not None:
        if run_n and task_group is not None:
            task_group.start_soon(_run, client, basket_id, run_n[0])
        else:  # raced into a transition without a processor
            await client.close()
    return response(basket_id, path, basket)


async def _run(nc: NextcloudClient, basket_id: int, n: int) -> None:
    """Run processor ``n`` to the end, then move the basket on: to the
    transition's target, or back where it came from if the run failed."""
    report = RunReport(outcomes=[])
    summary: dict[str, Any] = {}
    error = ""
    try:
        _, basket, _ = await _open(nc, basket_id)
        run = basket.runs[n - 1]
        summary = await PROCESSORS[run.processor].run(nc, basket, run.options, report)
    except Exception as e:
        logger.exception("Basket %s run %s failed", basket_id, n)
        error = (
            str(e)
            if isinstance(e, (WorkflowError, HTTPStatusError))
            else (f"run failed ({type(e).__name__})")
        )

    def finish(b: Basket) -> None:
        run = b.runs[n - 1]
        t = get_workflow(b.workflow).transition(run.from_state, run.transition)
        if b.state != t.running:  # moved on meanwhile: leave it
            return
        run.state = "failed" if error else "done"
        run.message, run.summary, run.outcomes = error, summary, report.outcomes
        run.finished_at = _now()
        to = run.from_state if error else t.target
        b.history.append(
            BasketEvent(
                at=run.finished_at,
                by=run.started_by,
                transition=t.id,
                from_state=b.state,
                to_state=to,
            )
        )
        b.state = to

    try:
        with anyio.CancelScope(shield=True):
            await _mutate(nc, basket_id, finish)
    except Exception:
        logger.exception("Could not record the end of basket %s run %s", basket_id, n)
    finally:
        await nc.close()
