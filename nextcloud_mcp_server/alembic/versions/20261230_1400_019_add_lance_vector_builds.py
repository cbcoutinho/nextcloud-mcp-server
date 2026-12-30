"""Add the Lance upkeep's vector build record (ADR-047 §11).

- ``lance_vector_builds``: per table key, the start (unix ms) of the
  upkeep's last vector index build, the upkeep run that started it
  (``owner``, the only run that may record its end), its end (NULL while it
  runs) and its result. A start with no end, or a ``failed`` result, that is
  less than an hour old stops another upkeep build, so a process killed
  during a build, or a build that keeps failing, is not repeated in a loop.

The table key is a hash of the table's location: the table holds no tenant
or user data. It works on SQLite and Postgres.

Revision ID: 019
Revises: 018
Create Date: 2026-12-30 14:00:00.000000
"""

import sqlalchemy as sa

from alembic import op

revision = "019"
down_revision = "018"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "lance_vector_builds",
        sa.Column("table_key", sa.Text, primary_key=True),
        sa.Column("started_at", sa.BigInteger, nullable=False),
        sa.Column("owner", sa.Text, nullable=False),
        sa.Column("ended_at", sa.BigInteger, nullable=True),
        sa.Column("result", sa.Text, nullable=True),
    )


def downgrade() -> None:
    op.drop_table("lance_vector_builds")
