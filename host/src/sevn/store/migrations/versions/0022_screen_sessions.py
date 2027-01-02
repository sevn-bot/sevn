"""Screen viewing/control sessions and their audit trail (plan 0075 D6, W1).

Chained after the merged 0021_push_registrations so databases at 0021 still run it.
"""

from __future__ import annotations

import sqlalchemy as sa
from alembic import op

revision = "0022_screen_sessions"
down_revision = "0021_push_registrations"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "screen_sessions",
        sa.Column("id", sa.String(), primary_key=True),
        sa.Column(
            "bot_id", sa.String(), sa.ForeignKey("bots.id", ondelete="CASCADE"), nullable=False
        ),
        sa.Column("device_id", sa.String(), nullable=True),
        sa.Column("source", sa.String(), nullable=False),
        sa.Column("mode", sa.String(), nullable=False),
        sa.Column("started_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("ended_at", sa.DateTime(timezone=True), nullable=True),
    )
    op.create_index(
        "ix_screen_sessions_bot_id_started_at", "screen_sessions", ["bot_id", "started_at"]
    )


def downgrade() -> None:
    op.drop_index("ix_screen_sessions_bot_id_started_at", table_name="screen_sessions")
    op.drop_table("screen_sessions")
