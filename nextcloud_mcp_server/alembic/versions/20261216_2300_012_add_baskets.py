"""Add the basket tables (ADR-046).

A basket is a set of documents moving through a workflow: its items, the runs
of its processors with their per-item outcomes, and its history. Approvals are
single-use tokens for changes to existing files.

Portable types only (Text holds JSON, BigInteger unix-epoch seconds), so the
same migration runs on SQLite and Postgres.

Revision ID: 012
Revises: 011
Create Date: 2026-12-16 23:00:00.000000
"""

import sqlalchemy as sa

from alembic import op

revision = "012"
down_revision = "011"
branch_labels = None
depends_on = None


def _text(name: str, default: str | None = None) -> sa.Column:
    return sa.Column(name, sa.Text(), nullable=False, server_default=default)


def upgrade() -> None:
    op.create_table(
        "baskets",
        sa.Column("id", sa.Integer(), primary_key=True, autoincrement=True),
        # The canonical Nextcloud UID, never the login name (GH #980).
        _text("owner_uid"),
        _text("name"),
        _text("workflow"),
        _text("state"),
        _text("data", "{}"),
        _text("queries", "[]"),
        _text("created_by"),
        _text("created_at"),
        _text("updated_at"),
        sa.Column("archived_at", sa.Text(), nullable=True),
        # Guards concurrent changes: every write expects the version it read.
        sa.Column("row_version", sa.BigInteger(), nullable=False, server_default="1"),
        sa.UniqueConstraint(
            "owner_uid", "workflow", "name", name="uq_baskets_owner_workflow_name"
        ),
    )
    op.create_table(
        "basket_items",
        sa.Column("basket_id", sa.Integer(), nullable=False),
        _text("doc_type"),
        _text("doc_id"),
        sa.Column("n", sa.BigInteger(), nullable=False),  # the order they were added
        _text("title", ""),
        _text("path", ""),
        _text("added_by", ""),
        _text("added_at", ""),
        _text("data", "{}"),
        sa.PrimaryKeyConstraint("basket_id", "doc_type", "doc_id"),
    )
    op.create_index("ix_basket_items_order", "basket_items", ["basket_id", "n"])
    op.create_table(
        "basket_runs",
        sa.Column("basket_id", sa.Integer(), nullable=False),
        sa.Column("n", sa.Integer(), nullable=False),
        _text("transition"),
        _text("processor"),
        _text("from_state"),
        _text("state"),
        _text("options", "{}"),
        _text("started_by"),
        _text("started_at"),
        sa.Column("finished_at", sa.Text(), nullable=True),
        _text("summary", "{}"),
        _text("message", ""),
        sa.Column("done", sa.Integer(), nullable=False, server_default="0"),
        sa.Column("heartbeat_at", sa.BigInteger(), nullable=False),
        sa.Column("cancel_requested", sa.Integer(), nullable=False, server_default="0"),
        sa.PrimaryKeyConstraint("basket_id", "n"),
    )
    op.create_index("ix_basket_runs_state", "basket_runs", ["state", "heartbeat_at"])
    op.create_table(
        "basket_outcomes",
        sa.Column("basket_id", sa.Integer(), nullable=False),
        sa.Column("run_n", sa.Integer(), nullable=False),
        _text("doc_type"),
        _text("doc_id"),
        _text("outcome"),
        _text("detail", ""),
        sa.PrimaryKeyConstraint("basket_id", "run_n", "doc_type", "doc_id"),
    )
    op.create_table(
        "basket_events",
        sa.Column("basket_id", sa.Integer(), nullable=False),
        sa.Column("n", sa.Integer(), nullable=False),
        _text("happened_at"),
        _text("actor"),
        _text("transition"),
        _text("from_state"),
        _text("to_state"),
        _text("note", ""),
        sa.PrimaryKeyConstraint("basket_id", "n"),
    )
    op.create_table(
        "basket_approvals",
        sa.Column("token_hash", sa.Text(), primary_key=True),
        _text("user_id"),
        _text("operation"),
        _text("subject"),
        sa.Column("expires_at", sa.BigInteger(), nullable=False),
    )


def downgrade() -> None:
    op.drop_table("basket_approvals")
    op.drop_table("basket_events")
    op.drop_table("basket_outcomes")
    op.drop_index("ix_basket_runs_state", table_name="basket_runs")
    op.drop_table("basket_runs")
    op.drop_index("ix_basket_items_order", table_name="basket_items")
    op.drop_table("basket_items")
    op.drop_table("baskets")
