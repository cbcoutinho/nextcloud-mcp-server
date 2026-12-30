"""Pydantic models for Nextcloud Collectives app."""

import logging
import re
from collections.abc import Iterable
from typing import Any, Literal, Protocol

from pydantic import BaseModel, Field, ValidationError, field_validator

from .base import BaseResponse, StatusResponse

logger = logging.getLogger(__name__)

#: Shared wording for the deep links. Populated by ``links.with_links``; see
#: ADR-035.
COLLECTIVE_URL_DESCRIPTION = (
    "Link that opens this collective in the Nextcloud Collectives app. Offer it to "
    "the user when referring to the collective. None for a trashed collective, or "
    "when the server has no browser-reachable Nextcloud base URL configured."
)

#: The ``doc_type`` every linkable row carries, in nc_semantic_search's words
#: (``INDEXED_DOC_TYPES``). A client pairs it with ``url`` to link the row
#: without guessing its type from the row's shape; see ADR-035 §5.
DOC_TYPE_DESCRIPTION = (
    "Item type, as nc_semantic_search names it: always 'collective_page'. Lets a "
    "client link the item by its url without guessing what it is."
)
PAGE_URL_DESCRIPTION = (
    "Link that opens this page in the Nextcloud Collectives app. Offer it to the "
    "user when referring to the page so they can read or edit it in place. None "
    "for a trashed page, or when the server has no browser-reachable Nextcloud "
    "base URL configured."
)
#: Shared wording for how Collectives tags relate to Nextcloud system tags.
COLLECTIVES_TAGS_NOTE = (
    "Collectives tags belong to the Collectives app and are separate from "
    "Nextcloud system (file) tags, but EXCLUDED_TAGS / ALLOWED_TAGS count both: "
    "a page is hidden when a system tag on its file or folders, or one of its "
    "Collectives tags, has an excluded name, and admitted by an allowed name "
    "from either source. Collectives tags do not trigger indexing "
    "(vector_sync_tag / keyword-index)."
)
PAGE_TAGS_DESCRIPTION = (
    "IDs of the Collectives tags on this page. Resolve them to names and colours "
    "with collectives_get_tags; the list may include IDs of tags that have since "
    "been deleted. Empty on Collectives older than 3.1.0. " + COLLECTIVES_TAGS_NOTE
)
TAG_COLOR_DESCRIPTION = (
    "Hex colour without '#' (e.g. 'FF0000'), or an empty string when the tag "
    "has no colour (the same value collectives_create_tag takes for no colour)"
)

# Domain Models


class Collective(BaseModel):
    """A Nextcloud Collective (wiki/knowledge base)."""

    id: int = Field(description="Collective ID")
    circleId: str = Field(description="Linked Circle/Team ID")
    emoji: str | None = Field(default=None, description="Collective emoji")
    name: str = Field(description="Collective name")
    level: int = Field(description="User's membership level")
    canEdit: bool = Field(description="Whether the user can edit")
    canShare: bool = Field(description="Whether the user can share")
    pageMode: int = Field(description="Default page mode: 0=view, 1=edit")
    trashTimestamp: int | None = Field(
        default=None, description="Timestamp when the collective was trashed"
    )
    url: str | None = Field(default=None, description=COLLECTIVE_URL_DESCRIPTION)


class PageInfo(BaseModel):
    """A page within a Collective."""

    id: int = Field(description="Page ID")
    title: str = Field(description="Page title")
    emoji: str | None = Field(default=None, description="Page emoji")
    fileName: str = Field(description="Markdown file name")
    filePath: str = Field(description="File path within the collective")
    collectivePath: str | None = Field(
        default=None, description="Collective folder path in user's files"
    )
    parentId: int = Field(description="Parent page ID (0 for root)")
    timestamp: int = Field(description="Last modification Unix timestamp")
    size: int = Field(description="Content size in bytes")
    lastUserId: str | None = Field(default=None, description="Last editor user ID")
    lastUserDisplayName: str | None = Field(
        default=None, description="Last editor display name"
    )
    subpageOrder: list[int] = Field(
        default_factory=list, description="Ordered subpage IDs"
    )
    isFullWidth: bool | None = Field(default=None, description="Full-width page layout")
    trashTimestamp: int | None = Field(
        default=None, description="Timestamp when the page was trashed"
    )
    tags: list[int] = Field(default_factory=list, description=PAGE_TAGS_DESCRIPTION)
    url: str | None = Field(default=None, description=PAGE_URL_DESCRIPTION)
    doc_type: Literal["collective_page"] = Field(
        default="collective_page", description=DOC_TYPE_DESCRIPTION
    )


def page_file_path(page: PageInfo) -> str | None:
    """WebDAV path of a page's markdown file: collectivePath/filePath/fileName.

    ``filePath`` is empty for a root-level page. ``None`` when the page record
    carries no ``collectivePath`` (the file cannot be located). Shared by the
    Collectives tools and the indexer, so both read the same file.
    """
    if not (page.collectivePath and page.fileName):
        return None
    parts = [page.collectivePath, page.filePath, page.fileName]
    return "/".join(p.strip("/") for p in parts if p)


def page_record_path(raw_page: object) -> str | None:
    """:func:`page_file_path` of a raw page record; ``None`` when unusable."""
    if not isinstance(raw_page, dict):
        return None
    try:
        return page_file_path(PageInfo(**raw_page))
    except ValidationError:
        return None


class CollectiveTagsUnavailable(Exception):
    """A collective's tag list could not be fetched (callers fail closed)."""


class _HasCollectives(Protocol):
    """A Nextcloud client, or the search layer's protocol for one."""

    @property
    def collectives(self) -> Any: ...


def page_tag_ids(raw_page: object) -> list[int]:
    """The Collectives tag IDs on a raw page record (``tags``); malformed ones skipped."""
    tags = raw_page.get("tags") if isinstance(raw_page, dict) else None
    if not isinstance(tags, list):
        return []
    ids: list[int] = []
    for tag in tags:
        try:
            ids.append(int(tag))
        except (TypeError, ValueError):
            continue
    return ids


class CollectiveTagNames:
    """Resolves Collectives tag IDs to names, one tag-list fetch per collective.

    Make one per tool call or scan. The tag list of a collective is fetched
    the first time a page of it carries tags, and never for a page without
    tags. IDs that no longer resolve (deleted tags) are ignored. A failed
    fetch is remembered for the collective, so it is not retried per page.
    """

    def __init__(self, client: _HasCollectives) -> None:
        self._client = client
        self._names: dict[int, dict[int, str] | None] = {}

    async def names(self, collective_id: int, tag_ids: Iterable[int]) -> list[str]:
        """The names of *tag_ids* in collective *collective_id*.

        Raises:
            CollectiveTagsUnavailable: If the tag list cannot be fetched.
        """
        ids = list(tag_ids)
        if not ids:
            return []
        if collective_id not in self._names:
            self._names[collective_id] = await self._fetch(collective_id)
        by_id = self._names[collective_id]
        if by_id is None:
            raise CollectiveTagsUnavailable(
                f"Collectives tags of collective {collective_id} could not be listed"
            )
        return [by_id[i] for i in ids if i in by_id]

    async def _fetch(self, collective_id: int) -> dict[int, str] | None:
        try:
            raw_tags = await self._client.collectives.get_tags(collective_id)
        except Exception as e:
            logger.warning(
                "Could not list the Collectives tags of collective %s: %s",
                collective_id,
                e,
                exc_info=True,
            )
            return None
        by_id: dict[int, str] = {}
        for tag in raw_tags if isinstance(raw_tags, list) else []:
            if not isinstance(tag, dict) or not isinstance(tag.get("name"), str):
                continue
            try:
                by_id[int(tag["id"])] = tag["name"]
            except (KeyError, TypeError, ValueError):
                continue
        return by_id


class CollectiveTag(BaseModel):
    """A tag within a Collective (separate from Nextcloud system tags)."""

    id: int = Field(description="Tag ID")
    collectiveId: int = Field(description="Parent collective ID")
    name: str = Field(description="Tag name")
    color: str = Field(default="", description=TAG_COLOR_DESCRIPTION)

    @field_validator("color", mode="before")
    @classmethod
    def validate_hex_color(cls, v: str | None) -> str:
        # Collectives stores "no colour" as an empty string. Keep it as "" so
        # the value can be passed back to collectives_create_tag.
        if v is None or v == "":
            return ""
        if not re.fullmatch(r"[0-9A-Fa-f]{3}(?:[0-9A-Fa-f]{3})?", v):
            raise ValueError(f"Invalid hex color: {v!r}")
        return v


# Response Models


class ListCollectivesResponse(BaseResponse):
    """Response for listing collectives."""

    collectives: list[Collective] = Field(description="List of collectives")
    total: int = Field(description="Total number of collectives")


class CreateCollectiveResponse(BaseResponse):
    """Response for creating a collective."""

    id: int = Field(description="Created collective ID")
    name: str = Field(description="Created collective name")
    emoji: str | None = Field(default=None, description="Collective emoji")
    url: str | None = Field(default=None, description=COLLECTIVE_URL_DESCRIPTION)


class CollectiveOperationResponse(StatusResponse):
    """Response for collective update operations."""

    collective_id: int = Field(description="ID of the affected collective")


class ListPagesResponse(BaseResponse):
    """Response for listing pages in a collective."""

    pages: list[PageInfo] = Field(description="List of pages")
    total: int = Field(description="Total number of pages")
    collective_id: int = Field(description="Collective ID")


class GetPageResponse(BaseResponse):
    """Response for getting a single page with content."""

    page: PageInfo = Field(description="Page metadata")
    collective_id: int | None = Field(default=None, description="Collective ID")
    content: str | None = Field(
        default=None,
        description="Page markdown content (fetched via WebDAV)",
    )
    etag: str | None = Field(
        default=None,
        description=(
            "Version tag of the page's markdown file. Pass it to "
            "collectives_update_page_content as etag so the update fails "
            "instead of overwriting a change made since this read."
        ),
    )


class CreatePageResponse(BaseResponse):
    """Response for creating a page."""

    id: int = Field(description="Created page ID")
    title: str = Field(description="Created page title")
    collective_id: int = Field(description="Collective ID")
    parent_id: int = Field(description="Parent page ID")
    etag: str | None = Field(
        default=None,
        description="Version tag of the page's markdown file after content was written",
    )
    url: str | None = Field(default=None, description=PAGE_URL_DESCRIPTION)
    doc_type: Literal["collective_page"] = Field(
        default="collective_page", description=DOC_TYPE_DESCRIPTION
    )


class UpdatePageContentResponse(BaseResponse):
    """Response for writing a page's markdown content."""

    id: int = Field(description="Page ID")
    collective_id: int = Field(description="Collective ID")
    etag: str | None = Field(
        default=None,
        description="New version tag of the page's markdown file, for the next update",
    )
    replacements: int | None = Field(
        default=None, description="Occurrences replaced, when edits were applied"
    )
    size: int = Field(description="Size of the page content in bytes")
    url: str | None = Field(default=None, description=PAGE_URL_DESCRIPTION)
    doc_type: Literal["collective_page"] = Field(
        default="collective_page", description=DOC_TYPE_DESCRIPTION
    )


class PageOperationResponse(StatusResponse):
    """Response for page operations (update, trash, emoji, tag)."""

    page_id: int = Field(description="ID of the affected page")
    collective_id: int = Field(description="Collective ID")


class SearchPagesResponse(BaseResponse):
    """Response for full-text search within a collective."""

    results: list[PageInfo] = Field(description="Matching pages")
    total: int = Field(description="Total number of results")
    query: str = Field(description="Search query")
    collective_id: int = Field(description="Collective ID")


class ListTrashedPagesResponse(ListPagesResponse):
    """Response for listing trashed pages in a collective."""


class ListTrashedCollectivesResponse(BaseResponse):
    """Response for listing trashed collectives."""

    collectives: list[Collective] = Field(description="List of trashed collectives")
    total: int = Field(description="Total number of trashed collectives")


class ListTagsResponse(BaseResponse):
    """Response for listing tags in a collective."""

    tags: list[CollectiveTag] = Field(description="List of tags")
    total: int = Field(description="Total number of tags")
    collective_id: int = Field(description="Collective ID")


class CreateTagResponse(BaseResponse):
    """Response for creating a tag."""

    id: int = Field(description="Created tag ID")
    name: str = Field(description="Tag name")
    color: str = Field(default="", description=TAG_COLOR_DESCRIPTION)
