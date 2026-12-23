"""Adding many documents to a basket at once (ADR-046 §5): everything a search
finds, or everything in a folder. Found and added on the server, so thousands of
ids never pass through a page or a model."""

import posixpath
from collections.abc import Iterable

from httpx2 import HTTPStatusError
from nextcloud_client import NextcloudClient
from nextcloud_client.webdav import like_predicate

from nextcloud_mcp_server.baskets import store
from nextcloud_mcp_server.baskets.models import (
    MAX_ITEMS,
    Basket,
    BasketItem,
    BulkAddResponse,
)
from nextcloud_mcp_server.baskets.workflow import WorkflowError
from nextcloud_mcp_server.capabilities import allowed_doc_types
from nextcloud_mcp_server.config import get_settings
from nextcloud_mcp_server.utils.validation import parse_modified_timestamp


async def add_from_search(
    nc: NextcloudClient,
    workflow: str,
    basket_id: int,
    query: str,
    folders: Iterable[str] = (),
    doc_types: Iterable[str] = (),
    modified_after: str | int | None = None,
    modified_before: str | int | None = None,
) -> BulkAddResponse:
    """Add every indexed document whose text contains ``query`` as a phrase, or
    whose path contains its words, that passes the filters and that the user can
    open."""
    # Lazy: baskets also work where there is no search index.
    from nextcloud_mcp_server.search.access_filter import (  # noqa: PLC0415
        FolderLookupError,
        FolderNotFoundError,
        list_accessible_scope,
        normalize_path_prefixes,
        resolve_prefix_folder_ids,
    )
    from nextcloud_mcp_server.search.exact import ExactMatchAlgorithm  # noqa: PLC0415
    from nextcloud_mcp_server.search.verification import (  # noqa: PLC0415
        verify_search_results,
    )

    if not get_settings().vector_sync_enabled:
        raise WorkflowError("this server has no search index; add a folder instead")
    prefixes = normalize_path_prefixes(None, list(folders))
    try:
        after = parse_modified_timestamp(modified_after, param_name="modified_after")
        before = parse_modified_timestamp(modified_before, param_name="modified_before")
    except ValueError as e:
        raise WorkflowError(str(e)) from e
    if after is not None and before is not None and after > before:
        raise WorkflowError("modified_after must be on or before modified_before")
    try:
        folder_ids = (
            await resolve_prefix_folder_ids(nc.webdav, path_prefixes=prefixes)
            if prefixes
            else []
        )
    except FolderNotFoundError as e:
        raise WorkflowError(f"there is no folder {', '.join(e.folders)}") from e
    except FolderLookupError as e:
        raise WorkflowError(str(e)) from e
    # The same limits as the search tool: shares, and what the admin allows.
    scope = await list_accessible_scope(nc.sharing, nc.username)
    allowed = await allowed_doc_types(nc, nc.username)
    if wanted := sorted(set(doc_types)):
        allowed = set(wanted) if allowed is None else allowed & set(wanted)
    algorithm = ExactMatchAlgorithm()
    found = []
    for doc_type in [None] if allowed is None else sorted(allowed):
        found += await algorithm.search(
            query,
            nc.username,
            doc_type=doc_type,
            modified_after=after,
            modified_before=before,
            accessible_owners=scope.owners,
            shared_root_ids=scope.share_root_ids,
            path_prefixes=prefixes,
            path_prefix_folder_ids=folder_ids,
        )
    found, _ = await verify_search_results(nc, found)
    found.sort(key=lambda r: (r.doc_type, r.title or ""))
    items = [
        BasketItem(
            doc_type=r.doc_type,
            doc_id=str(r.id),
            title=r.title or "",
            path=str((r.metadata or {}).get("path") or ""),
        )
        for r in found
    ]
    logged = f"every document with “{query}”"
    if prefixes:
        logged += f" in {', '.join(prefixes)}"
    if wanted:
        logged += f", of type {', '.join(wanted)}"
    if modified_after:
        logged += f", modified after {modified_after}"
    if modified_before:
        logged += f", modified before {modified_before}"
    return await _add(nc, workflow, basket_id, items, logged, algorithm.truncated)


async def files_in(
    nc: NextcloudClient, path: str, recursive: bool = True
) -> list[BasketItem]:
    """The files in a folder that the user and the access policy allow."""
    from nextcloud_mcp_server.server.tag_exclusion import (  # noqa: PLC0415
        get_file_access_policy,
    )

    path = "/" + path.strip("/")
    policy = await get_file_access_policy(nc.webdav)
    try:
        rows = await nc.webdav.search_files_all(
            scope=path.strip("/"),
            where_conditions=like_predicate("d:displayname", "%"),
            properties=["fileid", "getcontenttype", "resourcetype"],
        )
    except HTTPStatusError as e:
        if e.response.status_code == 404:
            raise WorkflowError(f"there is no folder {path}") from e
        raise
    items = []
    for row in rows:
        full = "/" + str(row["path"]).strip("/")
        if (
            row.get("is_directory")
            or row.get("content_type") == "httpd/unix-directory"
            or row.get("file_id") is None
            or not (recursive or posixpath.dirname(full) == path)
            or not policy.permits(full)
        ):
            continue
        items.append(
            BasketItem(
                doc_type="file",
                doc_id=str(row["file_id"]),
                title=posixpath.basename(full),
                path=full,
            )
        )
    return sorted(items, key=lambda i: i.path.casefold())


async def add_folder(
    nc: NextcloudClient,
    workflow: str,
    basket_id: int,
    path: str,
    recursive: bool = True,
) -> BulkAddResponse:
    """Add the files in a folder, indexed or not."""
    items = await files_in(nc, path, recursive)
    logged = f"folder: /{path.strip('/')}" + ("" if recursive else " (no subfolders)")
    return await _add(nc, workflow, basket_id, items, logged, False)


async def _add(
    nc: NextcloudClient,
    workflow: str,
    basket_id: int,
    found: list[BasketItem],
    logged: str,
    truncated: bool,
) -> BulkAddResponse:
    # What an earlier search found again, and what did not fit: filled in under
    # the transaction, which may run ``change`` more than once.
    tally = {"added": 0, "duplicates": 0, "left_out": 0}

    def change(b: Basket) -> None:
        have = {(i.doc_type, i.doc_id) for i in b.items}
        unique = {(i.doc_type, i.doc_id): i for i in found}
        new = [i for k, i in unique.items() if k not in have]
        fits = new[: max(0, MAX_ITEMS - len(b.items))]
        tally.update(
            added=len(fits),
            duplicates=len(unique) - len(new),
            left_out=len(new) - len(fits),
        )
        store.add_items(b, fits, nc.username, f"{logged} ({len(unique)} found)")

    response = await store.change_and_show(nc, workflow, basket_id, change)
    return BulkAddResponse(
        **response.model_dump(exclude={"success", "timestamp"}),
        **tally,
        search_truncated=truncated,
    )
