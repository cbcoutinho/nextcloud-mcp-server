"""Folder scope against a real (local, in-memory) qdrant-client collection.

Regression for GH #1982: with ``path_prefixes``, files from sibling folders
matched because the ``file_path`` ``MatchText`` fallback (a whole-token AND
match, not a path prefix) was OR-ed in for every point, so a file whose
``folder_ancestors`` lay outside the requested folder still matched by sharing
words with its path. The filter is shared by every algorithm (bm25, exact,
hybrid, semantic), so it is exercised here directly with ``scroll``.
"""

from __future__ import annotations

from collections.abc import Iterator

import pytest
from qdrant_client import QdrantClient
from qdrant_client.models import Distance, Filter, PointStruct, VectorParams

from nextcloud_mcp_server.search.access_filter import build_base_filter_conditions
from nextcloud_mcp_server.vector import payload_keys

pytestmark = pytest.mark.unit

_COLLECTION = "folder_scope"
_ROOT = "/Example/AI-Projects/Link-Test"

# Folder path -> fileid. Ancestor lists run immediate parent -> user root.
_FOLDERS = {
    "/Example": "10",
    "/Example/AI-Projects": "11",
    _ROOT: "12",
    f"{_ROOT}/Requirements": "20",
    f"{_ROOT}/Other": "21",
    f"{_ROOT}/Projects": "22",
    f"{_ROOT}/Projects/Nested": "23",
}
_USER_ROOT_ID = "1"

# (doc_id, path, has folder_ancestors). The last point predates the
# folder_ancestors payload key and must stay findable in its own folder.
_FILES = [
    (101, f"{_ROOT}/Requirements/LinkProbe-Requirement.md", True),
    (102, f"{_ROOT}/Other/LinkProbe-Requirement.md", True),
    (103, f"{_ROOT}/Projects/Consumer-A.md", True),
    (104, f"{_ROOT}/Projects/Nested/Consumer-B.md", True),
    (105, f"{_ROOT}/Projects/Reference.md", True),
    (106, f"{_ROOT}/Projects/Mixed.md", True),
    (107, f"{_ROOT}/Projects/Legacy.md", False),
]


def _ancestors(path: str) -> list[str]:
    parts = path.split("/")[1:-1]
    folders = ["/" + "/".join(parts[: i + 1]) for i in range(len(parts))]
    return [_FOLDERS[f] for f in reversed(folders)] + [_USER_ROOT_ID]


@pytest.fixture(scope="module")
def client() -> Iterator[QdrantClient]:
    qc = QdrantClient(":memory:")
    qc.create_collection(
        _COLLECTION, vectors_config=VectorParams(size=2, distance=Distance.COSINE)
    )
    points = []
    for doc_id, path, has_ancestors in _FILES:
        payload = {
            "user_id": "alice",
            "owner_id": "alice",
            "doc_id": str(doc_id),
            "doc_type": "file",
            "is_placeholder": False,
            "file_path": path,
        }
        if has_ancestors:
            payload[payload_keys.FOLDER_ANCESTORS] = _ancestors(path)
        points.append(PointStruct(id=doc_id, vector=[1.0, 0.0], payload=payload))
    # A note (no file_path, empty ancestors) to check unscoped search keeps it.
    points.append(
        PointStruct(
            id=900,
            vector=[1.0, 0.0],
            payload={
                "user_id": "alice",
                "owner_id": "alice",
                "doc_id": "900",
                "doc_type": "note",
                "is_placeholder": False,
                payload_keys.FOLDER_ANCESTORS: [],
            },
        )
    )
    qc.upsert(_COLLECTION, points=points)
    yield qc
    qc.close()


def _search(qc: QdrantClient, user_id: str, folders: list[str]) -> set[int]:
    """Doc ids matching the shared filter, resolving folders as the tool does."""
    conditions = build_base_filter_conditions(
        user_id,
        None,
        path_prefixes=folders,
        path_prefix_folder_ids=[_FOLDERS[f] for f in folders],
    )
    points, _ = qc.scroll(_COLLECTION, scroll_filter=Filter(must=conditions), limit=100)
    return {int(p.id) for p in points}


@pytest.mark.parametrize(
    ("folders", "expected"),
    [
        pytest.param(["Projects"], {103, 104, 105, 106, 107}, id="projects"),
        pytest.param(["Requirements"], {101}, id="requirements"),
        pytest.param(["Other"], {102}, id="other"),
        pytest.param(["Requirements", "Other"], {101, 102}, id="union"),
        pytest.param(
            ["Projects", "Other"], {102, 103, 104, 105, 106, 107}, id="union-2"
        ),
        pytest.param(["Projects/Nested"], {104}, id="nested"),
        pytest.param([""], set(range(101, 108)), id="parent-folder"),
    ],
)
def test_folder_scope_returns_only_descendants(
    client: QdrantClient, folders: list[str], expected: set[int]
) -> None:
    paths = [f"{_ROOT}/{f}" if f else _ROOT for f in folders]
    assert _search(client, "alice", paths) == expected


def test_unscoped_search_returns_everything(client: QdrantClient) -> None:
    assert _search(client, "alice", []) == {*range(101, 108), 900}


def test_folder_scope_keeps_access_control(client: QdrantClient) -> None:
    assert _search(client, "bob", [f"{_ROOT}/Projects"]) == set()
