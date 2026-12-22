"""Drop the browser_sessions table.

Astrolabe is the UI: the server-rendered ``/app`` pages and the browser login
(``/oauth/login``, ``/oauth/login-callback``, ``/oauth/logout``) that wrote
this table are gone, so nothing reads it any more.

Refresh tokens stored by the browser login live in ``refresh_tokens`` and are
kept. The downgrade recreates the (empty) table as migration 005 defined it, so
the schema round-trips.

Revision ID: 015
Revises: 014
Create Date: 2026-12-21 12:00:00.000000
"""

import sqlalchemy as sa

from alembic import op

revision = "015"
down_revision = "014"
branch_labels = None
depends_on = None


def upgrade() -> None:
    # Drop the indexes explicitly so the migration is symmetric with 005,
    # which created them explicitly.
    op.drop_index("idx_browser_sessions_expires", table_name="browser_sessions")
    op.drop_index("idx_browser_sessions_user", table_name="browser_sessions")
    op.drop_table("browser_sessions")


def downgrade() -> None:
    op.create_table(
        "browser_sessions",
        sa.Column("session_id", sa.Text, primary_key=True),
        sa.Column("user_id", sa.Text, nullable=False),
        # BigInteger to keep unix epochs in range on Postgres (see 001).
        sa.Column("created_at", sa.BigInteger, nullable=False),
        sa.Column("expires_at", sa.BigInteger, nullable=False),
    )
    op.create_index("idx_browser_sessions_user", "browser_sessions", ["user_id"])
    op.create_index("idx_browser_sessions_expires", "browser_sessions", ["expires_at"])
