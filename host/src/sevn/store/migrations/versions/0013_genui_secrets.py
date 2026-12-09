"""Persist versioned A2UI surfaces alongside their chat messages."""

from __future__ import annotations

import sqlalchemy as sa
from alembic import op

revision = "0013_genui_secrets"
down_revision = "0012_routing_usage"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "ui_surfaces",
        sa.Column("id", sa.String(), primary_key=True),
        sa.Column(
            "agent_id", sa.String(), sa.ForeignKey("agents.id", ondelete="CASCADE"), nullable=False
        ),
        sa.Column(
            "message_id",
            sa.String(),
            sa.ForeignKey("messages.id", ondelete="CASCADE"),
            nullable=False,
        ),
        sa.Column("state", sa.JSON(), nullable=False),
        sa.Column("version", sa.Integer(), nullable=False),
    )


def downgrade() -> None:
    op.drop_table("ui_surfaces")
