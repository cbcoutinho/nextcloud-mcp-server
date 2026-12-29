"""Guard: every ``MCPError`` names a standard JSON-RPC code (Deck card #2751).

Scans the sources, so a new tool or resource is covered without a test of its
own. A tool result carries no code (``NextcloudMCPServer.call_tool`` turns the
``MCPError`` into ``is_error`` content), so nothing at runtime would catch a
made-up one like ``-1``.
"""

import ast
from pathlib import Path

import pytest
from mcp.types import INTERNAL_ERROR, INVALID_PARAMS

from nextcloud_mcp_server.errors import error_code_for_status

pytestmark = pytest.mark.unit

ROOT = Path(__file__).parents[2]
SOURCES = sorted(
    p
    for pattern in ("nextcloud_mcp_server/**/*.py", "plugins/*/src/**/*.py")
    for p in ROOT.glob(pattern)
)

ERROR_TYPES = {"MCPError", "ErrorData"}
STANDARD_CODES = {"INVALID_PARAMS", "INTERNAL_ERROR"}


def _name(node: ast.expr | None) -> str | None:
    """``X`` for both ``X`` and ``module.X``."""
    if isinstance(node, ast.Attribute):
        return node.attr
    return node.id if isinstance(node, ast.Name) else None


def _is_standard(code: ast.expr | None) -> bool:
    if isinstance(code, ast.IfExp):
        return _is_standard(code.body) and _is_standard(code.orelse)
    if isinstance(code, ast.Call):
        return _name(code.func) == error_code_for_status.__name__
    return _name(code) in STANDARD_CODES


def _violations(source: str) -> list[int]:
    """Lines that build an MCP error without a standard named code."""
    lines = []
    for node in ast.walk(ast.parse(source)):
        if isinstance(node, ast.Call) and _name(node.func) in ERROR_TYPES:
            keywords = {k.arg: k.value for k in node.keywords}
            code = keywords.get("code") or next(iter(node.args), None)
            if not _is_standard(code):
                lines.append(node.lineno)
    return lines


def test_every_mcp_error_uses_a_standard_code():
    found = [
        f"{path.relative_to(ROOT)}:{line}"
        for path in SOURCES
        for line in _violations(path.read_text(encoding="utf-8"))
    ]
    assert not found, (
        "Use INVALID_PARAMS or INTERNAL_ERROR from mcp.types, or "
        f"error_code_for_status(); see CLAUDE.md, Error Handling: {found}"
    )


@pytest.mark.parametrize(
    "call",
    [
        'MCPError(code=-1, message="x")',
        'MCPError(-1, "x")',
        'MCPError(code=-32603, message="x")',
        'MCPError(message="x")',
        'MCPError(code=INVALID_PARAMS if ok else -1, message="x")',
        'exceptions.MCPError(code=-1, message="x")',
        'ErrorData(code=-1, message="x")',
    ],
)
def test_the_scan_rejects_other_codes(call: str):
    assert _violations(call) == [1]


@pytest.mark.parametrize(
    "call",
    [
        'MCPError(code=INVALID_PARAMS, message="x")',
        'MCPError(code=types.INTERNAL_ERROR, message="x")',
        'MCPError(code=error_code_for_status(404), message="x")',
    ],
)
def test_the_scan_accepts_standard_codes(call: str):
    assert _violations(call) == []


def test_the_scan_covers_the_tool_modules():
    """A moved package must not turn the guard into a scan of nothing."""
    scanned = {str(p.relative_to(ROOT)) for p in SOURCES}
    assert "nextcloud_mcp_server/server/notes.py" in scanned
    assert any(p.startswith("plugins/") for p in scanned)


@pytest.mark.parametrize("status", [400, 404, 409, 412, 413, 422])
def test_caller_fixable_statuses_are_invalid_params(status: int):
    assert error_code_for_status(status) == INVALID_PARAMS


@pytest.mark.parametrize("status", [401, 403, 429, 500, 503])
def test_other_statuses_are_internal_errors(status: int):
    assert error_code_for_status(status) == INTERNAL_ERROR
