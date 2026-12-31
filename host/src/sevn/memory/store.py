"""Staged bot memories. A turn's writes land only when that turn commits (D9)."""

from __future__ import annotations

import asyncio
import json
from collections.abc import AsyncGenerator, Collection, Mapping
from contextlib import asynccontextmanager
from dataclasses import dataclass, field
from typing import Literal, cast

from pydantic import BaseModel, ConfigDict
from sqlalchemy import event, select, text
from sqlalchemy.exc import OperationalError
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import Session, SessionTransaction

from sevn.config import Settings
from sevn.domain.errors import DomainError
from sevn.domain.ids import new_id
from sevn.domain.session import open_session
from sevn.store.db import utcnow
from sevn.store.fts import match_query
from sevn.store.models import Memory as MemoryRow

type Tier = Literal["pinned", "recall"]
type Origin = Literal["user", "bot"]


class MemoryRecord(BaseModel):
    """One committed or staged memory."""

    model_config = ConfigDict(extra="forbid")

    id: str
    bot_id: str
    text: str
    tier: Tier
    origin: Origin
    revision: int


@dataclass(slots=True)
class _Batch:
    bot_id: str
    inserts: list[MemoryRecord] = field(default_factory=list[MemoryRecord])
    deletes: list[str] = field(default_factory=list[str])
    tiers: list[tuple[str, str, int]] = field(default_factory=list[tuple[str, str, int]])


_locks: dict[str, asyncio.Lock] = {}
_pending: dict[str, _Batch] = {}
_writing: dict[str, _Batch] = {}


@asynccontextmanager
async def bot_write_lock(bot_id: str) -> AsyncGenerator[None]:
    """Serialize memory writes for one bot. Two bots may proceed together."""
    lock = _locks.get(bot_id)
    if lock is None:
        lock = asyncio.Lock()
        _locks[bot_id] = lock
    async with lock:
        yield


_SEARCH = text(
    "SELECT memories.id, memories.bot_id, memories.text, memories.tier, "
    "memories.origin, memories.revision "
    "FROM memories JOIN memories_fts ON memories_fts.id = memories.id "
    "WHERE memories.bot_id = :bot_id AND memories_fts MATCH :query "
    "ORDER BY bm25(memories_fts), memories.created_at DESC, memories.id LIMIT :limit"
)

# ``length`` of a text counts characters; of a blob, bytes.
_SIZES = text(
    "SELECT tier, count(*), sum(length(CAST(text AS BLOB))) "
    "FROM memories WHERE bot_id = :bot_id GROUP BY tier"
)

# ``shared`` counts the message's words a memory holds. The index does the counting, so it
# reads the whole text and ignores accents exactly as the match itself does.
_SEARCH_RECALL = text(
    "WITH shared AS ("
    "SELECT memories_fts.rowid AS row, count(*) AS words "
    "FROM json_each(:terms) AS term JOIN memories_fts ON memories_fts MATCH term.value "
    "GROUP BY memories_fts.rowid) "
    "SELECT memories.id, memories.bot_id, memories.text, memories.tier, "
    "memories.origin, memories.revision, shared.words "
    "FROM memories JOIN memories_fts ON memories_fts.id = memories.id "
    "JOIN shared ON shared.row = memories_fts.rowid "
    "WHERE memories.bot_id = :bot_id AND memories.tier = 'recall' "
    "AND memories.id NOT IN (SELECT value FROM json_each(:excluding)) "
    "AND memories_fts MATCH :query "
    "ORDER BY shared.words >= :needed DESC, bm25(memories_fts), "
    "memories.created_at DESC, memories.id LIMIT :limit"
)


async def search_memories(
    session: AsyncSession, bot_id: str, query: str, limit: int
) -> list[MemoryRecord]:
    """``bot_id``'s committed memories that match ``query`` (see ``fts.match_query``).

    The most relevant come first, the newest first among equals. A database error is
    raised: the caller decides what an unavailable search means.
    """
    match = match_query(query)
    if match is None:
        return []
    result = await session.execute(_SEARCH, {"bot_id": bot_id, "query": match, "limit": limit})
    return [_from_mapping(cast("Mapping[str, object]", dict(row))) for row in result.mappings()]


async def list_memories(session: AsyncSession, bot_id: str) -> list[MemoryRecord]:
    """Committed memories for ``bot_id``, oldest first."""
    rows = await session.scalars(
        select(MemoryRow).where(MemoryRow.bot_id == bot_id).order_by(MemoryRow.created_at)
    )
    return [_from_row(row) for row in rows]


async def newest_recall(
    session: AsyncSession, bot_id: str, limit: int, *, excluding: Collection[str] = ()
) -> list[MemoryRecord]:
    """``bot_id``'s most recently updated recall memories, then by id."""
    rows = await session.scalars(
        select(MemoryRow)
        .where(
            MemoryRow.bot_id == bot_id,
            MemoryRow.tier == "recall",
            MemoryRow.id.not_in(excluding),
        )
        .order_by(MemoryRow.updated_at.desc(), MemoryRow.id)
        .limit(limit)
    )
    return [_from_row(row) for row in rows]


async def tier_sizes(session: AsyncSession, bot_id: str) -> dict[str, tuple[int, int]]:
    """Per tier: how many committed memories ``bot_id`` has, and their UTF-8 bytes."""
    result = await session.execute(_SIZES, {"bot_id": bot_id})
    return {
        _text_cell(tier): (_int_cell(count), _int_cell(size)) for tier, count, size in result.all()
    }


async def search_recall(
    session: AsyncSession,
    bot_id: str,
    query: str,
    words: Collection[str],
    limit: int,
    *,
    needed: int,
    excluding: Collection[str] = (),
) -> list[tuple[MemoryRecord, int]]:
    """``bot_id``'s recall memories that match ``query``, each with how many ``words`` it holds.

    Memories holding at least ``needed`` words come first, so weaker matches never use up the
    ``limit``. Then the most relevant, then the newest. ``words`` come from ``fts.terms``.
    """
    match = match_query(query)
    if match is None:
        return []
    result = await session.execute(
        _SEARCH_RECALL,
        {
            "bot_id": bot_id,
            "query": match,
            "terms": json.dumps([f'"{word}"' for word in words]),
            "excluding": json.dumps(list(excluding)),
            "needed": needed,
            "limit": limit,
        },
    )
    rows = [cast("Mapping[str, object]", dict(row)) for row in result.mappings()]
    return [(_from_mapping(row), _int_cell(row["words"])) for row in rows]


class MemoryStore:
    """Pinned and recall memories for one host database."""

    async def save(
        self,
        bot_id: str,
        text: str,
        *,
        tier: str = "recall",
        origin: str = "bot",
        turn_id: str,
    ) -> MemoryRecord:
        """Stage an insert. ``search`` stays empty until ``commit``."""
        chosen = _tier(tier)
        who = _origin(origin)
        async with bot_write_lock(bot_id):
            if chosen == "pinned":
                await _reject_over_budget(bot_id, len(text.encode("utf-8")))
            record = MemoryRecord(
                id=new_id("mem_"),
                bot_id=bot_id,
                text=text,
                tier=chosen,
                origin=who,
                revision=1,
            )
            _batch(turn_id, bot_id).inserts.append(record)
            return record

    async def seed(self, session: AsyncSession, bot_id: str, memories: list[str]) -> None:
        """Insert recall memories and their search index in the new bot's transaction."""
        batch = _Batch(bot_id)
        batch.inserts.extend(
            MemoryRecord(
                id=new_id("mem_"), bot_id=bot_id, text=body, tier="recall", origin="bot", revision=1
            )
            for body in memories
            if body.strip()
        )
        await _apply(session, batch)

    async def search(self, bot_id: str, query: str, *, limit: int = 5) -> list[MemoryRecord]:
        """Committed memories that match ``query``, best first. Staged rows are hidden."""
        try:
            async with open_session() as session:
                return await search_memories(session, bot_id, query, limit)
        except OperationalError:
            return []

    async def commit(self, turn_id: str) -> None:
        """Write the turn's staged rows and drop the batch."""
        async with open_session() as session:
            await self.write(session, turn_id)
            await session.commit()

    async def rollback(self, turn_id: str) -> None:
        """Drop staged rows. Nothing is written."""
        _pending.pop(turn_id, None)

    async def write(self, session: AsyncSession, turn_id: str) -> None:
        """Write staged rows, retaining their reservation until the transaction ends."""
        batch = _pending.get(turn_id)
        if batch is None:
            return
        async with bot_write_lock(batch.bot_id):
            current = _pending.pop(turn_id, None)
            if current is None:
                return
            _writing[turn_id] = current

            def release(_session: Session, transaction: SessionTransaction) -> None:
                if transaction.parent is None and _writing.get(turn_id) is current:
                    _writing.pop(turn_id, None)

            event.listen(session.sync_session, "after_transaction_end", release)
            await _apply(session, current)

    async def set_tier(
        self,
        memory_id: str,
        tier: str,
        *,
        actor: str,
        revision: int,
    ) -> MemoryRecord:
        """Change a committed memory's tier. A user origin rejects a bot actor."""
        wanted = _tier(tier)
        current = await self._require(memory_id)
        async with bot_write_lock(current.bot_id):
            fresh = await self._require(memory_id)
            _guard_tier(fresh.origin, fresh.revision, actor=actor, revision=revision)
            if wanted == "pinned" and fresh.tier != "pinned":
                await _reject_over_budget(
                    fresh.bot_id, len(fresh.text.encode("utf-8")), replacing=memory_id
                )
            async with open_session() as session:
                row = await session.get(MemoryRow, memory_id)
                if row is None:
                    raise DomainError("not_found", "memory not found")
                row.tier = wanted
                row.revision += 1
                row.updated_at = utcnow()
                await session.commit()
                return _from_row(row)

    async def update_text(
        self,
        memory_id: str,
        text: str,
        *,
        revision: int | None,
    ) -> MemoryRecord:
        """Replace the text of a committed memory and bump its revision."""
        current = await self._require(memory_id)
        async with bot_write_lock(current.bot_id):
            fresh = await self._require(memory_id)
            if revision is not None and fresh.revision != revision:
                raise DomainError("revision_conflict", "revision conflict")
            if fresh.tier == "pinned":
                extra = len(text.encode("utf-8")) - len(fresh.text.encode("utf-8"))
                if extra > 0:
                    await _reject_over_budget(fresh.bot_id, extra)
            async with open_session() as session:
                row = await session.get(MemoryRow, memory_id)
                if row is None:
                    raise DomainError("not_found", "memory not found")
                row.text = text
                row.revision += 1
                row.updated_at = utcnow()
                await _replace_fts(session, memory_id, text)
                await session.commit()
                return _from_row(row)

    async def delete(self, memory_id: str) -> str:
        """Remove a committed memory and its search row."""
        current = await self._require(memory_id)
        async with bot_write_lock(current.bot_id):
            async with open_session() as session:
                row = await session.get(MemoryRow, memory_id)
                if row is None:
                    raise DomainError("not_found", "memory not found")
                await session.delete(row)
                await session.execute(
                    text("DELETE FROM memories_fts WHERE id = :id"),
                    {"id": memory_id},
                )
                await session.commit()
        return memory_id

    async def pin(
        self,
        memory_id: str,
        *,
        tier: str | None,
        revision: int | None,
    ) -> MemoryRecord:
        """Pin a memory, or set ``tier`` when the caller names one. Actor is the user."""
        current = await self._require(memory_id)
        wanted = "pinned" if tier is None else tier
        rev = current.revision if revision is None else revision
        return await self.set_tier(memory_id, wanted, actor="user", revision=rev)

    async def list_for(self, bot_id: str) -> list[MemoryRecord]:
        """Committed memories for ``bot_id``, oldest first."""
        async with open_session() as session:
            return await list_memories(session, bot_id)

    async def stage_delete(self, bot_id: str, memory_id: str, *, turn_id: str) -> None:
        """Stage a delete, or drop an insert from the same turn."""
        async with bot_write_lock(bot_id):
            batch = _batch(turn_id, bot_id)
            kept = [item for item in batch.inserts if item.id != memory_id]
            if len(kept) != len(batch.inserts):
                batch.inserts = kept
                return
            current = await self._require(memory_id)
            if current.bot_id != bot_id:
                raise DomainError("not_found", "memory not found")
            batch.deletes.append(memory_id)

    async def stage_tier(
        self,
        memory_id: str,
        tier: str,
        *,
        actor: str,
        revision: int,
        turn_id: str,
        caller_bot_id: str | None = None,
    ) -> MemoryRecord:
        """Stage a tier change. A user-origin row rejects a bot actor immediately.

        ``caller_bot_id`` scopes the change to that bot: another bot's memory
        is ``not_found``.
        """
        wanted = _tier(tier)
        bot_id = await self._bot_for(memory_id, turn_id)
        if caller_bot_id is not None and bot_id != caller_bot_id:
            raise DomainError("not_found", "memory not found")
        async with bot_write_lock(bot_id):
            batch = _pending.get(turn_id)
            if batch is not None:
                staged = _staged(batch, memory_id)
                if staged is not None:
                    _guard_tier(staged.origin, staged.revision, actor=actor, revision=revision)
                    if wanted == "pinned" and staged.tier != "pinned":
                        await _reject_over_budget(
                            staged.bot_id, len(staged.text.encode("utf-8")), replacing=memory_id
                        )
                    updated = staged.model_copy(update={"tier": wanted, "revision": revision + 1})
                    index = batch.inserts.index(staged)
                    batch.inserts[index] = updated
                    return updated
            current = await self._require(memory_id)
            _guard_tier(current.origin, current.revision, actor=actor, revision=revision)
            if wanted == "pinned" and current.tier != "pinned":
                await _reject_over_budget(
                    current.bot_id, len(current.text.encode("utf-8")), replacing=memory_id
                )
            _batch(turn_id, current.bot_id).tiers.append((memory_id, wanted, revision))
            return current.model_copy(update={"tier": wanted, "revision": revision + 1})

    async def _require(self, memory_id: str) -> MemoryRecord:
        async with open_session() as session:
            row = await session.get(MemoryRow, memory_id)
            if row is None:
                raise DomainError("not_found", "memory not found")
            return _from_row(row)

    async def _bot_for(self, memory_id: str, turn_id: str) -> str:
        batch = _pending.get(turn_id)
        if batch is not None and any(item.id == memory_id for item in batch.inserts):
            return batch.bot_id
        return (await self._require(memory_id)).bot_id


def _batch(turn_id: str, bot_id: str) -> _Batch:
    batch = _pending.get(turn_id)
    if batch is None:
        created = _Batch(bot_id=bot_id)
        _pending[turn_id] = created
        return created
    if batch.bot_id != bot_id:
        raise DomainError("invalid_params", "turn belongs to another bot")
    return batch


def _staged(batch: _Batch, memory_id: str) -> MemoryRecord | None:
    for record in batch.inserts:
        if record.id == memory_id:
            return record
    return None


async def _apply(session: AsyncSession, batch: _Batch) -> None:
    now = utcnow()
    for record in batch.inserts:
        session.add(
            MemoryRow(
                id=record.id,
                bot_id=record.bot_id,
                text=record.text,
                tier=record.tier,
                origin=record.origin,
                revision=record.revision,
                created_at=now,
                updated_at=now,
            )
        )
        await _replace_fts(session, record.id, record.text)
    for memory_id in batch.deletes:
        row = await session.get(MemoryRow, memory_id)
        if row is not None:
            await session.delete(row)
        await session.execute(
            text("DELETE FROM memories_fts WHERE id = :id"),
            {"id": memory_id},
        )
    for memory_id, tier, revision in batch.tiers:
        row = await session.get(MemoryRow, memory_id)
        if row is None:
            continue
        if row.revision != revision:
            raise DomainError("revision_conflict", "revision conflict")
        row.tier = tier
        row.revision += 1
        row.updated_at = utcnow()


async def _replace_fts(session: AsyncSession, memory_id: str, body: str) -> None:
    await session.execute(text("DELETE FROM memories_fts WHERE id = :id"), {"id": memory_id})
    await session.execute(
        text("INSERT INTO memories_fts (id, text) VALUES (:id, :text)"),
        {"id": memory_id, "text": body},
    )


async def _reject_over_budget(bot_id: str, extra: int, *, replacing: str | None = None) -> None:
    if await _pinned_bytes(bot_id, excluding=replacing) + extra > _budget():
        raise DomainError("pinned_budget", "pinned memory budget exceeded")


async def _pinned_bytes(bot_id: str, *, excluding: str | None = None) -> int:
    # Snapshot before yielding: a commit may release a reservation while this
    # read still sees the preceding database snapshot.
    batches = (*_pending.values(), *_writing.values())
    async with open_session() as session:
        rows = list(await session.scalars(select(MemoryRow).where(MemoryRow.bot_id == bot_id)))
    pinned = {row.id: row.text for row in rows if row.tier == "pinned"}
    texts = {row.id: row.text for row in rows}
    for batch in batches:
        if batch.bot_id != bot_id:
            continue
        for record in batch.inserts:
            if record.tier == "pinned":
                pinned[record.id] = record.text
        # Reserve promotions across all staged turns; do not credit uncommitted
        # demotions/deletes, since that turn may still fail or be cancelled.
        for memory_id, tier, _revision in batch.tiers:
            if tier == "pinned" and memory_id in texts:
                pinned[memory_id] = texts[memory_id]
    return sum(
        len(body.encode("utf-8")) for memory_id, body in pinned.items() if memory_id != excluding
    )


def _budget() -> int:
    return Settings.load().memory.pinned_budget


def _guard_tier(origin: str, current: int, *, actor: str, revision: int) -> None:
    if actor == "bot" and origin == "user":
        raise DomainError("memory_locked", "user memory is locked")
    if current != revision:
        raise DomainError("revision_conflict", "revision conflict")


def _tier(value: str) -> Tier:
    if value == "pinned" or value == "recall":
        return value
    raise DomainError("invalid_params", "unknown memory tier")


def _origin(value: str) -> Origin:
    if value == "user" or value == "bot":
        return value
    raise DomainError("invalid_params", "unknown memory origin")


def _from_row(row: MemoryRow) -> MemoryRecord:
    return MemoryRecord(
        id=row.id,
        bot_id=row.bot_id,
        text=row.text,
        tier=_tier(row.tier),
        origin=_origin(row.origin),
        revision=row.revision,
    )


def _from_mapping(row: Mapping[str, object]) -> MemoryRecord:
    return MemoryRecord(
        id=_text_cell(row["id"]),
        bot_id=_text_cell(row["bot_id"]),
        text=_text_cell(row["text"]),
        tier=_tier(_text_cell(row["tier"])),
        origin=_origin(_text_cell(row["origin"])),
        revision=_int_cell(row["revision"]),
    )


def _text_cell(value: object) -> str:
    if isinstance(value, str):
        return value
    raise DomainError("invalid_params", "memory row is incomplete")


def _int_cell(value: object) -> int:
    if isinstance(value, int) and not isinstance(value, bool):
        return value
    raise DomainError("invalid_params", "memory row is incomplete")
