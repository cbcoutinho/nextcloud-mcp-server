"""Basket workflows (POC): the state machine rules."""

import pytest

from nextcloud_mcp_server.baskets.builtin import BASKET, register_builtin
from nextcloud_mcp_server.baskets.workflow import (
    PROCESSORS,
    DataField,
    State,
    Transition,
    Workflow,
    WorkflowError,
    check_fields,
    register_workflow,
)

pytestmark = pytest.mark.unit


def test_only_transitions_from_the_current_state_are_offered():
    assert [t.id for t in BASKET.available("open")] == ["tag", "close"]
    assert [t.id for t in BASKET.available("done")] == ["reopen", "close"]
    assert BASKET.available("closed") == []
    with pytest.raises(WorkflowError, match="not possible"):
        BASKET.transition("closed", "reopen")


@pytest.mark.parametrize(
    ("transitions", "error"),
    [
        ((Transition("go", "Go", ("a",), "nowhere"),), "unknown state"),
        ((Transition("go", "Go", ("a",), "b", processor="p"),), "running state"),
        ((Transition("go", "Go", ("b",), "a"),), "final state"),
        ((Transition("go", "Go", ("a",), "b", processor="p", running="a"),), "lock"),
    ],
)
def test_a_malformed_workflow_fails_at_import(transitions, error):
    states = (State("a", "A", editable=True), State("b", "B", final=True))
    with pytest.raises(ValueError, match=error):
        Workflow("w", "W", "", states, "a", transitions)


def test_a_workflow_needs_its_processors_registered_first():
    w = Workflow(
        "w",
        "W",
        "",
        (State("a", "A", editable=True), State("r", "R"), State("b", "B")),
        "a",
        (Transition("go", "Go", ("a",), "b", processor="missing", running="r"),),
    )
    with pytest.raises(ValueError, match="unknown processor"):
        register_workflow(w)


def test_fields_keep_only_declared_names_and_coerce_lists():
    fields = (
        DataField("subject", "Subject", kind="list", required=True),
        DataField("note", "Note"),
    )
    assert check_fields(
        fields, {"subject": "Ann\n\n Ann B \n", "note": " x ", "extra": 1}
    ) == {
        "subject": ["Ann", "Ann B"],
        "note": "x",
    }
    with pytest.raises(WorkflowError, match="Subject is required"):
        check_fields(fields, {"subject": " \n "})


def test_the_builtin_workflow_registers_with_its_processor():
    register_builtin()
    assert "tag" in PROCESSORS
