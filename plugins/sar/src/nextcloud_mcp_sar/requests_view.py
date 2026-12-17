"""Subject access requests: collect documents about a person, review
them, export one redacted archive and record its disclosure.

``ui://sar/requests.html`` and its tools, over a basket that follows the ``sar``
workflow. A host opens the view from its menu and a model calls the same tools.
"""

import functools
from collections.abc import Awaitable, Callable
from pathlib import Path
from typing import Annotated, Any, Literal, TypeVar, cast

from mcp.server.mcpserver import Context
from mcp.server.mcpserver.exceptions import ToolError
from pydantic import Field

from nextcloud_mcp_sar.models import SarItem
from nextcloud_mcp_sar.workflow import WORKFLOW
from nextcloud_mcp_server.plugin_api import (
    MAX_PATH_PREFIXES,
    BasketItem,
    BasketListResponse,
    BasketResponse,
    BulkAddResponse,
    ItemRef,
    PeopleResponse,
    SemanticSearchResponse,
    WorkflowError,
    add_folder,
    add_from_search,
    app_tool,
    archive_basket,
    background_task_group,
    cancel_run,
    change_basket_items,
    create_basket,
    find_people,
    get_basket,
    get_client,
    inline_shared,
    list_baskets,
    register_view,
    resolve_background_client,
    run_transition,
    semantic_search,
    share_basket,
    unshare_basket,
)

MAX_ITEMS = 10_000
MemberType = Literal["user", "group"]
MemberRole = Literal["viewer", "editor"]
_VIEW_FILE = Path(__file__).with_name("requests_view.html")
_F = TypeVar("_F", bound=Callable[..., Awaitable[Any]])

URI = register_view(
    "ui://sar/requests.html",
    lambda: inline_shared(_VIEW_FILE.read_text()),
    title="Subject access requests",
)


class SarRequestItem(SarItem):
    """A document to add. Adding one that is there already changes its reason
    and pages."""

    title: Annotated[str, Field(max_length=500)] = ""
    path: Annotated[str, Field(max_length=4000)] = ""

    def basket_item(self) -> BasketItem:
        kept = {"reason", "page_start", "page_end"}
        return BasketItem(
            **self.model_dump(exclude=kept),
            data=self.model_dump(include=kept, exclude_unset=True),
        )


def _refusals(fn: _F) -> _F:
    """A step the workflow refuses is a tool error with its reason."""

    @functools.wraps(fn)
    async def wrapper(*args: Any, **kwargs: Any) -> Any:
        try:
            return await fn(*args, **kwargs)
        except WorkflowError as e:
            raise ToolError(str(e)) from e

    return cast(_F, wrapper)


@app_tool(
    URI,
    "sar.read",
    "files.read",
    effect="read",
    title="Subject Access Requests",
    launch={
        "placement": "navigation",
        "label": "Subject access requests",
        "icon": "account-search-outline",
    },
)
@_refusals
async def sar_request_home(
    ctx: Context, include_archived: bool = False
) -> BasketListResponse:
    """List your subject access requests and those shared with you, newest change
    first."""
    return await list_baskets(await get_client(ctx), WORKFLOW, include_archived)


@app_tool(URI, "sar.read", "files.read", effect="read", title="Get Request")
@_refusals
async def sar_request_get(
    ctx: Context,
    request_id: int,
    offset: Annotated[int, Field(ge=0)] = 0,
    limit: Annotated[int, Field(ge=1, le=500)] = 100,
) -> BasketResponse:
    """A request: one page of its documents (``items_total`` counts them all), its
    state, runs, and the transitions possible now."""
    return await get_basket(await get_client(ctx), WORKFLOW, request_id, offset, limit)


@app_tool(
    URI,
    "sar.write",
    "files.read",
    "files.write",
    effect="record",
    title="Create Request",
)
@_refusals
async def sar_request_create(
    ctx: Context,
    name: Annotated[str, Field(min_length=1, max_length=100)],
    subject: Annotated[list[str], Field(min_length=1, max_length=50)],
    folder: Annotated[str, Field(max_length=4000)] | None = None,
) -> BasketResponse:
    """Start a subject access request. ``subject`` is the person's names, emails
    and other identifiers: kept in the export, where every other person is
    redacted. ``folder`` is an existing folder for the archives, e.g. in a team
    folder: the request gets its own folder there. Without it that is made in
    /Subject access requests."""
    return await create_basket(
        await get_client(ctx), WORKFLOW, name, {"subject": subject}, folder
    )


@app_tool(URI, "sar.read", "semantic.read", effect="read", title="Search for a Request")
@_refusals
async def sar_request_search(
    ctx: Context,
    query: Annotated[str, Field(min_length=1, max_length=500)],
    limit: Annotated[int, Field(ge=1, le=100)] = 20,
    doc_types: list[str] | None = None,
    folders: Annotated[list[str], Field(max_length=MAX_PATH_PREFIXES)] | None = None,
    modified_after: str | int | None = None,
    modified_before: str | int | None = None,
    algorithm: Literal["hybrid", "semantic", "bm25", "exact"] = "hybrid",
    granularity: Literal["chunk", "document"] = "document",
    min_relevance: Annotated[float, Field(ge=0, le=1)] = 0.0,
) -> SemanticSearchResponse:
    """Search indexed documents to add to a request: one row per document, or
    the best passages (``granularity="chunk"``, and always for ``semantic``).
    ``exact`` lists documents that contain the query as a phrase, unranked, so
    ``min_relevance`` does not apply.

    Pass the query, and any filters in words, to ``sar_request_items`` along
    with the documents it found, also when it found none: the archive lists
    every search made for the request.
    """
    return await semantic_search(
        query=query,
        ctx=ctx,
        limit=limit,
        algorithm=algorithm,
        granularity="chunk" if algorithm == "semantic" else granularity,
        # Recall over precision: the reviewer sees every match, in the fused order,
        # with no score cut-off and no extra rerank call per search.
        score_threshold=0.0,
        min_relevance=0.0 if algorithm == "exact" else min_relevance,
        fusion="rrf",
        rerank=False,
        doc_types=doc_types,
        modified_after=modified_after,
        modified_before=modified_before,
        path_prefixes=folders,
    )


@app_tool(
    URI,
    "sar.write",
    "files.read",
    "files.write",
    effect="record",
    title="Change Request Documents",
)
@_refusals
async def sar_request_items(
    ctx: Context,
    request_id: int,
    add: Annotated[list[SarRequestItem], Field(max_length=MAX_ITEMS)] | None = None,
    remove: Annotated[list[ItemRef], Field(max_length=MAX_ITEMS)] | None = None,
    query: Annotated[str | None, Field(max_length=500)] = None,
    data: dict[str, Any] | None = None,
) -> BasketResponse:
    """Add or remove documents, log the search they came from, or change the
    subject (``data={"subject": [...]}``). Only before the redaction."""
    return await change_basket_items(
        await get_client(ctx),
        WORKFLOW,
        request_id,
        [i.basket_item() for i in add or []],
        [(r.doc_type, r.doc_id) for r in remove or []],
        query,
        data,
    )


@app_tool(
    URI,
    "sar.write",
    "files.read",
    "files.write",
    "semantic.read",
    effect="record",
    title="Add Everything a Search Finds",
)
@_refusals
async def sar_request_add_from_search(
    ctx: Context,
    request_id: int,
    query: Annotated[str, Field(min_length=1, max_length=500)],
    folders: Annotated[list[str], Field(max_length=MAX_PATH_PREFIXES)] | None = None,
    doc_types: list[str] | None = None,
    modified_after: str | int | None = None,
    modified_before: str | int | None = None,
) -> BulkAddResponse:
    """Add every indexed document that contains ``query`` as a phrase, or whose
    path contains its words, e.g. everything mentioning a person. The filters are
    those of ``sar_request_search``. The search is logged in the request."""
    return await add_from_search(
        await get_client(ctx),
        WORKFLOW,
        request_id,
        query,
        folders or [],
        doc_types or [],
        modified_after,
        modified_before,
    )


@app_tool(
    URI,
    "sar.write",
    "files.read",
    "files.write",
    effect="record",
    title="Add a Folder to a Request",
)
@_refusals
async def sar_request_add_folder(
    ctx: Context,
    request_id: int,
    path: Annotated[str, Field(min_length=1, max_length=4000)],
    recursive: bool = True,
) -> BulkAddResponse:
    """Add every file in a folder, and in its subfolders unless
    ``recursive=false``. The files need not be indexed."""
    return await add_folder(
        await get_client(ctx), WORKFLOW, request_id, path, recursive
    )


@app_tool(
    URI,
    "sar.write",
    "files.read",
    "files.write",
    "semantic.read",
    effect="copy",
    title="Move Request On",
)
@_refusals
async def sar_request_transition(
    ctx: Context,
    request_id: int,
    transition: str,
    options: dict[str, Any] | None = None,
    acknowledge_failures: bool = False,
) -> BasketResponse:
    """Take one of the request's ``transitions`` (from ``sar_request_get``).

    ``redact`` locks the request and builds the archive in the background: poll
    ``sar_request_get`` until the state moves on. What failed and where the
    archive is land in ``runs``.

    When ``failures_to_acknowledge`` is not 0, show the user the last run's
    ``failures`` and pass ``acknowledge_failures`` only if they accept them.
    """
    client = await get_client(ctx)
    return await run_transition(
        client,
        lambda: resolve_background_client(client.username),
        background_task_group(),
        WORKFLOW,
        request_id,
        transition,
        options or {},
        acknowledge_failures=acknowledge_failures,
    )


@app_tool(
    URI,
    "sar.write",
    "files.read",
    "files.write",
    effect="record",
    title="Stop Redaction",
)
@_refusals
async def sar_request_cancel(ctx: Context, request_id: int) -> BasketResponse:
    """Stop the redaction after the document it is working on. No archive is
    written, and the request goes back to review."""
    return await cancel_run(await get_client(ctx), WORKFLOW, request_id)


@app_tool(
    URI,
    "sar.write",
    "files.read",
    "files.write",
    effect="record",
    title="Archive Request",
)
@_refusals
async def sar_request_archive(
    ctx: Context, request_id: int, archived: bool = True
) -> BasketResponse:
    """Hide a finished request from the list, or show it again
    (``archived=false``). Deletes nothing."""
    return await archive_basket(await get_client(ctx), WORKFLOW, request_id, archived)


@app_tool(URI, "sar.write", "sharing.read", effect="read", title="Find People")
@_refusals
async def sar_request_people(
    ctx: Context, query: Annotated[str, Field(min_length=1, max_length=100)]
) -> PeopleResponse:
    """Users and groups a request can be shared with, by name."""
    return await find_people(await get_client(ctx), query)


@app_tool(
    URI,
    "sar.write",
    "files.read",
    "files.write",
    "sharing.write",
    effect="copy",
    title="Share Request",
)
@_refusals
async def sar_request_share(
    ctx: Context,
    request_id: int,
    member: Annotated[str, Field(min_length=1, max_length=255)],
    member_type: MemberType = "user",
    role: MemberRole = "editor",
) -> BasketResponse:
    """Share a request, or change what a member may do. Only its owner can.

    ``member`` is an id from ``sar_request_people``. A ``viewer`` reads the
    request, an ``editor`` also changes it and redacts. Either way its folder of
    archives is shared with them in Nextcloud, and they see the title and path
    of every document in it. They can open only the documents they have access
    to themselves.
    """
    return await share_basket(
        await get_client(ctx), WORKFLOW, request_id, member, member_type, role
    )


@app_tool(
    URI,
    "sar.write",
    "files.read",
    "files.write",
    "sharing.write",
    effect="copy",
    title="Stop Sharing Request",
)
@_refusals
async def sar_request_unshare(
    ctx: Context,
    request_id: int,
    member: Annotated[str, Field(min_length=1, max_length=255)],
    member_type: MemberType = "user",
) -> BasketResponse:
    """Take a member off a request, and stop sharing its folder with them."""
    return await unshare_basket(
        await get_client(ctx), WORKFLOW, request_id, member, member_type
    )
