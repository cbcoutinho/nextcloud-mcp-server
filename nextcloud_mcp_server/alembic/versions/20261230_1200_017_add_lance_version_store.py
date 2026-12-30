"""Add the Lance commit store's tables (ADR-047, ``LANCE_COMMIT=postgres``).

- ``lance_tables``: one row per table incarnation. ``location`` is the table
  folder, ``table_id`` a random id written into the table's schema metadata.
  Only one row per location is unretired at a time; a removed folder gets a
  new id and the old row is retired, never deleted.
- ``lance_table_versions``: one row per committed (claimed) version, unique
  on ``(table_id, version)``. ``manifest_path`` is the staging manifest a
  writer recorded until the copy to the final path is confirmed.

Neither table holds tenant or user data. On SQLite the tables are created
but unused: the commit store needs Postgres.

Revision ID: 017
Revises: 016
Create Date: 2026-12-30 12:00:00.000000
"""

import sqlalchemy as sa

from alembic import op

revision = "017"
down_revision = "016"
branch_labels = None
depends_on = None


def upgrade() -> None:
    # BigInteger keeps unix epochs (ms) and sizes in range on Postgres.
    op.create_table(
        "lance_tables",
        sa.Column("table_id", sa.Text, primary_key=True),
        sa.Column("location", sa.Text, nullable=False),
        sa.Column("created_at", sa.BigInteger, nullable=False),
        sa.Column("retired_at", sa.BigInteger, nullable=True),
    )
    # One unretired row per location (a partial unique index on both
    # Postgres and SQLite).
    op.create_index(
        "uq_lance_tables_live_location",
        "lance_tables",
        ["location"],
        unique=True,
        postgresql_where=sa.text("retired_at IS NULL"),
        sqlite_where=sa.text("retired_at IS NULL"),
    )
    op.create_table(
        "lance_table_versions",
        sa.Column("table_id", sa.Text, nullable=False),
        sa.Column("version", sa.BigInteger, nullable=False),
        sa.Column("manifest_path", sa.Text, nullable=False),
        sa.Column("manifest_size", sa.BigInteger, nullable=True),
        sa.Column("naming_scheme", sa.Text, nullable=True),
        sa.Column("created_at", sa.BigInteger, nullable=False),
        sa.PrimaryKeyConstraint("table_id", "version", name="pk_lance_table_versions"),
    )


def downgrade() -> None:
    op.drop_table("lance_table_versions")
    op.drop_index("uq_lance_tables_live_location", table_name="lance_tables")
    op.drop_table("lance_tables")
