"""Typed routine schedules, run history, budgets, and webhook receipts."""

from __future__ import annotations

import sqlalchemy as sa
from alembic import op

revision = "0016_routines"
down_revision = "0015_genui_secrets"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column(
        "bots", sa.Column("reply_aloud", sa.Boolean(), nullable=False, server_default="0")
    )
    op.add_column(
        "bots", sa.Column("notifications", sa.Boolean(), nullable=False, server_default="0")
    )
    op.add_column("routines", sa.Column("route_id", sa.String(), nullable=True))
    op.create_index("ix_routines_route_id", "routines", ["route_id"], unique=True)
    op.add_column(
        "routines", sa.Column("trigger_kind", sa.String(), nullable=False, server_default="cron")
    )
    op.add_column("routines", sa.Column("interval_s", sa.Integer(), nullable=True))
    op.add_column("routines", sa.Column("once_at", sa.DateTime(timezone=True), nullable=True))
    op.add_column(
        "routines",
        sa.Column("missed_policy", sa.String(), nullable=False, server_default="run_once"),
    )
    op.add_column("routines", sa.Column("continue_agent_id", sa.String(), nullable=True))
    op.add_column(
        "routines", sa.Column("silent_allowed", sa.Boolean(), nullable=False, server_default="1")
    )
    op.add_column("routines", sa.Column("last_run_at", sa.DateTime(timezone=True), nullable=True))
    op.add_column(
        "routines", sa.Column("last_useful_at", sa.DateTime(timezone=True), nullable=True)
    )
    op.add_column("messages", sa.Column("hidden", sa.Boolean(), nullable=False, server_default="0"))
    op.create_table(
        "routine_runs",
        sa.Column("id", sa.String(), primary_key=True),
        sa.Column(
            "routine_id",
            sa.String(),
            sa.ForeignKey("routines.id", ondelete="CASCADE"),
            nullable=False,
        ),
        sa.Column(
            "job_id",
            sa.String(),
            sa.ForeignKey("jobs.id", ondelete="CASCADE"),
            nullable=False,
            unique=True,
        ),
        sa.Column("agent_id", sa.String(), nullable=False),
        sa.Column("scheduled_for", sa.DateTime(timezone=True), nullable=False),
        sa.Column("started_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("status", sa.String(), nullable=False),
        sa.Column("silent", sa.Boolean(), nullable=False, server_default="0"),
        sa.Column("useful", sa.Boolean(), nullable=False, server_default="0"),
        sa.Column("cost_usd", sa.Float(), nullable=True),
        sa.Column("error", sa.JSON(), nullable=True),
    )
    op.create_index("ix_routine_runs_routine_id", "routine_runs", ["routine_id"])
    op.create_table(
        "budgets",
        sa.Column("id", sa.String(), primary_key=True),
        sa.Column("scope", sa.String(), nullable=False),
        sa.Column("bot_id", sa.String(), sa.ForeignKey("bots.id", ondelete="CASCADE")),
        sa.Column("period", sa.String(), nullable=False),
        sa.Column("limit_usd", sa.Float(), nullable=False),
        sa.Column("warn_at", sa.Float(), nullable=False, server_default="0.8"),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.CheckConstraint(
            "(scope = 'host' AND bot_id IS NULL) OR (scope = 'bot' AND bot_id IS NOT NULL)",
            name="ck_budgets_scope_bot",
        ),
        sa.CheckConstraint("period IN ('day', 'month')", name="ck_budgets_period"),
    )
    op.create_index(
        "uq_budgets_bot_period",
        "budgets",
        ["bot_id", "period"],
        unique=True,
        sqlite_where=sa.text("bot_id IS NOT NULL"),
    )
    op.create_index(
        "uq_budgets_host_period",
        "budgets",
        ["period"],
        unique=True,
        sqlite_where=sa.text("bot_id IS NULL"),
    )
    op.create_table(
        "webhook_receipts",
        sa.Column("route_id", sa.String(), primary_key=True),
        sa.Column("delivery_id", sa.String(), primary_key=True),
        sa.Column("received_at", sa.DateTime(timezone=True), nullable=False),
    )


def downgrade() -> None:
    op.drop_column("bots", "reply_aloud")
    op.drop_column("bots", "notifications")
    op.drop_table("webhook_receipts")
    op.drop_index("ix_routines_route_id", table_name="routines")
    op.drop_column("routines", "route_id")
    op.drop_table("budgets")
    op.drop_table("routine_runs")
    op.drop_column("messages", "hidden")
    for name in (
        "last_useful_at",
        "last_run_at",
        "silent_allowed",
        "continue_agent_id",
        "missed_policy",
        "once_at",
        "interval_s",
        "trigger_kind",
    ):
        op.drop_column("routines", name)
