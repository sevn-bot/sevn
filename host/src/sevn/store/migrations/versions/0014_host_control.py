"""Durable host-control audits and per-bot filesystem permissions."""

import sqlalchemy as sa
from alembic import op

revision = "0014_host_control"
down_revision = "0013_skills_mcp_bots"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "audit_log",
        sa.Column("id", sa.Integer, primary_key=True),
        sa.Column("at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("actor", sa.String, nullable=False),
        sa.Column("session_id", sa.String),
        sa.Column("device_id", sa.String),
        sa.Column("bot_id", sa.String),
        sa.Column("action", sa.String, nullable=False),
        sa.Column("detail", sa.JSON, nullable=False),
        sa.Column("outcome", sa.String, nullable=False),
        sa.CheckConstraint("actor IN ('owner','bot','host')", name="ck_audit_actor"),
        sqlite_autoincrement=True,
    )
    op.create_table(
        "bot_fs_grants",
        sa.Column(
            "bot_id", sa.String, sa.ForeignKey("bots.id", ondelete="CASCADE"), primary_key=True
        ),
        sa.Column("path", sa.String, primary_key=True),
        sa.Column("mode", sa.String, nullable=False),
        sa.Column("device", sa.String, nullable=False),
        sa.Column("inode", sa.String, nullable=False),
        sa.CheckConstraint("mode IN ('ro','rw')", name="ck_grant_mode"),
    )


def downgrade() -> None:
    op.drop_table("bot_fs_grants")
    op.drop_table("audit_log")
