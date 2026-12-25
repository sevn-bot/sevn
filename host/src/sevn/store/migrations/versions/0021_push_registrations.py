"""Push registrations (plan 0080 D7, W2.1).

Revision id is ``0021_push_registrations`` per the plan header, re-chained after plan
0075's ``0020_screen_sessions`` (K-MIG).
"""

from __future__ import annotations

import sqlalchemy as sa
from alembic import op

revision = "0021_push_registrations"
down_revision = "0020_screen_sessions"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "push_registrations",
        sa.Column("id", sa.String(), nullable=False),
        sa.Column("device_id", sa.String(), nullable=False),
        sa.Column("pubkey_x25519", sa.String(), nullable=True),
        sa.Column("token", sa.String(), nullable=True),
        sa.Column("platform", sa.String(), nullable=False, server_default="web"),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False),
        sa.ForeignKeyConstraint(["device_id"], ["devices.id"], ondelete="CASCADE"),
        sa.PrimaryKeyConstraint("id"),
    )
    op.create_index(
        "ix_push_registrations_device_id",
        "push_registrations",
        ["device_id"],
        unique=True,
    )


def downgrade() -> None:
    op.drop_index("ix_push_registrations_device_id", table_name="push_registrations")
    op.drop_table("push_registrations")
