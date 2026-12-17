"""Unit tests for processor._reconcile_tag_event.

A SystemTag MapperEvent enqueues a file task with only a fileid (file_path is
None). The reconcile resolves the file's *current* ``vector-index`` membership
and mutates the task into a concrete index (path/etag filled) or a delete.
"""

from unittest.mock import AsyncMock, MagicMock

import pytest

from nextcloud_mcp_server.config import Settings
from nextcloud_mcp_server.server.tag_exclusion import FileAccessPolicy
from nextcloud_mcp_server.vector import processor
from nextcloud_mcp_server.vector.processor import _reconcile_tag_event
from nextcloud_mcp_server.vector.scanner import DocumentTask


def _tag_task(doc_id: str = "478087") -> DocumentTask:
    return DocumentTask(
        user_id="alice",
        doc_id=doc_id,
        doc_type="file",
        operation="index",
        modified_at=0,
        file_path=None,
    )


@pytest.mark.unit
async def test_reconcile_tagged_file_becomes_index():
    """A fileid carrying the hybrid tag resolves to a concrete hybrid index task.

    Both tags are queried by default (keyword-index is on by default); the file
    is on vector-index, so hybrid precedence gives it index_mode "hybrid".
    """
    hybrid_file = {
        "id": "478087",
        "path": "/alice/files/Docs/report.pdf",
        "etag": "abc123",
        "last_modified_timestamp": 1762850245,
        # WebDAV SEARCH returns getcontentlength as "size"; the reconcile must
        # carry it so the pre-flight oversize gate applies to webhook-triggered
        # indexing too, not just scheduled scans.
        "size": 4096,
    }
    nc_client = MagicMock()
    nc_client.find_files_by_tag = AsyncMock(
        side_effect=lambda tag, mime_type_filter=None: (
            [hybrid_file] if tag == "vector-index" else []
        )
    )

    task = _tag_task("478087")
    await _reconcile_tag_event(task, nc_client)

    assert task.operation == "index"
    assert task.index_mode == "hybrid"
    assert task.file_path == "/alice/files/Docs/report.pdf"
    assert task.etag == "abc123"
    assert task.modified_at == 1762850245
    # Without this the pre-flight oversize gate is bypassed for every
    # webhook-triggered index, and a tagged huge PDF still gets fully downloaded.
    assert task.size_bytes == 4096
    nc_client.find_files_by_tag.assert_any_await(
        "vector-index", mime_type_filter=Settings().indexable_mime_types
    )


@pytest.mark.unit
async def test_reconcile_untagged_file_becomes_delete():
    """A fileid absent from the tagged set flips the task to a delete."""
    nc_client = MagicMock()
    nc_client.find_files_by_tag = AsyncMock(
        return_value=[
            {"id": "999", "path": "/alice/files/other.pdf", "etag": "z"},
        ]
    )

    task = _tag_task("478087")
    await _reconcile_tag_event(task, nc_client)

    assert task.operation == "delete"
    # Path stays None — the delete path addresses points by doc_id only.
    assert task.file_path is None


@pytest.mark.unit
async def test_reconcile_preserves_existing_etag():
    """An etag already on the task is not overwritten by the tag listing."""
    nc_client = MagicMock()
    nc_client.find_files_by_tag = AsyncMock(
        return_value=[
            {"id": "478087", "path": "/alice/files/r.pdf", "etag": "from-listing"}
        ]
    )

    task = _tag_task("478087")
    task.etag = "preset"
    await _reconcile_tag_event(task, nc_client)

    assert task.etag == "preset"
    assert task.file_path == "/alice/files/r.pdf"


@pytest.mark.unit
async def test_reconcile_treats_absent_size_as_unknown():
    """A SEARCH row without getcontentlength must not gate on a bogus zero."""
    nc_client = MagicMock()
    nc_client.find_files_by_tag = AsyncMock(
        side_effect=lambda tag, mime_type_filter=None: (
            [{"id": "478087", "path": "/alice/files/Docs/report.pdf", "etag": "abc"}]
            if tag == "vector-index"
            else []
        )
    )
    task = DocumentTask(
        user_id="alice",
        doc_id="478087",
        doc_type="file",
        operation="index",
        modified_at=0,
    )

    await _reconcile_tag_event(task, nc_client)

    assert task.size_bytes is None, "unknown size falls back to the post-download guard"


# --- EXCLUDED_TAGS / ALLOWED_TAGS ------------------------------------------------


@pytest.fixture
def tag_policy(mocker):
    """Set the policy the reconcile resolves."""

    def _set(**kwargs) -> None:
        mocker.patch(
            "nextcloud_mcp_server.vector.scanner.get_excluded_file_paths",
            AsyncMock(return_value=set()),
        )
        mocker.patch(
            "nextcloud_mcp_server.vector.scanner.file_access_policy",
            AsyncMock(return_value=FileAccessPolicy(**kwargs)),
        )

    return _set


def _tagged_client(path: str) -> MagicMock:
    nc_client = MagicMock()
    nc_client.find_files_by_tag = AsyncMock(
        return_value=[{"id": "478087", "path": path, "etag": "e"}]
    )
    return nc_client


@pytest.mark.unit
@pytest.mark.parametrize(
    ("policy", "path", "operation"),
    [
        ({"excluded": {"Projects/hr"}}, "/Projects/hr/pay.pdf", "delete"),
        ({"excluded": {"Projects/hr"}}, "/Projects/plan.pdf", "index"),
        ({"excluded": set(), "allowed": {"ai"}}, "/Projects/plan.pdf", "delete"),
        ({"excluded": set(), "allowed": {"ai"}}, "/ai/plan.pdf", "index"),
    ],
)
async def test_reconcile_applies_the_tag_policy(tag_policy, policy, path, operation):
    """The scanner drops a denied file, so a webhook must not index it either."""
    tag_policy(**policy)
    task = _tag_task()

    await _reconcile_tag_event(task, _tagged_client(path))

    assert task.operation == operation
    assert task.file_path == (path if operation == "index" else None)


@pytest.mark.unit
async def test_failed_allowlist_lookup_neither_indexes_nor_deletes(tag_policy, mocker):
    tag_policy(excluded=set(), deny_all=True)
    mocker.patch.object(processor, "get_qdrant_client", AsyncMock())
    index = mocker.patch.object(processor, "_index_document", AsyncMock())
    release = mocker.patch.object(processor, "release_document_for_user", AsyncMock())
    dropped = mocker.patch.object(processor, "record_ingest_dropped")
    unplace = mocker.patch.object(processor, "delete_placeholder_point", AsyncMock())

    await processor.process_document(_tag_task(), _tagged_client("/ai/plan.pdf"))

    index.assert_not_awaited()
    release.assert_not_awaited()
    dropped.assert_called_once_with("tag_policy_unavailable")
    # A fresh placeholder left behind would make the next scans skip the file.
    unplace.assert_awaited_once_with("478087", "file", "alice")
