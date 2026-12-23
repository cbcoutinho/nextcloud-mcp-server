"""Basket workflows: the states a basket moves through and the transitions
between them (generalises ADR-041's fixed open/processing/done/closed).

A workflow is declarative. A transition may run a **processor** (tag files,
build a redacted archive, ...): the basket then waits in the transition's
``running`` state until the processor ends, moving to ``target`` on success
and back where it came from on failure. Core runs workflows and has none of its
own: plugins register theirs.
"""

from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Any, Literal

if TYPE_CHECKING:
    from nextcloud_client import NextcloudClient

    from nextcloud_mcp_server.baskets.models import Basket, BasketItem


class WorkflowError(ValueError):
    """A transition or input the workflow does not allow."""


@dataclass(frozen=True)
class State:
    id: str
    label: str
    editable: bool = False  # items and basket data may change
    final: bool = False


@dataclass(frozen=True)
class Transition:
    id: str
    label: str
    sources: tuple[str, ...]
    target: str
    processor: str | None = None
    running: str | None = None  # the state while the processor runs
    confirm: str = ""  # shown before a host runs it
    # Changes or deletes existing files: only a tool that checked the user's
    # approval may take it (``store.transition(approved=True)``).
    in_place: bool = False
    # Refused until the user acknowledges the last run's failed items.
    needs_clean_run: bool = False


@dataclass(frozen=True)
class DataField:
    """One input: basket data set at create time, or a processor option."""

    name: str
    label: str
    kind: Literal["text", "list", "json"] = "text"  # json: the plugin's own shape
    required: bool = False
    help: str = ""


@dataclass(frozen=True)
class Workflow:
    id: str
    title: str
    description: str
    states: tuple[State, ...]
    initial: str
    transitions: tuple[Transition, ...]
    fields: tuple[DataField, ...] = ()
    # Where each basket gets its output folder, e.g. "/Reports". Empty: none.
    folder: str = ""

    def __post_init__(self) -> None:
        ids = [s.id for s in self.states]
        if len(set(ids)) != len(ids):
            raise ValueError(f"{self.id}: duplicate state")
        if self.initial not in ids:
            raise ValueError(f"{self.id}: initial state {self.initial!r} unknown")
        if len({t.id for t in self.transitions}) != len(self.transitions):
            raise ValueError(f"{self.id}: duplicate transition")
        for t in self.transitions:
            for s in (*t.sources, t.target, *([t.running] if t.running else [])):
                if s not in ids:
                    raise ValueError(f"{self.id}.{t.id}: unknown state {s!r}")
            if (t.processor is None) != (t.running is None):
                raise ValueError(f"{self.id}.{t.id}: a processor needs a running state")
            if any(self.state(s).final for s in t.sources):
                raise ValueError(f"{self.id}.{t.id}: leaves a final state")
            if t.running and self.state(t.running).editable:
                raise ValueError(
                    f"{self.id}.{t.id}: running state must lock the basket"
                )

    def state(self, state_id: str) -> State:
        for s in self.states:
            if s.id == state_id:
                return s
        raise WorkflowError(f"unknown state {state_id!r}")

    def available(self, state_id: str) -> list[Transition]:
        return [t for t in self.transitions if state_id in t.sources]

    def transition(self, state_id: str, transition_id: str) -> Transition:
        for t in self.available(state_id):
            if t.id == transition_id:
                return t
        raise WorkflowError(
            f"{transition_id!r} is not possible while the basket is {state_id!r}"
        )

    def check_data(self, data: dict[str, Any]) -> dict[str, Any]:
        """``data`` with only this workflow's fields, each of its kind."""
        return check_fields(self.fields, data)


def check_fields(fields: tuple[DataField, ...], data: dict[str, Any]) -> dict[str, Any]:
    out: dict[str, Any] = {}
    for f in fields:
        value = data.get(f.name)
        if f.kind == "list":
            if isinstance(value, str):
                value = [v.strip() for v in value.split("\n")]
            value = [v for v in (value or []) if isinstance(v, str) and v.strip()]
        elif f.kind == "json":
            pass  # the plugin validates its own shape
        else:
            value = value.strip() if isinstance(value, str) else ""
        if f.required and not value:
            raise WorkflowError(f"{f.label} is required")
        out[f.name] = value
    return out


Outcome = Literal["ok", "failed", "skipped"]


@dataclass
class RunReport:
    """Per-item outcomes of a processor run; nothing is dropped silently.

    ``cancelled`` is set when the user asked to stop. A ``run`` processor checks
    it between items and raises; what it returns or raises is then ignored. One
    that reports its items only at the end sets ``progress``.
    """

    outcomes: list[dict[str, str]] = field(default_factory=list)
    cancelled: bool = False
    progress: Callable[[], int] | None = None

    def done(self) -> int:
        return self.progress() if self.progress else len(self.outcomes)

    def item(
        self, doc_type: str, doc_id: str, outcome: Outcome, detail: str = ""
    ) -> None:
        self.outcomes.append(
            {
                "doc_type": doc_type,
                "doc_id": doc_id,
                "outcome": outcome,
                "detail": detail,
            }
        )


RunFn = Callable[
    ["NextcloudClient", "Basket", dict[str, Any], RunReport], Awaitable[dict[str, Any]]
]


@dataclass(frozen=True)
class ItemResult:
    outcome: Outcome
    detail: str = ""
    data: dict[str, Any] | None = None  # merged into the item's ``data``


# (client, basket, options) -> what every item needs, built once per run.
PrepareFn = Callable[["NextcloudClient", "Basket", dict[str, Any]], Awaitable[Any]]
ItemFn = Callable[["NextcloudClient", "BasketItem", Any], Awaitable[ItemResult]]


@dataclass(frozen=True)
class Processor:
    """Acts once on every item of a basket, as a set or item by item.

    ``run`` gets the whole basket, returns a summary (an archive path, a tag
    id, ...) and reports each item. ``run_item`` handles one item: the engine
    runs ``concurrency`` at a time, saves progress, and turns an exception into
    that item's failure. A ``WorkflowError`` from it stops the whole run.
    """

    id: str
    title: str
    run: RunFn | None = None
    run_item: ItemFn | None = None
    prepare: PrepareFn | None = None
    concurrency: int = 4
    item_types: frozenset[str] = frozenset({"*"})
    options: tuple[DataField, ...] = ()

    def __post_init__(self) -> None:
        if (self.run is None) == (self.run_item is None):
            raise ValueError(f"{self.id}: give either run or run_item")


WORKFLOWS: dict[str, Workflow] = {}
PROCESSORS: dict[str, Processor] = {}


def register_workflow(workflow: Workflow) -> None:
    """Add or replace a workflow. Its processors must be registered first."""
    for t in workflow.transitions:
        if t.processor and t.processor not in PROCESSORS:
            raise ValueError(f"{workflow.id}.{t.id}: unknown processor {t.processor!r}")
    WORKFLOWS[workflow.id] = workflow


def register_processor(processor: Processor) -> None:
    PROCESSORS[processor.id] = processor


def get_workflow(workflow_id: str) -> Workflow:
    try:
        return WORKFLOWS[workflow_id]
    except KeyError:
        raise WorkflowError(f"unknown workflow {workflow_id!r}") from None
