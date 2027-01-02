"""Computer-use RED-suite helpers (plan 0060 W1). Product imports stay inside calls.

``computer_bot`` arms a home whose ``computer.cua_path`` is a fake driver and
sets both switches; ``run_turn`` drives one Pydantic AI turn with a scripted
``FunctionModel`` and keeps every request's ``AgentInfo`` so tests can see which
tools and instructions the model was offered.
"""

from __future__ import annotations

import asyncio
import json
import os
import shutil
import sqlite3
import sys
from collections.abc import AsyncIterator, Callable, Sequence
from contextlib import asynccontextmanager
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import pytest

from support.botcore import arm_configured, upgrade_home
from support.canary import note_model_request
from support.chat import (
    connected,
    fetch_all,
    insert_job,
    insert_turn,
    load_modules,
    mint_id,
    ok,
    request,
)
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


_BOT_COLUMNS = {
    "computer_use": "UPDATE bots SET computer_use = ? WHERE id = ?",
    "network": "UPDATE bots SET network = ? WHERE id = ?",
}


def set_bot_column(home: Path, bot_id: str, column: str, value: object) -> None:
    statement = _BOT_COLUMNS.get(column)
    if statement is None:
        raise ValueError(f"unknown bot column {column!r}")
    with sqlite3.connect(home / "sevn.db") as db:
        db.execute(statement, (value, bot_id))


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
    extra: str = "",
) -> tuple[Any, Any]:
    """A home, one bot with ``computer_use = bot_on`` and one agent."""
    from sevn.domain.agents import AgentService
    from sevn.domain.bots import BotService

    arm_configured(monkeypatch, home, computer_toml(driver, host_on=host_on, extra=extra))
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
    images: list[bytes] = field(default_factory=list)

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
    from pydantic_ai.messages import (
        BinaryContent,
        ModelResponse,
        TextPart,
        ToolCallPart,
        ToolReturnPart,
        UserPromptPart,
    )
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
        record.images[:] = [
            item.data
            for message in messages
            for part in message.parts
            if isinstance(part, UserPromptPart) and not isinstance(part.content, str)
            for item in part.content
            if isinstance(item, BinaryContent)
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


TEXTEDIT = {"pid": 502, "window_id": 12}
SEARCH: Call = ("search_tools", {"queries": ["window", "list_windows", "type_text", "click"]})


# --- a host with one running turn --------------------------------------------


@dataclass
class ComputerHost:
    """A connected host, one computer-use bot and a running turn of its agent."""

    home: Path
    hub: Any
    client: Any
    bot: Any
    agent: Any
    turn_id: str

    def actions(self) -> list[dict[str, Any]]:
        sql = "SELECT * FROM computer_actions ORDER BY at, rowid"
        return [dict(row) for row in fetch_all(self.home, sql)]

    def action_events(self) -> list[dict[str, Any]]:
        sql = "SELECT payload FROM events WHERE type='computer.action' ORDER BY seq"
        return [json.loads(row["payload"]) for row in fetch_all(self.home, sql)]

    def cards(self, status: str | None = None) -> list[dict[str, Any]]:
        """Approval cards, oldest first."""
        sql = "SELECT * FROM pending_requests WHERE ? IN ('', status) ORDER BY created_at, rowid"
        rows = [dict(row) for row in fetch_all(self.home, sql, (status or "",))]
        return [{**row, "payload": json.loads(row["payload"])} for row in rows]

    async def answer(self, card: dict[str, Any], answer: str) -> None:
        params = {"pending_id": card["id"], "answer": answer, "op_id": mint_id("op_")}
        frame, _ = await request(self.client, "pending.answer", params)
        ok(frame)

    @asynccontextmanager
    async def answering(self, answer: str) -> AsyncIterator[None]:
        """Give every approval card the same answer, as a user at the app would."""

        async def loop() -> None:
            while True:
                for card in self.cards("waiting"):
                    await self.answer(card, answer)
                await asyncio.sleep(0.05)

        task = asyncio.create_task(loop())
        try:
            yield
        finally:
            task.cancel()
            await asyncio.wait({task})


@asynccontextmanager
async def computer_host(
    home: Path,
    monkeypatch: pytest.MonkeyPatch,
    driver: FakeDriver,
    *,
    running_turn: bool = True,
    **bot: Any,
) -> AsyncIterator[ComputerHost]:
    """``bot`` takes the options of :func:`computer_bot`.

    ``running_turn=False`` leaves the agent idle, for tests that send a message.
    """
    from sevn.computer.gateway import close_computer
    from sevn.runtime.worker import bind

    async with connected(home, monkeypatch) as (host, client):
        load_modules("sevn.api.bots", "sevn.api.messages", "sevn.api.pending")
        bind(host.hub)
        record, agent = await computer_bot(home, monkeypatch, driver, **bot)
        turn_id = ""
        if running_turn:
            job_id = await insert_job(
                home,
                bot_id=record.id,
                agent_id=agent.id,
                text="fixture turn",
                status="started",
                job_id=mint_id("job_"),
            )
            turn_id = await insert_turn(
                home,
                agent_id=agent.id,
                thread_id=agent.thread_id,
                job_id=job_id,
                status="running",
            )
        try:
            yield ComputerHost(home, host.hub, client, record, agent, turn_id)
        finally:
            await close_computer()


def places_holding(home: Path, value: str) -> list[str]:
    """Every database table, and every ``sevn.db*`` file, that holds ``value``.

    The files also show text that a later write replaced.
    """
    found: list[str] = []
    with sqlite3.connect(home / "sevn.db") as db:
        tables = [row[0] for row in db.execute("SELECT name FROM sqlite_master WHERE type='table'")]
        for table in tables:
            quote = '"'
            identifier = quote + table.replace('"', '""') + quote
            statement = "SELECT * FROM "
            statement += identifier
            rows = db.execute(statement).fetchall()
            if value in repr(rows):
                found.append(table)
    found += [path.name for path in home.glob("sevn.db*") if value.encode() in path.read_bytes()]
    return found


# --- live gates ----------------------------------------------------------------


def real_driver() -> Path:
    """The driver a live gate uses; skips when the machine has none."""
    configured = os.environ.get("SEVN_CUA_PATH") or shutil.which("cua-driver")
    if not configured:
        pytest.skip("no cua-driver: set SEVN_CUA_PATH or put cua-driver on PATH")
    path = Path(configured).absolute()
    assert path.is_file(), f"SEVN_CUA_PATH names no file: {path}"
    return path


@dataclass
class LiveComputer:
    """Driver calls made as a bot: the Pydantic AI toolset, the gateway, the daemon."""

    bot: Any
    agent: Any
    driver: Path
    images: list[bytes] = field(default_factory=list)

    async def __call__(self, tool: str, args: dict[str, Any]) -> Any:
        """One turn that calls ``tool``; returns what the model saw. Any refusal fails.

        The bot's policy is ``ask``, so a risky call could never run in a gate.
        """
        search: Call = ("search_tools", {"queries": [tool]})
        record = await run_turn(self.bot, self.agent, [search, (tool, args)])
        if tool not in record.offered():
            await self._skip_without_permissions()
            raise AssertionError(f"the bot was not offered {tool}: {record.instructions()}")
        assert record.approvals() == [], f"{tool} asked for approval"
        [value] = record.returned(tool)
        assert isinstance(value, dict), value
        assert "error" not in value, value
        self.images = record.images
        return value

    async def _skip_without_permissions(self) -> None:
        """A Mac whose user has not granted the permissions is not a gate machine.

        sevn's own word is not enough: the driver must say so too.
        """
        from sevn.computer.cua_daemon import run_driver

        if sys.platform != "darwin":
            return
        _, text = await run_driver(self.driver, "permissions", "status", "--json")
        answer = json.loads(text)
        missing = [key for key in ("accessibility", "screen_recording") if answer.get(key) is False]
        if missing:
            pytest.skip(f"gate machine: Cua Driver has no {' and no '.join(missing)} permission")


@asynccontextmanager
async def live_computer(home: Path, monkeypatch: pytest.MonkeyPatch) -> AsyncIterator[LiveComputer]:
    """A bot with both switches on and the machine's real driver."""
    from sevn.computer.gateway import close_computer

    driver = real_driver()
    bot, agent = await computer_bot(
        home, monkeypatch, FakeDriver(path=driver, state=home / "no-fake-state")
    )
    try:
        yield LiveComputer(bot, agent, driver)
    finally:
        await close_computer()


def png_size(images: list[bytes]) -> tuple[int, int]:
    """Width and height of the one PNG in ``images``."""
    [image] = images
    assert image.startswith(b"\x89PNG\r\n\x1a\n"), image[:16]
    return int.from_bytes(image[16:20], "big"), int.from_bytes(image[20:24], "big")


async def eventually(poll: Callable[[], Any], *, tries: int = 40) -> Any:
    """The first truthy ``await poll()``, else ``None``."""
    for _ in range(tries):
        if found := await poll():
            return found
        await asyncio.sleep(0.25)
    return None
