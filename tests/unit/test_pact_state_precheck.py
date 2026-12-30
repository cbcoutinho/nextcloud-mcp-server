"""The local-pact pre-check of the /mcp provider verifier (Deck card #2418):
a pact state no handler covers is reported before the verifier runs."""

import json
from pathlib import Path

import pytest

from tests.support.pact_states import unhandled_states

pytestmark = pytest.mark.unit

PROVIDER = "kettle-provider"


def _write_pact(directory: Path, states: list[str], provider: str = PROVIDER) -> Path:
    pact = {
        "consumer": {"name": "kettle-consumer"},
        "provider": {"name": provider},
        "interactions": [
            {
                "description": f"a request given {state}",
                "providerStates": [{"name": state}],
            }
            for state in states
        ],
        "metadata": {"pactSpecification": {"version": "4.0"}},
    }
    path = directory / f"kettle-consumer-{provider}.json"
    path.write_text(json.dumps(pact), encoding="utf-8")
    return path


def test_names_the_state_without_a_handler(tmp_path: Path) -> None:
    _write_pact(tmp_path, ["the kettle is full", "a teapot is brewing"])

    missing = unhandled_states(tmp_path, PROVIDER, {"the kettle is full": None})

    assert missing == ["a teapot is brewing"]


def test_a_pact_whose_states_are_all_handled_passes(tmp_path: Path) -> None:
    _write_pact(tmp_path, ["a teapot is brewing"])

    assert unhandled_states(tmp_path, PROVIDER, {"a teapot is brewing": None}) == []


def test_names_every_unhandled_state_once(tmp_path: Path) -> None:
    _write_pact(tmp_path, ["a teapot is brewing", "the cups are warm"] * 2)

    assert unhandled_states(tmp_path, PROVIDER, {}) == [
        "a teapot is brewing",
        "the cups are warm",
    ]


def test_ignores_pacts_against_another_provider(tmp_path: Path) -> None:
    _write_pact(tmp_path, ["a teapot is brewing"], provider="another-provider")

    assert unhandled_states(tmp_path, PROVIDER, {}) == []


def test_reads_a_single_pact_file_and_a_v2_state(tmp_path: Path) -> None:
    path = tmp_path / "v2.json"
    path.write_text(
        json.dumps(
            {
                "provider": {"name": PROVIDER},
                "interactions": [{"providerState": "a teapot is brewing"}],
            }
        ),
        encoding="utf-8",
    )

    assert unhandled_states(path, PROVIDER, {}) == ["a teapot is brewing"]


def test_vector_store_status_states_have_handlers(tmp_path: Path) -> None:
    """Deck #2699: an invented consumer pact for GET
    /internal/vector-store/status uses the two states the provider verifier
    registers, so the pre-check finds nothing unhandled."""
    from tests.contract.test_mcp_provider_verification import (  # noqa: PLC0415
        _PROVIDER_STATES,
        PROVIDER_NAME,
    )

    _write_pact(
        tmp_path,
        [
            "the vector store status token is configured",
            "the vector store is opened and reachable",
        ],
        provider=PROVIDER_NAME,
    )
    assert unhandled_states(tmp_path, PROVIDER_NAME, _PROVIDER_STATES) == []
