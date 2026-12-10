"""Baskets view (POC): collect documents into a basket and move it through
its workflow, from a host's navigation or any MCP client.

The same tools serve both: Astrolabe opens ``ui://nextcloud-mcp/baskets.html``
from its menu (``basket_home`` is the navigation launch tool), and a model
calls them directly. Plugins add workflows and processors
(``plugin_api.register_workflow`` / ``register_processor``).
"""

import functools
from collections.abc import Awaitable, Callable
from pathlib import Path
from typing import Annotated, Any, TypeVar, cast

from mcp.server.mcpserver import Context
from mcp.server.mcpserver.exceptions import ToolError
from pydantic import BaseModel, Field

from nextcloud_mcp_server.apps import app_tool, inline_shared, register_view
from nextcloud_mcp_server.baskets import store
from nextcloud_mcp_server.baskets.builtin import register_builtin
from nextcloud_mcp_server.baskets.models import (
    MAX_ITEMS,
    BasketItem,
    BasketListResponse,
    BasketResponse,
)
from nextcloud_mcp_server.baskets.workflow import WorkflowError
from nextcloud_mcp_server.context import get_client
from nextcloud_mcp_server.models.semantic import SemanticSearchResponse

_VIEW_FILE = Path(__file__).with_name("view.html")
_F = TypeVar("_F", bound=Callable[..., Awaitable[Any]])

register_builtin()

BASKETS_URI = register_view(
    "ui://nextcloud-mcp/baskets.html",
    lambda: inline_shared(_VIEW_FILE.read_text()),
    title="Baskets",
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


class ItemRef(BaseModel):
    doc_type: str
    doc_id: str | int


@app_tool(
    BASKETS_URI,
    "files.read",
    effect="read",
    title="Baskets",
    launch={"placement": "navigation", "label": "Baskets", "icon": "basket-outline"},
)
@_refusals
async def basket_home(ctx: Context) -> BasketListResponse:
    """List your baskets and the workflows a new basket can follow."""
    return await store.list_baskets(await get_client(ctx))


@app_tool(BASKETS_URI, "files.read", effect="read", title="Get Basket")
@_refusals
async def basket_get(
    ctx: Context,
    basket_id: int,
    offset: Annotated[int, Field(ge=0)] = 0,
    limit: Annotated[int, Field(ge=1, le=500)] = 100,
) -> BasketResponse:
    """A basket: one page of its items (``items_total`` counts them all), its
    state, runs, and the transitions possible now."""
    return await store.get_basket(await get_client(ctx), basket_id, offset, limit)


@app_tool(
    BASKETS_URI, "files.read", "files.write", effect="copy", title="Create Basket"
)
@_refusals
async def basket_create(
    ctx: Context,
    name: Annotated[str, Field(min_length=1, max_length=100)],
    workflow: str = "basket",
    data: dict[str, Any] | None = None,
) -> BasketResponse:
    """Create a basket that follows ``workflow`` (see ``basket_home``).

    ``data`` holds the workflow's fields, e.g. the subject's names for a
    ``sar`` basket. Stored as ``/Baskets/<name>/basket.json``.
    """
    return await store.create_basket(await get_client(ctx), name, workflow, data or {})


@app_tool(BASKETS_URI, "semantic.read", effect="read", title="Search for a Basket")
@_refusals
async def basket_search(
    ctx: Context,
    query: Annotated[str, Field(min_length=1, max_length=500)],
    limit: Annotated[int, Field(ge=1, le=50)] = 20,
) -> SemanticSearchResponse:
    """Search indexed documents, one row per document, to add to a basket.

    Pass the query to ``basket_items`` along with the documents it found, so
    the basket logs the searches its items came from.
    """
    from nextcloud_mcp_server.server.semantic import nc_semantic_search  # noqa: PLC0415

    return await nc_semantic_search(
        query=query,
        ctx=ctx,
        limit=limit,
        granularity="document",
        score_threshold=0.0,
        min_relevance=0.0,
        fusion="rrf",
        rerank=False,
        doc_types=None,
        modified_after=None,
        modified_before=None,
        path_prefixes=None,
    )


@app_tool(
    BASKETS_URI, "files.read", "files.write", effect="copy", title="Change Basket Items"
)
@_refusals
async def basket_items(
    ctx: Context,
    basket_id: int,
    add: Annotated[list[BasketItem], Field(max_length=MAX_ITEMS)] | None = None,
    remove: Annotated[list[ItemRef], Field(max_length=MAX_ITEMS)] | None = None,
    query: Annotated[str | None, Field(max_length=500)] = None,
    data: dict[str, Any] | None = None,
) -> BasketResponse:
    """Add or remove items, log the search they came from, or update the
    workflow's fields. Only while the basket's state allows changes."""
    return await store.change_items(
        await get_client(ctx),
        basket_id,
        add or [],
        [(r.doc_type, str(r.doc_id)) for r in remove or []],
        query,
        data,
    )


@app_tool(
    BASKETS_URI,
    "files.read",
    "files.write",
    "semantic.read",
    effect="copy",
    title="Move Basket On",
)
@_refusals
async def basket_transition(
    ctx: Context,
    basket_id: int,
    transition: str,
    options: dict[str, Any] | None = None,
) -> BasketResponse:
    """Take one of the basket's ``transitions`` (from ``basket_get``).

    One that runs a processor (tag, redacted export, ...) locks the basket and
    runs in the background: poll ``basket_get`` until the state moves on. The
    run's per-item outcomes and summary land in ``runs``.
    """
    from nextcloud_mcp_server.app import background_task_group  # noqa: PLC0415
    from nextcloud_mcp_server.vector.oauth_sync import (  # noqa: PLC0415
        resolve_background_client,
    )

    client = await get_client(ctx)
    return await store.transition(
        client,
        lambda: resolve_background_client(client.username),
        background_task_group(),
        basket_id,
        transition,
        options or {},
    )
