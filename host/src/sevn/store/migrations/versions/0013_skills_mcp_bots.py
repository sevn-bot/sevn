"""Store the owner-managed MCP registry and bot allowlists."""

from __future__ import annotations

import sqlalchemy as sa
from alembic import op

revision = "0013_skills_mcp_bots"
down_revision = "0012_routing_usage"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column("bots", sa.Column("created_by_agent_id", sa.String(), nullable=True))
    op.add_column("bots", sa.Column("created_from_message_id", sa.String(), nullable=True))
    op.add_column(
        "bots", sa.Column("creation_depth", sa.Integer(), server_default="0", nullable=False)
    )
    op.add_column("jobs", sa.Column("root_job_id", sa.String(), nullable=True))
    op.add_column("jobs", sa.Column("reply_to_agent_id", sa.String(), nullable=True))
    op.create_index("ix_jobs_peer_root", "jobs", ["root_job_id", "reply_to_agent_id"])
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

    op.create_table(
        "skills",
        sa.Column("name", sa.String(), primary_key=True),
        sa.Column("current_revision", sa.String(), nullable=False),
    )
    op.create_table(
        "skill_revisions",
        sa.Column(
            "name", sa.String(), sa.ForeignKey("skills.name", ondelete="CASCADE"), primary_key=True
        ),
        sa.Column("revision", sa.String(), primary_key=True),
        sa.Column("sha256", sa.String(), nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
    )
    op.create_table(
        "bot_skills",
        sa.Column(
            "bot_id", sa.String(), sa.ForeignKey("bots.id", ondelete="CASCADE"), primary_key=True
        ),
        sa.Column("name", sa.String(), primary_key=True),
        sa.Column("pinned_revision", sa.String(), nullable=True),
        sa.Column("enabled", sa.Boolean(), nullable=False),
    )


def downgrade() -> None:
    op.drop_column("bots", "creation_depth")
    op.drop_column("bots", "created_from_message_id")
    op.drop_column("bots", "created_by_agent_id")
    op.drop_index("ix_jobs_peer_root", table_name="jobs")
    op.drop_column("jobs", "reply_to_agent_id")
    op.drop_column("jobs", "root_job_id")
    op.drop_table("bot_skills")
    op.drop_table("skill_revisions")
    op.drop_table("skills")
    op.drop_table("bot_mcp_servers")
    op.drop_table("mcp_servers")
    op.drop_column("turns", "failover_reason")
    op.drop_column("turns", "failover_from")
    op.drop_column("turns", "runtime")
    op.drop_column("agents", "runtime_transfer_pending")
    op.drop_column("bots", "backup_model")
    op.drop_column("bots", "backup_runtime")
