"""Migration 016 adds the AS proxy's refresh grant tables.

Runs the real Alembic chain on a temporary SQLite database, both as a clean
install and as an upgrade of a database that already holds tokens.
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

_TABLES = {"refresh_grants", "refresh_grant_tokens", "refresh_grant_policy"}


def _tables(db_path) -> set[str]:
    with sqlite3.connect(db_path) as conn:
        rows = conn.execute(
            "SELECT name FROM sqlite_master WHERE type = 'table'"
        ).fetchall()
    return {row[0] for row in rows}


def test_clean_install_creates_the_table(tmp_path):
    db_path = tmp_path / "tokens.db"

    upgrade_database(f"sqlite+aiosqlite:///{db_path}", "head")

    assert _TABLES <= _tables(db_path)


def test_upgrade_from_015_keeps_stored_tokens(tmp_path):
    db_path = tmp_path / "tokens.db"
    db_url = f"sqlite+aiosqlite:///{db_path}"
    upgrade_database(db_url, "015")
    assert not _TABLES & _tables(db_path)
    with sqlite3.connect(db_path) as conn:
        conn.execute(
            "INSERT INTO refresh_tokens "
            "(user_id, encrypted_token, created_at, updated_at) "
            "VALUES ('alice', x'01', 1, 1)"
        )

    upgrade_database(db_url, "016")

    assert get_current_revision(db_url) == "016"
    assert _TABLES <= _tables(db_path)
    with sqlite3.connect(db_path) as conn:
        assert conn.execute("SELECT user_id FROM refresh_tokens").fetchall() == [
            ("alice",)
        ]

    downgrade_database(db_url, "015")
    assert not _TABLES & _tables(db_path)
