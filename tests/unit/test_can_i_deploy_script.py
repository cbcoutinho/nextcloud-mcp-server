"""The Pact gate script: blocks a known break, warns on "not verified yet"."""

import os
import subprocess
from pathlib import Path

import pytest

pytestmark = pytest.mark.unit

SCRIPT = Path(__file__).parents[2] / ".github/scripts/can-i-deploy.sh"


def _row(success: str) -> str:
    return f"│ astrolabe ┆ 855911c ┆ nextcloud-mcp-server ┆ f63355c ┆ {success:<8} ┆ 1      │"


@pytest.mark.parametrize(
    ("output", "pact_exit", "expected", "annotation"),
    [
        (_row("true"), 0, 0, None),
        (_row("false"), 1, 1, "::error"),
        (_row("unknown"), 1, 0, "::warning"),
        (_row("unknown") + "\n" + _row("false"), 1, 1, "::error"),
        (_row("true") + "\n" + _row("unknown"), 1, 0, "::warning"),
        ("connection refused, host unknown", 1, 1, "::error"),
        ("", 1, 1, "::error"),
    ],
)
def test_gate(tmp_path, output, pact_exit, expected, annotation) -> None:
    fake = tmp_path / "pact"
    fake.write_text(f"#!/bin/sh\ncat <<'EOF'\n{output}\nEOF\nexit {pact_exit}\n")
    fake.chmod(0o755)
    result = subprocess.run(
        [str(SCRIPT), "nextcloud-mcp-server"],
        env={
            "PATH": f"{tmp_path}:{os.environ['PATH']}",
            "PACT_BROKER": "https://broker.example.test",
            "PACT_USERNAME": "u",
            "PACT_PASSWORD": "p",
            "GITHUB_SHA": "f63355c",
        },
        capture_output=True,
        text=True,
    )
    assert result.returncode == expected, result.stdout + result.stderr
    if annotation:
        assert annotation in result.stdout
    else:
        assert "::" not in result.stdout
