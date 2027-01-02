"""``computer_actions`` rows and ``computer.action`` events (plan 0060 D11).

The row is written before the driver sees the call and completed after, so an action that a
crash or an interrupt cuts short still shows up, as ``running`` or ``interrupted``. If the
row cannot be written, the action does not run.
"""

from __future__ import annotations

from typing import Literal

from sevn.computer.policy import Args, ScreenMemory, args_text
from sevn.domain.ids import new_id
from sevn.domain.session import open_session
from sevn.store.db import utcnow
from sevn.store.models import ComputerAction

type ActionStatus = Literal["ok", "error", "interrupted"]


async def begin(bot_id: str, agent_id: str, tool: str, args: Args, memory: ScreenMemory) -> str:
    """Record that ``tool`` is about to run; returns the action id."""
    app, window = memory.target(args)
    action_id = new_id("act_")
    async with open_session() as session:
        session.add(
            ComputerAction(
                id=action_id,
                bot_id=bot_id,
                agent_id=agent_id,
                tool=tool,
                target_app=app,
                target_window=window,
                args_redacted=args_text(tool, args, memory),
                result_status="running",
                at=utcnow(),
            )
        )
        await session.commit()
    return action_id


async def finish(action_id: str, status: ActionStatus, args: Args, memory: ScreenMemory) -> None:
    """Complete the row and emit ``computer.action``. The event carries no arguments."""
    app, window = memory.target(args)
    async with open_session() as session:
        row = await session.get(ComputerAction, action_id)
        if row is None:
            return
        row.result_status = status
        # A snapshot names its own window, which may not have been listed before.
        row.target_app = row.target_app or app
        row.target_window = window or row.target_window
        payload: dict[str, object] = {
            "action_id": row.id,
            "bot_id": row.bot_id,
            "agent_id": row.agent_id,
            "tool": row.tool,
            "target_app": row.target_app,
            "target_window": row.target_window,
            "result_status": status,
        }
        await session.commit()
    from sevn.runtime.worker import current

    worker = current()
    if worker is not None:
        await worker.hub.emit("computer.action", action_id, payload)
