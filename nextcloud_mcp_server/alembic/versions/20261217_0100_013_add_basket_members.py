"""Add basket sharing (ADR-046 §3): members, and the folder shared with them.

Revision ID: 013
Revises: 012
Create Date: 2026-12-17 01:00:00.000000
"""

import sqlalchemy as sa

from alembic import op

revision = "013"
down_revision = "012"
branch_labels = None
depends_on = None


def upgrade() -> None:
    # The output folder's Nextcloud file id: the same for every member, while
    # its path differs per user. NULL until something needs the folder.
    op.add_column("baskets", sa.Column("folder_id", sa.Text(), nullable=True))
    op.create_table(
        "basket_members",
        sa.Column("basket_id", sa.Integer(), nullable=False),
        sa.Column("principal_type", sa.Text(), nullable=False),  # user | group
        sa.Column("principal_id", sa.Text(), nullable=False),
        sa.Column("role", sa.Text(), nullable=False),  # viewer | editor
        sa.Column("share_id", sa.Text(), nullable=True),  # of the folder
        sa.PrimaryKeyConstraint("basket_id", "principal_type", "principal_id"),
    )
    op.create_index(
        "ix_basket_members_principal",
        "basket_members",
        ["principal_type", "principal_id"],
    )


def downgrade() -> None:
    op.drop_index("ix_basket_members_principal", table_name="basket_members")
    op.drop_table("basket_members")
    op.drop_column("baskets", "folder_id")
