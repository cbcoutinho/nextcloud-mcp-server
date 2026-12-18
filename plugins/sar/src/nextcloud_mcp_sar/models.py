"""Models for SAR export archives (ADR-040)."""

from pydantic import BaseModel, Field, field_validator, model_validator


class SarItem(BaseModel):
    """One document to include in the archive."""

    doc_type: str = Field(
        description='Document type as returned by search, e.g. "file", "note".'
    )
    doc_id: str = Field(description="Document id as returned by search (`id`).")
    reason: str = Field(
        default="",
        max_length=2000,
        description="Why this document is included (optional). Redacted like the "
        "documents.",
    )
    page_start: int | None = Field(
        default=None, ge=1, description="First page to include (paged documents)."
    )
    page_end: int | None = Field(
        default=None, ge=1, description="Last page to include (paged documents)."
    )

    @field_validator("doc_id", mode="before")
    @classmethod
    def _stringify_id(cls, value: object) -> object:
        # Search returns numeric ids; the index stores them as strings.
        return str(value) if isinstance(value, int) else value

    @model_validator(mode="after")
    def _check_pages(self) -> "SarItem":
        if (
            self.page_start is not None
            and self.page_end is not None
            and self.page_end < self.page_start
        ):
            raise ValueError("page_end must be >= page_start")
        return self


class SarFailedItem(BaseModel):
    """A document that could not be exported. Ids only, never content."""

    doc_type: str
    doc_id: str
    error: str


class SarExportRendering(BaseModel):
    """How the exported documents were rendered. Counts only, never content."""

    original_layout: int = Field(
        description="Documents exported as their original PDF, redacted in place."
    )
    text: int = Field(
        description="Documents exported as a text render: not a PDF with a "
        "text layer, or the in-place redaction failed its residual check."
    )


class SarExport(BaseModel):
    """One export while it runs, and how it went."""

    archive_path: str
    processed: int = 0
    # Kept out of the archive, whose index lists them by number.
    failed_items: list[SarFailedItem] = Field(default_factory=list)
    # Set at the end, when original_layout + text == processed - failed.
    rendering: SarExportRendering | None = None
