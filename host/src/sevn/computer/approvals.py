"""Approval for computer actions that arrive over the sevn MCP bridge (plan 0060 D11).

Codex and ACP agents call the driver's tools as MCP tools and give up on a slow answer, while
a person may take minutes. So a risky call waits briefly, then answers ``approval_required``
and keeps its card open; repeating the same call in the same turn picks up the decision. One
decision covers one call.
"""

from __future__ import annotations

import asyncio
import json
from typing import Final

from sevn.computer.errors import ComputerError
from sevn.computer.policy import Args, memory_for, safe_args
from sevn.runtime.live_approvals import live_approval_for

_WAIT_S: Final = 40.0

type _Key = tuple[str, str, str, str]

_open: dict[_Key, asyncio.Task[str]] = {}


async def require_approval(turn_id: str, agent_id: str, tool: str, args: Args, reason: str) -> None:
    """Return once the user approves this exact call; otherwise raise."""
    if turn_id == "":
        raise ComputerError("approval_denied", "this action needs approval, which needs a turn")
    key = (turn_id, agent_id, tool, json.dumps(args, sort_keys=True, default=str))
    task = _open.get(key)
    if task is None or task.cancelled():
        task = asyncio.create_task(_decision(turn_id, agent_id, tool, args, reason))
        _open[key] = task
    done, _ = await asyncio.wait({task}, timeout=_WAIT_S)
    if not done:
        raise ComputerError(
            "approval_required",
            f"This {reason}, so the user must approve it. They have been asked. "
            "Repeat exactly the same call to continue once they answer.",
        )
    if task.cancelled() or task.exception() is not None or task.result() != "approve":
        _open.pop(key, None)
        raise ComputerError("approval_denied", "the user did not approve this action")
    # One decision covers one call: only the waiter that consumes the task may run.
    if _open.get(key) is not task:
        raise ComputerError(
            "approval_required",
            "That approval was already used by another call; ask the user again.",
        )
    _open.pop(key, None)


async def _decision(turn_id: str, agent_id: str, tool: str, args: Args, reason: str) -> str:
    from sevn.runtime.worker import current

    worker = current()
    hub = worker.hub if worker is not None else None
    shown = {**safe_args(tool, args, memory_for(agent_id)), "reason": reason}
    async with live_approval_for(turn_id, agent_id, hub, tool, shown) as (_, future):
        return await future


async def end_turn(turn_id: str) -> None:
    """Withdraw the cards a finished turn left open, so a late answer runs nothing."""
    tasks = [_open.pop(key) for key in list(_open) if key[0] == turn_id]
    for task in tasks:
        task.cancel()
    if tasks:
        await asyncio.wait(tasks)
