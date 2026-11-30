"""Pydantic models for WebDAV responses."""

from datetime import datetime
from typing import List, Literal, Optional

from pydantic import BaseModel, Field

from .base import BaseResponse, StatusResponse

#: Outcome of a document parse, and the shape of what came back. Defined here
#: (the response contract) so the tool, the parser and the model cannot drift
#: into three slightly different vocabularies.
ParseStatus = Literal["parsed", "failed", "skipped", "not_applicable"]
ContentFormat = Literal["text", "markdown", "base64"]

# Field descriptions shared by the version models.
_VERSION_MODIFIED = "Last-modified of this version"
_VERSION_LABEL = "Version label, when set"
_FILE_ID = "Nextcloud file id"


class FileInfo(BaseModel):
    """Model for file/directory information."""

    name: str = Field(description="File/directory name")
    path: str = Field(description="Full path")
    is_directory: bool = Field(description="Whether this is a directory")
    size: Optional[int] = Field(
        None, description="File size in bytes (None for directories)"
    )
    content_type: Optional[str] = Field(None, description="MIME content type")
    last_modified: Optional[str] = Field(
        None, description="Last modification time (ISO format)"
    )
    etag: Optional[str] = Field(None, description="ETag for versioning")
    file_id: Optional[int] = Field(None, description="Nextcloud file ID")
    is_favorite: Optional[bool] = Field(None, description="Whether file is favorited")
    url: str | None = Field(
        default=None,
        description=(
            "Link that opens this file or folder in Nextcloud. Offer it to the "
            "user when referring to the file so they can open it in place. None "
            "when the server has no browser-reachable Nextcloud base URL "
            "configured, or when this entry carries no file_id."
        ),
    )

    @property
    def last_modified_datetime(self) -> Optional[datetime]:
        """Convert last modified string to datetime."""
        if not self.last_modified:
            return None
        try:
            return datetime.fromisoformat(self.last_modified.replace("Z", "+00:00"))
        except (ValueError, AttributeError):
            return None


class DirectoryListing(BaseResponse):
    """Response model for directory listings."""

    path: str = Field(description="Directory path")
    files: List[FileInfo] = Field(description="Files and directories in the path")
    total_count: int = Field(description="Total number of items")
    directories_count: int = Field(description="Number of directories")
    files_count: int = Field(description="Number of files")
    total_size: int = Field(default=0, description="Total size of all files in bytes")


class ReadFileResponse(BaseResponse):
    """Response model for reading file contents."""

    path: str = Field(description="File path")
    content: str = Field(description="File content (text or base64 for binary)")
    content_type: str = Field(description="MIME content type")
    size: int = Field(description="File size in bytes (raw, pre-parse)")
    encoding: Optional[str] = Field(
        None, description="Encoding used (e.g., 'base64' for binary files)"
    )
    parsed: bool = Field(
        default=False,
        description=(
            "Whether text was successfully extracted from a document "
            "(PDF, DOCX, ...). Equivalent to parse_status == 'parsed'."
        ),
    )
    parse_status: ParseStatus = Field(
        default="not_applicable",
        description=(
            "Outcome of the document parse: 'parsed' (content is extracted text), "
            "'failed' (a parse was attempted and did not produce text -- see "
            "parse_notes), 'skipped' (the caller asked for the raw file), or "
            "'not_applicable' (nothing here needed parsing, e.g. a text file or a "
            "type no processor handles)."
        ),
    )
    parse_tier: Optional[str] = Field(
        None,
        description=(
            "Extraction tier that produced the content: 'fast' (plain text layer), "
            "'structured' (markdown reconstruction) or 'ocr'."
        ),
    )
    parse_processor: Optional[str] = Field(
        None, description="Name of the processor that produced the content"
    )
    content_format: ContentFormat = Field(
        default="text",
        description=(
            "What `content` actually is: markdown with headings/tables, plain "
            "text, or base64-encoded bytes."
        ),
    )
    parse_notes: List[str] = Field(
        default_factory=list,
        description=(
            "Plain statements about anything that degraded this read -- OCR "
            "unavailable, markdown structure not reconstructed, size cap hit, "
            "parse failed. When non-empty, report them; the content is not the "
            "whole document."
        ),
    )
    parsing_metadata: Optional[dict] = Field(
        None, description="Raw document-processor metadata when a parse ran"
    )
    page_count: Optional[int] = Field(
        None,
        description=(
            "Total pages in the document (paged documents such as PDF, when a "
            "parse ran). Compare with page_end to see whether more remains."
        ),
    )
    page_start: Optional[int] = Field(
        None,
        description="First page (1-based) the content covers, for a page-range read",
    )
    page_end: Optional[int] = Field(
        None,
        description="Last page (1-based, inclusive) the content covers, for a page-range read",
    )
    line_start: int | None = Field(
        None,
        description="First line (1-based) the content covers, for a line-range read",
    )
    line_end: int | None = Field(
        None,
        description=(
            "Last line (1-based, inclusive) the content covers, for a line-range "
            "read. Compare with total_lines to see whether more remains."
        ),
    )
    total_lines: int | None = Field(
        None, description="Number of lines in the whole file, for a line-range read"
    )
    etag: Optional[str] = Field(None, description="ETag for versioning")
    last_modified: Optional[str] = Field(None, description="Last modification time")
    url: str | None = Field(
        default=None,
        description=(
            "Link that opens this file in Nextcloud. Offer it alongside the "
            "content so the user can open the original -- particularly when "
            "`parse_notes` says the extraction was degraded and what you have "
            "is not the whole document. None when the server has no "
            "browser-reachable Nextcloud base URL configured, or when the file "
            "has no resolvable fileid."
        ),
    )


class WriteFileResponse(StatusResponse):
    """Response model for writing files."""

    path: str = Field(description="File path that was written")
    size: Optional[int] = Field(
        None,
        description="Size of the written file in bytes (decoded content, not the "
        "caller-supplied string length)",
    )
    created: bool = Field(description="Whether a new file was created (vs overwritten)")
    etag: Optional[str] = Field(
        None,
        description=(
            "ETag of the file as written. Pass it straight back as `if_match` on "
            "the next write to chain edits without re-reading. None if the server "
            "did not return one (some proxies strip it) — re-read the file to "
            "obtain it in that case."
        ),
    )


class FileEdit(BaseModel):
    """One replacement for ``nc_webdav_edit_file``."""

    old_string: str = Field(
        min_length=1,
        description=(
            "Exact text to replace, including whitespace, indentation and line "
            "breaks. Must occur exactly once unless replace_all is true."
        ),
    )
    new_string: str = Field(
        description="Replacement text. An empty string deletes old_string."
    )
    replace_all: bool = Field(
        False, description="Replace every occurrence instead of exactly one"
    )


class EditFileResponse(BaseResponse):
    """Response model for an in-place text edit."""

    path: str = Field(description="File path that was edited")
    etag: str | None = Field(
        None,
        description=(
            "ETag of the file as written. Pass it as if_match to the next edit or "
            "write to make sure nobody changed the file in between. None if the "
            "server did not return one."
        ),
    )
    edits_applied: int = Field(description="Number of edits applied, in order")
    replacements: int = Field(
        description="Occurrences replaced in total (more than edits_applied when "
        "replace_all matched several)"
    )
    size: int = Field(description="Size of the file as written, in bytes")
    diff: str = Field(
        description="Unified diff of the change with two lines of context, to "
        "check it without re-reading the file"
    )
    diff_truncated: bool = Field(
        False,
        description="Whether the diff was cut short. The edit itself is complete.",
    )


class CreateDirectoryResponse(StatusResponse):
    """Response model for directory creation."""

    path: str = Field(description="Directory path that was created")
    created: bool = Field(
        description="Whether directory was created or already existed"
    )


class DeleteResourceResponse(StatusResponse):
    """Response model for resource deletion."""

    path: str = Field(description="Path that was deleted")
    was_directory: bool = Field(
        description="Whether the deleted resource was a directory"
    )
    items_deleted: Optional[int] = Field(
        None, description="Number of items deleted (for directories)"
    )


class MoveResourceResponse(StatusResponse):
    """Response model for resource move/rename operations."""

    source_path: str = Field(description="Original path of the resource")
    destination_path: str = Field(description="New path of the resource")
    overwrite: bool = Field(
        description="Whether the destination was overwritten if it existed"
    )


class CopyResourceResponse(StatusResponse):
    """Response model for resource copy operations."""

    source_path: str = Field(description="Original path of the resource")
    destination_path: str = Field(description="Destination path for the copy")
    overwrite: bool = Field(
        description="Whether the destination was overwritten if it existed"
    )


class FileComment(BaseModel):
    """A single comment on a file."""

    id: int = Field(description="Comment ID")
    message: str = Field(description="Comment text, mentions included as typed")
    actor_id: str = Field(description="User ID of the comment's author")
    actor_type: str = Field(description="Actor type, normally 'users'")
    actor_display_name: Optional[str] = Field(
        None, description="Display name of the comment's author"
    )
    creation_datetime: Optional[str] = Field(
        None, description="When the comment was posted (RFC 1123 date)"
    )
    verb: str = Field(description="Comment verb, normally 'comment'")
    is_unread: bool = Field(
        default=False, description="Whether the comment is unread by you"
    )


class ListFileCommentsResponse(BaseResponse):
    """Response model for listing the comments on a file."""

    results: List[FileComment] = Field(description="Comments, newest first")
    count: int = Field(
        description=(
            "Number of comments in this page. Nextcloud does not report a "
            "thread total — a full page means there may be more, so page with "
            "`offset`."
        )
    )
    path: str = Field(description="Path of the commented file")
    file_id: int = Field(description="Nextcloud file ID the comments belong to")
    limit: int = Field(description="Page size that was requested")
    offset: int = Field(description="Number of newest comments that were skipped")


class CreateFileCommentResponse(BaseResponse):
    """Response model for posting a comment on a file."""

    path: str = Field(description="Path of the commented file")
    file_id: int = Field(description="Nextcloud file ID the comment was posted on")
    comment_id: Optional[int] = Field(
        None,
        description=(
            "ID of the created comment. None if the server did not name the new "
            "comment's location — the comment was still posted."
        ),
    )
    message: str = Field(description="The comment text that was posted")


class SearchFilesResponse(BaseResponse):
    """Response model for WebDAV search operations."""

    results: List[FileInfo] = Field(description="Search results")
    total_found: int = Field(description="Total number of files found")
    scope: str = Field(description="The scope/path that was searched")
    filters_applied: Optional[dict] = Field(
        None, description="Filters that were applied to the search"
    )


class TrashEntry(BaseModel):
    """One item in the trash bin."""

    id: str = Field(description="Trashbin entry id, needed to restore it")
    name: Optional[str] = Field(
        None, description="File name the entry had before deletion"
    )
    original_location: Optional[str] = Field(
        None, description="Path the entry was deleted from"
    )
    deleted_at: Optional[int] = Field(
        None, description="Deletion time as a Unix timestamp"
    )
    size: Optional[int] = Field(None, description="Size in bytes")
    href: Optional[str] = Field(None, description="Full DAV path of the entry")


class ListTrashResponse(BaseResponse):
    """Deleted files currently held in the trash bin."""

    items: List[TrashEntry] = Field(default_factory=list, description="Trashed items")
    total_count: int = Field(description="Number of trashed items")


class RestoreFromTrashResponse(BaseResponse):
    """Outcome of restoring a trashed entry."""

    entry_id: str = Field(description="Trashbin entry id that was restored")


class FileVersion(BaseModel):
    """One stored version of a file."""

    version_id: str = Field(description="Version id, needed to read or restore it")
    size: Optional[int] = Field(None, description="Size in bytes")
    modified: Optional[str] = Field(None, description=_VERSION_MODIFIED)
    content_type: Optional[str] = Field(None, description="MIME type of this version")
    revision_etag: Optional[str] = Field(
        None,
        description=(
            "ETag of this revision (its revision id). Not the live file's ETag: "
            "never pass it as nc_webdav_write_file's if_match"
        ),
    )
    label: Optional[str] = Field(None, description=_VERSION_LABEL)
    author: Optional[str] = Field(
        None,
        description=(
            "User id of whoever created this revision, when the storage backend "
            "records it"
        ),
    )
    is_current: Optional[bool] = Field(
        None,
        description=(
            "Whether this entry is the file's current content. Nextcloud lists "
            "the current revision alongside the stored ones"
        ),
    )


class ListVersionsResponse(BaseResponse):
    """Versions of a file, including the current revision."""

    path: str = Field(description="Path the versions belong to")
    file_id: str = Field(description=_FILE_ID)
    current_etag: Optional[str] = Field(
        None,
        description=(
            "ETag of the live file, the one to pass as nc_webdav_write_file's if_match"
        ),
    )
    versions: List[FileVersion] = Field(
        default_factory=list,
        description="Versions, newest first; the current revision is flagged",
    )
    total_count: int = Field(description="Number of versions listed")


class ReadVersionResponse(ReadFileResponse):
    """Content of one version of a file.

    ``etag`` is the live file's ETag only when ``is_current`` is true; for a
    historical revision it is ``None`` and the revision is identified by
    ``revision_etag``, so it can never be mistaken for a write precondition.
    """

    version_id: str = Field(description="Version id that was read")
    is_current: bool = Field(
        description=(
            "True when the requested revision is the file's current content, "
            "which is then read from the file itself"
        )
    )
    modified: Optional[str] = Field(None, description=_VERSION_MODIFIED)
    revision_etag: Optional[str] = Field(
        None, description="ETag of this revision (its revision id)"
    )
    label: Optional[str] = Field(None, description=_VERSION_LABEL)
    author: Optional[str] = Field(
        None, description="User id of whoever created this revision, when recorded"
    )


class DiffRevision(BaseModel):
    """One side of a version comparison.

    The content facts (``size``, ``content_type``, ``line_*``, ``bom``) are
    None for a side that was not downloaded, which happens when the other side
    was over the size limit and the result is 'not_compared'.
    """

    version_id: str = Field(
        description="Version id, as nc_webdav_list_versions lists it"
    )
    is_current: bool = Field(
        description="True when this side is the file's current content"
    )
    etag: Optional[str] = Field(
        None,
        description=(
            "The live file's ETag, set only when is_current is true. It is the "
            "value to pass as nc_webdav_write_file's if_match"
        ),
    )
    revision_etag: Optional[str] = Field(
        None,
        description=(
            "ETag of this revision (its revision id). Never a write precondition"
        ),
    )
    modified: Optional[str] = Field(None, description=_VERSION_MODIFIED)
    label: Optional[str] = Field(None, description=_VERSION_LABEL)
    author: Optional[str] = Field(
        None, description="User id of whoever created this revision, when recorded"
    )
    content_type: Optional[str] = Field(None, description="MIME type as served")
    size: Optional[int] = Field(
        None, description="Size in bytes, when the content was downloaded"
    )
    line_count: Optional[int] = Field(
        None, description="Number of lines, when the content was decoded as text"
    )
    line_endings: Optional[Literal["lf", "crlf", "cr", "mixed", "none"]] = Field(
        None,
        description=(
            "Line endings used, when decoded as text. 'none' means a single "
            "line without an ending, or an empty file"
        ),
    )
    final_newline: Optional[bool] = Field(
        None, description="Whether the text ends with a line ending"
    )
    bom: Optional[bool] = Field(
        None, description="Whether the text starts with a UTF-8 byte-order mark"
    )


class DiffVersionsResponse(BaseResponse):
    """A line diff between two revisions of one file."""

    path: str = Field(description="Path of the file compared")
    file_id: str = Field(description=_FILE_ID)
    from_version: DiffRevision = Field(description="The 'before' side (lines '-')")
    to_version: DiffRevision = Field(description="The 'after' side (lines '+')")
    result: Literal["equal", "different", "not_compared"] = Field(
        description=(
            "'equal' and 'different' are decided on the complete bytes of both "
            "revisions, never on the displayed diff. 'not_compared' means at "
            "least one side could not be downloaded in full; see reason"
        )
    )
    reason: Optional[str] = Field(
        None,
        description=(
            "Why the result is 'not_compared', or why no diff is shown for "
            "'different' revisions (not text, or too large to diff)"
        ),
    )
    diff: Optional[str] = Field(
        None,
        description=(
            "Unified diff from from_version to to_version. Line endings count: a "
            "line whose only change is trailing whitespace or its ending shows "
            'them escaped, as [trailing "\\r\\n"], and a last line without an '
            "ending is followed by '\\ No newline at end of file'. None when "
            "the revisions are equal or no diff could be made"
        ),
    )
    truncated: bool = Field(
        False,
        description=(
            "True when the diff was cut to fit the response. The last hunk "
            "shown may then be incomplete, so its @@ header can count more "
            "lines than follow. The result and the line counts stay exact"
        ),
    )
    whitespace_only: Optional[bool] = Field(
        None,
        description=(
            "For text that differs: true when the revisions differ only in "
            "whitespace, line endings or the final newline. Whitespace is "
            "Python's definition, so form feed and Unicode spaces count, "
            "although only CR and LF break lines"
        ),
    )
    lines_added: Optional[int] = Field(
        None, description="Lines added ('+') over the whole diff, even if truncated"
    )
    lines_removed: Optional[int] = Field(
        None,
        description="Lines removed ('-') over the whole diff, even if truncated",
    )
    context_lines: int = Field(description="Unchanged lines shown around a change")


class RestoreVersionResponse(BaseResponse):
    """Outcome of rolling a file back to an earlier version."""

    path: str = Field(description="Path that was rolled back")
    restored_version: str = Field(description="Version id that is now current")


class SetVersionLabelResponse(BaseResponse):
    """Outcome of naming, renaming or un-naming a file version."""

    path: str = Field(description="Path the version belongs to")
    version_id: str = Field(description="Version id that was labelled")
    label: Optional[str] = Field(
        None, description="Label the version now carries, or None if cleared"
    )
    previous_label: Optional[str] = Field(
        None, description="Label the version carried before, or None"
    )


class SystemTag(BaseModel):
    """A system tag defined on the instance."""

    id: int = Field(description="Tag id")
    name: str = Field(description="Tag display name")
    assignable: bool = Field(
        default=True, description="Whether users may assign this tag"
    )


class ListTagsResponse(BaseResponse):
    """Every system tag on the instance."""

    tags: List[SystemTag] = Field(default_factory=list, description="Tags, by name")
    total_count: int = Field(description="Number of tags")


class FileTagsResponse(BaseResponse):
    """Tags assigned to one file."""

    path: str = Field(description="Path the tags belong to")
    file_id: str = Field(description=_FILE_ID)
    tags: List[SystemTag] = Field(default_factory=list, description="Assigned tags")


class FilesByTagResponse(BaseResponse):
    """Files carrying a given tag."""

    tag: str = Field(description="Tag name that was searched for")
    tag_id: Optional[int] = Field(None, description="Tag id, when the tag exists")
    files: List[FileInfo] = Field(default_factory=list, description="Matching files")
    total_count: int = Field(description="Number of matching files")


class TagFileResponse(BaseResponse):
    """Outcome of attaching or detaching a tag."""

    path: str = Field(description="Path that was tagged or untagged")
    tag: str = Field(description="Tag name")
    tag_id: int = Field(description="Tag id")
    assigned: bool = Field(description="True after tagging, False after untagging")


class ViewImageResponse(BaseResponse):
    """Structured part of ``nc_webdav_view_image``. The image itself travels
    alongside it as an MCP image block."""

    path: str = Field(description="Path of the image file")
    mime_type: str = Field(
        description="Format of the image sent: image/jpeg or image/png"
    )
    width: int = Field(description="Width of the image sent, in pixels")
    height: int = Field(description="Height of the image sent, in pixels")
    source: Literal["preview", "original"] = Field(
        description=(
            "What the image was made from: Nextcloud's preview of the file, or "
            "the original file when Nextcloud had no preview for it"
        )
    )
    source_width: int = Field(
        description=(
            "Width of the image it was made from. Larger than width when the "
            "image was scaled down, so a larger max_size would show more detail."
        )
    )
    source_height: int = Field(description="Height of the image it was made from")
    size: int = Field(description="Size of the image sent, in bytes")
    url: str | None = Field(
        default=None,
        description=(
            "Link that opens the file in Nextcloud. None when the server has no "
            "browser-reachable Nextcloud base URL configured."
        ),
    )
