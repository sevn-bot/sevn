"""Blocking approval handoffs shared by JSON-RPC runtime adapters."""

from __future__ import annotations

import asyncio
from collections.abc import AsyncGenerator
from contextlib import asynccontextmanager
from typing import cast

from sevn.computer.policy import scrub_call
from sevn.domain.ids import new_id
from sevn.domain.session import open_session
from sevn.protocol.hub import Hub
from sevn.runtime.base import TurnContext
from sevn.secrets.redact_tools import redact_tool_result
from sevn.store.db import utcnow
from sevn.store.models import PendingRequest, Turn

_waits: dict[str, asyncio.Future[str]] = {}


def release_live_approval(pending_id: str, decision: str) -> bool:
    future = _waits.get(pending_id)
    if future is None or future.done():
        return False
    future.set_result(decision)
    return True


@asynccontextmanager
async def live_approval(
    turn: TurnContext, hub: Hub | None, name: str, args: dict[str, object]
) -> AsyncGenerator[tuple[str, asyncio.Future[str]]]:
    async with live_approval_for(turn.turn_id, turn.agent.id, hub, name, args) as handoff:
        yield handoff


@asynccontextmanager
async def live_approval_for(
    turn_id: str | None, agent_id: str, hub: Hub | None, name: str, args: dict[str, object]
) -> AsyncGenerator[tuple[str, asyncio.Future[str]]]:
    """One waiting approval card for a turn that is still running."""
    args = scrub_call(agent_id, name, args)
    pending_id = new_id("pend_")
    future = asyncio.get_running_loop().create_future()
    _waits[pending_id] = future
    persisted = False
    try:
        if turn_id is not None:
            async with open_session() as session:
                row = await session.get(Turn, turn_id)
                if row is not None and row.agent_id == agent_id and row.status == "running":
                    session.add(
                        PendingRequest(
                            id=pending_id,
                            turn_id=turn_id,
                            agent_id=agent_id,
                            kind="approval",
                            tool_call_id=pending_id,
                            payload={
                                "name": name,
                                "args": cast("dict[str, object]", redact_tool_result(args)),
                            },
                            status="waiting",
                            created_at=utcnow(),
                        )
                    )
                    await session.commit()
                    persisted = True
        if persisted and hub is not None:
            await hub.emit(
                "pending.created",
                pending_id,
                {
                    "pending_id": pending_id,
                    "turn_id": turn_id,
                    "agent_id": agent_id,
                    "kind": "approval",
                },
            )
        yield pending_id, future
    finally:
        _waits.pop(pending_id, None)
        if persisted:
            async with open_session() as session:
                row = await session.get(PendingRequest, pending_id)
                if row is not None and row.status == "waiting":
                    row.status = "expired"
                    row.resolved_at = utcnow()
                    await session.commit()
