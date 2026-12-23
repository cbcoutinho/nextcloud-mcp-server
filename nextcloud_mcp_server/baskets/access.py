"""Who may do what with a basket, and sharing it (ADR-046 §3).

A basket has one owner, and members: Nextcloud users or groups, as ``viewer``
(read) or ``editor`` (change it and move it on). Its output folder is shared
with them in Nextcloud, with the owner's credentials. Documents are not: every
member opens those, and runs use them, with their own access.
"""

import logging
import time
from typing import Any

from httpx2 import HTTPStatusError
from nextcloud_client import NextcloudClient

from nextcloud_mcp_server.baskets import store
from nextcloud_mcp_server.baskets.models import (
    Basket,
    BasketEvent,
    BasketMember,
    BasketResponse,
    MemberType,
    PeopleResponse,
    Person,
    Role,
)
from nextcloud_mcp_server.baskets.workflow import WorkflowError, get_workflow

logger = logging.getLogger(__name__)

MAX_MEMBERS = 100
_GROUPS_SECONDS = 300
_SHARE_TYPES: dict[MemberType, int] = {"user": 0, "group": 1}
_PERMISSIONS = {"viewer": 1, "editor": 15}  # read; read, update, create, delete
# UID -> (when read, groups). Someone removed from a group keeps the group's
# baskets for up to _GROUPS_SECONDS, though only documents they can read.
_groups: dict[str, tuple[float, list[str]]] = {}


async def _groups_of(nc: NextcloudClient, uid: str) -> list[str]:
    read_at, groups = _groups.get(uid, (0.0, []))
    if read_at and time.monotonic() - read_at < _GROUPS_SECONDS:
        return groups
    try:
        groups = await nc.users.get_current_user_groups()
    except Exception:
        # Closed: without an answer, only what is shared with the user directly.
        logger.warning("Could not read the user's groups", exc_info=True)
        return []
    _groups[uid] = (time.monotonic(), groups)
    return groups


async def principals(nc: NextcloudClient, db: Any, workflow: str) -> tuple[str, list]:
    """SQL that is true for a ``basket_members`` row naming this user or one of
    their groups, and its parameters."""
    uid = await store.uid_of(nc)
    any_group = await (
        await db.execute(
            "SELECT 1 FROM basket_members m JOIN baskets b ON b.id = m.basket_id "
            "WHERE m.principal_type = 'group' AND b.workflow = ? LIMIT 1",
            (workflow,),
        )
    ).fetchone()
    groups = await _groups_of(nc, uid) if any_group else []
    sql = "(principal_type = 'user' AND principal_id = ?)"
    if groups:
        marks = ", ".join("?" * len(groups))
        sql += f" OR (principal_type = 'group' AND principal_id IN ({marks}))"
    return f"({sql})", [uid, *groups]


async def authorize(
    nc: NextcloudClient, workflow: str, basket_id: int, need: Role = "viewer"
) -> tuple[store.Owner, Role]:
    """The basket's owner and this user's role. A basket they have no part in
    looks like one that does not exist."""
    uid = await store.uid_of(nc)
    async with (await store.open_storage()).acquire() as db:
        found = await (
            await db.execute(
                "SELECT owner_uid FROM baskets WHERE id = ? AND workflow = ?",
                (basket_id, workflow),
            )
        ).fetchone()
        if found is None:
            raise store.BasketNotFound(f"no basket {basket_id}")
        owner = (found[0], workflow)
        if found[0] == uid:
            return owner, "owner"
        mine, params = await principals(nc, db, workflow)
        rows = await (
            await db.execute(
                f"SELECT role FROM basket_members WHERE basket_id = ? AND {mine}",
                (basket_id, *params),
            )
        ).fetchall()
    roles = {r[0] for r in rows}
    if not roles:
        raise store.BasketNotFound(f"no basket {basket_id}")
    role: Role = "editor" if "editor" in roles else "viewer"
    if need == "owner":
        raise WorkflowError("only the owner can do this")
    if need == "editor" and role == "viewer":
        raise WorkflowError("this is shared with you to view, not to change")
    return owner, role


def clean_folder(folder: str) -> str:
    """The user's ``folder`` as an absolute path, "" for the root."""
    parts = [p for p in folder.strip().split("/") if p]
    if any(p in (".", "..") for p in parts):
        raise WorkflowError("a folder cannot contain '.' or '..'")
    return "".join(f"/{p}" for p in parts)


async def make_folder(
    nc: NextcloudClient, basket_id: int, path: str, *, new: bool = False
) -> None:
    """Make the basket's output folder and remember its file id. ``new``
    refuses a folder that exists: sharing the basket would share what is in it."""
    parent = path.rsplit("/", 1)[0] or "/"
    try:
        made = await nc.webdav.create_directory(path)
    except HTTPStatusError as e:
        why = {
            403: f"you cannot add folders to {parent}",
            404: f"there is no folder {parent}",
            409: f"there is no folder {parent}",
        }.get(e.response.status_code, f"HTTP {e.response.status_code}")
        raise WorkflowError(f"could not create the folder {path}: {why}") from e
    if new and made["status_code"] == 405:
        raise WorkflowError(f"{path} already exists: choose another name or folder")
    folder_id = await nc.webdav.get_fileid(path)
    if folder_id is None:
        raise WorkflowError(f"could not create the folder {path}")
    async with (await store.open_storage()).acquire() as db:
        await db.execute(
            "UPDATE baskets SET folder_id = ? WHERE id = ?", (folder_id, basket_id)
        )
        await db.commit()


async def output_folder(
    nc: NextcloudClient, workflow: str, basket_id: int, role: Role
) -> str:
    """Where this user finds the basket's output folder, or "" for a workflow
    without one. The owner's is created when it is missing."""
    root = get_workflow(workflow).folder
    if not root:
        return ""
    async with (await store.open_storage()).acquire() as db:
        row = await (
            await db.execute(
                "SELECT name, folder_id, folder FROM baskets WHERE id = ?", (basket_id,)
            )
        ).fetchone()
    name, folder_id, chosen = row
    if folder_id is not None:
        found = await nc.webdav.find_files_by_ids([int(folder_id)])
        if found:
            return "/" + str(found[0]["path"]).strip("/")
    if role != "owner":
        raise WorkflowError(
            f"you cannot open the folder of {name!r}: accept its share in Files, "
            "or ask the owner to share it with you again"
        )
    path = chosen or f"{root}/{name}"
    if path == f"{root}/{name}":
        await nc.webdav.create_directory(root)  # 405 when it exists: fine
    await make_folder(nc, basket_id, path)
    return path


def _event(nc: NextcloudClient, b: Basket, note: str) -> BasketEvent:
    return BasketEvent(
        at=store.utc_now(),
        by=nc.username,
        transition="sharing",
        from_state=b.state,
        to_state=b.state,
        note=note,
    )


async def _share_id(
    basket_id: int, member_type: MemberType, member: str
) -> tuple[bool, str | None, str | None]:
    """Whether they are a member, the folder share made for them, and their role."""
    async with (await store.open_storage()).acquire() as db:
        row = await (
            await db.execute(
                "SELECT share_id, role FROM basket_members WHERE basket_id = ? "
                "AND principal_type = ? AND principal_id = ?",
                (basket_id, member_type, member),
            )
        ).fetchone()
    return (False, None, None) if row is None else (True, row[0], row[1])


async def _unshare_folder(nc: NextcloudClient, share_id: str) -> None:
    try:
        await nc.sharing.delete_share(int(share_id))
    except HTTPStatusError as e:
        if e.response.status_code != 404:  # 404: already gone
            raise WorkflowError(
                f"Nextcloud did not stop sharing the folder "
                f"(HTTP {e.response.status_code})"
            ) from e


async def _share_folder(
    nc: NextcloudClient,
    path: str,
    member_type: MemberType,
    member: str,
    permissions: int,
    share_id: str | None,
) -> dict[str, Any]:
    try:
        if share_id is not None:
            try:
                return await nc.sharing.update_share(int(share_id), permissions)
            except HTTPStatusError as e:
                if e.response.status_code != 404:  # 404: removed by hand
                    raise
        return await nc.sharing.create_share(
            path, member, _SHARE_TYPES[member_type], permissions
        )
    except (HTTPStatusError, RuntimeError, ValueError) as e:
        why = f"HTTP {e.response.status_code}" if isinstance(e, HTTPStatusError) else e
        raise WorkflowError(
            f"Nextcloud did not share {path} with {member!r} ({why}): check that "
            "they exist, and that the folder is not shared with them already"
        ) from e


async def share_basket(
    nc: NextcloudClient,
    workflow: str,
    basket_id: int,
    member: str,
    member_type: MemberType = "user",
    role: Role = "editor",
) -> BasketResponse:
    """Give a user or group a part in the basket, or change it, and share its
    output folder to match. They are not added if Nextcloud refuses the share."""
    if role not in _PERMISSIONS:
        raise WorkflowError("a member is a viewer or an editor")
    owner, _ = await authorize(nc, workflow, basket_id, "owner")
    member = member.strip()
    if not member or (member_type == "user" and member == owner[0]):
        raise WorkflowError("name someone other than the owner")
    was_member, share_id, old_role = await _share_id(basket_id, member_type, member)
    made: str | None = None
    if path := await output_folder(nc, workflow, basket_id, "owner"):
        share = await _share_folder(
            nc, path, member_type, member, _PERMISSIONS[role], share_id
        )
        # Nextcloud's spelling of the name is the one membership is matched on.
        member = str(share.get("share_with") or member)
        if str(share["id"]) != share_id:
            made = share_id = str(share["id"])

    def change(b: Basket) -> None:
        if not was_member and len(b.members) >= MAX_MEMBERS:
            raise WorkflowError(f"at most {MAX_MEMBERS} members")
        b.members = [
            m for m in b.members if (m.member_type, m.member) != (member_type, member)
        ] + [BasketMember(member=member, member_type=member_type, role=role)]
        b.history.append(_event(nc, b, f"shared with {member} ({role})"))

    async def write(db: Any) -> None:
        await db.execute(
            "INSERT INTO basket_members "
            "(basket_id, principal_type, principal_id, role, share_id) "
            "VALUES (?, ?, ?, ?, ?) "
            "ON CONFLICT (basket_id, principal_type, principal_id) "
            "DO UPDATE SET role = excluded.role, share_id = excluded.share_id",
            (basket_id, member_type, member, role, share_id),
        )

    try:
        return await store.change_and_show(nc, workflow, basket_id, change, write)
    except BaseException:
        # Never leave the folder open to someone who is not a member.
        if made is not None:
            await _unshare_folder(nc, made)
        elif share_id is not None and old_role in _PERMISSIONS and old_role != role:
            # The share kept its id but got the new role's permissions: give the
            # old ones back, so folder and membership agree.
            await nc.sharing.update_share(int(share_id), _PERMISSIONS[old_role])
        raise


async def unshare_basket(
    nc: NextcloudClient,
    workflow: str,
    basket_id: int,
    member: str,
    member_type: MemberType = "user",
) -> BasketResponse:
    """Take a member off the basket and stop sharing its output folder with
    them."""
    await authorize(nc, workflow, basket_id, "owner")
    was_member, share_id, _ = await _share_id(basket_id, member_type, member)
    if not was_member:
        raise WorkflowError(f"{member!r} is not a member")
    if share_id is not None:
        await _unshare_folder(nc, share_id)

    def change(b: Basket) -> None:
        b.members = [
            m for m in b.members if (m.member_type, m.member) != (member_type, member)
        ]
        b.history.append(_event(nc, b, f"no longer shared with {member}"))

    async def write(db: Any) -> None:
        await db.execute(
            "DELETE FROM basket_members WHERE basket_id = ? "
            "AND principal_type = ? AND principal_id = ?",
            (basket_id, member_type, member),
        )

    return await store.change_and_show(nc, workflow, basket_id, change, write)


async def find_people(nc: NextcloudClient, query: str) -> PeopleResponse:
    """The users and groups this user may share with, by name. An account's id
    need not look like its name (LDAP, single sign-on)."""
    types = {number: name for name, number in _SHARE_TYPES.items()}
    return PeopleResponse(
        people=[
            Person(member=s["id"], member_type=types[s["share_type"]], label=s["label"])
            for s in await nc.sharing.search_sharees(query, list(types))
            if s["share_type"] in types
        ]
    )
