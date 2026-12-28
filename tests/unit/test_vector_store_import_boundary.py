"""Only the Qdrant store may import ``qdrant_client`` (ADR-047).

The vector store protocol (``nextcloud_mcp_server/vector/store/``) keeps the
index behind one interface, so a second store (Lance) can serve it. That holds
only while ``qdrant_client`` stays inside ``vector/store/qdrant/``. Modules
that predate the protocol are listed in ``NOT_YET_MIGRATED``; Parts 1b (search
path) and 1c (write paths) move them, and the list only shrinks: a listed
module that no longer imports ``qdrant_client`` fails the test until it is
removed from the list.
"""

import ast
from pathlib import Path

import pytest

pytestmark = pytest.mark.unit

PACKAGE = Path(__file__).resolve().parents[2] / "nextcloud_mcp_server"

ALLOWED_PREFIX = "vector/store/qdrant/"

# Outside vector/store/, only the backend-neutral factory may import the
# Qdrant store itself: callers get their store through
# ``vector.store.factory.get_vector_store``, so they stay store-neutral.
STORE_PREFIX = "vector/store/"
FACTORY = "vector/store/factory.py"

# Historical Alembic migration; it is never rewritten.
HISTORICAL = frozenset({"alembic/versions/20260721_1200_009_add_document_paths.py"})

NOT_YET_MIGRATED = frozenset(
    {
        "admin/payload_backfill.py",
        "api/management.py",
        "app.py",
        "apps/document_viewer/tools.py",
        "search/access_filter.py",
        "search/algorithms.py",
        "search/bm25_hybrid.py",
        "search/context.py",
        "search/exact.py",
        "search/semantic.py",
        "server/semantic.py",
        "vector/collection_metadata.py",
        "vector/dead_letter.py",
        "vector/eviction.py",
        "vector/image_ingest.py",
        "vector/metrics_publisher.py",
        "vector/placeholder.py",
        "vector/processor.py",
        "vector/purge.py",
        "vector/qdrant_client.py",
        "vector/scan_snapshot.py",
        "vector/scanner.py",
        "vector/sharing_state.py",
        "vector/visualization.py",
    }
)


def _is_qdrant(name: str) -> bool:
    """The ``qdrant_client`` package, or the server's own client factory module
    ``vector/qdrant_client.py`` (it moves into the store in Part 1c)."""
    parts = name.split(".")
    return parts[0] == "qdrant_client" or "qdrant_client" in parts[1:]


def imports_qdrant_client(source: str) -> bool:
    """True when the module imports ``qdrant_client`` anywhere, function-level
    and ``TYPE_CHECKING`` imports included."""
    for node in ast.walk(ast.parse(source)):
        if isinstance(node, ast.Import):
            names = [alias.name for alias in node.names]
        elif isinstance(node, ast.ImportFrom):
            base = ("." if node.level else "") + (node.module or "")
            names = [base] + [f"{base}.{alias.name}" for alias in node.names]
        else:
            continue
        if any(_is_qdrant(n) for n in names):
            return True
    return False


def _is_qdrant_store(name: str) -> bool:
    """``vector.store.qdrant`` (absolute or relative), or a name in it."""
    parts = [p for p in name.lstrip(".").split(".") if p]
    return any(
        parts[i : i + 2] == ["store", "qdrant"] for i in range(len(parts) - 1)
    ) or any(n in ("QdrantVectorStore", "get_qdrant_store") for n in parts)


def imports_qdrant_store(source: str) -> bool:
    """True when the module imports the Qdrant store, at any level."""
    for node in ast.walk(ast.parse(source)):
        if isinstance(node, ast.Import):
            names = [alias.name for alias in node.names]
        elif isinstance(node, ast.ImportFrom):
            base = ("." if node.level else "") + (node.module or "")
            names = [base] + [f"{base}.{alias.name}" for alias in node.names]
        else:
            continue
        if any(_is_qdrant_store(n) for n in names):
            return True
    return False


def store_import_violations(
    root: Path, not_yet_migrated: frozenset[str] = frozenset()
) -> list[str]:
    """Modules outside vector/store/ importing the Qdrant store directly.

    Not-yet-migrated modules are Qdrant-bound anyway (``vector/placeholder.py``
    derives its Qdrant filters with ``to_qdrant_filter``); once one leaves
    ``NOT_YET_MIGRATED``, this check holds for it too."""
    return [
        f"{module} imports the Qdrant store; get the store from "
        "vector.store.factory.get_vector_store instead"
        for module in sorted(
            path.relative_to(root).as_posix() for path in root.rglob("*.py")
        )
        if not module.startswith(STORE_PREFIX)
        and module not in not_yet_migrated
        and imports_qdrant_store((root / module).read_text(encoding="utf-8"))
    ]


def scan(root: Path) -> set[str]:
    """Package-relative paths of every module under ``root`` importing it."""
    return {
        path.relative_to(root).as_posix()
        for path in root.rglob("*.py")
        if imports_qdrant_client(path.read_text(encoding="utf-8"))
    }


def violations(found: set[str], not_yet_migrated: frozenset[str]) -> list[str]:
    errors = []
    for module in sorted(found):
        if module.startswith(ALLOWED_PREFIX) or module in HISTORICAL:
            continue
        if module not in not_yet_migrated:
            errors.append(
                f"{module} imports qdrant_client; go through the VectorStore "
                "protocol (nextcloud_mcp_server/vector/store/) instead"
            )
    for module in sorted(not_yet_migrated - found):
        errors.append(
            f"{module} no longer imports qdrant_client; remove it from "
            "NOT_YET_MIGRATED so the list only shrinks"
        )
    return errors


def test_only_the_qdrant_store_imports_qdrant_client():
    assert violations(scan(PACKAGE), NOT_YET_MIGRATED) == []


def test_store_package_is_scanned():
    assert any(m.startswith(ALLOWED_PREFIX) for m in scan(PACKAGE))


@pytest.mark.parametrize(
    "source",
    [
        "import qdrant_client\n",
        "from qdrant_client import models\n",
        "from qdrant_client.http.models import Filter\n",
        "def f():\n    import qdrant_client.models as m\n    return m\n",
        "from typing import TYPE_CHECKING\nif TYPE_CHECKING:\n"
        "    from qdrant_client import AsyncQdrantClient\n",
    ],
)
def test_planted_import_fails(tmp_path, source):
    (tmp_path / "search").mkdir()
    (tmp_path / "search" / "planted.py").write_text(source)
    assert violations(scan(tmp_path), frozenset()) == [
        "search/planted.py imports qdrant_client; go through the VectorStore "
        "protocol (nextcloud_mcp_server/vector/store/) instead"
    ]


def test_planted_import_inside_the_store_passes(tmp_path):
    (tmp_path / "vector" / "store" / "qdrant").mkdir(parents=True)
    (tmp_path / "vector" / "store" / "qdrant" / "x.py").write_text(
        "import qdrant_client\n"
    )
    assert violations(scan(tmp_path), frozenset()) == []


@pytest.mark.parametrize(
    "source",
    [
        "from .qdrant_client import get_qdrant_client\n",
        "from ..vector import qdrant_client\n",
        "from nextcloud_mcp_server.vector.qdrant_client import get_qdrant_client\n",
    ],
)
def test_client_factory_import_fails(tmp_path, source):
    (tmp_path / "m.py").write_text(source)
    assert len(violations(scan(tmp_path), frozenset())) == 1


@pytest.mark.parametrize(
    "source",
    [
        "import qdrant_clientele\n",
        "from nextcloud_mcp_server.vector.store import VectorStore\n",
        "from .qdrant_clientele import x\n",
    ],
)
def test_lookalike_imports_pass(tmp_path, source):
    (tmp_path / "m.py").write_text(source)
    assert violations(scan(tmp_path), frozenset()) == []


def test_migrated_module_left_on_the_list_fails(tmp_path):
    (tmp_path / "search").mkdir()
    (tmp_path / "search" / "done.py").write_text("x = 1\n")
    assert violations(scan(tmp_path), frozenset({"search/done.py"})) == [
        "search/done.py no longer imports qdrant_client; remove it from "
        "NOT_YET_MIGRATED so the list only shrinks"
    ]


def test_only_the_factory_imports_the_qdrant_store():
    assert store_import_violations(PACKAGE, NOT_YET_MIGRATED) == []


@pytest.mark.parametrize(
    "source",
    [
        "from nextcloud_mcp_server.vector.store.qdrant import get_qdrant_store\n",
        "from nextcloud_mcp_server.vector.store.qdrant.store import "
        "QdrantVectorStore\n",
        "import nextcloud_mcp_server.vector.store.qdrant\n",
        "def f():\n    from ..vector.store.qdrant import QdrantVectorStore\n",
        "from nextcloud_mcp_server.vector.store import qdrant\n",
    ],
)
def test_planted_qdrant_store_import_fails(tmp_path, source):
    (tmp_path / "search").mkdir()
    (tmp_path / "search" / "planted.py").write_text(source)
    assert store_import_violations(tmp_path) == [
        "search/planted.py imports the Qdrant store; get the store from "
        "vector.store.factory.get_vector_store instead"
    ]


def test_factory_may_import_the_qdrant_store(tmp_path):
    (tmp_path / "vector" / "store").mkdir(parents=True)
    (tmp_path / "vector" / "store" / "factory.py").write_text(
        "def f():\n    from nextcloud_mcp_server.vector.store.qdrant import "
        "get_qdrant_store\n"
    )
    (tmp_path / "search").mkdir()
    (tmp_path / "search" / "ok.py").write_text(
        "from nextcloud_mcp_server.vector.store.factory import get_vector_store\n"
    )
    assert store_import_violations(tmp_path) == []
