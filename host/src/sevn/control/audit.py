"""Append-only audit records independent of the event replay window."""

from __future__ import annotations

from typing import Literal

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from sevn.contracts.host_control import AuditEntry, AuditPage
from sevn.domain.session import open_session
from sevn.log import redact_string
from sevn.store.db import utcnow
from sevn.store.models import AuditRow


def append(
    session: AsyncSession,
    action: str,
    *,
    device_id: str | None,
    detail: dict[str, str],
    outcome: str = "ok",
    actor: Literal["owner", "bot", "host"] = "owner",
    bot_id: str | None = None,
) -> AuditRow:
    row = AuditRow(
        at=utcnow(),
        actor=actor,
        device_id=device_id,
        session_id=None,
        bot_id=bot_id,
        action=action,
        detail={key: redact_string(value) for key, value in detail.items()},
        outcome=outcome,
    )
    session.add(row)
    return row


async def page(after: int, limit: int) -> AuditPage:
    async with open_session() as session:
        rows = await session.scalars(
            select(AuditRow).where(AuditRow.id > after).order_by(AuditRow.id).limit(limit)
        )
        return AuditPage(rows=[AuditEntry.model_validate(row) for row in rows])
