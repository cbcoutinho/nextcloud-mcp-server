"""Add the AS proxy's refresh grants: which client a refresh token belongs to.

The AS proxy (ADR-023) refreshes against the IdP with the MCP server's own
client credentials, so the IdP cannot tell which MCP client a refresh token
was issued to. These tables let the proxy check it (RFC 6749 §6):

- ``refresh_grants``: one row per authorization, with the client it was made
  for and, for a confidential client, a SHA-256 of its secret.
- ``refresh_grant_tokens``: every refresh token handed out under a grant, as a
  SHA-256. A rotated-away token keeps its row, with ``consumed_at`` set, so
  that presenting it again is recognised as reuse (RFC 9700 §4.14.2).
- ``refresh_grant_policy``: one row, the time until which refresh tokens issued
  before these tables existed are still accepted. It is set here so that the
  window starts when the database is upgraded, and not on each server start.

No token or secret is stored, only hashes of them.

Revision ID: 016
Revises: 015
Create Date: 2026-12-23 12:00:00.000000
"""

import time

import sqlalchemy as sa

from alembic import op

revision = "016"
down_revision = "015"
branch_labels = None
depends_on = None

# How long after the upgrade a refresh token with no recorded client works.
_UNBOUND_WINDOW_SECONDS = 30 * 24 * 3600


def upgrade() -> None:
    # BigInteger keeps unix epochs in range on Postgres (see 001).
    op.create_table(
        "refresh_grants",
        sa.Column("grant_id", sa.Text, primary_key=True),
        sa.Column("client_id", sa.Text, nullable=False),
        sa.Column("client_secret_hash", sa.Text, nullable=True),
        sa.Column("created_at", sa.BigInteger, nullable=False),
        sa.Column("expires_at", sa.BigInteger, nullable=False),
        sa.Column("revoked_at", sa.BigInteger, nullable=True),
    )
    op.create_index("idx_refresh_grants_expires", "refresh_grants", ["expires_at"])

    op.create_table(
        "refresh_grant_tokens",
        sa.Column("token_hash", sa.Text, primary_key=True),
        sa.Column("grant_id", sa.Text, nullable=False),
        sa.Column("created_at", sa.BigInteger, nullable=False),
        sa.Column("expires_at", sa.BigInteger, nullable=False),
        sa.Column("consumed_at", sa.BigInteger, nullable=True),
    )
    op.create_index(
        "idx_refresh_grant_tokens_expires", "refresh_grant_tokens", ["expires_at"]
    )

    policy = op.create_table(
        "refresh_grant_policy",
        sa.Column("id", sa.Integer, primary_key=True),
        sa.Column("unbound_accepted_until", sa.BigInteger, nullable=False),
    )
    op.bulk_insert(
        policy,
        [
            {
                "id": 1,
                "unbound_accepted_until": int(time.time()) + _UNBOUND_WINDOW_SECONDS,
            }
        ],
    )


def downgrade() -> None:
    op.drop_table("refresh_grant_policy")
    op.drop_index("idx_refresh_grant_tokens_expires", table_name="refresh_grant_tokens")
    op.drop_table("refresh_grant_tokens")
    op.drop_index("idx_refresh_grants_expires", table_name="refresh_grants")
    op.drop_table("refresh_grants")
