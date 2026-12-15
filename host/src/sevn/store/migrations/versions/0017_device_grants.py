"""Advertised device capabilities, owner grants and device uploads (plan 0085 D2-D4, D10).

``devices.caps`` holds the JSON list a device last advertised (NULL reads as no
capabilities). ``device_grants`` keeps one row per owner grant; revoking sets
``revoked_at`` and a partial unique index allows one live grant per
``(device_id, bot_id, cap)``. ``device_uploads`` records each file a device
uploaded for a call; the bytes live in the bot's workspace at ``path``.
"""

from __future__ import annotations

import sqlalchemy as sa
from alembic import op

revision = "0017_device_grants"
down_revision = "0016_routines"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column("devices", sa.Column("caps", sa.JSON(), nullable=True))
    op.create_table(
        "device_grants",
        sa.Column("id", sa.String(), nullable=False),
        sa.Column(
            "device_id",
            sa.String(),
            sa.ForeignKey("devices.id", ondelete="CASCADE"),
            nullable=False,
        ),
        sa.Column(
            "bot_id",
            sa.String(),
            sa.ForeignKey("bots.id", ondelete="CASCADE"),
            nullable=False,
        ),
        sa.Column("cap", sa.String(), nullable=False),
        sa.Column("options", sa.JSON(), nullable=False, server_default="{}"),
        sa.Column("granted_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("revoked_at", sa.DateTime(timezone=True), nullable=True),
        sa.PrimaryKeyConstraint("id"),
    )
    op.create_index("ix_device_grants_bot_id", "device_grants", ["bot_id"])
    op.create_index(
        "uq_device_grants_live",
        "device_grants",
        ["device_id", "bot_id", "cap"],
        unique=True,
        sqlite_where=sa.text("revoked_at IS NULL"),
    )
    op.create_table(
        "device_uploads",
        sa.Column("id", sa.String(), nullable=False),
        sa.Column("call_id", sa.String(), nullable=False),
        sa.Column("device_id", sa.String(), nullable=False),
        sa.Column(
            "bot_id",
            sa.String(),
            sa.ForeignKey("bots.id", ondelete="CASCADE"),
            nullable=False,
        ),
        sa.Column("turn_id", sa.String(), nullable=False),
        sa.Column("name", sa.String(), nullable=False),
        sa.Column("mime", sa.String(), nullable=False),
        sa.Column("size", sa.Integer(), nullable=False),
        sa.Column("path", sa.String(), nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.PrimaryKeyConstraint("id"),
    )
    op.create_index("ix_device_uploads_call_id", "device_uploads", ["call_id"])


def downgrade() -> None:
    op.drop_index("ix_device_uploads_call_id", table_name="device_uploads")
    op.drop_table("device_uploads")
    op.drop_index("uq_device_grants_live", table_name="device_grants")
    op.drop_index("ix_device_grants_bot_id", table_name="device_grants")
    op.drop_table("device_grants")
    op.drop_column("devices", "caps")
