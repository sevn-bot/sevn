"""Browser profiles, the computer action log, and the bot switches for both (plan 0060)."""

from __future__ import annotations

import sqlalchemy as sa
from alembic import op

revision = "0018_browser_computer"
down_revision = "0017_device_grants"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column(
        "bots", sa.Column("browser_enabled", sa.Boolean(), nullable=False, server_default="1")
    )
    op.create_table(
        "browser_profiles",
        sa.Column(
            "bot_id",
            sa.String(),
            sa.ForeignKey("bots.id", ondelete="CASCADE"),
            primary_key=True,
        ),
        sa.Column("path", sa.String(), nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("last_used_at", sa.DateTime(timezone=True), nullable=False),
    )
    op.add_column(
        "bots", sa.Column("computer_use", sa.Boolean(), nullable=False, server_default="0")
    )
    op.create_table(
        "computer_actions",
        sa.Column("id", sa.String(), primary_key=True),
        sa.Column(
            "bot_id", sa.String(), sa.ForeignKey("bots.id", ondelete="CASCADE"), nullable=False
        ),
        sa.Column("agent_id", sa.String(), nullable=False),
        sa.Column("tool", sa.String(), nullable=False),
        sa.Column("target_app", sa.String(), nullable=False),
        sa.Column("target_window", sa.String(), nullable=False),
        sa.Column("args_redacted", sa.String(), nullable=False),
        sa.Column("result_status", sa.String(), nullable=False),
        sa.Column("at", sa.DateTime(timezone=True), nullable=False),
    )
    op.create_index("ix_computer_actions_bot_id_at", "computer_actions", ["bot_id", "at"])


def downgrade() -> None:
    op.drop_index("ix_computer_actions_bot_id_at", table_name="computer_actions")
    op.drop_table("computer_actions")
    op.drop_column("bots", "computer_use")
    op.drop_table("browser_profiles")
    op.drop_column("bots", "browser_enabled")
