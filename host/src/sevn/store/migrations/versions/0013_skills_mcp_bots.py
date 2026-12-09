"""Store the owner-managed MCP registry and bot allowlists."""

from __future__ import annotations

import sqlalchemy as sa
from alembic import op

revision = "0013_skills_mcp_bots"
down_revision = "0012_routing_usage"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column("bots", sa.Column("backup_runtime", sa.String(), nullable=True))
    op.add_column("bots", sa.Column("backup_model", sa.String(), nullable=True))
    op.add_column(
        "agents",
        sa.Column(
            "runtime_transfer_pending", sa.Boolean(), nullable=False, server_default=sa.false()
        ),
    )
    op.add_column("turns", sa.Column("runtime", sa.String(), nullable=True))
    op.add_column("turns", sa.Column("failover_from", sa.String(), nullable=True))
    op.add_column("turns", sa.Column("failover_reason", sa.String(), nullable=True))
    op.create_table(
        "mcp_servers",
        sa.Column("id", sa.String(), primary_key=True),
        sa.Column("name", sa.String(), nullable=False, unique=True),
        sa.Column("transport", sa.String(), nullable=False),
        sa.Column("command", sa.String(), nullable=True),
        sa.Column("args", sa.JSON(), nullable=False),
        sa.Column("url", sa.String(), nullable=True),
        sa.Column("env_refs", sa.JSON(), nullable=False),
        sa.Column("header_refs", sa.JSON(), nullable=False),
        sa.Column("auth", sa.String(), nullable=False, server_default="none"),
        sa.Column("oauth_refs", sa.JSON(), nullable=True),
        sa.Column("enabled", sa.Boolean(), nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
    )
    op.create_table(
        "bot_mcp_servers",
        sa.Column(
            "bot_id", sa.String(), sa.ForeignKey("bots.id", ondelete="CASCADE"), primary_key=True
        ),
        sa.Column(
            "server_id",
            sa.String(),
            sa.ForeignKey("mcp_servers.id", ondelete="CASCADE"),
            primary_key=True,
        ),
        sa.Column("enabled", sa.Boolean(), nullable=False),
    )


def downgrade() -> None:
    op.drop_table("bot_mcp_servers")
    op.drop_table("mcp_servers")
    op.drop_column("turns", "failover_reason")
    op.drop_column("turns", "failover_from")
    op.drop_column("turns", "runtime")
    op.drop_column("agents", "runtime_transfer_pending")
    op.drop_column("bots", "backup_model")
    op.drop_column("bots", "backup_runtime")
