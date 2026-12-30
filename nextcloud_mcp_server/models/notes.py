"""Pydantic models for Notes app responses."""

from datetime import datetime
from typing import List, Literal, Optional

from pydantic import BaseModel, Field

from .base import BaseResponse, IdResponse, StatusResponse

#: Shared wording for the deep link, so all five notes responses describe it the
#: same way. Populated by ``links.with_links``; see ADR-035.
NOTE_URL_DESCRIPTION = (
    "Link that opens this note in the Nextcloud Notes app. Offer it to the user "
    "when referring to the note so they can read or edit it in place. None when "
    "the server has no browser-reachable Nextcloud base URL configured."
)

#: The ``doc_type`` every linkable row carries, in nc_semantic_search's words
#: (``INDEXED_DOC_TYPES``). A client pairs it with ``url`` to link the row
#: without guessing its type from the row's shape; see ADR-035 §5.
DOC_TYPE_DESCRIPTION = (
    "Item type, as nc_semantic_search names it: always 'note'. Lets a "
    "client link the item by its url without guessing what it is."
)


class Note(BaseModel):
    """Model for a Nextcloud note."""

    id: int = Field(description="Note ID")
    title: str = Field(description="Note title")
    content: str = Field(description="Note content in markdown")
    category: str = Field(default="", description="Note category")
    modified: int = Field(description="Unix timestamp of last modification")
    favorite: bool = Field(
        default=False, description="Whether note is marked as favorite"
    )
    etag: str = Field(description="ETag for versioning")
    readonly: bool = Field(default=False, description="Whether note is read-only")
    url: str | None = Field(default=None, description=NOTE_URL_DESCRIPTION)
    doc_type: Literal["note"] = Field(default="note", description=DOC_TYPE_DESCRIPTION)

    @property
    def modified_datetime(self) -> datetime:
        """Convert Unix timestamp to datetime."""
        return datetime.fromtimestamp(self.modified)


class NoteSearchResult(BaseModel):
    """Model for note search results (limited fields)."""

    id: int = Field(description="Note ID")
    title: str = Field(description="Note title")
    category: str = Field(default="", description="Note category")
    score: Optional[float] = Field(None, description="Search relevance score")
    url: str | None = Field(default=None, description=NOTE_URL_DESCRIPTION)
    doc_type: Literal["note"] = Field(default="note", description=DOC_TYPE_DESCRIPTION)


class NotesSettings(BaseModel):
    """Model for Notes app settings."""

    notesPath: str = Field(description="Path to notes directory")
    fileSuffix: str = Field(description="File suffix for notes")
    noteMode: str = Field(description="Note mode setting")


class CreateNoteResponse(IdResponse):
    """Response model for note creation."""

    title: str = Field(description="The created note title")
    category: str = Field(description="The created note category")
    etag: str = Field(description="Current ETag for the created note")
    url: str | None = Field(default=None, description=NOTE_URL_DESCRIPTION)
    doc_type: Literal["note"] = Field(default="note", description=DOC_TYPE_DESCRIPTION)


class UpdateNoteResponse(BaseResponse):
    """Response model for note updates."""

    id: int = Field(description="The updated note ID")
    title: str = Field(description="The updated note title")
    category: str = Field(description="The updated note category")
    etag: str = Field(description="Current ETag for the updated note")
    url: str | None = Field(default=None, description=NOTE_URL_DESCRIPTION)
    doc_type: Literal["note"] = Field(default="note", description=DOC_TYPE_DESCRIPTION)


class DeleteNoteResponse(StatusResponse):
    """Response model for note deletion."""

    deleted_id: int = Field(description="ID of the deleted note")


class NoteAttachmentResponse(BaseResponse):
    """Response model for reading a note attachment.

    ``content`` carries the attachment's exact bytes: as text when the file is
    ``text/*`` and valid UTF-8 (``encoding="utf-8"``), as base64 otherwise
    (``encoding="base64"``). Over the inline size limit both are None and
    ``message`` says why.
    """

    uri: str = Field(description="Resource URI of the attachment")
    note_id: int = Field(description="ID of the note the attachment belongs to")
    filename: str = Field(description="Attachment filename")
    mime_type: str | None = Field(
        default=None,
        description=(
            "MIME type Nextcloud reports for the file; None when it was too "
            "large to read"
        ),
    )
    size: int | None = Field(
        default=None,
        description="Attachment size in bytes; None when it was too large to read",
    )
    encoding: Literal["utf-8", "base64"] | None = Field(
        default=None,
        description=(
            "How `content` encodes the file's bytes: 'utf-8' (text as-is) or "
            "'base64'. None when the content was omitted."
        ),
    )
    content: str | None = Field(
        default=None,
        description="The attachment's content, encoded as `encoding` says",
    )
    message: str | None = Field(
        default=None, description="Why the content was omitted, if it was"
    )


class AppendContentResponse(BaseResponse):
    """Response model for appending content to a note."""

    id: int = Field(description="The updated note ID")
    title: str = Field(description="The updated note title")
    category: str = Field(description="The updated note category")
    etag: str = Field(description="Current ETag for the updated note")
    url: str | None = Field(default=None, description=NOTE_URL_DESCRIPTION)
    doc_type: Literal["note"] = Field(default="note", description=DOC_TYPE_DESCRIPTION)


class SearchNotesResponse(BaseResponse):
    """Response model for note search."""

    results: List[NoteSearchResult] = Field(
        description=(
            "Matching notes, newest modified first. With `limit` set, at most "
            "`limit` of them, so possibly fewer than `total_found`"
        )
    )
    query: str = Field(description="The search query used")
    total_found: int = Field(
        description="Number of notes matching the query; never cut by `limit`"
    )


class ListNotesResponse(BaseResponse):
    """Response model for listing notes.

    ``total_found`` precedes ``results`` on purpose: clients that truncate a long
    tool result (Astrolabe cuts at 8 KB) must still see the count.
    """

    total_found: int = Field(
        description="Number of notes matching the filter (all notes when no "
        "category is given), even when results is cut short by limit"
    )
    category: str | None = Field(
        default=None, description="The category filter applied, if any"
    )
    results: List[NoteSearchResult] = Field(
        description="Notes (id, title, category); may be fewer than total_found "
        "when the listing is capped"
    )
