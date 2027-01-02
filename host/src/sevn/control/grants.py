"""Owner-managed directory grants, constrained by the current host profile."""

from __future__ import annotations

import asyncio
from pathlib import Path

from sqlalchemy import select
from sqlalchemy.dialects.sqlite import insert

from sevn.contracts.host_control import EffectiveProfile, FsGrant, FsGrantMode
from sevn.control import audit, profile
from sevn.domain.errors import DomainError
from sevn.domain.session import open_session
from sevn.store.models import Bot, BotFsGrant


def _identity(path: Path, selected: EffectiveProfile) -> tuple[str, str] | None:
    try:
        if (
            not path.is_absolute()
            or path.resolve(strict=True) != path
            or not path.is_dir()
            or not any(path.is_relative_to(root) for root in selected.fs_extra_roots)
        ):
            return None
        info = path.stat()
        return (str(info.st_dev), str(info.st_ino))
    except (OSError, RuntimeError, ValueError):
        return None


async def active_grants(bot_id: str, selected: EffectiveProfile | None = None) -> list[FsGrant]:
    if selected is None:
        selected = (await asyncio.to_thread(profile.effective)).profile
    if not selected.fs_extra_roots:
        return []
    async with open_session() as session:
        result = await session.scalars(
            select(BotFsGrant).where(BotFsGrant.bot_id == bot_id).order_by(BotFsGrant.path)
        )
        rows = list(result)
    return await asyncio.to_thread(_active, rows, selected)


def _active(rows: list[BotFsGrant], selected: EffectiveProfile) -> list[FsGrant]:
    active: list[FsGrant] = []
    for row in rows:
        path = Path(row.path)
        if _identity(path, selected) == (row.device, row.inode):
            active.append(FsGrant(path=path, mode="rw" if row.mode == "rw" else "ro"))
    return active


async def set_grant(
    bot_id: str, path: Path, mode: FsGrantMode, *, device_id: str | None
) -> FsGrant:
    selected = (await asyncio.to_thread(profile.effective)).profile
    identity = await asyncio.to_thread(_identity, path, selected)
    if identity is None:
        raise DomainError("over_ceiling", "grant must be a canonical directory under an extra root")
    async with open_session() as session:
        if await session.get(Bot, bot_id) is None:
            raise DomainError("not_found", "bot not found")
        values = {"mode": mode, "device": identity[0], "inode": identity[1]}
        await session.execute(
            insert(BotFsGrant)
            .values(bot_id=bot_id, path=str(path), **values)
            .on_conflict_do_update(index_elements=["bot_id", "path"], set_=values)
        )
        audit.append(
            session,
            "bots.fs_grant",
            device_id=device_id,
            bot_id=bot_id,
            detail={"path": str(path), "mode": mode},
        )
        await session.commit()
    return FsGrant(path=path, mode=mode)


async def revoke(bot_id: str, path: Path, *, device_id: str | None) -> None:
    async with open_session() as session:
        row = await session.get(BotFsGrant, (bot_id, str(path)))
        if row is not None:
            await session.delete(row)
        audit.append(
            session,
            "bots.fs_revoke",
            device_id=device_id,
            bot_id=bot_id,
            detail={"path": str(path)},
        )
        await session.commit()
