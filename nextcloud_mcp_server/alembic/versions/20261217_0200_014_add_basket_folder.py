"""Add the path a basket's output folder is made at (ADR-046 §2).

Revision ID: 014
Revises: 013
Create Date: 2026-12-17 02:00:00.000000
"""

import sqlalchemy as sa

from alembic import op

revision = "014"
down_revision = "013"
branch_labels = None
depends_on = None


def upgrade() -> None:
    # In the owner's files. folder_id finds the folder once it exists, also
    # after somebody moved it. NULL: the workflow's own place.
    op.add_column("baskets", sa.Column("folder", sa.Text(), nullable=True))


def downgrade() -> None:
    op.drop_column("baskets", "folder")
