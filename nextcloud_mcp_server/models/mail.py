"""Pydantic models for Nextcloud Mail app responses."""

from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator

from .base import BaseResponse, StatusResponse


class _LabelledAddress(BaseModel):
    """Fields shared by addresses the Mail app returns and recipients we send.

    Each subclass declares ``email`` itself: optional when read from Mail,
    required when sending. A subclass may not narrow a field it inherits.
    """

    model_config = ConfigDict(populate_by_name=True)

    label: str | None = Field(None, description="Display name")


class MailAddress(_LabelledAddress):
    """An email address with an optional display label."""

    email: str | None = Field(None, description="Email address")


class MailRecipient(_LabelledAddress):
    """A recipient passed to the send and draft tools: ``email`` is required
    and has the shape of an address."""

    email: str = Field(description="Email address")

    @field_validator("email")
    @classmethod
    def _looks_like_an_address(cls, value: str) -> str:
        # Not full RFC 5322 validation: enough to refuse what the Mail app
        # would otherwise answer with a bare 500 (a name, a stray space).
        address = value.strip()
        local, at, domain = address.rpartition("@")
        if not at or not local or not domain or any(c.isspace() for c in address):
            raise ValueError(f"not an email address: {value!r}")
        return address


class MailAccount(BaseModel):
    """A configured mail account (from the ``/api/accounts`` endpoint)."""

    model_config = ConfigDict(populate_by_name=True)

    id: int = Field(description="Account ID")
    # Mail 5.x's /api/accounts returns the address as ``emailAddress`` (not
    # ``email``); ``populate_by_name`` keeps the field accessible as ``email``.
    email: str = Field(alias="emailAddress", description="Account email address")
    is_delegated: bool = Field(
        False, alias="isDelegated", description="Whether this is a delegated account"
    )
    editor_mode: str | None = Field(
        None,
        alias="editorMode",
        description="Composer mode, 'richtext' or 'plaintext'. Mail tools "
        "write HTML for 'richtext' unless is_html is given.",
    )
    has_signature: bool = Field(
        False,
        description="Whether a signature is configured. Mail tools append it "
        "unless include_signature is false.",
    )

    @model_validator(mode="before")
    @classmethod
    def _derive_has_signature(cls, data: Any) -> Any:
        # The signature text itself stays out of the response.
        if isinstance(data, dict) and "has_signature" not in data:
            sig = data.get("signature")
            data = {**data, "has_signature": isinstance(sig, str) and bool(sig.strip())}
        return data


class MailMailbox(BaseModel):
    """A mailbox (folder) within an account."""

    model_config = ConfigDict(populate_by_name=True)

    # ``databaseId`` is the numeric id used by list_messages; ``id`` is a
    # base64-encoded mailbox name (a string), so we expose the numeric one.
    database_id: int = Field(alias="databaseId", description="Numeric mailbox ID")
    name: str = Field(description="IMAP mailbox name (e.g. INBOX, Sent)")
    display_name: str | None = Field(
        None, alias="displayName", description="Human-readable mailbox name"
    )
    account_id: int = Field(alias="accountId", description="Parent account ID")
    special_use: list[str] = Field(
        default_factory=list,
        alias="specialUse",
        description="Special-use roles (e.g. inbox, sent, trash)",
    )
    unread: int = Field(0, description="Number of unread messages")


class MailMessageFlags(BaseModel):
    """IMAP flags on a message."""

    model_config = ConfigDict(populate_by_name=True)

    seen: bool = False
    flagged: bool = False
    answered: bool = False
    deleted: bool = False
    draft: bool = False
    forwarded: bool = False
    has_attachments: bool = Field(False, alias="hasAttachments")
    important: bool = False


class MailTag(BaseModel):
    """A mail tag (an IMAP keyword, scoped to one user).

    ``imap_label`` is derived by the server from the display name and is what
    the tag assign/remove routes address, so it is carried through rather than
    re-derived client-side.
    """

    model_config = ConfigDict(populate_by_name=True)

    id: int = Field(description="Tag database ID (per-user)")
    display_name: str | None = Field(None, alias="displayName")
    imap_label: str | None = Field(
        None, alias="imapLabel", description="IMAP keyword, e.g. $vector_index"
    )
    color: str | None = Field(None, description="Hex colour")


class MailAttachment(BaseModel):
    """Metadata for a message attachment."""

    model_config = ConfigDict(populate_by_name=True)

    # Attachment id is a string and may be null for inline/body-part messages.
    id: str | None = Field(None, description="Attachment ID")
    file_name: str | None = Field(
        None, alias="fileName", description="Attachment file name"
    )
    mime: str | None = Field(None, description="MIME type")
    size: int | None = Field(None, description="Size in bytes")
    cid: str | None = Field(None, description="Content-ID (for inline attachments)")
    disposition: str | None = Field(
        None, description="Content disposition (attachment/inline)"
    )


class MailMessageSummary(BaseModel):
    """Lightweight message envelope for mailbox listings."""

    model_config = ConfigDict(populate_by_name=True)

    # ``databaseId`` is the numeric id passed to get_message.
    database_id: int = Field(alias="databaseId", description="Numeric message ID")
    uid: int | None = Field(None, description="IMAP UID")
    subject: str | None = Field(None, description="Message subject")
    date_int: int | None = Field(
        None, alias="dateInt", description="Sent date as a Unix timestamp (seconds)"
    )
    from_: list[MailAddress] = Field(
        default_factory=list, alias="from", description="Sender addresses"
    )
    to: list[MailAddress] = Field(
        default_factory=list, description="Recipient addresses"
    )
    mailbox_id: int | None = Field(
        None, alias="mailboxId", description="Parent mailbox ID"
    )
    preview_text: str | None = Field(
        None, alias="previewText", description="Short preview snippet"
    )
    flags: MailMessageFlags | None = Field(None, description="IMAP flags")


class MailMessage(BaseModel):
    """Full message with body (from the message/{id} endpoint)."""

    model_config = ConfigDict(populate_by_name=True)

    id: int = Field(description="Numeric message ID")
    uid: int | None = Field(None, description="IMAP UID")
    message_id: str | None = Field(
        None, alias="messageId", description="RFC Message-ID header"
    )
    subject: str | None = Field(None, description="Message subject")
    date_int: int | None = Field(
        None, alias="dateInt", description="Sent date as a Unix timestamp (seconds)"
    )
    from_: list[MailAddress] = Field(
        default_factory=list, alias="from", description="Sender addresses"
    )
    to: list[MailAddress] = Field(
        default_factory=list, description="Recipient addresses"
    )
    cc: list[MailAddress] = Field(default_factory=list, description="CC addresses")
    bcc: list[MailAddress] = Field(default_factory=list, description="BCC addresses")
    has_html_body: bool = Field(
        False, alias="hasHtmlBody", description="Whether the body is HTML"
    )
    body: str | None = Field(
        None,
        description="Rendered body (sanitized HTML if hasHtmlBody, else plain text)",
    )
    attachments: list[MailAttachment] = Field(
        default_factory=list, description="Message attachments"
    )
    # The message endpoint returns flags just like the listing does. Carrying
    # them here is what makes nc_mail_set_flags verifiable: without it the only
    # way to read back a flag you just wrote is to re-list the whole mailbox.
    flags: MailMessageFlags | None = Field(None, description="IMAP flags")


# --- Response Models ---


class ListAccountsResponse(BaseResponse):
    """Response model for listing mail accounts."""

    results: list[MailAccount] = Field(description="List of mail accounts")
    total_count: int = Field(description="Total number of accounts")


class ListMailboxesResponse(BaseResponse):
    """Response model for listing mailboxes."""

    results: list[MailMailbox] = Field(description="List of mailboxes")
    total_count: int = Field(description="Total number of mailboxes")


#: How fresh the results of nc_mail_list_messages are (see its docstring).
ListSyncStatus = Literal[
    "synced", "initial_sync", "timed_out", "busy", "failed", "skipped"
]


class ListMessagesResponse(BaseResponse):
    """Response model for listing message envelopes."""

    results: list[MailMessageSummary] = Field(description="List of message summaries")
    total_count: int = Field(
        description="Number of messages returned in this page (NOT the mailbox "
        "total, which isn't known without a full scan); page with cursor and "
        "stop on an empty result"
    )
    has_more: bool = Field(False, description="Whether more messages may exist")
    sync_status: ListSyncStatus | None = Field(
        None,
        description="How fresh the results are: synced (changes fetched from "
        "IMAP first), initial_sync (mailbox loaded from IMAP for the first "
        "time), timed_out, busy or failed (served from Mail's cache, which may be "
        "behind; see notice), skipped (no sync was requested)",
    )
    notice: str | None = Field(
        None, description="What to know about the freshness of these results"
    )


class GetMessageResponse(BaseResponse):
    """Response model for getting a single full message."""

    message: MailMessage = Field(description="Full message details")


class SendMessageResponse(BaseResponse):
    """Response model for sending a message."""

    success: bool = Field(
        default=True, description="Whether the message was sent successfully"
    )
    message: str = Field(default="", description="Status or error message")
    attachments: list[str] = Field(
        default_factory=list, description="File names of the attachments sent"
    )


class SendDraftResponse(BaseResponse):
    """Response model for sending a saved draft."""

    account_id: int = Field(description="Mail account the message was sent from")
    draft_message_id: int = Field(description="Database id of the draft that was sent")
    subject: str = Field(description="Subject of the sent message")
    to: list[str] = Field(description="Addresses the message was sent to (To)")
    cc: list[str] = Field(default_factory=list, description="Cc addresses")
    bcc: list[str] = Field(default_factory=list, description="Bcc addresses")
    attachments: list[str] = Field(
        default_factory=list, description="File names of the attachments sent"
    )
    in_reply_to: str | None = Field(
        None, description="Message-ID the message replies to, if any"
    )
    draft_deleted: bool = Field(
        description="Whether the draft was removed (moved to trash) after sending"
    )
    warnings: list[str] = Field(default_factory=list, description="Things to know")
    message: str = Field(description="What happened")


class SaveDraftResponse(BaseResponse):
    """Response model for saving a draft (nothing is sent)."""

    account_id: int = Field(description="Mail account the draft was saved to")
    subject: str = Field(description="Subject of the saved draft")
    move_result: str | None = Field(
        None,
        description="The Mail app's confirmation that the draft was written to "
        "IMAP, e.g. 'Message moved to IMAP'",
    )
    attachments: list[str] = Field(
        default_factory=list,
        description="File names of the attachments on the saved draft, as the "
        "Mail app stored them",
    )
    message_id: int | None = Field(
        None,
        description="Database id of the saved draft in the Drafts mailbox "
        "(usable with nc_mail_update_draft), or null when it could not be "
        "identified with certainty; 'message' then says why",
    )
    message: str = Field(description="Human-readable summary")


class UpdateDraftResponse(BaseResponse):
    """Response model for replacing a draft with a revised one (nothing is sent)."""

    account_id: int = Field(description="Mail account the draft belongs to")
    old_message_id: int = Field(
        description="Database id of the draft that was replaced"
    )
    old_draft_deleted: bool = Field(
        description="Whether the old draft was removed from the Drafts mailbox "
        "(moved to trash). False means both drafts now exist; see 'warnings'"
    )
    message_id: int | None = Field(
        None,
        description="Database id of the new draft, or null when it could not be "
        "identified with certainty; 'message' then says why",
    )
    subject: str = Field(description="Subject of the new draft")
    attachments: list[str] = Field(
        default_factory=list,
        description="File names of the attachments on the new draft, as the "
        "Mail app stored them",
    )
    move_result: str | None = Field(
        None,
        description="The Mail app's confirmation that the new draft was written "
        "to IMAP, e.g. 'Message moved to IMAP'",
    )
    warnings: list[str] = Field(
        default_factory=list,
        description="Things the caller should know about, e.g. that the old "
        "draft could not be deleted",
    )
    message: str = Field(description="Human-readable summary")


class MailActionResponse(StatusResponse):
    """Response model for a write that returns no data (flags, move, delete).

    The Mail app answers these with an empty body, so the useful payload is the
    affected message ID plus the human-readable summary from ``StatusResponse``.
    """

    message_id: int = Field(description="Database ID of the affected message")


class MailTagResponse(BaseResponse):
    """Response model for tag create/assign/remove."""

    tag: MailTag = Field(description="The affected tag")
    message_id: int | None = Field(
        None, description="Message the tag was assigned to or removed from"
    )


class GetMessageSourceResponse(BaseResponse):
    """Response model for the raw RFC 2822 source of a message."""

    message_id: int = Field(description="Database ID of the message")
    source: str | None = Field(None, description="Raw RFC 2822 message source")


class GetAttachmentResponse(BaseResponse):
    """Response model for getting a single attachment.

    Intentionally does NOT nest ``MailAttachment``: the get-attachment path
    returns a different shape (``name``/``mime``/``size``/``content``) than the
    attachment entries on a message listing, which ``MailAttachment`` models
    (``id``/``fileName``/``cid``/``disposition``, and no ``content``).
    """

    name: str | None = Field(None, description="Attachment file name")
    mime: str | None = Field(None, description="MIME type")
    size: int | None = Field(None, description="Size in bytes")
    content: str | None = Field(None, description="Attachment content, base64-encoded")


class ViewMailAttachmentResponse(BaseResponse):
    """Structured part of ``nc_mail_view_attachment``. The image itself travels
    alongside it as an MCP image block."""

    message_id: int = Field(description="Message the attachment belongs to")
    attachment_id: str = Field(description="ID of the attachment")
    name: str = Field(description="File name of the attachment")
    mime_type: str = Field(
        description="Format of the image sent: image/jpeg or image/png"
    )
    width: int = Field(description="Width of the image sent, in pixels")
    height: int = Field(description="Height of the image sent, in pixels")
    source_width: int = Field(
        description=(
            "Width of the attachment as decoded, after orientation. Larger than "
            "width when the image was scaled down, so a larger max_size would "
            "show more detail."
        )
    )
    source_height: int = Field(
        description="Height of the attachment as decoded, after orientation"
    )
    size: int = Field(description="Size of the image sent, in bytes")
