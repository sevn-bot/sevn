"""Pack visible history for the first turn on a different runtime."""

from __future__ import annotations

from collections.abc import Sequence
from datetime import datetime
from typing import cast

from sqlalchemy import select

from sevn.domain.agents import AgentRecord
from sevn.domain.bots import BotRecord
from sevn.domain.session import open_session
from sevn.log import redact_string
from sevn.store.models import Message, Turn

_BUDGET = 32_000
_RECENT = "Recent conversation\n"
_OLDER = "\n\nOlder excerpts\n"
_WORK = "\n\nWork steps\n"
_INSTRUCTIONS = "\n\nInstructions\n"


def build_transfer(*, messages: Sequence[str], work_steps: Sequence[str], instructions: str) -> str:
    steps = redact_string("\n".join(work_steps))[-2000:]
    instructions = redact_string(instructions)[:2000]
    history = [redact_string(message) for message in messages]
    base = _BUDGET - len(_RECENT + _OLDER + _WORK + _INSTRUCTIONS)
    recent_limit = base - 4000 - len(steps) - len(instructions)
    recent: list[str] = []
    cost = 0
    boundary = len(history)
    while boundary and cost < recent_limit:
        boundary -= 1
        line = history[boundary]
        slot = recent_limit - cost - bool(recent)
        recent.append(line[-slot:] if slot > 0 else "")
        cost += min(len(line), max(slot, 0)) + int(len(recent) > 1)
    older = "\n".join(history[:boundary])[-4000:]
    # Fill remaining recent space from the truncated boundary message.
    if recent and boundary < len(history):
        available = base - len(steps) - len(instructions) - len(older) - cost
        recent[-1] = history[boundary][-(len(recent[-1]) + available) :]
    return (
        _RECENT
        + "\n".join(reversed(recent))
        + _OLDER
        + older
        + _WORK
        + steps
        + _INSTRUCTIONS
        + instructions
    )


def _dict(value: object) -> dict[str, object]:
    return cast("dict[str, object]", value) if isinstance(value, dict) else {}


async def transfer_for(agent: AgentRecord, bot: BotRecord, *, before: datetime) -> str:
    # Routing persists queued messages before the worker starts. Bound both
    # queries to the same completed history, even if opening the runtime took time.
    completed = (
        Turn.agent_id == agent.id,
        Turn.thread_id == agent.thread_id,
        Turn.status == "done",
        Turn.started_at < before,
        Turn.finished_at <= before,
    )
    async with open_session() as session:
        recent = list(
            await session.scalars(
                select(Message)
                .join(Message.turn)
                .where(*completed, Message.thread_id == agent.thread_id, Message.hidden.is_(False))
                .order_by(Message.created_at.desc(), Message.id.desc())
                .limit(250)
            )
        )
        saved = list(
            await session.scalars(
                select(Turn.model_messages)
                .where(*completed)
                .order_by(Turn.started_at.desc())
                .limit(20)
            )
        )
    conversation: list[str] = []
    for message in reversed(recent):
        text = " ".join(
            body for item in message.parts if isinstance(body := _dict(item).get("text"), str)
        )
        if text:
            conversation.append(f"{message.role}: {text}")
    steps: list[str] = []
    for messages in reversed(saved):
        for message in messages or ():
            parts = _dict(message).get("parts")
            if not isinstance(parts, list):
                continue
            for part in cast("list[object]", parts):
                data = _dict(part)
                if data.get("part_kind") != "tool-call":
                    continue
                name = data.get("tool_name")
                if isinstance(name, str):
                    payload = _dict(data.get("args"))
                    detail = payload.get("path") if "path" in payload else payload.get("command")
                    steps.append(name if not isinstance(detail, str) else f"{name}: {detail}")
    return build_transfer(messages=conversation, work_steps=steps, instructions=bot.instructions)
