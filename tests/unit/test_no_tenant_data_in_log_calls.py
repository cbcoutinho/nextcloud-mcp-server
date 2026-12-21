"""No log call passes a file name, path, folder, title or URL (Deck card #2362).

Logs have other readers and other retention than the Nextcloud data they come
from. A log call that formats a path-, name- or URL-named variable is how a
customer's file name ends up in them. This AST check walks the server and the
client package and fails on any ``logger.*`` / ``log.*`` call that passes such
a variable or attribute, positionally, inside an f-string or as an ``extra=``
value. It also catches the ``.content``, ``.text`` and ``.headers`` of a
request or response.

In the document pipeline (``vector/``, ``document_processors/``,
``server/webdav.py``) a ``user_id`` / ``user`` variable is caught too: those
lines identify a document by its id, not by its owner.

Wrap the value instead: ``describe_file(file_id, path)`` for a file,
``sanitize_url(url)`` / ``sanitize_url_path(url)`` for a URL (both from
``nextcloud_client.log_safety``). Their arguments are not checked.

A call site that must stay is listed in ``ALLOWLIST`` with its file, its
function and the reason.
"""

from __future__ import annotations

import ast
import re
from pathlib import Path

import pytest

pytestmark = pytest.mark.unit

REPO = Path(__file__).resolve().parents[2]
ROOTS = (REPO / "nextcloud_mcp_server", REPO / "packages/nextcloud-client/src")

LOG_METHODS = frozenset(
    {"debug", "info", "warning", "warn", "error", "exception", "critical", "log"}
)
LOGGER_NAMES = frozenset({"logger", "log", "_logger", "_log", "LOGGER"})

# Identifiers (variables or attributes) whose value is a path, a name or a URL.
SENSITIVE = re.compile(r"path|filename|file_name|folder|title|url", re.IGNORECASE)
# ...except identifiers that only say something *about* one.
NOT_SENSITIVE = re.compile(
    r"^(n_|num_|count_)|_(count|len|length|size|depth|kind|type|id|ids|mode)$"
    r"|^url_(template|safe)$|^(has|is)_",
    re.IGNORECASE,
)
# In the document pipeline the owner is not logged either.
PIPELINE_SENSITIVE = re.compile(r"^(user_id|user|owner_id|owner|username)$")
PIPELINE_PREFIXES = (
    "nextcloud_mcp_server/vector/",
    "nextcloud_mcp_server/document_processors/",
    "nextcloud_mcp_server/server/webdav.py",
)
# .content / .text / .headers of these are request or response bodies.
BODY_ATTRS = frozenset({"content", "text", "headers"})
HTTP_OBJECT = re.compile(r"^(r|req|request|resp|response|res|http_response)$")

# Calls whose arguments are made safe for a log line.
SAFE_CALLS = frozenset(
    {
        "describe_file",
        "sanitize_url",
        "sanitize_url_path",
        "template_dav_path",
        "template_route_path",
        # auth/oauth_routes.py: an IdP error body parsed with its secrets
        # fingerprinted; it holds no customer data.
        "_redact_error_body",
        "len",
        "type",
        "bool",
        "isinstance",
    }
)

# (file relative to the repository, enclosing function): reason.
ALLOWLIST: dict[tuple[str, str], str] = {
    (
        "packages/nextcloud-client/src/nextcloud_client/__init__.py",
        "log_request",
    ): "logs sorted(request.headers.keys()): header names only, never values",
    (
        "packages/nextcloud-client/src/nextcloud_client/__init__.py",
        "log_response",
    ): "logs response.headers.get('Content-Length'): a byte count",
}


def _identifier(node: ast.AST) -> str | None:
    if isinstance(node, ast.Name):
        return node.id
    if isinstance(node, ast.Attribute):
        return node.attr
    return None


def _string_key(node: ast.AST) -> str | None:
    """The literal key of ``x["key"]`` or ``x.get("key", ...)``, else None."""
    if isinstance(node, ast.Subscript):
        key = node.slice
    elif (
        isinstance(node, ast.Call)
        and isinstance(node.func, ast.Attribute)
        and node.func.attr == "get"
        and node.args
    ):
        key = node.args[0]
    else:
        return None
    if isinstance(key, ast.Constant) and isinstance(key.value, str):
        return key.value
    return None


def _call_name(node: ast.Call) -> str | None:
    return _identifier(node.func)


def _is_log_call(node: ast.Call) -> bool:
    func = node.func
    if not isinstance(func, ast.Attribute) or func.attr not in LOG_METHODS:
        return False
    target = _identifier(func.value)
    return target is not None and (target in LOGGER_NAMES or target.endswith("logger"))


def _offending(node: ast.AST, pipeline: bool) -> list[str]:
    """Sensitive identifiers in ``node``, skipping arguments of safe calls."""
    found: list[str] = []
    stack = [node]
    while stack:
        current = stack.pop()
        if isinstance(current, ast.Call) and _call_name(current) in SAFE_CALLS:
            continue
        key = _string_key(current)
        if key is not None and SENSITIVE.search(key) and not NOT_SENSITIVE.search(key):
            # ``f["path"]`` / ``f.get("path")``: a path read by its key.
            found.append(repr(key))
            continue
        name = _identifier(current)
        if name is not None and not isinstance(current, ast.Call):
            if SENSITIVE.search(name) and not NOT_SENSITIVE.search(name):
                found.append(name)
            elif pipeline and PIPELINE_SENSITIVE.match(name):
                found.append(name)
            elif (
                isinstance(current, ast.Attribute)
                and current.attr in BODY_ATTRS
                and HTTP_OBJECT.match(_identifier(current.value) or "")
            ):
                found.append(f"{_identifier(current.value)}.{current.attr}")
            if isinstance(current, ast.Attribute):
                # ``doc.title`` is caught above; ``doc`` alone is not checked,
                # and ``file_path.name`` is caught through its base.
                stack.append(current.value)
            continue
        if isinstance(current, ast.Call):
            # The callee's name is not a value (``logger.info(get_path_count())``
            # passes a count), but a method's receiver is (``path.strip()``).
            if isinstance(current.func, ast.Attribute):
                stack.append(current.func.value)
            stack.extend(current.args)
            stack.extend(kw.value for kw in current.keywords)
            continue
        stack.extend(ast.iter_child_nodes(current))
    return found


def _log_values(call: ast.Call) -> list[ast.AST]:
    values: list[ast.AST] = list(call.args)
    for keyword in call.keywords:
        if keyword.arg == "extra":
            values.append(keyword.value)
    return values


class _Visitor(ast.NodeVisitor):
    def __init__(self, relative: str) -> None:
        self.relative = relative
        self.pipeline = relative.startswith(PIPELINE_PREFIXES)
        self.function = "<module>"
        self.hits: list[tuple[str, str, int, list[str]]] = []

    def _visit_function(self, node: ast.FunctionDef | ast.AsyncFunctionDef) -> None:
        outer, self.function = self.function, node.name
        self.generic_visit(node)
        self.function = outer

    visit_FunctionDef = _visit_function
    visit_AsyncFunctionDef = _visit_function

    def visit_Call(self, node: ast.Call) -> None:
        if _is_log_call(node):
            names: list[str] = []
            for value in _log_values(node):
                names.extend(_offending(value, self.pipeline))
            if names:
                self.hits.append((self.relative, self.function, node.lineno, names))
        self.generic_visit(node)


def scan_source(source: str, relative: str) -> list[tuple[str, str, int, list[str]]]:
    visitor = _Visitor(relative)
    visitor.visit(ast.parse(source))
    return visitor.hits


def _scan_repository() -> list[tuple[str, str, int, list[str]]]:
    hits: list[tuple[str, str, int, list[str]]] = []
    for root in ROOTS:
        for path in sorted(root.rglob("*.py")):
            relative = path.relative_to(REPO).as_posix()
            hits.extend(scan_source(path.read_text(encoding="utf-8"), relative))
    return hits


def test_no_log_call_passes_a_path_name_or_url():
    offending = [
        f"{file}:{line} in {function}(): {', '.join(sorted(set(names)))}"
        for file, function, line, names in _scan_repository()
        if (file, function) not in ALLOWLIST
    ]
    assert not offending, (
        "log calls pass a file name, path, folder, title, URL or body; wrap it "
        "with describe_file()/sanitize_url() or allowlist it with a reason:\n"
        + "\n".join(offending)
    )


def test_allowlist_has_no_stale_entries():
    used = {(file, function) for file, function, _, _ in _scan_repository()}
    stale = sorted(set(ALLOWLIST) - used)
    assert not stale, f"allowlisted call sites no longer offend: {stale}"


def test_allowlist_entries_give_a_reason():
    assert all(reason.strip() for reason in ALLOWLIST.values())


# ---------------------------------------------------------------- self-test


@pytest.mark.parametrize(
    "source",
    [
        'logger.info("indexed %s", file_path)',
        'logger.warning(f"page {page.title} failed")',
        'log.debug("x", extra={"where": doc.folder})',
        'self.logger.error("bad %r", response.text)',
        'logger.info("GET %s", url)',
        'logger.info("%s", ", ".join(paths))',
        'logger.info("%s", path.strip())',
        'logger.debug("file %s", f.get("path"))',
        'logger.debug("file %s", item["title"])',
    ],
)
def test_self_test_catches_a_bad_call(source):
    assert scan_source(source, "nextcloud_mcp_server/example.py")


def test_self_test_catches_a_user_id_in_the_pipeline():
    source = 'logger.info("doc %s for %s", doc_id, user_id)'
    assert scan_source(source, "nextcloud_mcp_server/vector/example.py")
    assert not scan_source(source, "nextcloud_mcp_server/api/example.py")


@pytest.mark.parametrize(
    "source",
    [
        'logger.info("indexed %s", describe_file(doc_id, file_path))',
        'logger.info("GET %s", sanitize_url(url))',
        'logger.info("%s paths", len(paths))',
        'logger.info("depth %s", path_depth)',
        "print(file_path)",
        'logger.info("doc %s", doc_id, extra=desc.extra)',
    ],
)
def test_self_test_passes_a_safe_call(source):
    assert not scan_source(source, "nextcloud_mcp_server/vector/example.py")


_PLACEHOLDER = re.compile(r"%(?:\([^)]*\))?[-#0 +]*\*?\d*(?:\.\d+)?[sdrifgexXocu%]")


def test_log_call_placeholders_match_their_arguments():
    """Removing a value from a log call must remove its ``%s`` too.

    A mismatch only fails when the line is emitted ("--- Logging error ---"),
    so it slips through tests that do not reach that line.
    """
    mismatched: list[str] = []
    for root in ROOTS:
        for path in sorted(root.rglob("*.py")):
            for node in ast.walk(ast.parse(path.read_text(encoding="utf-8"))):
                if not (isinstance(node, ast.Call) and _is_log_call(node)):
                    continue
                args = node.args
                if node.func.attr == "log":  # type: ignore[attr-defined]  # ty: ignore[unresolved-attribute]
                    args = args[1:]
                if not args or any(isinstance(a, ast.Starred) for a in args):
                    continue
                first = args[0]
                if not (
                    isinstance(first, ast.Constant) and isinstance(first.value, str)
                ):
                    continue
                wanted = [m for m in _PLACEHOLDER.findall(first.value) if m != "%%"]
                if "%(" in first.value or len(wanted) == len(args) - 1:
                    continue
                mismatched.append(
                    f"{path.relative_to(REPO)}:{node.lineno}: "
                    f"{len(wanted)} placeholders, {len(args) - 1} arguments"
                )
    assert not mismatched, "\n".join(mismatched)
