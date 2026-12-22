"""No log call formats a file name, a path, a folder, a title or a URL.

Logs reach readers with other access and retention than the tenant's
Nextcloud data (Deck card #2362). A file is logged through
``nextcloud_client.log_safety.describe_file`` (``file_id=<id> ext=<ext>``) and a
URL through ``sanitize_url``. This test walks the source with ``ast`` (it never
imports the modules it scans) and fails on a ``logger.*``/``log.*`` call that
passes, as a positional argument, inside an f-string or as an ``extra=`` value:

* a variable or attribute named like ``*path*``, ``*filename*``,
  ``*file_name*``, ``*folder*``, ``*title*`` or ``*url*``;
* ``.content``, ``.text`` or ``.headers`` of a request or a response.

An argument inside a call to one of ``_SAFE_WRAPPERS`` (``describe_file``,
``sanitize_url``, ``len``, …) is fine: those reduce the value to something safe.
Exceptions go in ``ALLOWLIST`` with the file, the function and a reason.
"""

from __future__ import annotations

import ast
import re
from collections.abc import Iterator
from dataclasses import dataclass
from pathlib import Path

import pytest

pytestmark = pytest.mark.unit

ROOT = Path(__file__).resolve().parents[2]
SCANNED = (ROOT / "nextcloud_mcp_server", ROOT / "packages/nextcloud-client/src")

_LOG_METHODS = frozenset(
    {"debug", "info", "warning", "warn", "error", "exception", "critical", "log"}
)
_SENSITIVE_NAME = re.compile(r"path|filename|file_name|folder|title|url", re.I)
_BODY_ATTRS = frozenset({"content", "text", "headers"})
_HTTP_OBJECT = re.compile(r"(^|_)(request|response|req|resp)$", re.I)

# Calls whose result is safe to log whatever goes in.
_SAFE_WRAPPERS = frozenset(
    {
        "describe_file",
        "sanitize_url",
        "sanitize_url_path",
        "inbound_path",
        "len",
        "type",
        "bool",
        "isinstance",
    }
)

# (repo-relative file, enclosing function) -> reason. Keep each entry narrow
# and say why the value logged is not tenant data.
ALLOWLIST: dict[tuple[str, str], str] = {
    (
        "packages/nextcloud-client/src/nextcloud_client/__init__.py",
        "log_request",
    ): "logs header names only (request.headers.keys()), never values",
    (
        "packages/nextcloud-client/src/nextcloud_client/__init__.py",
        "log_response",
    ): "logs the Content-Length header value only",
    # Inbound request paths: the telemetry layer of this stack records them
    # by route template (C0.3) and removes these four entries; the stale-entry
    # test below fails if they outlive it.
    (
        "nextcloud_mcp_server/api/management.py",
        "authenticate",
    ): "inbound route path; templated by inbound_path in the telemetry layer of this stack",
    (
        "nextcloud_mcp_server/api/management.py",
        "search_scope_refusal",
    ): "inbound route path; templated by inbound_path in the telemetry layer of this stack",
    (
        "nextcloud_mcp_server/app.py",
        "log_client_user_agent",
    ): "inbound route path; templated by inbound_path in the telemetry layer of this stack",
    (
        "nextcloud_mcp_server/observability/middleware.py",
        "dispatch",
    ): "inbound route path; templated by inbound_path in the telemetry layer of this stack",
    (
        "nextcloud_mcp_server/alembic/env.py",
        "get_database_url",
    ): "operator configuration (a service endpoint or a database location), not tenant data",
    (
        "nextcloud_mcp_server/migrations.py",
        "get_alembic_config",
    ): "operator configuration (a service endpoint or a database location), not tenant data; the password is masked",
    (
        "nextcloud_mcp_server/migrations.py",
        "get_current_revision",
    ): "operator configuration (a service endpoint or a database location), not tenant data",
    (
        "nextcloud_mcp_server/api/management.py",
        "get_user_session",
    ): "auth/token module, out of scope for this check (owner decision); the user id of a refused cross-user request is a security audit fact",
    (
        "nextcloud_mcp_server/api/management.py",
        "revoke_user_access",
    ): "auth/token module, out of scope for this check (owner decision); the user id of a refused cross-user request is a security audit fact",
    (
        "nextcloud_mcp_server/api/passwords.py",
        "_extract_basic_auth",
    ): "auth/token module, out of scope for this check (owner decision); the path user id of a refused credential is a security audit fact",
    (
        "nextcloud_mcp_server/api/passwords.py",
        "_authenticate_request",
    ): "auth/token module, out of scope for this check (owner decision); the user id of a rate-limited credential guess is a security audit fact",
    (
        "nextcloud_mcp_server/app.py",
        "setup_oauth_config",
    ): "operator configuration (a service endpoint or a database location), not tenant data (the server's public URL)",
    (
        "nextcloud_mcp_server/app.py",
        "setup_oauth_config_for_multi_user_basic",
    ): "operator configuration (a service endpoint or a database location), not tenant data (the OIDC discovery URL)",
    (
        "nextcloud_mcp_server/app.py",
        "get_app",
    ): "operator configuration (a service endpoint or a database location), not tenant data (the OIDC discovery URL)",
    (
        "nextcloud_mcp_server/auth/astrolabe_client.py",
        "get_access_token",
    ): "auth/token module, out of scope for this check (owner decision); logs the configured discovery URL",
    (
        "nextcloud_mcp_server/auth/client_registration.py",
        "register_client",
    ): "auth/token module, out of scope for this check (owner decision); logs the identity provider's error answer",
    (
        "nextcloud_mcp_server/auth/client_registration.py",
        "delete_client",
    ): "auth/token module, out of scope for this check (owner decision); logs the identity provider's error answer",
    (
        "nextcloud_mcp_server/auth/client_registration.py",
        "ensure_oauth_client",
    ): "auth/token module, out of scope for this check (owner decision); logs the configured resource URL",
    (
        "nextcloud_mcp_server/auth/login_flow.py",
        "initiate",
    ): "auth/token module, out of scope for this check (owner decision); logs the Login Flow URL Nextcloud returned",
    (
        "nextcloud_mcp_server/auth/login_flow.py",
        "_rewrite_to_nextcloud_host",
    ): "auth/token module, out of scope for this check (owner decision); logs a Login Flow URL being rewritten to the public host",
    (
        "nextcloud_mcp_server/auth/oauth_routes.py",
        "oauth_authorize",
    ): "auth/token module, out of scope for this check (owner decision); logs the identity provider's authorize URL",
    (
        "nextcloud_mcp_server/auth/oauth_routes.py",
        "_oauth_callback_as_proxy",
    ): "auth/token module, out of scope for this check (owner decision); logs the identity provider's error answer",
    (
        "nextcloud_mcp_server/auth/oauth_routes.py",
        "_token_refresh",
    ): "auth/token module, out of scope for this check (owner decision); logs the identity provider's error answer",
    (
        "nextcloud_mcp_server/auth/oauth_routes.py",
        "oauth_register_proxy",
    ): "auth/token module, out of scope for this check (owner decision); logs the identity provider's error answer",
    (
        "nextcloud_mcp_server/auth/oidc_setup.py",
        "run_oidc_setup_in_background",
    ): "auth/token module, out of scope for this check (owner decision); logs the configured discovery URL",
    (
        "nextcloud_mcp_server/auth/storage.py",
        "from_env",
    ): "auth/token module, out of scope for this check (owner decision); logs the token database location, password masked",
    (
        "nextcloud_mcp_server/auth/storage.py",
        "initialize",
    ): "auth/token module, out of scope for this check (owner decision); logs the token database location, password masked",
    (
        "nextcloud_mcp_server/auth/token_broker.py",
        "_refresh_access_token",
    ): "auth/token module, out of scope for this check (owner decision); logs the identity provider's error answer",
    (
        "nextcloud_mcp_server/auth/token_broker.py",
        "_refresh_access_token_with_scopes",
    ): "auth/token module, out of scope for this check (owner decision); logs the identity provider's error answer",
    (
        "nextcloud_mcp_server/auth/unified_verifier.py",
        "__init__",
    ): "auth/token module, out of scope for this check (owner decision); logs the server's configured public URL",
    (
        "nextcloud_mcp_server/providers/gateway.py",
        "get_token",
    ): "operator configuration (a service endpoint or a database location), not tenant data (the mounted token file)",
    (
        "nextcloud_mcp_server/providers/gateway.py",
        "__init__",
    ): "operator configuration (a service endpoint or a database location), not tenant data",
    (
        "nextcloud_mcp_server/providers/mistral.py",
        "__init__",
    ): "operator configuration (a service endpoint or a database location), not tenant data",
    (
        "nextcloud_mcp_server/providers/ollama.py",
        "__init__",
    ): "operator configuration (a service endpoint or a database location), not tenant data",
    (
        "nextcloud_mcp_server/providers/openai.py",
        "__init__",
    ): "operator configuration (a service endpoint or a database location), not tenant data",
    (
        "nextcloud_mcp_server/providers/registry.py",
        "create_provider",
    ): "operator configuration (a service endpoint or a database location), not tenant data",
}


@dataclass(frozen=True)
class Finding:
    file: str
    function: str
    line: int
    name: str

    def __str__(self) -> str:
        return f"{self.file}:{self.line} in {self.function}(): {self.name}"


def _dotted(node: ast.expr) -> str:
    if isinstance(node, ast.Name):
        return node.id
    if isinstance(node, ast.Attribute):
        return f"{_dotted(node.value)}.{node.attr}"
    return ""


def _is_log_call(node: ast.Call) -> bool:
    func = node.func
    if not isinstance(func, ast.Attribute) or func.attr not in _LOG_METHODS:
        return False
    owner = func.value
    name = (
        owner.id
        if isinstance(owner, ast.Name)
        else owner.attr
        if isinstance(owner, ast.Attribute)
        else ""
    )
    return name == "log" or name.lower().endswith("logger")


def _leaf_name(node: ast.expr) -> str:
    if isinstance(node, ast.Name):
        return node.id
    if isinstance(node, ast.Attribute):
        return node.attr
    return ""


def _offending(expr: ast.expr) -> Iterator[str]:
    """Names in ``expr`` that would log a file name, a URL or a body."""
    stack: list[ast.AST] = [expr]
    while stack:
        node = stack.pop()
        if isinstance(node, ast.Call):
            if _leaf_name(node.func) in _SAFE_WRAPPERS:
                continue
            # The callee itself is not logged, only its arguments and result.
            stack.extend(node.args)
            stack.extend(kw.value for kw in node.keywords)
            if isinstance(node.func, ast.Attribute):
                stack.append(node.func.value)
            continue
        if isinstance(node, ast.Attribute):
            if node.attr in _BODY_ATTRS and _HTTP_OBJECT.search(_leaf_name(node.value)):
                yield _dotted(node)
                continue
            if _SENSITIVE_NAME.search(node.attr):
                yield _dotted(node)
                continue
        if isinstance(node, ast.Name) and _SENSITIVE_NAME.search(node.id):
            yield node.id
            continue
        stack.extend(ast.iter_child_nodes(node))


def _logged_values(call: ast.Call) -> Iterator[ast.expr]:
    yield from call.args
    for kw in call.keywords:
        if kw.arg != "extra":
            continue
        if isinstance(kw.value, ast.Dict):
            yield from (v for v in kw.value.values if v is not None)
        else:
            yield kw.value


def scan_source(source: str, file: str) -> list[Finding]:
    """Every offending log argument in ``source``, with its enclosing function."""
    tree = ast.parse(source)
    findings: list[Finding] = []

    def visit(node: ast.AST, function: str) -> None:
        for child in ast.iter_child_nodes(node):
            if isinstance(child, ast.FunctionDef | ast.AsyncFunctionDef):
                visit(child, child.name)
                continue
            if isinstance(child, ast.Call) and _is_log_call(child):
                for value in _logged_values(child):
                    for name in _offending(value):
                        findings.append(Finding(file, function, child.lineno, name))
            visit(child, function)

    visit(tree, "<module>")
    return findings


def _scan_repository() -> list[Finding]:
    findings: list[Finding] = []
    for root in SCANNED:
        for path in sorted(root.rglob("*.py")):
            rel = path.relative_to(ROOT).as_posix()
            findings.extend(scan_source(path.read_text(encoding="utf-8"), rel))
    return findings


def test_no_log_call_formats_a_file_name_path_or_url():
    findings = [f for f in _scan_repository() if (f.file, f.function) not in ALLOWLIST]
    assert not findings, (
        "log calls that pass a file name, path, folder, title, URL or an HTTP "
        "body; log describe_file(...) or sanitize_url(...) instead, or add an "
        "ALLOWLIST entry with a reason:\n" + "\n".join(map(str, findings))
    )


def test_allowlist_entries_are_still_needed():
    used = {(f.file, f.function) for f in _scan_repository()}
    stale = sorted(set(ALLOWLIST) - used)
    assert not stale, f"ALLOWLIST entries with nothing to exempt: {stale}"


def test_allowlist_entries_have_reasons():
    assert all(reason.strip() for reason in ALLOWLIST.values())


# --- self-test on planted source -------------------------------------------

_PLANTED = """
import logging
logger = logging.getLogger(__name__)

def positional(file_path):
    logger.info("indexing %s", file_path)

def fstring(doc):
    logger.warning(f"failed {doc.title}")

def request_url(request):
    logger.debug("%s", request.url)

def extra_value(folder):
    logger.error("boom", extra={"folder": folder})

def response_body(response):
    log.debug("body %s", response.text)

def safe(file_id, file_path, url, response):
    logger.info("indexing %s", describe_file(file_id, file_path))
    logger.debug("GET %s", sanitize_url(url))
    logger.debug("%d bytes", len(response.content))
    logger.info("count %d", 3, exc_info=True)
"""


def test_self_test_catches_planted_calls():
    by_function = {f.function: f.name for f in scan_source(_PLANTED, "planted.py")}
    assert by_function == {
        "positional": "file_path",
        "fstring": "doc.title",
        "request_url": "request.url",
        "extra_value": "folder",
        "response_body": "response.text",
    }


def test_scanner_does_not_import_what_it_scans():
    # A syntax-valid module that would raise on import is scanned fine.
    source = "raise SystemExit('imported')\nlogger.info('%s', path)\n"
    assert [f.name for f in scan_source(source, "x.py")] == ["path"]
