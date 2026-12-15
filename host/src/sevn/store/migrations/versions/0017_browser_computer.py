"""Per-bot browser profiles and the bot browser switch (plan 0060)."""

from __future__ import annotations

import sqlalchemy as sa
from alembic import op

revision = "0017_browser_computer"
down_revision = "0016_routines"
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


def downgrade() -> None:
    op.drop_table("browser_profiles")
    op.drop_column("bots", "browser_enabled")
