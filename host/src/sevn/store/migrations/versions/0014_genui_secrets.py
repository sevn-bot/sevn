"""Persist versioned A2UI surfaces and metadata for host-owned secrets."""

from __future__ import annotations

import sqlalchemy as sa
from alembic import op

revision = "0014_genui_secrets"
down_revision = "0013_skills_mcp_bots"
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

    op.create_table(
        "secret_refs",
        sa.Column("id", sa.String(), primary_key=True),
        sa.Column("name", sa.String(), nullable=False),
        sa.Column("scope", sa.String(), nullable=False),
        sa.Column("owner_id", sa.String(), nullable=False),
        sa.Column("kind", sa.String(), nullable=False),
        sa.Column("store_key", sa.String(), nullable=False, unique=True),
        sa.Column("created_by", sa.String(), nullable=True),
        sa.Column("used_by", sa.JSON(), nullable=False),
        sa.Column("last_used_at", sa.DateTime(timezone=True), nullable=True),
        sa.UniqueConstraint("scope", "owner_id", "name", name="uq_secret_ref_owner_name"),
    )
    op.create_table(
        "secret_requests",
        sa.Column("id", sa.String(), primary_key=True),
        sa.Column("name", sa.String(), nullable=False),
        sa.Column("label", sa.String(), nullable=False),
        sa.Column("help", sa.String(), nullable=True),
        sa.Column("help_url", sa.String(), nullable=True),
        sa.Column("kind", sa.String(), nullable=False),
        sa.Column("scope", sa.String(), nullable=False),
        sa.Column("owner_id", sa.String(), nullable=False),
        sa.Column("agent_id", sa.String(), sa.ForeignKey("agents.id", ondelete="CASCADE")),
        sa.Column("turn_id", sa.String(), sa.ForeignKey("turns.id", ondelete="CASCADE")),
        sa.Column("status", sa.String(), nullable=False),
        sa.Column("submit_op_id", sa.String(), nullable=True, unique=True),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
    )
    op.create_table(
        "mcp_app_attachments",
        sa.Column("id", sa.String(), primary_key=True),
        sa.Column(
            "bot_id", sa.String(), sa.ForeignKey("bots.id", ondelete="CASCADE"), nullable=False
        ),
        sa.Column(
            "agent_id", sa.String(), sa.ForeignKey("agents.id", ondelete="CASCADE"), nullable=False
        ),
        sa.Column("resource_uri", sa.String(), nullable=False),
        sa.Column("html", sa.Text(), nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
    )


def downgrade() -> None:
    op.drop_table("mcp_app_attachments")
    op.drop_table("secret_requests")
    op.drop_table("secret_refs")
    op.drop_table("ui_surfaces")
