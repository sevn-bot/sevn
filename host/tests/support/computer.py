"""Computer-use RED-suite helpers (plan 0060 W1). Product imports stay inside calls.

``computer_bot`` arms a home whose ``computer.cua_path`` is a fake driver and
sets both switches; ``run_turn`` drives one Pydantic AI turn with a scripted
``FunctionModel`` and keeps every request's ``AgentInfo`` so tests can see which
tools and instructions the model was offered.
"""

from __future__ import annotations

import sqlite3
from collections.abc import Callable, Sequence
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import pytest

from support.botcore import arm_configured, upgrade_home
from support.canary import note_model_request
from support.chat import mint_id
from support.cua import FakeDriver

type Call = tuple[str, dict[str, Any]]


def computer_toml(driver: FakeDriver | None, *, host_on: bool = True, extra: str = "") -> str:
    text = (
        '[secrets]\nbackend = "age-file"\n\n'
        f"[computer_use]\nenabled = {'true' if host_on else 'false'}\n"
    )
    if driver is not None:
        text += f"\n[computer]\ncua_path = {str(driver.path)!r}\n"
    return text + extra


def set_bot_column(home: Path, bot_id: str, column: str, value: object) -> None:
    with sqlite3.connect(home / "sevn.db") as db:
        db.execute(f"UPDATE bots SET {column} = ? WHERE id = ?", (value, bot_id))  # noqa: S608 — fixed column names from tests


async def computer_bot(
    home: Path,
    monkeypatch: pytest.MonkeyPatch,
    driver: FakeDriver | None,
    *,
    bot_on: bool = True,
    host_on: bool = True,
    policy: str = "ask",
    runtime: str = "pydantic_ai",
    access: str = "workspace",
) -> tuple[Any, Any]:
    """A home, one bot with ``computer_use = bot_on`` and one agent."""
    from sevn.domain.agents import AgentService
    from sevn.domain.bots import BotService

    arm_configured(monkeypatch, home, computer_toml(driver, host_on=host_on))
    await upgrade_home(home)
    bot = await BotService().create(
        "Computer fixture", approval_policy=policy, runtime=runtime, access=access
    )
    set_bot_column(home, bot.id, "computer_use", 1 if bot_on else 0)
    if runtime == "claude":
        set_bot_column(home, bot.id, "network", "on")
    bot = await BotService().get(bot.id)
    agent = await AgentService().spawn(bot.id)
    return bot, agent


@dataclass
class TurnRecord:
    events: list[Any] = field(default_factory=list)
    infos: list[Any] = field(default_factory=list)
    returns: list[Any] = field(default_factory=list)

    def offered(self, index: int = -1) -> set[str]:
        """Tool names the model saw on request ``index``."""
        return {tool.name for tool in self.infos[index].function_tools}

    def instructions(self, index: int = -1) -> str:
        info = self.infos[index]
        parts = [str(getattr(info, "instructions", "") or "")]
        parts += [str(tool.description or "") for tool in info.function_tools]
        return "\n".join(parts)

    def approvals(self) -> list[str]:
        names: list[str] = []
        for event in self.events:
            if event.kind == "turn_finished" and event.approvals:
                names += [call.name for call in event.approvals]
        return names

    def returned(self, tool: str) -> list[Any]:
        return [part.content for part in self.returns if part.tool_name == tool]


async def run_turn(
    bot: Any,
    agent: Any,
    script: Sequence[Call | Callable[[TurnRecord], Call | None]],
    *,
    text: str = "Use the computer",
) -> TurnRecord:
    """One turn: each step is a tool call (or a callable choosing one), then text."""
    from pydantic_ai.messages import ModelResponse, TextPart, ToolCallPart, ToolReturnPart
    from pydantic_ai.models.function import FunctionModel
    from sevn.runtime.base import TurnContext
    from sevn.runtime.runtimes.pydantic_ai import PydanticAIRuntime

    record = TurnRecord()
    steps = list(script)

    def respond(messages: list[Any], info: Any) -> ModelResponse:
        record.infos.append(info)
        record.returns[:] = [
            part
            for message in messages
            for part in message.parts
            if isinstance(part, ToolReturnPart)
        ]
        note_model_request({"model_name": "computer_turn", "messages": repr(messages)})
        index = len(record.infos) - 1
        if index >= len(steps):
            return ModelResponse(parts=[TextPart("done")])
        step = steps[index]
        call = step(record) if callable(step) else step
        if call is None:
            return ModelResponse(parts=[TextPart("done")])
        name, args = call
        return ModelResponse(parts=[ToolCallPart(name, args, tool_call_id=mint_id("call_"))])

    runtime = PydanticAIRuntime(model=FunctionModel(respond))
    turn = TurnContext(agent=agent, bot=bot, text=text, turn_id=mint_id("turn_"))
    record.events = [event async for event in runtime.run_turn(turn)]
    return record


SEARCH: Call = ("search_tools", {"queries": ["window", "list_windows", "type_text", "click"]})
