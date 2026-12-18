"""Baskets in the server's database, and the engine that moves them through
their workflow (ADR-046).

A library for plugins, with no tools or routes of its own: a plugin's tools and
routes are thin adapters over these functions. Each takes the user's client and
the workflow, and sees only that workflow's baskets, so one plugin's tools cannot
reach another's. A change is one
transaction, guarded by the basket's ``row_version`` and applied again on a
conflict. A transition with a processor runs it in the background with a client
that outlives the request. A run saves what it found as it goes, and one whose
server stopped is ended by the next request that looks at its basket.
"""

import dataclasses
import json
import logging
import time
from collections.abc import Awaitable, Callable
from datetime import datetime, timezone
from typing import Any

import anyio
from anyio.abc import TaskGroup
from httpx2 import HTTPStatusError
from nextcloud_client import NextcloudClient
from sqlalchemy.exc import IntegrityError

from nextcloud_mcp_server.auth.storage import RefreshTokenStorage, get_shared_storage
from nextcloud_mcp_server.baskets.models import (
    MAX_FAILURES_SHOWN,
    MAX_ITEMS,
    MAX_QUERIES,
    Basket,
    BasketEvent,
    BasketItem,
    BasketListResponse,
    BasketMember,
    BasketResponse,
    BasketRun,
    BasketSummary,
    Role,
    TransitionInfo,
    WorkflowInfo,
)
from nextcloud_mcp_server.baskets.workflow import (
    PROCESSORS,
    Processor,
    RunReport,
    Transition,
    Workflow,
    WorkflowError,
    check_fields,
    get_workflow,
)
from nextcloud_mcp_server.config import is_ephemeral_token_db, is_sqlite_url

logger = logging.getLogger(__name__)

_WRITE_ATTEMPTS = 5
PAGE = 100
# How often a run saves its progress, says it is alive and looks for a cancel.
_BEAT_SECONDS = 2.0
# shortcut: compared with this server's clock, so replicas must roughly agree on
# the time; the database's clock if they ever don't.
_STALE_SECONDS = 90
_ROWS_PER_INSERT = 100
# login name -> canonical UID, which owns the baskets (GH #980).
_uids: dict[str, str] = {}


class BasketNotFound(WorkflowError):
    """No such basket, or not this user's."""


class _Conflict(Exception):
    """The basket changed since it was read."""


def utc_now() -> str:
    return datetime.now(timezone.utc).isoformat()


def _fields(fields: Any) -> list[dict[str, Any]]:
    return [dataclasses.asdict(f) for f in fields]


def workflow_info(w: Workflow) -> WorkflowInfo:
    return WorkflowInfo(
        id=w.id,
        title=w.title,
        description=w.description,
        initial=w.initial,
        folder=w.folder,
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
        raise WorkflowError("a name is 1-100 characters, without '/'")
    return name


async def open_storage() -> RefreshTokenStorage:
    storage = await get_shared_storage()
    url = storage.database_url
    if is_sqlite_url(url) and is_ephemeral_token_db(url.split("///", 1)[1]):
        raise WorkflowError(
            "baskets need a database that survives a restart: set "
            "TOKEN_STORAGE_DB or DATABASE_URL on the MCP server"
        )
    return storage


async def uid_of(nc: NextcloudClient) -> str:
    """The user's canonical UID. Refuses rather than fall back to the login
    name, which would file a basket under an owner who never sees it again."""
    if nc.username not in _uids:
        await nc.webdav._ensure_principal_id()
        if not nc.webdav._principal_discovered:
            raise WorkflowError("Nextcloud did not say who you are; try again")
        _uids[nc.username] = nc.webdav._principal_or_username()
    return _uids[nc.username]


_ITEM = "doc_type, doc_id, title, path, added_by, added_at, data"
_RUN = (
    "n, transition, processor, from_state, state, options, started_by, "
    "started_at, finished_at, summary, message, done, heartbeat_at"
)
Key = tuple[str, str]
Owner = tuple[str, str]  # (canonical UID, workflow id): whose baskets, and which


@dataclasses.dataclass
class _Loaded:
    """A basket as read, with what is needed to write back only what changed."""

    basket: Basket
    version: int
    items_total: int
    item_data: dict[Key, str]
    stale: list[int]  # runs whose server stopped
    role: Role = "owner"


def _key(i: BasketItem) -> Key:
    return i.doc_type, i.doc_id


async def _load(
    db: Any,
    owner: Owner,
    basket_id: int,
    offset: int = 0,
    limit: int | None = None,
) -> _Loaded:
    """The basket with all its items, or with one page of them (``limit``)."""

    async def rows(sql: str, *params: Any) -> list[Any]:
        return await (await db.execute(sql, params)).fetchall()

    found = await rows(
        "SELECT * FROM baskets WHERE id = ? AND owner_uid = ? AND workflow = ?",
        basket_id,
        *owner,
    )
    if not found:
        raise BasketNotFound(f"no basket {basket_id}")
    b = found[0]
    page = "" if limit is None else " LIMIT ? OFFSET ?"
    items = await rows(
        f"SELECT {_ITEM} FROM basket_items WHERE basket_id = ? ORDER BY n{page}",
        basket_id,
        *(() if limit is None else (limit, offset)),
    )
    total = len(items)
    if limit is not None:
        total = (
            await rows(
                "SELECT COUNT(*) FROM basket_items WHERE basket_id = ?", basket_id
            )
        )[0][0]
    runs = await rows(
        f"SELECT {_RUN} FROM basket_runs WHERE basket_id = ? ORDER BY n", basket_id
    )
    counts: dict[int, dict[str, int]] = {}
    for run_n, outcome, count in await rows(
        "SELECT run_n, outcome, COUNT(*) FROM basket_outcomes "
        "WHERE basket_id = ? GROUP BY run_n, outcome",
        basket_id,
    ):
        counts.setdefault(run_n, {})[outcome] = count
    failures: dict[int, list[dict[str, str]]] = {}
    for run_n, doc_type, doc_id, detail in await rows(
        # Capped per run, so an older run's failures are not crowded out.
        "SELECT run_n, doc_type, doc_id, detail FROM ("
        "SELECT run_n, doc_type, doc_id, detail, ROW_NUMBER() OVER "
        "(PARTITION BY run_n ORDER BY doc_id) AS k FROM basket_outcomes "
        "WHERE basket_id = ? AND outcome = 'failed') AS f"
        + ("" if limit is None else f" WHERE k <= {MAX_FAILURES_SHOWN}")
        + " ORDER BY run_n DESC, doc_id",
        basket_id,
    ):
        failures.setdefault(run_n, []).append(
            {"doc_type": doc_type, "doc_id": doc_id, "detail": detail}
        )
    events = await rows(
        "SELECT happened_at, actor, transition, from_state, to_state, note "
        "FROM basket_events WHERE basket_id = ? ORDER BY n",
        basket_id,
    )
    members = await rows(
        "SELECT principal_id, principal_type, role FROM basket_members "
        "WHERE basket_id = ? ORDER BY principal_type, principal_id",
        basket_id,
    )
    basket = Basket(
        name=b["name"],
        owner=b["owner_uid"],
        members=[
            BasketMember(member=m[0], member_type=m[1], role=m[2]) for m in members
        ],
        workflow=b["workflow"],
        state=b["state"],
        data=json.loads(b["data"]),
        queries=json.loads(b["queries"]),
        created_by=b["created_by"],
        created_at=b["created_at"],
        updated_at=b["updated_at"],
        archived_at=b["archived_at"],
        output_folder=b["folder"] or "",
        items=[
            BasketItem(
                doc_type=i["doc_type"],
                doc_id=i["doc_id"],
                title=i["title"],
                path=i["path"],
                added_by=i["added_by"],
                added_at=i["added_at"],
                data=json.loads(i["data"]),
            )
            for i in items
        ],
        runs=[
            BasketRun(
                n=r["n"],
                transition=r["transition"],
                processor=r["processor"],
                from_state=r["from_state"],
                state=r["state"],
                options=json.loads(r["options"]),
                started_by=r["started_by"],
                started_at=r["started_at"],
                finished_at=r["finished_at"],
                summary=json.loads(r["summary"]),
                message=r["message"],
                done=r["done"],
                counts=counts.get(r["n"], {}),
                failures=failures.get(r["n"], []),
            )
            for r in runs
        ],
        history=[
            BasketEvent(
                at=e[0],
                by=e[1],
                transition=e[2],
                from_state=e[3],
                to_state=e[4],
                note=e[5],
            )
            for e in events
        ],
    )
    old = time.time() - _STALE_SECONDS
    return _Loaded(
        basket=basket,
        version=b["row_version"],
        items_total=total,
        item_data={(i["doc_type"], i["doc_id"]): i["data"] for i in items},
        stale=[
            r["n"] for r in runs if r["state"] == "running" and r["heartbeat_at"] < old
        ],
    )


async def _open(
    nc: NextcloudClient,
    workflow: str,
    basket_id: int,
    offset: int = 0,
    limit: int | None = None,
) -> _Loaded:
    """The basket, once any run whose server stopped is ended."""
    storage = await open_storage()
    owner, role = await _authorize(nc, workflow, basket_id)
    async with storage.acquire() as db:
        loaded = await _load(db, owner, basket_id, offset, limit)
    loaded.role = role
    if not loaded.stale:
        return loaded
    for n in loaded.stale:
        await _end_run(owner, basket_id, n, RunReport(), {}, {}, error=_STOPPED)
    async with storage.acquire() as db:
        loaded = await _load(db, owner, basket_id, offset, limit)
    loaded.role = role
    return loaded


async def _authorize(
    nc: NextcloudClient, workflow: str, basket_id: int, need: Role = "viewer"
) -> tuple[Owner, Role]:
    # Lazy: access.py builds on this module.
    from nextcloud_mcp_server.baskets.access import authorize  # noqa: PLC0415

    return await authorize(nc, workflow, basket_id, need)


_STOPPED = "the server stopped during this run; start it again"


async def _insert(db: Any, table: str, columns: str, rows: list[tuple]) -> None:
    one = f"({', '.join('?' * len(columns.split(',')))})"
    for at in range(0, len(rows), _ROWS_PER_INSERT):
        chunk = rows[at : at + _ROWS_PER_INSERT]
        await db.execute(
            f"INSERT INTO {table} ({columns}) VALUES {', '.join([one] * len(chunk))} "
            "ON CONFLICT DO NOTHING",
            [v for row in chunk for v in row],
        )


async def _save_item_data(db: Any, basket_id: int, data: dict[Key, str]) -> None:
    for (doc_type, doc_id), value in data.items():
        await db.execute(
            "UPDATE basket_items SET data = ? "
            "WHERE basket_id = ? AND doc_type = ? AND doc_id = ?",
            (value, basket_id, doc_type, doc_id),
        )


async def _write(db: Any, basket_id: int, was: _Loaded, runs: int, events: int) -> None:
    """Write what changed in ``was.basket`` since it was read. It then had
    ``runs`` runs and ``events`` events."""
    b = was.basket
    # First, so that a concurrent change of the same basket waits here.
    updated = await db.execute(
        "UPDATE baskets SET state = ?, data = ?, queries = ?, updated_at = ?, "
        "archived_at = ?, row_version = row_version + 1 "
        "WHERE id = ? AND row_version = ?",
        (
            b.state,
            json.dumps(b.data),
            json.dumps(b.queries),
            b.updated_at,
            b.archived_at,
            basket_id,
            was.version,
        ),
    )
    if updated.rowcount != 1:
        raise _Conflict
    items = {_key(i): i for i in b.items}
    for doc_type, doc_id in was.item_data.keys() - items.keys():
        await db.execute(
            "DELETE FROM basket_items "
            "WHERE basket_id = ? AND doc_type = ? AND doc_id = ?",
            (basket_id, doc_type, doc_id),
        )
    changed: dict[Key, str] = {}
    added: list[BasketItem] = []
    for key, item in items.items():
        if key not in was.item_data:
            added.append(item)
        elif (value := json.dumps(item.data)) != was.item_data[key]:
            changed[key] = value
    await _save_item_data(db, basket_id, changed)
    if added:
        last = await (
            await db.execute(
                "SELECT COALESCE(MAX(n), 0) FROM basket_items WHERE basket_id = ?",
                (basket_id,),
            )
        ).fetchone()
        await _insert(
            db,
            "basket_items",
            f"basket_id, n, {_ITEM}",
            [
                (
                    basket_id,
                    n,
                    i.doc_type,
                    i.doc_id,
                    i.title,
                    i.path,
                    i.added_by,
                    i.added_at,
                    json.dumps(i.data),
                )
                for n, i in enumerate(added, last[0] + 1)
            ],
        )
    await _insert(
        db,
        "basket_runs",
        f"basket_id, {_RUN}",
        [
            (
                basket_id,
                r.n,
                r.transition,
                r.processor,
                r.from_state,
                r.state,
                json.dumps(r.options),
                r.started_by,
                r.started_at,
                r.finished_at,
                json.dumps(r.summary),
                r.message,
                r.done,
                int(time.time()),
            )
            for r in b.runs[runs:]
        ],
    )
    await _insert(
        db,
        "basket_events",
        "basket_id, n, happened_at, actor, transition, from_state, to_state, note",
        [
            (basket_id, n, e.at, e.by, e.transition, e.from_state, e.to_state, e.note)
            for n, e in enumerate(b.history[events:], events + 1)
        ],
    )


async def _mutate(
    owner: Owner,
    basket_id: int,
    change: Callable[[Basket], None],
    also: Callable[[Any], Awaitable[None]] | None = None,
) -> _Loaded:
    """Apply ``change`` to a fresh copy and write what it changed, in one
    transaction with ``also``. Starts over if the basket changed meanwhile.
    ``change`` raises WorkflowError to refuse."""
    storage = await open_storage()
    for _ in range(_WRITE_ATTEMPTS):
        async with storage.acquire() as db:
            loaded = await _load(db, owner, basket_id)
            b = loaded.basket
            runs, events = len(b.runs), len(b.history)
            change(b)
            b.updated_at = utc_now()
            try:
                await _write(db, basket_id, loaded, runs, events)
            except _Conflict:
                continue
            if also is not None:
                await also(db)
            await db.commit()
            loaded.items_total = len(b.items)
            return loaded
    raise WorkflowError("the basket is being changed by someone else; try again")


def _response(basket_id: int, loaded: _Loaded, offset: int = 0) -> BasketResponse:
    basket = loaded.basket
    w = get_workflow(basket.workflow)
    return BasketResponse(
        basket_id=basket_id,
        basket=basket,
        items_total=loaded.items_total,
        items_offset=offset,
        role=loaded.role,
        transitions=[
            TransitionInfo(
                id=t.id,
                label=t.label,
                target=t.target,
                processor=t.processor,
                confirm=t.confirm,
                in_place=t.in_place,
                failures_to_acknowledge=_unacknowledged(t, basket),
                options=_fields(PROCESSORS[t.processor].options) if t.processor else [],
            )
            for t in (
                []
                if basket.archived_at or loaded.role == "viewer"
                else w.available(basket.state)
            )
        ],
    )


def _first_page(basket_id: int, loaded: _Loaded) -> BasketResponse:
    loaded.basket.items = loaded.basket.items[:PAGE]
    for run in loaded.basket.runs:
        run.failures = run.failures[:MAX_FAILURES_SHOWN]
    return _response(basket_id, loaded)


async def create_basket(
    nc: NextcloudClient,
    workflow: str,
    name: str,
    data: dict[str, Any],
    folder: str | None = None,
) -> BasketResponse:
    """``folder``: an existing folder to make the basket's output folder in,
    instead of the workflow's own. It is made at once, so that a folder the user
    cannot write to is refused here and not when a run ends."""
    from nextcloud_mcp_server.baskets import access  # noqa: PLC0415

    w = get_workflow(workflow)
    name = _validate_name(name)
    checked = w.check_data(data)
    if folder and not w.folder:
        raise WorkflowError(f"a {w.title.lower()} has no output folder")
    path = f"{access.clean_folder(folder) if folder else w.folder}/{name}"
    storage, uid, now = await open_storage(), await uid_of(nc), utc_now()
    async with storage.acquire() as db:
        try:
            created = await db.execute(
                "INSERT INTO baskets (owner_uid, name, workflow, state, data, "
                "created_by, created_at, updated_at, folder) "
                "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?) "
                "RETURNING id",
                (
                    uid,
                    name,
                    w.id,
                    w.initial,
                    json.dumps(checked),
                    nc.username,
                    now,
                    now,
                    path if w.folder else None,
                ),
            )
            row = await created.fetchone()
            await db.commit()
        except IntegrityError as e:
            raise WorkflowError(f"{name!r} already exists") from e
    if folder:
        try:
            await access.make_folder(nc, row[0], path, new=True)
        except BaseException:
            with anyio.CancelScope(shield=True):
                async with storage.acquire() as db:
                    await db.execute("DELETE FROM baskets WHERE id = ?", (row[0],))
                    await db.commit()
            raise
    return await get_basket(nc, workflow, row[0])


async def list_baskets(
    nc: NextcloudClient, workflow: str, include_archived: bool = False
) -> BasketListResponse:
    """The user's own baskets and those shared with them."""
    from nextcloud_mcp_server.baskets.access import principals  # noqa: PLC0415

    w = get_workflow(workflow)
    storage, uid = await open_storage(), await uid_of(nc)
    async with storage.acquire() as db:
        mine, params = await principals(nc, db, workflow)
        shared = await (
            await db.execute(
                f"SELECT basket_id, role FROM basket_members WHERE {mine}", params
            )
        ).fetchall()
        # shortcut: one statement per request lists them all; page it once
        # someone has more baskets than a screen holds.
        visible = (
            "b.workflow = ? AND (b.owner_uid = ? OR b.id IN "
            f"(SELECT basket_id FROM basket_members WHERE {mine}))"
        )
        access = (workflow, uid, *params)
        stale = await (
            await db.execute(
                "SELECT r.basket_id, r.n, b.owner_uid FROM basket_runs r "
                f"JOIN baskets b ON b.id = r.basket_id WHERE {visible} "
                "AND r.state = 'running' AND r.heartbeat_at < ?",
                (*access, int(time.time()) - _STALE_SECONDS),
            )
        ).fetchall()
    for basket_id, n, owner_uid in stale:
        owner = (owner_uid, workflow)
        await _end_run(owner, basket_id, n, RunReport(), {}, {}, error=_STOPPED)
    async with storage.acquire() as db:
        rows = await (
            await db.execute(
                "SELECT b.id, b.owner_uid, b.name, b.state, b.updated_at, "
                "b.archived_at, (SELECT COUNT(*) FROM basket_items i "
                "WHERE i.basket_id = b.id) AS items FROM baskets b "
                f"WHERE {visible}"
                + ("" if include_archived else " AND b.archived_at IS NULL")
                + " ORDER BY b.updated_at DESC",
                access,
            )
        ).fetchall()
    editor = {r[0] for r in shared if r[1] == "editor"}

    def role(basket_id: int, owner_uid: str) -> Role:
        if owner_uid == uid:
            return "owner"
        return "editor" if basket_id in editor else "viewer"

    return BasketListResponse(
        baskets=[
            BasketSummary(
                basket_id=r["id"],
                name=r["name"],
                state=r["state"],
                state_label=w.state(r["state"]).label,
                items=r["items"],
                updated_at=r["updated_at"],
                archived=r["archived_at"] is not None,
                owner=r["owner_uid"],
                role=role(r["id"], r["owner_uid"]),
            )
            for r in rows
        ],
        workflow=workflow_info(w),
    )


async def get_basket(
    nc: NextcloudClient,
    workflow: str,
    basket_id: int,
    offset: int = 0,
    limit: int = PAGE,
) -> BasketResponse:
    loaded = await _open(nc, workflow, basket_id, offset, limit)
    return _response(basket_id, loaded, offset)


async def archive_basket(
    nc: NextcloudClient, workflow: str, basket_id: int, archived: bool = True
) -> BasketResponse:
    """Hide a finished basket from the list, or show it again. Deletes nothing."""

    def change(b: Basket) -> None:
        if not get_workflow(b.workflow).state(b.state).final:
            raise WorkflowError("only a finished basket can be archived")
        b.archived_at = utc_now() if archived else None

    return await change_and_show(nc, workflow, basket_id, change)


def _require_editable(basket: Basket) -> None:
    state = get_workflow(basket.workflow).state(basket.state)
    if not state.editable:
        raise WorkflowError(
            f"the basket is {state.label.lower()}: it cannot change now"
        )


def add_items(b: Basket, add: list[BasketItem], user: str, query: str | None) -> None:
    """Add what is not in the basket yet, and log the search it came from. An
    item that is there already takes over the ``data`` it is added with."""
    if add:
        _require_editable(b)
    now = utc_now()
    have = {_key(i): i for i in b.items}
    for item in add:
        if (there := have.get(_key(item))) is not None:
            there.data = {**there.data, **item.data}
            continue
        new = item.model_copy(update={"added_by": user, "added_at": now})
        have[_key(new)] = new
        b.items.append(new)
    if len(b.items) > MAX_ITEMS:
        raise WorkflowError(f"a basket holds at most {MAX_ITEMS} items")
    if query and query not in b.queries:
        if len(b.queries) >= MAX_QUERIES:
            raise WorkflowError(f"a basket logs at most {MAX_QUERIES} searches")
        b.queries.append(query)


async def change_items(
    nc: NextcloudClient,
    workflow: str,
    basket_id: int,
    add: list[BasketItem],
    remove: list[tuple[str, str]],
    query: str | None = None,
    data: dict[str, Any] | None = None,
) -> BasketResponse:
    def change(b: Basket) -> None:
        if remove or data is not None:
            _require_editable(b)
        gone = set(remove)
        b.items = [i for i in b.items if _key(i) not in gone]
        add_items(b, add, nc.username, query)
        if data is not None:
            b.data = get_workflow(b.workflow).check_data(data)

    return await change_and_show(nc, workflow, basket_id, change)


async def change_and_show(
    nc: NextcloudClient,
    workflow: str,
    basket_id: int,
    change: Callable[[Basket], None],
    also: Callable[[Any], Awaitable[None]] | None = None,
) -> BasketResponse:
    owner, role = await _authorize(nc, workflow, basket_id, "editor")
    loaded = await _mutate(owner, basket_id, change, also)
    loaded.role = role
    return _first_page(basket_id, loaded)


async def change_basket(
    nc: NextcloudClient,
    workflow: str,
    basket_id: int,
    change: Callable[[Basket], None],
) -> Basket:
    """For a plugin's own operations: apply ``change`` in one transaction. It
    raises WorkflowError to refuse, and checks the basket's state itself."""
    owner, _ = await _authorize(nc, workflow, basket_id, "editor")
    return (await _mutate(owner, basket_id, change)).basket


async def read_basket(nc: NextcloudClient, workflow: str, basket_id: int) -> Basket:
    """The whole basket, items unpaged."""
    return (await _open(nc, workflow, basket_id)).basket


def _unacknowledged(t: Transition, b: Basket) -> int:
    """How many failures of the last run ``t`` needs the user to acknowledge."""
    return b.runs[-1].counts.get("failed", 0) if t.needs_clean_run and b.runs else 0


async def transition(
    nc: NextcloudClient,
    background: Callable[[], Any],
    task_group: TaskGroup | None,
    workflow: str,
    basket_id: int,
    transition_id: str,
    options: dict[str, Any],
    *,
    approved: bool = False,
    acknowledge_failures: bool = False,
    before: Callable[[Basket], None] | None = None,
) -> BasketResponse:
    """Take ``transition_id`` from the basket's state. One with a processor
    locks the basket in its running state and starts the run in the
    background; ``background()`` builds the run's long-lived client.

    ``approved``: the caller checked the user's approval, which an ``in_place``
    transition needs. ``acknowledge_failures``: the user accepted the last
    run's failed items, which a ``needs_clean_run`` transition needs. ``before``
    runs on the basket in the same transaction, just before it moves on, and may
    change it or refuse with WorkflowError."""
    from nextcloud_mcp_server.baskets.access import output_folder  # noqa: PLC0415

    owner, role = await _authorize(nc, workflow, basket_id, "editor")
    run_n: list[int] = []
    checked: list[dict[str, Any]] = []

    def change(b: Basket) -> None:
        w = get_workflow(b.workflow)
        t = w.transition(b.state, transition_id)
        if t.in_place and not approved:
            raise WorkflowError(
                f"{t.label!r} changes existing files: the user must approve it first"
            )
        failures = _unacknowledged(t, b)
        if failures and not acknowledge_failures:
            raise WorkflowError(
                f"{failures} of the last run's items failed: check them and "
                f"acknowledge that before {t.label!r}"
            )
        if before is not None:
            before(b)
        event = BasketEvent(
            at=utc_now(),
            by=nc.username,
            transition=t.id,
            from_state=b.state,
            to_state=t.running or t.target,
            note=f"acknowledged {failures} failed items" if failures else "",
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

    # The run's client and folder first: failing to get one must not leave the
    # basket locked in its running state.
    current = (await get_basket(nc, workflow, basket_id, limit=1)).basket
    planned = get_workflow(current.workflow).transition(current.state, transition_id)
    folder, client = "", None
    if planned.processor:
        folder = await output_folder(nc, workflow, basket_id, role)
        client = await background()
    try:
        loaded = await _mutate(owner, basket_id, change)
    except BaseException:
        if client is not None:
            await client.close()
        raise
    if client is not None:
        if run_n and task_group is not None:
            task_group.start_soon(_run, client, owner, basket_id, run_n[0], folder)
        else:  # raced into a transition without a processor
            await client.close()
    loaded.role = role
    return _first_page(basket_id, loaded)


async def cancel_run(
    nc: NextcloudClient, workflow: str, basket_id: int
) -> BasketResponse:
    """Ask the running processor to stop. It finishes the items it is working
    on, then the basket goes back to the state the run started from."""
    await _authorize(nc, workflow, basket_id, "editor")
    await _open(nc, workflow, basket_id, limit=1)
    async with (await open_storage()).acquire() as db:
        asked = await db.execute(
            "UPDATE basket_runs SET cancel_requested = 1 "
            "WHERE basket_id = ? AND state = 'running'",
            (basket_id,),
        )
        await db.commit()
    if not asked.rowcount:
        raise WorkflowError("nothing is running")
    return await get_basket(nc, workflow, basket_id)


async def _run_items(
    nc: NextcloudClient,
    basket_id: int,
    n: int,
    basket: Basket,
    processor: Processor,
    report: RunReport,
    found: dict[Key, dict[str, Any]],
) -> None:
    """Run a per-item processor over the basket, ``concurrency`` at a time."""
    assert processor.run_item is not None
    run_item = processor.run_item
    shared = None
    if processor.prepare is not None:
        shared = await processor.prepare(nc, basket, basket.runs[n - 1].options)
    limit = anyio.CapacityLimiter(processor.concurrency)
    fatal: list[WorkflowError] = []

    async def one(item: BasketItem) -> None:
        async with limit:
            # An item is never interrupted halfway, only not started.
            if report.cancelled or fatal:
                return
            try:
                r = await run_item(nc, item, shared)
            except WorkflowError as e:
                fatal.append(e)
                return
            except Exception:
                logger.exception(
                    "Basket %s run %s: item %s failed", basket_id, n, item.doc_id
                )
                report.item(item.doc_type, item.doc_id, "failed", "unexpected error")
                return
        if r.data:
            item.data.update(r.data)
            found[_key(item)] = item.data
        report.item(item.doc_type, item.doc_id, r.outcome, r.detail)

    async with anyio.create_task_group() as workers:
        for item in basket.items:
            workers.start_soon(one, item)
    if fatal:
        raise fatal[0]


async def _beat(
    basket_id: int, n: int, report: RunReport, found: dict[Key, dict[str, Any]]
) -> None:
    """While run ``n`` works: save what it found, say it is alive, and pass on a
    request to cancel. Ends once the run is no longer this one's to finish."""
    while True:
        await anyio.sleep(_BEAT_SECONDS)
        saving = {k: json.dumps(v) for k, v in found.items()}
        try:
            async with (await open_storage()).acquire() as db:
                alive = await db.execute(
                    "UPDATE basket_runs SET heartbeat_at = ?, done = ? "
                    "WHERE basket_id = ? AND n = ? AND state = 'running' "
                    "RETURNING cancel_requested",
                    (int(time.time()), report.done(), basket_id, n),
                )
                row = await alive.fetchone()
                if row is None:  # ended as stale meanwhile
                    report.cancelled = True
                    return
                await _save_item_data(db, basket_id, saving)
                await db.commit()
        except Exception:  # the end of the run saves everything again
            logger.warning(
                "Could not save progress of basket %s", basket_id, exc_info=True
            )
            continue
        if row[0]:
            report.cancelled = True
        for key, value in saving.items():
            if key in found and json.dumps(found[key]) == value:
                del found[key]


async def _run(
    nc: NextcloudClient, owner: Owner, basket_id: int, n: int, folder: str = ""
) -> None:
    """Run processor ``n`` to the end, then move the basket on: to the
    transition's target, or back where it came from if the run failed or was
    cancelled."""
    report = RunReport()
    summary: dict[str, Any] = {}
    found: dict[Key, dict[str, Any]] = {}
    error = ""
    try:
        async with (await open_storage()).acquire() as db:
            basket = (await _load(db, owner, basket_id)).basket
        basket.folder = folder
        run = basket.runs[n - 1]
        processor = PROCESSORS[run.processor]
        async with anyio.create_task_group() as tg:
            tg.start_soon(_beat, basket_id, n, report, found)
            try:
                if processor.run is not None:
                    summary = await processor.run(nc, basket, run.options, report)
                else:
                    await _run_items(nc, basket_id, n, basket, processor, report, found)
            except Exception as e:
                # Caught here, as the task group would wrap it.
                if not report.cancelled:
                    logger.exception("Basket %s run %s failed", basket_id, n)
                    error = (
                        str(e)
                        if isinstance(e, (WorkflowError, HTTPStatusError))
                        else f"run failed ({type(e).__name__})"
                    )
            tg.cancel_scope.cancel()
    except Exception as e:
        logger.exception("Basket %s run %s failed", basket_id, n)
        error = error or f"run failed ({type(e).__name__})"
    outcomes = [o["outcome"] for o in report.outcomes]
    if outcomes and all(o == "failed" for o in outcomes):
        error = error or "every item failed: " + report.outcomes[0]["detail"]
    try:
        with anyio.CancelScope(shield=True):
            await _end_run(owner, basket_id, n, report, summary, found, error=error)
    except Exception:
        logger.exception("Could not record the end of basket %s run %s", basket_id, n)
    finally:
        await nc.close()


async def _end_run(
    owner: Owner,
    basket_id: int,
    n: int,
    report: RunReport,
    summary: dict[str, Any],
    found: dict[Key, dict[str, Any]],
    *,
    error: str,
) -> None:
    """Record the end of run ``n`` and move the basket on, unless that already
    happened."""
    state = "cancelled" if report.cancelled else "failed" if error else "done"
    message = "cancelled" if report.cancelled else error
    at = utc_now()

    def move(b: Basket) -> None:
        run = b.runs[n - 1]
        t = get_workflow(b.workflow).transition(run.from_state, run.transition)
        if run.state != "running" or b.state != t.running:
            raise _Ended
        for item in b.items:
            if data := found.get(_key(item)):
                item.data.update(data)
        to = t.target if state == "done" else run.from_state
        b.history.append(
            BasketEvent(
                at=at,
                by=run.started_by,
                transition=t.id,
                from_state=b.state,
                to_state=to,
                note="" if state == "done" else message,
            )
        )
        b.state = to

    async def record(db: Any) -> None:
        await db.execute(
            "UPDATE basket_runs SET state = ?, message = ?, summary = ?, "
            "finished_at = ?, "  # a run ended as stale keeps its last progress
            "done = CASE WHEN ? > done THEN ? ELSE done END "
            "WHERE basket_id = ? AND n = ?",
            (
                state,
                message,
                json.dumps(summary),
                at,
                report.done(),
                report.done(),
                basket_id,
                n,
            ),
        )
        await _insert(
            db,
            "basket_outcomes",
            "basket_id, run_n, doc_type, doc_id, outcome, detail",
            [
                (basket_id, n, o["doc_type"], o["doc_id"], o["outcome"], o["detail"])
                for o in report.outcomes
            ],
        )

    try:
        await _mutate(owner, basket_id, move, record)
    except _Ended:
        logger.warning("Basket %s run %s had already ended", basket_id, n)


class _Ended(Exception):
    """The run was ended by another request or replica."""
