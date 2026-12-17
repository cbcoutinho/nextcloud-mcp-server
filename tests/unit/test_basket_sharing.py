"""Sharing a basket (ADR-046 §3): who may do what, and the folder shared to match."""

from types import SimpleNamespace

import anyio
import httpx2
import pytest

from nextcloud_mcp_server.auth import storage
from nextcloud_mcp_server.auth.storage import RefreshTokenStorage
from nextcloud_mcp_server.baskets import access, store
from nextcloud_mcp_server.baskets.models import BasketItem
from nextcloud_mcp_server.baskets.workflow import (
    PROCESSORS,
    WORKFLOWS,
    Processor,
    State,
    Transition,
    Workflow,
    WorkflowError,
)

pytestmark = pytest.mark.unit


def _refused(status: int) -> httpx2.HTTPStatusError:
    request = httpx2.Request("POST", "http://nc/shares")
    return httpx2.HTTPStatusError(
        str(status), request=request, response=httpx2.Response(status, request=request)
    )


class Nextcloud:
    """Folders, shares and groups; a share puts the folder in a member's root."""

    def __init__(self) -> None:
        self.folders: dict[str, str] = {}  # the owner's path -> file id
        self.shares: dict[int, dict] = {}
        self.groups: dict[str, list[str]] = {}
        self.refuse: int | None = None  # a share
        self.refuse_folder: int | None = None
        self.made = 0

    def user(self, uid: str) -> SimpleNamespace:
        async def nothing():
            return None

        async def create_directory(path):
            if self.refuse_folder:
                raise _refused(self.refuse_folder)
            if path in self.folders:
                return {"status_code": 405}
            self.folders[path] = str(len(self.folders) + 1)
            return {"status_code": 201}

        async def get_fileid(path):
            return self.folders.get(path)

        async def find_files_by_ids(ids):
            at = {v: k for k, v in self.folders.items()}[str(ids[0])]
            if uid == "owner":
                return [{"path": at}]
            mine = {uid, *self.groups.get(uid, [])}
            shared = any(
                s["path"] == at and s["share_with"] in mine
                for s in self.shares.values()
            )
            return [{"path": "/" + at.rsplit("/", 1)[1]}] if shared else []

        async def create_share(path, share_with, share_type, permissions):
            if self.refuse:
                raise _refused(self.refuse)
            self.made += 1
            self.shares[self.made] = {
                "id": self.made,
                "path": path,
                "share_with": share_with,
                "type": share_type,
                "permissions": permissions,
            }
            return self.shares[self.made]

        async def update_share(share_id, permissions):
            if share_id not in self.shares:
                raise _refused(404)
            self.shares[share_id]["permissions"] = permissions
            return self.shares[share_id]

        async def delete_share(share_id):
            if share_id not in self.shares:
                raise _refused(404)
            del self.shares[share_id]

        async def get_current_user_groups():
            if uid == "cut-off":
                raise _refused(500)
            return self.groups.get(uid, [])

        return SimpleNamespace(
            username=uid,
            close=nothing,
            webdav=SimpleNamespace(
                _ensure_principal_id=nothing,
                _principal_discovered=True,
                _principal_or_username=lambda: uid,
                create_directory=create_directory,
                get_fileid=get_fileid,
                find_files_by_ids=find_files_by_ids,
            ),
            sharing=SimpleNamespace(
                create_share=create_share,
                update_share=update_share,
                delete_share=delete_share,
            ),
            users=SimpleNamespace(get_current_user_groups=get_current_user_groups),
        )


@pytest.fixture
async def cloud(tmp_path, monkeypatch):
    shared = RefreshTokenStorage(db_path=str(tmp_path / "server.db"))
    await shared.initialize()
    monkeypatch.setattr(storage, "_shared_instance", shared)
    monkeypatch.setattr(store, "_uids", {})
    monkeypatch.setattr(store, "_BEAT_SECONDS", 0.01)
    monkeypatch.setattr(access, "_groups", {})
    folders: list[str] = []

    async def run(_nc, basket, _options, report):
        folders.append(basket.folder)
        for i in basket.items:
            report.item(i.doc_type, i.doc_id, "ok")
        return {}

    monkeypatch.setitem(PROCESSORS, "p", Processor("p", "P", run=run))
    states = (State("a", "A", editable=True), State("r", "R"), State("b", "B"))
    go = Transition("go", "Go", ("a",), "b", "p", "r")
    monkeypatch.setitem(
        WORKFLOWS, "w", Workflow("w", "W", "", states, "a", (go,), folder="/Out")
    )
    nextcloud = Nextcloud()
    nextcloud.ran_in = folders
    return nextcloud


async def _make(cloud) -> int:
    owner = cloud.user("owner")
    made = await store.create_basket(owner, "w", "B", {})
    item = BasketItem(doc_type="file", doc_id="1")
    await store.change_items(owner, "w", made.basket_id, [item], [])
    return made.basket_id


async def _writes(nc, basket_id: int) -> list:
    """Every way to change a basket, as calls that have not been made."""

    async def background():
        return nc

    async def go():
        refused = None
        async with anyio.create_task_group() as tg:
            try:
                await store.transition(nc, background, tg, "w", basket_id, "go", {})
            except WorkflowError as e:  # not wrapped in an ExceptionGroup
                refused = e
        if refused:
            raise refused

    item = BasketItem(doc_type="file", doc_id="2")
    return [
        lambda: store.change_items(nc, "w", basket_id, [item], []),
        lambda: store.change_basket(nc, "w", basket_id, lambda b: None),
        lambda: store.cancel_run(nc, "w", basket_id),
        lambda: store.archive_basket(nc, "w", basket_id),
        go,
    ]


async def test_a_viewer_reads_and_can_change_nothing(cloud):
    basket_id = await _make(cloud)
    viewer = cloud.user("vi")
    await access.share_basket(
        cloud.user("owner"), "w", basket_id, "vi", "user", "viewer"
    )
    seen = await store.get_basket(viewer, "w", basket_id)
    assert (seen.role, seen.items_total, seen.transitions) == ("viewer", 1, [])
    (listed,) = (await store.list_baskets(viewer, "w")).baskets
    assert (listed.role, listed.owner) == ("viewer", "owner")
    for write in await _writes(viewer, basket_id):
        with pytest.raises(WorkflowError, match="to view"):
            await write()
    after = await store.get_basket(viewer, "w", basket_id)
    assert (after.items_total, after.basket.state) == (1, "a")


async def test_an_editor_in_a_group_redacts_into_the_shared_folder(cloud):
    cloud.groups["ed"] = ["team"]
    basket_id = await _make(cloud)
    await access.share_basket(
        cloud.user("owner"), "w", basket_id, "team", "group", "editor"
    )
    editor = cloud.user("ed")
    assert (await store.get_basket(editor, "w", basket_id)).role == "editor"
    await (await _writes(editor, basket_id))[-1]()
    done = await store.get_basket(editor, "w", basket_id)
    assert (done.basket.state, done.basket.runs[0].started_by) == ("b", "ed")
    assert cloud.ran_in == ["/B"]  # where the share puts it, not the owner's path


async def test_only_the_owner_shares(cloud):
    basket_id = await _make(cloud)
    await access.share_basket(cloud.user("owner"), "w", basket_id, "ed")
    with pytest.raises(WorkflowError, match="only the owner"):
        await access.share_basket(cloud.user("ed"), "w", basket_id, "friend")
    with pytest.raises(WorkflowError, match="only the owner"):
        await access.unshare_basket(cloud.user("ed"), "w", basket_id, "ed")
    # To anyone else it does not exist.
    for call in (
        access.share_basket(cloud.user("x"), "w", basket_id, "x"),
        store.get_basket(cloud.user("x"), "w", basket_id),
    ):
        with pytest.raises(store.BasketNotFound):
            await call
    assert (await store.list_baskets(cloud.user("x"), "w")).baskets == []


async def test_the_folder_share_follows_the_role_and_ends_with_membership(cloud):
    basket_id = await _make(cloud)
    owner, member = cloud.user("owner"), cloud.user("m")
    await access.share_basket(owner, "w", basket_id, "m", "user", "viewer")
    assert [(s["path"], s["permissions"]) for s in cloud.shares.values()] == [
        ("/Out/B", 1)
    ]
    shared = await access.share_basket(owner, "w", basket_id, "m", "user", "editor")
    assert [s["permissions"] for s in cloud.shares.values()] == [15]
    assert [(m.member, m.role) for m in shared.basket.members] == [("m", "editor")]
    await access.unshare_basket(owner, "w", basket_id, "m")
    assert cloud.shares == {}
    with pytest.raises(store.BasketNotFound):
        await store.get_basket(member, "w", basket_id)


async def test_a_share_nextcloud_refuses_adds_nobody(cloud):
    basket_id = await _make(cloud)
    cloud.refuse = 403
    with pytest.raises(WorkflowError, match="did not share"):
        await access.share_basket(cloud.user("owner"), "w", basket_id, "m")
    with pytest.raises(store.BasketNotFound):
        await store.get_basket(cloud.user("m"), "w", basket_id)


async def test_a_member_who_cannot_be_added_keeps_no_share(cloud, monkeypatch):
    monkeypatch.setattr(access, "MAX_MEMBERS", 1)
    basket_id = await _make(cloud)
    owner = cloud.user("owner")
    await access.share_basket(owner, "w", basket_id, "one")
    with pytest.raises(WorkflowError, match="at most 1"):
        await access.share_basket(owner, "w", basket_id, "two")
    assert [s["share_with"] for s in cloud.shares.values()] == ["one"]


async def test_a_share_removed_by_hand_is_made_again_and_can_be_ended(cloud):
    basket_id = await _make(cloud)
    owner = cloud.user("owner")
    await access.share_basket(owner, "w", basket_id, "m")
    cloud.shares.clear()
    # The member cannot find the folder: refused, and the basket is not locked.
    with pytest.raises(WorkflowError, match="cannot open the folder"):
        await (await _writes(cloud.user("m"), basket_id))[-1]()
    assert (await store.get_basket(owner, "w", basket_id)).basket.state == "a"
    await access.share_basket(owner, "w", basket_id, "m", "user", "viewer")
    assert [s["permissions"] for s in cloud.shares.values()] == [1]
    cloud.shares.clear()
    left = await access.unshare_basket(owner, "w", basket_id, "m")
    assert left.basket.members == []


async def test_without_an_answer_about_groups_nothing_is_shown(cloud):
    cloud.groups["cut-off"] = ["team"]
    basket_id = await _make(cloud)
    await access.share_basket(cloud.user("owner"), "w", basket_id, "team", "group")
    with pytest.raises(store.BasketNotFound):
        await store.get_basket(cloud.user("cut-off"), "w", basket_id)


async def test_adding_an_item_again_updates_its_data(cloud):
    basket_id = await _make(cloud)
    owner = cloud.user("owner")
    again = BasketItem(doc_type="file", doc_id="1", data={"reason": "named in it"})
    await store.change_items(owner, "w", basket_id, [again], [])
    (item,) = (await store.get_basket(owner, "w", basket_id)).basket.items
    assert item.data == {"reason": "named in it"}


async def test_the_output_folder_goes_where_the_owner_chose(cloud):
    owner = cloud.user("owner")
    made = await store.create_basket(owner, "w", "B", {}, "HR/Cases/")
    assert made.basket.output_folder == "/HR/Cases/B"
    assert list(cloud.folders) == ["/HR/Cases/B"]  # at once, and no other
    await access.share_basket(owner, "w", made.basket_id, "m")
    assert [s["path"] for s in cloud.shares.values()] == ["/HR/Cases/B"]


@pytest.mark.parametrize(
    ("folder", "status", "why"),
    [
        ("/HR", 403, "cannot add folders to /HR"),
        ("/HR", 409, "no folder /HR"),
        ("/Used", None, "already exists"),  # sharing would expose what is in it
        ("/HR/../x", None, "cannot contain"),
    ],
)
async def test_a_folder_that_cannot_be_used_makes_no_basket(cloud, folder, status, why):
    owner = cloud.user("owner")
    cloud.folders["/Used/B"], cloud.refuse_folder = "9", status
    with pytest.raises(WorkflowError, match=why):
        await store.create_basket(owner, "w", "B", {}, folder)
    assert (await store.list_baskets(owner, "w")).baskets == []


async def test_a_role_that_is_not_saved_leaves_the_folder_as_it_was(cloud, monkeypatch):
    basket_id = await _make(cloud)
    owner = cloud.user("owner")
    await access.share_basket(owner, "w", basket_id, "m", "user", "viewer")

    async def fail(*args, **kwargs):
        raise RuntimeError("database gone")

    monkeypatch.setattr(store, "change_and_show", fail)
    with pytest.raises(RuntimeError):
        await access.share_basket(owner, "w", basket_id, "m", "user", "editor")
    assert [s["permissions"] for s in cloud.shares.values()] == [1]
