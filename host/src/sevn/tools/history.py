"""Search and read UI messages that stay in the store after compaction (D16)."""

from __future__ import annotations

import re
from collections.abc import Collection
from typing import cast

from pydantic import BaseModel, ConfigDict
from sqlalchemy import bindparam, select, text
from sqlalchemy.exc import OperationalError
from sqlalchemy.ext.asyncio import AsyncSession

from sevn.decisions.base import redact_text
from sevn.decisions.registry import screen_inbound
from sevn.domain.errors import DomainError
from sevn.domain.session import open_session
from sevn.store.fts import clip, match_query, telling_terms, terms
from sevn.store.models import Message, Thread
from sevn.tools.registry import TurnDeps, register_toolset

_LIMIT = 20
_MAX_LIMIT = 50
_SNIPPET_TOKENS = 32
# A token has no length limit, so a snippet is also bounded in bytes.
_MAX_HIT_BYTES = 1000
_WORD = re.compile(r"[^\W_]+")
_SEARCH = text(
    "SELECT messages.id AS message_id, messages.role AS role, messages_fts.text AS body, "
    "snippet(messages_fts, 1, '', '', '…', :tokens) AS excerpt "
    "FROM messages_fts "
    "JOIN messages ON messages.id = messages_fts.id "
    "JOIN threads ON threads.id = messages.thread_id "
    "WHERE threads.bot_id = :bot_id AND messages_fts MATCH :query "
    "AND (:thread_id IS NULL OR messages.thread_id = :thread_id) "
    "AND messages.turn_id NOT IN :excluded_turns "
    "AND (:include_hidden OR NOT messages.hidden) "
    "ORDER BY bm25(messages_fts), messages.created_at DESC, messages.id "
    "LIMIT :limit"
).bindparams(bindparam("excluded_turns", expanding=True))


class HistoryHit(BaseModel):
    """One UI message matched by ``history.search``. ``text`` is an excerpt of it."""

    model_config = ConfigDict(extra="forbid")

    message_id: str
    role: str
    text: str


class HistoryPage(BaseModel):
    """One UI message and the cursor of the next message in its thread."""

    model_config = ConfigDict(extra="forbid")

    text: str
    cursor: str


async def search_messages(
    session: AsyncSession,
    bot_id: str,
    query: str,
    limit: int,
    *,
    thread_id: str | None = None,
    exclude_turn_ids: Collection[str] = (),
    include_hidden: bool = True,
    snippet_tokens: int = _SNIPPET_TOKENS,
) -> list[HistoryHit]:
    """``bot_id``'s UI messages that match ``query``, as redacted excerpts.

    ``fts.match_query`` says which match. The most relevant come first, the newest first
    among equals. ``snippet_tokens`` is 1 to 64, the range SQLite accepts. A database error
    is raised: the caller decides what an unavailable search means.
    """
    match = match_query(query)
    if match is None:
        return []
    result = await session.execute(
        _SEARCH,
        {
            "bot_id": bot_id,
            "query": match,
            "limit": limit,
            "thread_id": thread_id,
            "excluded_turns": list(exclude_turn_ids),
            "include_hidden": include_hidden,
            "tokens": snippet_tokens,
        },
    )
    hits: list[HistoryHit] = []
    for row in result.mappings():
        body = _text_cell(row["body"])
        excerpt = _text_cell(row["excerpt"])
        # SQLite cuts the raw text, so its snippet may hold a piece of a secret that
        # redaction no longer knows. Such a message is redacted whole, then cut here.
        redacted = redact_text(body)
        if redacted != body:
            excerpt = _excerpt(redacted, query, snippet_tokens)
        hits.append(
            HistoryHit(
                message_id=_text_cell(row["message_id"]),
                role=_text_cell(row["role"]),
                text=clip(excerpt, _MAX_HIT_BYTES),
            )
        )
    return hits


async def search(bot_id: str, query: str, *, limit: int = _LIMIT) -> list[HistoryHit]:
    """Stored UI messages for ``bot_id`` that match ``query``, best first."""
    try:
        async with open_session() as session:
            return await search_messages(session, bot_id, query, limit)
    except OperationalError:
        return []


async def read(
    bot_id: str,
    *,
    message_id: str | None = None,
    cursor: str | None = None,
) -> HistoryPage:
    """Read one of ``bot_id``'s UI messages by id, or the message a cursor names.

    A message in another bot's thread is ``not_found``, the same as a missing one.
    """
    target = message_id if message_id else cursor
    if target is None or target == "":
        raise DomainError("invalid_params", "message id or cursor is required")
    async with open_session() as session:
        row = await session.get(Message, target)
        thread = None if row is None else await session.get(Thread, row.thread_id)
        if row is None or thread is None or thread.bot_id != bot_id:
            raise DomainError("not_found", "message not found")
        nxt = await _next_message(session, row)
        page_cursor = "" if nxt is None else nxt.id
        return HistoryPage(text=_parts_text(row.parts), cursor=page_cursor)


def history_toolset(deps: TurnDeps) -> dict[str, object]:
    """Deferred history tools bound to one bot."""

    async def search_history(query: str, limit: int = _LIMIT) -> str:
        """Search this bot's stored UI messages: id, excerpt. ``limit`` caps the hits (1-50).

        ``history.read`` returns a whole message by id.
        """
        found = await search(deps.bot_id, query, limit=min(max(limit, 1), _MAX_LIMIT))
        # Stored messages include tool output and pasted text: untrusted data.
        return await screen_inbound("\n".join(f"{hit.message_id}\t{hit.text}" for hit in found))

    async def read_history(message_id: str = "", cursor: str = "") -> str:
        """Read one stored UI message, then the next one when ``cursor`` is set."""
        page = await read(
            deps.bot_id,
            message_id=None if message_id == "" else message_id,
            cursor=None if cursor == "" else cursor,
        )
        text = await screen_inbound(page.text)
        if page.cursor == "":
            return text
        return f"{text}\ncursor={page.cursor}"

    return {"history.search": search_history, "history.read": read_history}


def _excerpt(body: str, query: str, tokens: int) -> str:
    """At most ``tokens`` words of ``body`` from just before the first telling word of ``query``."""
    words = list(_WORD.finditer(body))
    wanted = set(telling_terms(query) or terms(query))
    hit = next((i for i, word in enumerate(words) if wanted & set(terms(word.group()))), 0)
    first = max(0, min(hit - tokens // 4, len(words) - tokens))
    last = first + tokens
    start = 0 if first == 0 else words[first].start()
    end = len(body) if last >= len(words) else words[last - 1].end()
    return ("…" if start > 0 else "") + body[start:end] + ("…" if end < len(body) else "")


def _parts_text(parts: list[object]) -> str:
    chunks: list[str] = []
    for part in parts:
        if not isinstance(part, dict):
            continue
        text_value = cast("dict[object, object]", part).get("text")
        if isinstance(text_value, str):
            chunks.append(text_value)
    return "\n".join(chunks)


async def _next_message(session: AsyncSession, row: Message) -> Message | None:
    rows = list(await session.scalars(select(Message).where(Message.thread_id == row.thread_id)))
    rows.sort(key=lambda item: (item.created_at, item.id))
    for index, item in enumerate(rows):
        if item.id != row.id:
            continue
        if index + 1 < len(rows):
            return rows[index + 1]
        return None
    return None


def _text_cell(value: object) -> str:
    if isinstance(value, str):
        return value
    raise DomainError("invalid_params", "message row is incomplete")


register_toolset(
    "history",
    history_toolset,
    set(),
    deferred={"history.search", "history.read"},
)
