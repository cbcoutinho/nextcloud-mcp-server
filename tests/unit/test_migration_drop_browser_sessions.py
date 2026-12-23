"""Migration 015 drops the ``browser_sessions`` table (Astrolabe is the UI).

Runs the real Alembic chain on a temporary SQLite database: at head the table
and its indexes are gone, and a downgrade to 014 recreates them empty.
"""

from __future__ import annotations

import sqlite3

import pytest

from nextcloud_mcp_server.migrations import (
    downgrade_database,
    get_current_revision,
    upgrade_database,
)

pytestmark = pytest.mark.unit

_INDEXES = {"idx_browser_sessions_user", "idx_browser_sessions_expires"}


def _objects(db_path, kind: str) -> set[str]:
    with sqlite3.connect(db_path) as conn:
        rows = conn.execute(
            "SELECT name FROM sqlite_master WHERE type = ?", (kind,)
        ).fetchall()
    return {row[0] for row in rows}


def test_head_has_no_browser_sessions_table(tmp_path):
    db_path = tmp_path / "tokens.db"
    db_url = f"sqlite+aiosqlite:///{db_path}"

    upgrade_database(db_url, "head")

    assert "browser_sessions" not in _objects(db_path, "table")
    assert not _INDEXES & _objects(db_path, "index")
    # Tables the server still uses survive the migration.
    assert "refresh_tokens" in _objects(db_path, "table")


def test_downgrade_to_014_recreates_browser_sessions(tmp_path):
    db_path = tmp_path / "tokens.db"
    db_url = f"sqlite+aiosqlite:///{db_path}"
    upgrade_database(db_url, "015")

    downgrade_database(db_url, "014")

    assert get_current_revision(db_url) == "014"
    assert "browser_sessions" in _objects(db_path, "table")
    assert _INDEXES <= _objects(db_path, "index")
    with sqlite3.connect(db_path) as conn:
        assert conn.execute("SELECT COUNT(*) FROM browser_sessions").fetchone() == (0,)

    upgrade_database(db_url, "head")
    assert "browser_sessions" not in _objects(db_path, "table")
