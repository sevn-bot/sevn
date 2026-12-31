"""Choose which recall memories one turn adds to its lane's prompt."""

from __future__ import annotations

import unicodedata
from collections.abc import Collection, Iterable, Sequence
from dataclasses import dataclass

from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.ext.asyncio import AsyncSession

from sevn.config import MemorySettings
from sevn.contracts.panel import RecallMode, RecallSource
from sevn.decisions.base import redact_text
from sevn.log import logger
from sevn.memory.store import (
    MemoryRecord,
    list_memories,
    newest_recall,
    search_memories,
    tier_sizes,
)
from sevn.store.fts import terms

_CANDIDATES = 50


@dataclass(frozen=True, slots=True)
class RecallReport:
    """What a turn added, by id. ``selected`` holds the text and never leaves the prompt."""

    mode: RecallMode
    injected: tuple[str, ...] = ()
    skipped: tuple[str, ...] = ()
    candidates: int = 0
    budget_bytes: int = 0
    used_bytes: int = 0
    selected: tuple[MemoryRecord, ...] = ()
    source: RecallSource = "memory"


async def select_recall(
    session: AsyncSession,
    bot_id: str,
    text: str,
    shown_ids: Collection[str],
    settings: MemorySettings,
) -> RecallReport:
    """The recall memories to add for the message ``text``, best first.

    ``shown_ids`` are the memories the lane already has; they are never selected again. A
    database error selects nothing: it must not send the whole tier or fail the turn.
    """
    try:
        return await _select(session, bot_id, text, shown_ids, settings)
    except SQLAlchemyError as exc:
        # The exception text holds the statement's parameters, so the message itself.
        logger.warning("recall selection failed: {kind}", kind=type(exc).__name__)
        return RecallReport(mode="error", budget_bytes=settings.recall_turn_budget)


def everything(
    rows: Iterable[MemoryRecord], shown_ids: Collection[str], *, mode: RecallMode, budget: int = 0
) -> RecallReport:
    """Report a turn that carries the whole recall tier: new are the memories not yet shown."""
    recall = [row for row in rows if row.tier == "recall"]
    fresh = tuple(row for row in recall if row.id not in shown_ids)
    return RecallReport(
        mode=mode,
        injected=tuple(row.id for row in fresh),
        candidates=len(recall),
        budget_bytes=budget,
        used_bytes=sum(_size(row) for row in fresh),
        selected=fresh,
    )


def redacted(record: MemoryRecord) -> MemoryRecord:
    """``record`` with registered secrets replaced, as the model may see it."""
    return record.model_copy(update={"text": redact_text(record.text)})


async def _select(
    session: AsyncSession,
    bot_id: str,
    text: str,
    shown_ids: Collection[str],
    settings: MemorySettings,
) -> RecallReport:
    sizes = await tier_sizes(session, bot_id)
    if sizes.get("recall", (0, 0))[1] <= settings.recall_whole_budget:
        rows = [redacted(row) for row in await list_memories(session, bot_id)]
        return everything(rows, shown_ids, mode="whole", budget=settings.recall_whole_budget)
    wanted = _words(terms(text))
    if not wanted:
        newest = await newest_recall(
            session, bot_id, settings.recall_fallback_k, excluding=shown_ids
        )
        return _fill("fallback", newest, len(newest), settings.recall_fallback_k, settings)
    # The search covers both tiers and shown memories: leave room so neither hides a new hit.
    room = _CANDIDATES + sizes.get("pinned", (0, 0))[0] + len(shown_ids)
    hits = await search_memories(session, bot_id, text, room)
    fresh = [hit for hit in hits if hit.tier == "recall" and hit.id not in shown_ids]
    candidates = fresh[:_CANDIDATES]
    needed = min(settings.recall_min_terms, len(wanted))
    qualified = [
        hit for hit in candidates if len(wanted & _words(terms(hit.text, limit=None))) >= needed
    ]
    return _fill("query", qualified, len(candidates), settings.recall_top_k, settings)


def _fill(
    mode: RecallMode,
    ranked: Sequence[MemoryRecord],
    candidates: int,
    count: int,
    settings: MemorySettings,
) -> RecallReport:
    """Take whole memories in order up to ``count`` and the turn's byte budget."""
    taken: list[MemoryRecord] = []
    skipped: list[str] = []
    used = 0
    for record in map(redacted, ranked):
        if len(taken) == count:
            break
        size = _size(record)
        if used + size > settings.recall_turn_budget:
            # Never cut: half a fact can say the opposite.
            skipped.append(record.id)
            continue
        taken.append(record)
        used += size
    return RecallReport(
        mode=mode if taken or skipped else "none",
        injected=tuple(record.id for record in taken),
        skipped=tuple(skipped),
        candidates=candidates,
        budget_bytes=settings.recall_turn_budget,
        used_bytes=used,
        selected=tuple(taken),
    )


def _words(found: Iterable[str]) -> set[str]:
    """Terms without accents: the index ignores them, so ``cafe`` shares ``café``."""
    return {
        "".join(
            char
            for char in unicodedata.normalize("NFD", term)
            if unicodedata.category(char) != "Mn"
        )
        for term in found
    }


def _size(record: MemoryRecord) -> int:
    return len(record.text.encode("utf-8"))
