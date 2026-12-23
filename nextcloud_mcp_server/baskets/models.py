"""Baskets as the operations return them, for a plugin's tools and routes."""

from typing import Any, Literal

from pydantic import BaseModel, Field, field_validator

from nextcloud_mcp_server.models.base import BaseResponse

MemberType = Literal["user", "group"]
Role = Literal["owner", "editor", "viewer"]

MAX_ITEMS = 10_000
MAX_QUERIES = 1000
MAX_FAILURES_SHOWN = 100


class BasketItem(BaseModel):
    doc_type: str
    doc_id: str
    title: str = ""
    path: str = ""
    added_by: str = ""
    added_at: str = ""
    # What the workflow keeps per item: a proposal, a decision, a result.
    data: dict[str, Any] = Field(default_factory=dict)

    @field_validator("doc_id", mode="before")
    @classmethod
    def _stringify_id(cls, value: object) -> object:
        return str(value) if isinstance(value, int) else value


class BasketRun(BaseModel):
    n: int
    transition: str
    processor: str
    from_state: str
    state: Literal["running", "done", "failed", "cancelled"] = "running"
    options: dict[str, Any] = Field(default_factory=dict)
    started_by: str = ""
    started_at: str = ""
    finished_at: str | None = None
    summary: dict[str, Any] = Field(default_factory=dict)
    counts: dict[str, int] = Field(
        default_factory=dict, description="Items per outcome: ok, failed, skipped"
    )
    failures: list[dict[str, str]] = Field(
        default_factory=list, description="The items that failed, and why"
    )
    message: str = ""
    done: int = 0  # items handled so far


class BasketEvent(BaseModel):
    at: str
    by: str
    transition: str
    from_state: str
    to_state: str
    note: str = ""


class BasketMember(BaseModel):
    member: str = Field(description="The user's or group's Nextcloud id")
    member_type: MemberType = "user"
    role: Role


class Basket(BaseModel):
    name: str
    workflow: str
    state: str
    data: dict[str, Any] = Field(default_factory=dict)
    items: list[BasketItem] = Field(default_factory=list)
    queries: list[str] = Field(default_factory=list)
    runs: list[BasketRun] = Field(default_factory=list)
    history: list[BasketEvent] = Field(default_factory=list)
    created_by: str = ""
    created_at: str = ""
    updated_at: str = ""
    archived_at: str | None = None
    owner: str = ""
    members: list[BasketMember] = Field(default_factory=list)
    output_folder: str = Field(
        default="", description="Where its output folder was made, in the owner's files"
    )
    # For a processor: where the user who started the run finds the output folder.
    folder: str = Field(default="", exclude=True)


class TransitionInfo(BaseModel):
    id: str
    label: str
    target: str
    processor: str | None = None
    confirm: str = ""
    in_place: bool = False
    failures_to_acknowledge: int = Field(
        default=0, description="Failed items the user must accept first"
    )
    options: list[dict[str, Any]] = Field(default_factory=list)


class BasketSummary(BaseModel):
    basket_id: int
    name: str
    state: str
    state_label: str
    items: int
    updated_at: str
    archived: bool = False
    owner: str = ""
    role: Role = "owner"


class WorkflowInfo(BaseModel):
    id: str
    title: str
    description: str
    initial: str
    folder: str = Field(
        default="", description="Where output folders go unless the user chooses"
    )
    states: list[dict[str, Any]]
    transitions: list[dict[str, Any]]
    fields: list[dict[str, Any]]


class BasketListResponse(BaseResponse):
    baskets: list[BasketSummary]
    workflow: WorkflowInfo


class BasketResponse(BaseResponse):
    basket_id: int
    basket: Basket = Field(description="The basket, with one page of its items")
    items_total: int
    items_offset: int = 0
    role: Role = Field(default="owner", description="What you may do with it")
    transitions: list[TransitionInfo] = Field(
        description="What can happen next, from the basket's current state"
    )


class BulkAddResponse(BasketResponse):
    added: int
    duplicates: int = Field(description="Found, but already in the basket")
    left_out: int = Field(description="Found, but the basket is full")
    search_truncated: bool = Field(
        description="There were more hits than a search lists"
    )


class Person(BaseModel):
    member: str
    member_type: MemberType
    label: str = Field(description="Their display name")


class PeopleResponse(BaseResponse):
    people: list[Person]


class ItemRef(BaseModel):
    doc_type: str
    doc_id: str

    @field_validator("doc_id", mode="before")
    @classmethod
    def _stringify_id(cls, value: object) -> object:
        return str(value) if isinstance(value, int) else value
