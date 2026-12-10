"""Basket documents as stored (``basket.json``) and as tools return them."""

from typing import Any, Literal

from pydantic import BaseModel, Field, field_validator

from nextcloud_mcp_server.models.base import BaseResponse

MAX_ITEMS = 2000
MAX_QUERIES = 1000


class BasketItem(BaseModel):
    doc_type: str
    doc_id: str
    title: str = ""
    path: str = ""
    added_by: str = ""
    added_at: str = ""

    @field_validator("doc_id", mode="before")
    @classmethod
    def _stringify_id(cls, value: object) -> object:
        return str(value) if isinstance(value, int) else value


class BasketRun(BaseModel):
    n: int
    transition: str
    processor: str
    from_state: str
    state: Literal["running", "done", "failed"] = "running"
    options: dict[str, Any] = Field(default_factory=dict)
    started_by: str = ""
    started_at: str = ""
    finished_at: str | None = None
    summary: dict[str, Any] = Field(default_factory=dict)
    outcomes: list[dict[str, str]] = Field(default_factory=list)
    message: str = ""


class BasketEvent(BaseModel):
    at: str
    by: str
    transition: str
    from_state: str
    to_state: str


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


class TransitionInfo(BaseModel):
    id: str
    label: str
    target: str
    processor: str | None = None
    confirm: str = ""
    options: list[dict[str, Any]] = Field(default_factory=list)


class BasketSummary(BaseModel):
    basket_id: int
    name: str
    workflow: str
    state: str
    state_label: str
    items: int
    updated_at: str


class WorkflowInfo(BaseModel):
    id: str
    title: str
    description: str
    initial: str
    states: list[dict[str, Any]]
    transitions: list[dict[str, Any]]
    fields: list[dict[str, Any]]


class BasketListResponse(BaseResponse):
    baskets: list[BasketSummary]
    workflows: list[WorkflowInfo]


class BasketResponse(BaseResponse):
    basket_id: int
    path: str
    basket: Basket = Field(description="The basket, with one page of its items")
    items_total: int
    items_offset: int = 0
    workflow: WorkflowInfo
    transitions: list[TransitionInfo] = Field(
        description="What can happen next, from the basket's current state"
    )
