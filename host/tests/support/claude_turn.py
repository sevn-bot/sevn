"""One Claude turn whose computer calls pass through sevn's gate (plan 0060 W4.R)."""

from __future__ import annotations

from collections.abc import Callable
from typing import Any

from fakes.fake_claude import FakeClaudeClient

from support.computer import ComputerHost


def computer_call(
    tool: str, args: dict[str, Any] | None = None, *, before: Callable[[], None] | None = None
) -> dict[str, Any]:
    """A ``FakeClaudeClient`` step that calls one driver tool."""
    step = {"kind": "mcp_tool", "server": "cua-driver", "tool": tool, "args": args or {}}
    return step if before is None else {**step, "before": before}


async def claude_turn(
    host: ComputerHost, script: list[dict[str, Any]], client: Any = None
) -> FakeClaudeClient:
    """Run ``script`` as the turn of ``host``; ``client=False`` uses the real CLI instead."""
    from sevn.runtime.base import TurnContext
    from sevn.runtime.runtimes.claude import ClaudeRuntime

    fake = FakeClaudeClient([*script, {"type": "result", "usage": {}}])
    runtime = ClaudeRuntime(client=None if client is False else fake, hub=host.hub)
    turn = TurnContext(agent=host.agent, bot=host.bot, text="go", turn_id=host.turn_id)
    try:
        await runtime.open(host.agent)
        kinds = [event.kind async for event in runtime.run_turn(turn)]
    finally:
        await runtime.close(host.agent.id)
    assert "turn_finished" in kinds
    return fake
