"""claim requests awaiting admin approval

Revision ID: d8e1f2a3b4c5
Revises: c4a7e91d2b30
Create Date: 2026-12-18 12:00:00.000000

"""
from typing import Sequence, Union

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

# revision identifiers, used by Alembic.
revision: str = 'd8e1f2a3b4c5'
down_revision: Union[str, Sequence[str], None] = 'c4a7e91d2b30'
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    """Upgrade schema."""
    op.create_table(
        "claim_requests",
        sa.Column("id", postgresql.UUID(as_uuid=True), primary_key=True),
        sa.Column("player_id", postgresql.UUID(as_uuid=True), sa.ForeignKey("players.id", ondelete="CASCADE"), nullable=False),
        sa.Column("discord_id", sa.String(32), nullable=False),
        sa.Column("discord_name", sa.String(64), nullable=False),
        sa.Column("status", sa.String(16), nullable=False, server_default="pending"),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("resolved_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("resolved_by", sa.String(64), nullable=True),
    )
    op.create_index("ix_claim_requests_status", "claim_requests", ["status"])
    op.create_index("ix_claim_requests_discord_id", "claim_requests", ["discord_id"])


def downgrade() -> None:
    """Downgrade schema."""
    op.drop_index("ix_claim_requests_discord_id", table_name="claim_requests")
    op.drop_index("ix_claim_requests_status", table_name="claim_requests")
    op.drop_table("claim_requests")
