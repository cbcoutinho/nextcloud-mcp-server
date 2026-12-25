"""Add the summary an approval token was minted with (ADR-047).

A ``person=True`` tool refuses a token without one: the host dialog shows it,
so the person confirms a change the server described, not one the page did.
NULL for every other approval, as before.

Revision ID: 016
Revises: 015
Create Date: 2026-12-25 12:00:00.000000
"""

import sqlalchemy as sa

from alembic import op

revision = "016"
down_revision = "015"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column("basket_approvals", sa.Column("summary", sa.Text(), nullable=True))


def downgrade() -> None:
    op.drop_column("basket_approvals", "summary")
