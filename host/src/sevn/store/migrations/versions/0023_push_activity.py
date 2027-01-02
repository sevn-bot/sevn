"""Live Activity push tokens per device (plan 0090 D5).

Chained after the merged 0022_screen_sessions; databases at 0022 upgrade without losing rows.
"""

from __future__ import annotations

import sqlalchemy as sa
from alembic import op

revision = "0023_push_activity"
down_revision = "0022_screen_sessions"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column(
        "push_registrations",
        sa.Column("activity_token", sa.String(), nullable=True),
    )


def downgrade() -> None:
    with op.batch_alter_table("push_registrations") as batch:
        batch.drop_column("activity_token")
