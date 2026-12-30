"""Operator re-drive of terminal dead-letter markers (Deck card #523)."""

import json
from typing import Any

import pytest

from nextcloud_mcp_server.admin import dead_letter_redrive as handler_mod
from nextcloud_mcp_server.api.management import AdminScopeRequired
from nextcloud_mcp_server.config import Settings
from nextcloud_mcp_server.vector import dead_letter
from nextcloud_mcp_server.vector.store import AnyOf, ChunkPage, ChunkRecord, Eq, factory

ETAG = "etag-1"
SIG = "sig-1"
WINDOW_START = 1_700_000_000
WINDOW_END = 1_700_003_600


class FakeQdrant:
    """In-memory stand-in for the vector store's list_chunks/delete_chunks."""

    def __init__(self, points: dict[str, dict[str, Any]]) -> None:
        self.points = dict(points)
        self.scroll_limits: list[int] = []
        self.delete_batches: list[list[str]] = []
        self.fail_delete_on_call: int | None = None

    @staticmethod
    def _matches(payload: dict[str, Any], flt: Any) -> bool:
        for cond in (flt.children if flt is not None else None) or []:
            if isinstance(cond, AnyOf):
                if payload.get(cond.field) not in cond.values:
                    return False
                continue
            assert isinstance(cond, Eq)
            if payload.get(cond.field) != cond.value:
                return False
        return True

    async def list_chunks(self, filter=None, cursor=None, limit=100, **_kw):
        self.scroll_limits.append(limit)
        ids = sorted(pid for pid, p in self.points.items() if self._matches(p, filter))
        if cursor is not None:
            ids = [pid for pid in ids if pid >= cursor]
        page = ids[:limit]
        next_cursor = ids[limit] if len(ids) > limit else None
        records = [ChunkRecord(id=pid, payload=self.points[pid]) for pid in page]
        return ChunkPage(records, next_cursor)

    async def delete_chunks(self, ids):
        if self.fail_delete_on_call == len(self.delete_batches) + 1:
            raise RuntimeError("qdrant unavailable")
        batch = list(ids)
        self.delete_batches.append(batch)
        for pid in batch:
            self.points.pop(pid, None)

    async def delete_where(self, flt):
        if self.fail_delete_on_call == len(self.delete_batches) + 1:
            raise RuntimeError("qdrant unavailable")
        batch = sorted(pid for pid, p in self.points.items() if self._matches(p, flt))
        self.delete_batches.append(batch)
        for pid in batch:
            del self.points[pid]


def _marker(
    doc_id: str,
    *,
    terminal: bool = True,
    reason: str = "error",
    failed_at: int = WINDOW_START + 60,
    doc_type: str = "file",
    file_path: str | None = "/Archive/Scans/a.pdf",
) -> tuple[str, dict[str, Any]]:
    payload: dict[str, Any] = {
        "doc_id": doc_id,
        "doc_type": doc_type,
        "is_placeholder": True,
        "dead_letter": terminal,
        "attempts": 1,
        "etag": ETAG,
        "tiers_sig": SIG,
        "reason": reason,
        "failed_at": failed_at,
        # Current parse revision, as ``_upsert_marker`` writes it: without it
        # an ``error``/``oom`` marker reads as stale and is not dead-lettered.
        dead_letter.PARSE_REV_KEY: dead_letter.PARSE_REV,
    }
    if file_path is not None:
        payload["file_path"] = file_path
    return dead_letter._generate_dead_letter_id(doc_type, doc_id), payload


@pytest.fixture
def fake_qdrant(mocker):
    def install(*markers: tuple[str, dict[str, Any]]) -> FakeQdrant:
        fake = FakeQdrant(dict(markers))
        mocker.patch.object(factory, "_override", fake)
        return fake

    return install


def _remaining_doc_ids(fake: FakeQdrant) -> set[str]:
    return {p["doc_id"] for p in fake.points.values()}


# --- core: redrive_dead_letters -------------------------------------------------


async def test_dry_run_counts_and_samples_without_deleting(fake_qdrant):
    fake = fake_qdrant(*(_marker(f"{i}") for i in range(30)))

    result = await dead_letter.redrive_dead_letters(reason="error")

    assert result["dry_run"] is True
    assert result["matched"] == 30
    assert result["deleted"] == 0
    assert len(result["sample"]) == dead_letter.REDRIVE_SAMPLE_SIZE == 20
    assert set(result["sample"][0]) == {"doc_type", "doc_id"}
    assert fake.delete_batches == []
    assert len(fake.points) == 30


async def test_real_run_deletes_only_terminal_markers_matching_every_filter(
    fake_qdrant,
):
    fake = fake_qdrant(
        _marker("hit-1"),
        _marker("hit-2", failed_at=WINDOW_END),  # inclusive upper bound
        _marker("soft", terminal=False),
        _marker("other-reason", reason="timeout"),
        _marker("before-window", failed_at=WINDOW_START - 1),
        _marker("after-window", failed_at=WINDOW_END + 1),
        _marker("other-folder", file_path="/Archive/Photos/b.pdf"),
        _marker("no-path", file_path=None),
        _marker("note", doc_type="note", file_path=None),
    )

    result = await dead_letter.redrive_dead_letters(
        dry_run=False,
        reason="error",
        failed_after=WINDOW_START,
        failed_before=WINDOW_END,
        doc_type="file",
        path_prefix="/Archive/Scans/",
    )

    assert result["matched"] == 2
    assert result["deleted"] == 2
    assert {s["doc_id"] for s in result["sample"]} == {"hit-1", "hit-2"}
    assert _remaining_doc_ids(fake) == {
        "soft",
        "other-reason",
        "before-window",
        "after-window",
        "other-folder",
        "no-path",
        "note",
    }


async def test_soft_markers_survive_a_reason_only_run(fake_qdrant):
    fake = fake_qdrant(_marker("terminal"), _marker("soft", terminal=False))

    result = await dead_letter.redrive_dead_letters(dry_run=False, reason="error")

    assert result["deleted"] == 1
    assert _remaining_doc_ids(fake) == {"soft"}
    assert (
        fake.points[dead_letter._generate_dead_letter_id("file", "soft")]["attempts"]
        == 1
    )


async def test_deletion_pages_in_bounded_batches(fake_qdrant):
    fake = fake_qdrant(*(_marker(f"doc-{i:03d}") for i in range(25)))

    result = await dead_letter.redrive_dead_letters(
        dry_run=False, reason="error", batch_size=10
    )

    assert result["matched"] == 25
    assert result["deleted"] == 25
    assert fake.points == {}
    assert [len(b) for b in fake.delete_batches] == [10, 10, 5]
    assert set(fake.scroll_limits) == {10}


async def test_qdrant_error_reports_count_deleted_so_far(fake_qdrant):
    fake = fake_qdrant(*(_marker(f"doc-{i:03d}") for i in range(25)))
    fake.fail_delete_on_call = 2

    with pytest.raises(dead_letter.RedriveError) as excinfo:
        await dead_letter.redrive_dead_letters(
            dry_run=False, reason="error", batch_size=10
        )

    assert excinfo.value.deleted == 10
    assert "10" in str(excinfo.value)
    assert len(fake.points) == 15


async def test_redriven_document_is_no_longer_dead_lettered(fake_qdrant):
    fake_qdrant(_marker("doc-a"))
    assert await dead_letter.is_dead_lettered("doc-a", "file", ETAG, SIG) is True

    await dead_letter.redrive_dead_letters(dry_run=False, reason="error")

    assert await dead_letter.is_dead_lettered("doc-a", "file", ETAG, SIG) is False


# --- HTTP handler ----------------------------------------------------------------


def _request(mocker, body: Any = None, *, raw: bytes | None = None):
    request = mocker.MagicMock()
    if raw is not None:
        request.json = mocker.AsyncMock(side_effect=json.JSONDecodeError("x", "", 0))
    else:
        request.json = mocker.AsyncMock(return_value=body)
    return request


@pytest.fixture
def admin(mocker):
    mocker.patch.object(handler_mod, "require_admin_scope", return_value="admin")
    mocker.patch.object(
        handler_mod, "get_settings", return_value=Settings(vector_sync_enabled=True)
    )


async def test_handler_requires_admin_scope(mocker):
    mocker.patch.object(
        handler_mod, "require_admin_scope", side_effect=AdminScopeRequired("nope")
    )
    redrive = mocker.patch.object(handler_mod, "redrive_dead_letters")

    resp = await handler_mod.handle_dead_letter_redrive(
        _request(mocker, {"reason": "error"})
    )

    assert resp.status_code == 403
    redrive.assert_not_called()


@pytest.mark.parametrize(
    "body",
    [
        {},
        {"dry_run": False},
        {"reason": None, "dry_run": False},
        {"reason": ""},
        {"failed_after": "yesterday"},
        {"failed_after": True},
        {"dry_run": "no", "reason": "error"},
        {"reason": "error", "unexpected": 1},
        {"failed_after": 10, "failed_before": 5},
        ["reason"],
    ],
)
async def test_handler_rejects_bodies_without_a_valid_filter(mocker, admin, body):
    redrive = mocker.patch.object(handler_mod, "redrive_dead_letters")

    resp = await handler_mod.handle_dead_letter_redrive(_request(mocker, body))

    assert resp.status_code == 400
    redrive.assert_not_called()


async def test_handler_rejects_invalid_json(mocker, admin):
    resp = await handler_mod.handle_dead_letter_redrive(_request(mocker, raw=b"{"))
    assert resp.status_code == 400


async def test_handler_defaults_to_dry_run(mocker, admin, fake_qdrant):
    fake = fake_qdrant(_marker("doc-a"))

    resp = await handler_mod.handle_dead_letter_redrive(
        _request(mocker, {"reason": "error"})
    )

    assert resp.status_code == 200
    body = json.loads(resp.body)
    assert body == {
        "dry_run": True,
        "matched": 1,
        "deleted": 0,
        "sample": [{"doc_type": "file", "doc_id": "doc-a"}],
        "by_reason": {"error": {"matched": 1, "cleared": 0}},
    }
    assert len(fake.points) == 1


async def test_handler_real_run_deletes(mocker, admin, fake_qdrant):
    fake = fake_qdrant(_marker("doc-a"), _marker("doc-b", reason="timeout"))

    resp = await handler_mod.handle_dead_letter_redrive(
        _request(mocker, {"dry_run": False, "reason": "error"})
    )

    assert resp.status_code == 200
    assert json.loads(resp.body)["deleted"] == 1
    assert _remaining_doc_ids(fake) == {"doc-b"}


async def test_handler_returns_5xx_with_partial_count(mocker, admin):
    mocker.patch.object(
        handler_mod,
        "redrive_dead_letters",
        side_effect=dead_letter.RedriveError(
            "interrupted after deleting 3 marker(s)", matched=5, deleted=3
        ),
    )

    resp = await handler_mod.handle_dead_letter_redrive(
        _request(mocker, {"dry_run": False, "reason": "error"})
    )

    assert resp.status_code == 503
    body = json.loads(resp.body)
    assert body["deleted"] == 3
    assert "3" in body["error"]


async def test_handler_log_line_omits_path_prefix(mocker, admin, fake_qdrant, caplog):
    fake_qdrant(_marker("doc-a"))
    caplog.set_level("INFO", logger=handler_mod.__name__)

    await handler_mod.handle_dead_letter_redrive(
        _request(mocker, {"path_prefix": "/Archive/Scans/"})
    )

    assert "Dead-letter re-drive" in caplog.text
    assert "/Archive/Scans/" not in caplog.text


def _failed_placeholder(doc_id: str) -> tuple[str, dict[str, Any]]:
    payload = {
        "doc_id": doc_id,
        "doc_type": "file",
        "user_id": "alice",
        "is_placeholder": True,
        "status": "failed",
        "file_path": "/Archive/Scans/c.pdf",
    }
    return f"ph-{doc_id}", payload


@pytest.mark.parametrize(
    "body", [{"doc_type": "file"}, {"reason": "placeholder_failed"}]
)
async def test_handler_clears_failed_placeholders_without_a_reason(
    mocker, admin, fake_qdrant, body
):
    """AC-11 (Deck #2826): same core clear, failed placeholders included."""
    pending = {
        "doc_id": "doc-q",
        "doc_type": "file",
        "is_placeholder": True,
        "status": "pending",
    }
    fake = fake_qdrant(_failed_placeholder("doc-p"), ("pending", pending))

    resp = await handler_mod.handle_dead_letter_redrive(
        _request(mocker, {"dry_run": False, **body})
    )

    assert resp.status_code == 200
    result = json.loads(resp.body)
    assert {"dry_run", "matched", "deleted", "sample", "by_reason"} <= set(result)
    assert result["deleted"] == 1
    assert result["by_reason"] == {"placeholder_failed": {"matched": 1, "cleared": 1}}
    assert _remaining_doc_ids(fake) == {"doc-q"}
