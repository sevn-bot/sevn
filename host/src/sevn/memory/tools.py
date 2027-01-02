"""Memory tools registered for every bot (D9, D12)."""

from __future__ import annotations

from sevn.decisions.base import redact_text
from sevn.decisions.registry import screen_inbound
from sevn.domain.errors import DomainError
from sevn.memory.store import MemoryStore
from sevn.store.fts import clip
from sevn.tools.registry import TurnDeps, register_toolset

_MAX_LIMIT = 20
_MAX_TEXT_BYTES = 1000


def memory_toolset(deps: TurnDeps) -> dict[str, object]:
    """Tools bound to one turn. Writes stay staged until that turn commits."""
    store = MemoryStore()

    async def save(text: str, tier: str = "recall") -> str:
        """Save a memory for this bot. ``tier`` is pinned or recall."""
        record = await store.save(
            deps.bot_id,
            text,
            tier=tier,
            origin="bot",
            turn_id=deps.turn_id,
        )
        return f"{record.id}\t{record.tier}\trevision {record.revision}"

    async def search(query: str, limit: int = 5) -> str:
        """Find committed memories: id, tier, revision, text. ``limit`` caps the hits (1-20)."""
        found = await store.search(deps.bot_id, query, limit=min(max(limit, 1), _MAX_LIMIT))
        lines: list[str] = []
        for item in found:
            # Redact before the cut, so that it cannot leave part of a secret behind.
            body = clip(redact_text(item.text), _MAX_TEXT_BYTES)
            lines.append(f"{item.id}\t{item.tier}\trevision {item.revision}\t{body}")
        # A memory may have been saved from a page or a mail: untrusted data.
        return await screen_inbound("\n".join(lines))

    async def forget(id: str) -> str:
        """Forget a memory at the end of this turn."""
        await store.stage_delete(deps.bot_id, id, turn_id=deps.turn_id)
        return id

    async def pin(id: str, revision: int) -> str:
        """Pin a memory the bot itself saved. User memories stay locked."""
        try:
            await store.stage_tier(
                id,
                "pinned",
                actor="bot",
                revision=revision,
                turn_id=deps.turn_id,
                caller_bot_id=deps.bot_id,
            )
        except DomainError as exc:
            return exc.code
        return id

    return {
        "memory.save": save,
        "memory.search": search,
        "memory.forget": forget,
        "memory.pin": pin,
    }


register_toolset(
    "memory",
    memory_toolset,
    {"memory.save", "memory.search"},
    deferred={"memory.forget", "memory.pin"},
)
