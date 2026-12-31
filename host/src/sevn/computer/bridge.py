"""The driver's tools on the sevn MCP bridge, for Codex and ACP agents (plan 0060 D10, D11).

These CLIs never get the driver's own MCP entry: a direct connection would pass the action
log, the risk check and redaction. They call the same tools on sevn's server instead.
"""

from __future__ import annotations

from mcp import types

from sevn.computer import control
from sevn.computer.approvals import require_approval
from sevn.computer.errors import ComputerError
from sevn.computer.gateway import require_enabled, run_action
from sevn.computer.policy import TOOLS, Args, asks, memory_for, risk
from sevn.computer.toolset import prepare
from sevn.domain.bots import BotService
from sevn.tools.registry import TurnDeps


async def bridged_tools(deps: TurnDeps) -> list[types.Tool]:
    """Read per listing, so a switch turned off takes the tools away."""
    prepared = await prepare(await BotService().get(deps.bot_id), deps.agent_id)
    return list(prepared.tools.values())


def is_computer_tool(name: str) -> bool:
    return name in TOOLS


async def call_bridged(deps: TurnDeps, name: str, args: Args) -> tuple[list[object], bool]:
    """``(content, is_error)`` for one call; content is a value, then any images."""
    from sevn.tools.case_guard import in_case, not_run

    if in_case(deps.agent_id):
        return [not_run(name)], False
    memory = memory_for(deps.agent_id)
    try:
        bot, _ = await require_enabled(deps.bot_id)
        control.require_not_paused(bot.id)
        reason = risk(name, args, memory)
        if reason is not None and asks(bot):
            await require_approval(deps.turn_id, deps.agent_id, name, args, reason)
        result = await run_action(bot.id, deps.agent_id, name, args)
    except ComputerError as exc:
        return [{"error": exc.code, "message": exc.message}], True
    return [result.value, *result.images], False
