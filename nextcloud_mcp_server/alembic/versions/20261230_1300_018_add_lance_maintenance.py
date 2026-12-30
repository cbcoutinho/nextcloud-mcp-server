"""Add the Lance maintenance tables (ADR-047 §10).

- ``lance_maintenance_claims``: at most one row per table key, held by the
  run that maintains the table. ``expires_at`` (unix ms) lets a crashed
  run's claim lapse.
- ``lance_maintenance_runs``: the finish time (unix ms) of the last run that
  finished every step, per table key.

The table key is a hash of the table's location: neither table holds tenant
or user data. Both work on SQLite and Postgres.

Revision ID: 018
Revises: 017
Create Date: 2026-12-30 13:00:00.000000
"""

import sqlalchemy as sa

from alembic import op

revision = "018"
down_revision = "017"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "lance_maintenance_claims",
        sa.Column("table_key", sa.Text, primary_key=True),
        sa.Column("owner", sa.Text, nullable=False),
        sa.Column("expires_at", sa.BigInteger, nullable=False),
    )
    op.create_table(
        "lance_maintenance_runs",
        sa.Column("table_key", sa.Text, primary_key=True),
        sa.Column("last_success_at", sa.BigInteger, nullable=False),
    )


def downgrade() -> None:
    op.drop_table("lance_maintenance_runs")
    op.drop_table("lance_maintenance_claims")
