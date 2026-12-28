"""Push registrations (plan 0080 D7, W2.1).

Revision id is ``0021_push_registrations`` per the plan header: the head at the base
commit is ``0019_browser_computer`` and plan 0075 owns ``0020``. Re-chain after the real
head if another plan lands first (K-MIG).
"""

from __future__ import annotations

import sqlalchemy as sa
from alembic import op

revision = "0021_push_registrations"
down_revision = "0019_browser_computer"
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
