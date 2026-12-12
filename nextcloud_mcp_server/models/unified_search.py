"""Response models for the Unified Search tools (``server/unified_search.py``)."""

from typing import Any

from pydantic import BaseModel, Field

from .base import BaseResponse


class SearchProviderInfo(BaseModel):
    """One search provider Nextcloud registered with Unified Search."""

    id: str = Field(description="Provider id, to pass in nc_search's `providers`")
    app_id: str | None = Field(None, description="App that registered the provider")
    name: str = Field(description="Display name")
    order: int | None = Field(None, description="Nextcloud's sort key")
    filters: list[str] = Field(
        default_factory=list,
        description="Filters the provider supports (term, since, until, person, ...)",
    )


class ListSearchProvidersResponse(BaseResponse):
    """Providers available to the calling user, in Nextcloud's order."""

    providers: list[SearchProviderInfo] = Field(default_factory=list)


class UnifiedSearchEntry(BaseModel):
    """One search hit. UI-only fields (thumbnail, icon, rounded) are dropped."""

    title: str = Field(description="Title as Nextcloud returned it")
    subline: str = Field("", description="Second line as Nextcloud returned it")
    url: str | None = Field(None, description="Link to the hit (resourceUrl)")
    source: str | None = Field(
        None,
        description="fulltextsearch only: the content provider (e.g. 'files')",
    )
    excerpt: str | None = Field(
        None, description="fulltextsearch only: the matching excerpt"
    )
    document_title: str | None = Field(
        None, description="fulltextsearch only: the document's title or path"
    )
    file_id: int | None = Field(None, description="Nextcloud file id, when known")
    path: str | None = Field(
        None,
        description="File path relative to the user's root, usable with nc_webdav_* tools",
    )
    last_modified: str | None = Field(None, description="Last modification, if given")
    attributes: dict[str, Any] = Field(
        default_factory=dict, description="Remaining provider-specific attributes"
    )


class ProviderSearchResults(BaseModel):
    """The results of one provider, or why it has none."""

    provider_id: str
    name: str | None = Field(None, description="Provider display name")
    is_paginated: bool = False
    cursor: str | None = Field(
        None, description="Pass back as `cursor` (with this provider alone) for more"
    )
    entries: list[UnifiedSearchEntry] = Field(default_factory=list)
    withheld_count: int = Field(
        0, description="Entries withheld by the EXCLUDED_TAGS/ALLOWED_TAGS policy"
    )
    error: str | None = Field(
        None, description="Why this provider failed, was skipped or was refused"
    )


class UnifiedSearchResponse(BaseResponse):
    """Unified Search results, grouped per provider in the requested order."""

    term: str
    results: list[ProviderSearchResults] = Field(default_factory=list)
