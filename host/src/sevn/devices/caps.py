"""Advertised device capabilities (plan 0085 D2, spec §10.4).

A paired device lists what it offers in ``hello.caps`` and replaces the list
with a ``device.caps`` frame. Only D1 capability names are kept; everything else
(``agui_events``, bare names, unknown ``device.*``) is dropped. Loopback sessions
have no device record and so never reach this module.
"""

from __future__ import annotations

from collections.abc import Iterable
from typing import Any, cast

from sqlalchemy import CursorResult, update

from sevn.contracts.devices import DEVICE_CAPS
from sevn.domain.session import open_session
from sevn.store.db import utcnow
from sevn.store.models import Device

_KNOWN: frozenset[str] = frozenset(DEVICE_CAPS)


def known_caps(advertised: Iterable[str]) -> list[str]:
    """The D1 capabilities in ``advertised``, first occurrence order, without duplicates."""
    kept: list[str] = []
    for cap in advertised:
        if cap in _KNOWN and cap not in kept:
            kept.append(cap)
    return kept


def stored_caps(raw: object) -> list[str]:
    """Decode a ``devices.caps`` value; NULL or anything malformed reads as none."""
    if not isinstance(raw, list):
        return []
    return known_caps(item for item in cast("list[object]", raw) if isinstance(item, str))


async def advertise(device_id: str, advertised: Iterable[str]) -> list[str] | None:
    """Replace the device's caps and set ``last_seen``; return the caps kept.

    ``None`` means the device is unknown or was revoked meanwhile; nothing is written.
    """
    kept = known_caps(advertised)
    stmt = (
        update(Device)
        .where(Device.id == device_id)
        .where(Device.revoked_at.is_(None))
        .values(caps=kept, last_seen=utcnow())
    )
    async with open_session() as session:
        updated = cast("CursorResult[Any]", await session.execute(stmt))
        await session.commit()
        return kept if updated.rowcount == 1 else None
