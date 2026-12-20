"""Find the provider states a local pact uses that no handler covers.

A provider-state callback that raises makes the pact core retry the state
change for minutes before it gives up, so a provider verifier calls this before
``Verifier.verify()`` to fail at once, naming every state it has no handler
for. Plain JSON reading: no pact FFI, so unit tests can exercise it.
"""

import json
from collections.abc import Container
from pathlib import Path


def _state_names(interaction: dict) -> list[str]:
    # V3/V4 pacts list ``providerStates``; V2 has one ``providerState`` string.
    names = [s.get("name", "") for s in interaction.get("providerStates") or []]
    if legacy := interaction.get("providerState"):
        names.append(legacy)
    return [n for n in names if n]


def unhandled_states(
    pact_dir: str | Path, provider: str, handled: Container[str]
) -> list[str]:
    """The sorted state names in ``pact_dir``'s pacts against ``provider`` that
    ``handled`` has no key for. ``pact_dir`` may also name one pact file."""
    root = Path(pact_dir)
    paths = [root] if root.is_file() else sorted(root.glob("*.json"))
    missing: set[str] = set()
    for path in paths:
        pact = json.loads(path.read_text(encoding="utf-8"))
        if (pact.get("provider") or {}).get("name") != provider:
            continue
        for interaction in pact.get("interactions") or []:
            missing.update(n for n in _state_names(interaction) if n not in handled)
    return sorted(missing)
