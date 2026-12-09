"""Pydantic models for Nextcloud Unified Search responses."""

from typing import Any

from pydantic import BaseModel, ConfigDict, Field, field_validator

from nextcloud_mcp_server.models.base import BaseResponse


def _php_map(value: Any) -> Any:
    """PHP encodes an empty map as ``[]``; read anything but an object as empty."""
    return value if isinstance(value, dict) else {}


class UnifiedSearchProvider(BaseModel):
    """A search provider the instance offers to the user."""

    model_config = ConfigDict(extra="ignore", populate_by_name=True)

    id: str = Field(description="Pass as `provider` to nc_unified_search")
    app_id: str | None = Field(
        default=None,
        validation_alias="appId",
        description="The app that registered the provider",
    )
    name: str = Field(description="Display name, in the user's language")
    order: int | None = Field(default=None, description="Display order in the UI")
    filters: dict[str, str] = Field(
        default_factory=dict,
        description="Filters the provider supports, {name: type}. `term` is the "
        "one nc_unified_search uses",
    )

    _normalise_filters = field_validator("filters", mode="before")(_php_map)


class ListUnifiedSearchProvidersResponse(BaseResponse):
    providers: list[UnifiedSearchProvider]


class UnifiedSearchEntry(BaseModel):
    """One search hit, as the provider describes it for the Nextcloud UI."""

    model_config = ConfigDict(extra="ignore", populate_by_name=True)

    title: str
    subline: str = Field(
        default="", description="Second line in the UI, e.g. a folder or a date"
    )
    resource_url: str = Field(
        default="",
        validation_alias="resourceUrl",
        description="Link to the hit in the Nextcloud web UI",
    )
    thumbnail_url: str = Field(default="", validation_alias="thumbnailUrl")
    attributes: dict[str, Any] = Field(
        default_factory=dict,
        description="Provider-specific details. The files provider sets `fileId` "
        "and `path` (usable with the nc_webdav_* tools)",
    )

    _normalise_attributes = field_validator("attributes", mode="before")(_php_map)


class UnifiedSearchResponse(BaseResponse):
    """One page of a provider's search results."""

    provider: str = Field(description="The provider id that was searched")
    provider_name: str = Field(default="", description="The provider's display name")
    results: list[UnifiedSearchEntry]
    is_paginated: bool = Field(
        default=False,
        description="The provider pages its results: pass `cursor` to read on, "
        "until a page comes back empty. The server may cap `limit`, so a short "
        "page is not proof of the end",
    )
    cursor: int | str | None = Field(
        default=None,
        description="Opaque paging cursor; pass it back unchanged as `cursor`",
    )
    excluded_count: int = Field(
        default=0,
        description="Hits left out because their `path` is hidden by "
        "EXCLUDED_TAGS or outside ALLOWED_TAGS",
    )
