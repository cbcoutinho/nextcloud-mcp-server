"""Basket workflows: the state machine rules."""

from types import SimpleNamespace

import pytest

from nextcloud_mcp_server.baskets import store
from nextcloud_mcp_server.baskets.workflow import (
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
    states = (State("open", "Open", editable=True), State("closed", "C", final=True))
    w = Workflow(
        "w",
        "W",
        "",
        states,
        "open",
        (Transition("close", "Close", ("open",), "closed"),),
    )
    assert [t.id for t in w.available("open")] == ["close"]
    assert w.available("closed") == []
    with pytest.raises(WorkflowError, match="not possible"):
        w.transition("closed", "close")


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


async def test_uid_of_is_not_cached_by_login_name():
    """GHSA-j4j2-4425-9j4g: a reused login (LDAP) with a new UID must not
    inherit the former user's UID, and so their baskets."""

    def client(principal: str):
        async def discover():
            pass

        return SimpleNamespace(
            username="alice",
            webdav=SimpleNamespace(
                _ensure_principal_id=discover,
                _principal_discovered=True,
                _principal_or_username=lambda: principal,
            ),
        )

    assert await store.uid_of(client("old-uuid")) == "old-uuid"
    assert await store.uid_of(client("new-uuid")) == "new-uuid"
