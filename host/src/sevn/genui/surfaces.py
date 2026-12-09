"""Persist each surface, its message part, and its update events atomically."""

from __future__ import annotations

import json
from dataclasses import dataclass

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

from sevn.contracts.errors import JsonObject
from sevn.domain.ids import new_id
from sevn.domain.session import open_session
from sevn.genui.errors import SurfaceError
from sevn.genui.validate import validate_surface
from sevn.protocol.hub import Hub
from sevn.runtime.turn_store import message_event
from sevn.store.db import utcnow
from sevn.store.models import Agent, Event, Message, Turn, UiSurface

BOT_REVIEW_PREFIX = "bot-review-"


@dataclass(frozen=True, slots=True)
class SurfaceVersion:
    surface_id: str
    version: int


async def render_surface(
    *,
    surface_id: str,
    agent_id: str,
    turn_id: str,
    messages: list[JsonObject],
    hub: Hub | None,
) -> SurfaceVersion:
    if surface_id.startswith(BOT_REVIEW_PREFIX):
        raise SurfaceError("forbidden", "bot review surface IDs are reserved")
    async with open_session() as session:
        await session.execute(text("BEGIN IMMEDIATE"))
        result, events = await stage_surface(
            session, surface_id=surface_id, agent_id=agent_id, turn_id=turn_id, messages=messages
        )
        await session.commit()
    if hub is not None:
        for event in events:
            await hub.relay(event)
    return result


async def stage_surface(
    session: AsyncSession,
    *,
    surface_id: str,
    agent_id: str,
    turn_id: str,
    messages: list[JsonObject],
) -> tuple[SurfaceVersion, list[Event]]:
    """Use the caller's write transaction for surface and event updates."""
    if not surface_id or len(surface_id) > 160:
        raise SurfaceError("invalid_ui", "surface_id must contain 1 to 160 characters")
    turn = await session.get(Turn, turn_id)
    agent = await session.get(Agent, agent_id)
    if turn is None or agent is None or turn.agent_id != agent_id:
        raise SurfaceError("forbidden", "turn does not belong to this agent")
    if agent.status == "archived":
        raise SurfaceError("surface_closed", "surface is closed")
    row = await session.get(UiSurface, surface_id)
    if row is not None and row.agent_id != agent_id:
        raise SurfaceError("forbidden", "surface does not belong to this agent")
    validated = validate_surface(surface_id, row.state if row else [], messages)
    events: list[Event] = []
    if row is None:
        message = await _add_message(session, turn, agent)
        row = UiSurface(
            id=surface_id, agent_id=agent_id, message_id=message.id, state=[], version=0
        )
        session.add(row)
    else:
        message = await session.get(Message, row.message_id)
        if message is None:
            raise SurfaceError("not_found", "surface message not found")
    row.version += 1
    row.state = validated.snapshot
    message.parts = [
        {
            "type": "ui_surface",
            "surface_id": surface_id,
            "version": str(row.version),
            "messages": json.dumps(row.state, ensure_ascii=False, separators=(",", ":")),
        }
    ]
    if row.version == 1:
        events.append(message_event(message))
    events.append(
        Event(
            type="ui.surface",
            entity=surface_id,
            created_at=utcnow(),
            payload={
                "surface_id": surface_id,
                "version": row.version,
                "messages": validated.updates,
            },
        )
    )
    session.add_all(events)
    return SurfaceVersion(surface_id, row.version), events


async def _add_message(session: AsyncSession, turn: Turn, agent: Agent) -> Message:
    message = Message(
        id=new_id("msg_"),
        thread_id=turn.thread_id,
        turn_id=turn.id,
        agent_id=turn.agent_id,
        role="assistant",
        author=agent.bot_id,
        parts=[],
        created_at=utcnow(),
    )
    session.add(message)
    await session.flush()
    return message
