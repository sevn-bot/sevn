"""One Codex app-server process with independent agent threads."""

from __future__ import annotations

import asyncio
import json
from collections.abc import AsyncIterator
from contextlib import AsyncExitStack, suppress
from dataclasses import dataclass, field
from typing import cast

from sevn.control.native import require_native_access, restricted_host
from sevn.domain.agents import AgentRecord
from sevn.domain.bots import BotService
from sevn.domain.session import open_session
from sevn.domain.workspace import placed
from sevn.log import redact_message, redact_string
from sevn.mcp_bridge.server import open_bridge
from sevn.protocol.hub import Hub
from sevn.runtime.base import PendingAnswer, SessionRef, TurnContext, requested_model
from sevn.runtime.errors import TurnError
from sevn.runtime.events import RuntimeEvent
from sevn.runtime.live_approvals import live_approval, release_live_approval
from sevn.runtime.procs import command_for, configured_runtime_env, stop_process
from sevn.skills.install import install_skills
from sevn.store.models import Agent
from sevn.tools.registry import TurnDeps

type Body = dict[str, object]
type RequestId = str | int

_APPROVAL_METHODS = frozenset(
    {
        "item/commandExecution/requestApproval",
        "item/fileChange/requestApproval",
        "item/permissions/requestApproval",
        "mcpServer/elicitation/request",
    }
)


def _body(value: object) -> Body:
    return cast("Body", value) if isinstance(value, dict) else {}


def _text(value: object) -> str:
    return value if isinstance(value, str) else ""


@dataclass
class _Lane:
    stack: AsyncExitStack
    thread_id: str
    incoming: asyncio.Queue[Body | None] = field(default_factory=asyncio.Queue[Body | None])
    turn_id: str = ""
    active: bool = False


class _Process:
    def __init__(self, process: asyncio.subprocess.Process, lanes: dict[str, _Lane]) -> None:
        self.process = process
        self.lanes = lanes
        self.pending: dict[int, asyncio.Future[Body]] = {}
        self.counter = 0
        self.reader = asyncio.create_task(self._read())

    async def send(self, body: Body) -> None:
        writer = self.process.stdin
        if writer is None or writer.is_closing():
            raise TurnError("Codex app-server is closed")
        writer.write(json.dumps({"jsonrpc": "2.0", **body}).encode() + b"\n")
        await writer.drain()

    async def request(self, method: str, params: Body) -> Body:
        self.counter += 1
        identifier = self.counter
        future = asyncio.get_running_loop().create_future()
        self.pending[identifier] = future
        try:
            await self.send({"method": method, "id": identifier, "params": params})
            async with asyncio.timeout(30):
                return await future
        finally:
            self.pending.pop(identifier, None)

    async def _read(self) -> None:
        reader = self.process.stdout
        if reader is None:
            return
        try:
            while line := await reader.readline():
                try:
                    body = _body(json.loads(line))
                except (ValueError, UnicodeError):
                    continue
                method = _text(body.get("method"))
                request_id = body.get("id")
                if not method and isinstance(request_id, int):
                    future = self.pending.get(request_id)
                    if future is not None and not future.done():
                        if body.get("error") is not None:
                            future.set_exception(TurnError("Codex app-server request failed"))
                        else:
                            future.set_result(_body(body.get("result")))
                    continue
                params = _body(body.get("params"))
                thread_id = _text(params.get("threadId"))
                lane = next(
                    (lane for lane in self.lanes.values() if lane.thread_id == thread_id), None
                )
                if lane is not None and lane.active:
                    lane.incoming.put_nowait(body)
                elif isinstance(request_id, str | int):
                    await self.send(
                        {
                            "id": request_id,
                            "error": {"code": -32601, "message": "No active turn"},
                        }
                    )
        finally:
            for future in tuple(self.pending.values()):
                if not future.done():
                    future.set_exception(TurnError("Codex app-server disconnected"))
            for lane in tuple(self.lanes.values()):
                lane.incoming.put_nowait(None)

    async def close(self) -> None:
        self.reader.cancel()
        with suppress(asyncio.CancelledError, OSError, ValueError):
            await self.reader
        await stop_process(self.process)


class CodexRuntime:
    def __init__(self, *, hub: Hub | None = None, command: tuple[str, ...] | None = None) -> None:
        self._hub = hub
        self._command = command
        self._lanes: dict[str, _Lane] = {}
        self._turns: dict[str, TurnContext] = {}
        self._process: _Process | None = None
        self._start_lock = asyncio.Lock()

    async def _running(self) -> _Process:
        async with self._start_lock:
            if self._process is not None:
                if not self._process.reader.done() and self._process.process.returncode is None:
                    return self._process
                await self._process.close()
                self._process = None
            command = self._command or await command_for("codex", "app-server")
            if command is None:
                raise TurnError("Codex CLI is not installed")
            child = await asyncio.create_subprocess_exec(
                *command,
                env=await configured_runtime_env("codex"),
                stdin=asyncio.subprocess.PIPE,
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.DEVNULL,
                limit=4 * 1024 * 1024,
            )
            process = _Process(child, self._lanes)
            try:
                await process.request(
                    "initialize",
                    {
                        "clientInfo": {"name": "sevn", "version": "0.1.0"},
                        "capabilities": {"experimentalApi": False},
                    },
                )
                await process.send({"method": "initialized"})
            except BaseException:
                await process.close()
                raise
            self._process = process
            return process

    async def list_models(self) -> list[tuple[str, str]]:
        try:
            async with asyncio.timeout(5):
                process = await self._running()
                catalog = await process.request("model/list", {"limit": 100})
        except (OSError, TimeoutError, TurnError):
            return []
        rows = catalog.get("data")
        if not isinstance(rows, list):
            return []
        models: list[tuple[str, str]] = []
        for raw in cast("list[object]", rows):
            item = _body(raw)
            identifier = _text(item.get("model"))
            if identifier and not item.get("hidden"):
                models.append(
                    (
                        f"codex:{redact_string(identifier)}",
                        redact_string(_text(item.get("displayName")) or identifier),
                    )
                )
        return models

    async def open(self, agent: AgentRecord) -> SessionRef:
        await require_native_access("Codex")
        lane = self._lanes.get(agent.id)
        if lane is not None:
            return SessionRef(agent.id, lane.thread_id)
        bot = placed(await BotService().get(agent.bot_id), agent.id)
        await install_skills(bot, "codex")
        process = await self._running()
        async with AsyncExitStack() as stack:
            deps = TurnDeps(bot_id=agent.bot_id, agent_id=agent.id)

            def current() -> TurnDeps:
                turn = self._turns.get(agent.id)
                return TurnDeps(
                    bot_id=agent.bot_id,
                    agent_id=agent.id,
                    turn_id=(turn.turn_id or "") if turn else "",
                )

            bridge = await stack.enter_async_context(open_bridge(deps, current=current))
            params: Body = {
                "cwd": bot.workspace_path,
                "approvalPolicy": "untrusted",
                "sandbox": "read-only" if bot.access == "isolated" else "workspace-write",
                "config": {
                    "mcp_servers": {
                        "sevn": {
                            "url": bridge.url,
                            "http_headers": {"Authorization": f"Bearer {bridge.bearer}"},
                        },
                    },
                    "sandbox_workspace_write": {
                        "network_access": bot.network == "on" and bot.access != "isolated",
                    },
                },
                "developerInstructions": bot.instructions,
            }
            model = requested_model.get() or bot.model
            if model.startswith("codex:"):
                params["model"] = model.removeprefix("codex:")
            method = "thread/start"
            if agent.runtime_session_ref:
                method = "thread/resume"
                params["threadId"] = agent.runtime_session_ref
            result = await process.request(method, params)
            thread_id = _text(_body(result.get("thread")).get("id"))
            if not thread_id:
                raise TurnError("Codex app-server did not return a thread")
            self._lanes[agent.id] = _Lane(stack.pop_all(), thread_id)
        async with open_session() as session:
            row = await session.get(Agent, agent.id)
            if row is not None and row.runtime == agent.runtime:
                row.runtime_session_ref = thread_id
                await session.commit()
        return SessionRef(agent.id, thread_id)

    async def run_turn(self, turn: TurnContext) -> AsyncIterator[RuntimeEvent]:
        await require_native_access("Codex")
        lane = self._lanes.get(turn.agent.id)
        process = self._process
        if lane is None or process is None:
            raise TurnError("Codex session is not open")
        lane.active = True
        self._turns[turn.agent.id] = turn
        try:
            yield RuntimeEvent(kind="session_bound", session_ref=lane.thread_id)
            response = await process.request(
                "turn/start",
                {
                    "threadId": lane.thread_id,
                    "input": [{"type": "text", "text": turn.text}],
                },
            )
            lane.turn_id = _text(_body(response.get("turn")).get("id"))
            if not lane.turn_id:
                raise TurnError("Codex app-server did not return a turn")
            async for event in self._events(process, lane, turn):
                yield event
        finally:
            self._turns.pop(turn.agent.id, None)
            lane.active = False
            lane.turn_id = ""

    async def _events(
        self, process: _Process, lane: _Lane, turn: TurnContext
    ) -> AsyncIterator[RuntimeEvent]:
        while True:
            message = await lane.incoming.get()
            if message is None:
                yield RuntimeEvent(kind="error", code="runtime_exit")
                return
            method = _text(message.get("method"))
            params = _body(message.get("params"))
            native_turn = _body(params.get("turn"))
            identifier = _text(params.get("turnId")) or _text(native_turn.get("id"))
            if identifier and identifier != lane.turn_id:
                continue
            request_id = message.get("id")
            if isinstance(request_id, str | int):
                if method in _APPROVAL_METHODS:
                    if await restricted_host():
                        result = _approval_response(method, params, approve=False)
                        await process.send({"id": request_id, "result": result})
                        continue
                    name = method.split("/")[1]
                    async with live_approval(turn, self._hub, name, params) as (pending_id, future):
                        yield RuntimeEvent(
                            kind="permission_request", request_id=pending_id, tool=name
                        )
                        done, _ = await asyncio.wait(
                            (future, process.reader), return_when=asyncio.FIRST_COMPLETED
                        )
                        if future not in done:
                            raise TurnError("Codex disconnected during approval")
                        decision = future.result()
                        approved = decision == "approve" and not await restricted_host()
                        result = _approval_response(method, params, approve=approved)
                        await process.send({"id": request_id, "result": result})
                else:
                    await process.send(
                        {
                            "id": request_id,
                            "error": {"code": -32601, "message": "Unsupported server request"},
                        }
                    )
                continue
            if method == "item/agentMessage/delta":
                yield RuntimeEvent(
                    kind="text_delta", text=redact_message(_text(params.get("delta")))
                )
            elif method in {"item/reasoning/summaryTextDelta", "item/reasoning/textDelta"}:
                yield RuntimeEvent(
                    kind="thinking_delta", text=redact_message(_text(params.get("delta")))
                )
            elif method in {"item/started", "item/completed"}:
                event = _tool_event(method, _body(params.get("item")))
                if event is not None:
                    yield event
            elif method == "turn/completed":
                yield _finish(native_turn)
                return

    async def answer(self, pending_id: str, answer: PendingAnswer) -> None:
        release_live_approval(pending_id, answer.decision)

    async def interrupt(self, agent_id: str) -> None:
        lane = self._lanes.get(agent_id)
        process = self._process
        if lane is not None and lane.turn_id and process is not None:
            await process.request(
                "turn/interrupt",
                {
                    "threadId": lane.thread_id,
                    "turnId": lane.turn_id,
                },
            )

    async def steer(self, agent_id: str, text: str) -> bool:
        lane = self._lanes.get(agent_id)
        process = self._process
        if lane is None or not lane.turn_id or process is None:
            return False
        await process.request(
            "turn/steer",
            {
                "threadId": lane.thread_id,
                "expectedTurnId": lane.turn_id,
                "input": [{"type": "text", "text": text}],
            },
        )
        return True

    async def close(self, agent_id: str) -> None:
        lane = self._lanes.pop(agent_id, None)
        if lane is not None:
            await lane.stack.aclose()

    async def aclose(self) -> None:
        async with self._start_lock:
            for agent_id in tuple(self._lanes):
                await self.close(agent_id)
            if self._process is not None:
                await self._process.close()
                self._process = None


def _approval_response(method: str, params: Body, *, approve: bool) -> Body:
    if method == "item/permissions/requestApproval":
        return {"permissions": _body(params.get("permissions")) if approve else {}, "scope": "turn"}
    if method == "mcpServer/elicitation/request":
        return {"action": "accept" if approve else "decline"}
    return {"decision": "accept" if approve else "decline"}


def _tool_event(method: str, item: Body) -> RuntimeEvent | None:
    name = _text(item.get("type"))
    if name not in {"commandExecution", "fileChange", "mcpToolCall", "dynamicToolCall"}:
        return None
    if method == "item/started":
        return RuntimeEvent(kind="tool_call_started", name=name)
    return RuntimeEvent(kind="tool_call_finished", name=name, ok=item.get("status") == "completed")


def _finish(turn: Body) -> RuntimeEvent:
    status = _text(turn.get("status"))
    if status == "interrupted":
        return RuntimeEvent(kind="error", code="interrupted")
    if status == "failed":
        error = _body(turn.get("error"))
        detail = _text(error.get("message"))
        reason_key = str(error.get("codexErrorInfo") or "")
        if any(
            marker in (reason_key + detail).lower()
            for marker in (
                "usagelimit",
                "rate_limit",
                "rate limit",
                "quota",
                "usage limit",
            )
        ):
            return RuntimeEvent(kind="turn_finished", stop="quota", reason=redact_string(detail))
        return RuntimeEvent(kind="error", code="failed")
    return RuntimeEvent(kind="turn_finished", model_messages=[])
