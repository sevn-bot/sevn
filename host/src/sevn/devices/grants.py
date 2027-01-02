"""Owner grants: which bot may use which capability of which device (plan 0085 D3).

A grant is one of the two gates of a device call; the device's own toggle and OS
permission are the other, and the device decides last. Revoking sets
``revoked_at`` and keeps the row. Revoking a device revokes its grants
(``sevn.identity.devices.revoke`` calls ``revoke_device_grants``).
"""

from __future__ import annotations

from datetime import datetime
from typing import Any

from sqlalchemy import Select, Update, select, update
from sqlalchemy.dialects.sqlite import insert
from sqlalchemy.ext.asyncio import AsyncSession

from sevn.contracts.devices import DEVICE_CAPS, DeviceGrantRecord
from sevn.contracts.errors import JsonObject
from sevn.control import audit
from sevn.domain.errors import DomainError
from sevn.domain.ids import new_id
from sevn.domain.session import open_session
from sevn.store.db import utcnow
from sevn.store.models import Bot, Device, DeviceGrant

_ID_PREFIX = "dgr_"


async def list_grants(
    *, device_id: str | None = None, bot_id: str | None = None
) -> list[DeviceGrantRecord]:
    """Live grants, optionally narrowed to one device and/or one bot."""
    stmt = select(DeviceGrant).where(DeviceGrant.revoked_at.is_(None))
    if device_id is not None:
        stmt = stmt.where(DeviceGrant.device_id == device_id)
    if bot_id is not None:
        stmt = stmt.where(DeviceGrant.bot_id == bot_id)
    async with open_session() as session:
        rows = await session.scalars(stmt.order_by(DeviceGrant.granted_at, DeviceGrant.id))
        return [record(row) for row in rows]


async def grant(
    device_id: str,
    bot_id: str,
    cap: str,
    options: JsonObject | None = None,
    *,
    by_device_id: str | None,
) -> DeviceGrantRecord:
    """Grant ``cap`` on ``device_id`` to ``bot_id``.

    Granting again while a grant is live keeps that one grant and stores the new options.
    ``by_device_id`` is the owner's own device for the audit row (``None`` on loopback).
    """
    async with open_session() as session:
        row = await stage_grant(session, device_id, bot_id, cap, options, by_device_id=by_device_id)
        await session.commit()
        return record(row)


async def stage_grant(
    session: AsyncSession,
    device_id: str,
    bot_id: str,
    cap: str,
    options: JsonObject | None = None,
    *,
    by_device_id: str | None,
) -> DeviceGrant:
    """``grant`` in the caller's session, for the caller to commit."""
    if cap not in DEVICE_CAPS:
        raise DomainError("invalid_params", f"unknown device capability: {cap}")
    values: dict[str, Any] = {"options": dict(options or {}), "granted_at": utcnow()}
    device = await session.get(Device, device_id)
    if device is None or device.revoked_at is not None:
        raise DomainError("not_found", f"device not found: {device_id}")
    if await session.get(Bot, bot_id) is None:
        raise DomainError("not_found", f"bot not found: {bot_id}")
    await session.execute(
        insert(DeviceGrant)
        .values(id=new_id(_ID_PREFIX), device_id=device_id, bot_id=bot_id, cap=cap, **values)
        .on_conflict_do_update(
            index_elements=["device_id", "bot_id", "cap"],
            index_where=DeviceGrant.revoked_at.is_(None),
            set_=values,
        )
    )
    row = await session.scalar(_live(device_id, bot_id, cap))
    if row is None:
        # The upsert holds the write lock, so only a vanished device row gets here.
        raise DomainError("not_found", f"device not found: {device_id}")
    _audit(session, "device_grants.grant", row, by_device_id)
    return row


async def revoke(grant_id: str, *, by_device_id: str | None) -> DeviceGrantRecord:
    """Set ``revoked_at``. Revoking a revoked grant returns it unchanged, with no audit row."""
    async with open_session() as session:
        row = await session.get(DeviceGrant, grant_id)
        if row is None:
            raise DomainError("not_found", f"device grant not found: {grant_id}")
        if row.revoked_at is None:
            row.revoked_at = utcnow()
            _audit(session, "device_grants.revoke", row, by_device_id)
            await session.commit()
        return record(row)


async def live_grant(device_id: str, bot_id: str, cap: str) -> DeviceGrantRecord | None:
    """The unrevoked grant for exactly this device, bot and capability, if any."""
    async with open_session() as session:
        row = await session.scalar(
            _live(device_id, bot_id, cap)
            .join(Device, Device.id == DeviceGrant.device_id)
            .where(Device.revoked_at.is_(None))
        )
        return None if row is None else record(row)


def revoke_device_grants(device_id: str, now: datetime) -> Update:
    """The statement that revokes every live grant of one device, for the caller's session."""
    return (
        update(DeviceGrant)
        .where(DeviceGrant.device_id == device_id)
        .where(DeviceGrant.revoked_at.is_(None))
        .values(revoked_at=now)
    )


def record(row: DeviceGrant) -> DeviceGrantRecord:
    return DeviceGrantRecord(
        id=row.id,
        device_id=row.device_id,
        bot_id=row.bot_id,
        cap=row.cap,
        options=dict(row.options),
        granted_at=row.granted_at,
        revoked_at=row.revoked_at,
    )


def _audit(session: AsyncSession, action: str, row: DeviceGrant, by_device_id: str | None) -> None:
    """D11g: like ``bots.fs_grant``; the granted device is in ``detail``."""
    detail = {"device_id": row.device_id, "cap": row.cap}
    if row.options.get("precise") is True:
        detail["precise"] = "true"
    audit.append(session, action, device_id=by_device_id, bot_id=row.bot_id, detail=detail)


def _live(device_id: str, bot_id: str, cap: str) -> Select[DeviceGrant]:
    return (
        select(DeviceGrant)
        .where(DeviceGrant.device_id == device_id)
        .where(DeviceGrant.bot_id == bot_id)
        .where(DeviceGrant.cap == cap)
        .where(DeviceGrant.revoked_at.is_(None))
    )
