"""Bridge ACP stdio sessions and prompt updates into sevn turns.

Each workspace gets a process for the active prompt. Sevn keeps its public
conversation identity and saves the ACP session ID for loading after idle.
"""

from __future__ import annotations

import asyncio
import json
import shutil
import tempfile
from collections.abc import AsyncIterator
from contextlib import AsyncExitStack, suppress
from dataclasses import dataclass
from pathlib import Path
from typing import cast

from acp import PROTOCOL_VERSION, Client, RequestError, spawn_agent_process, text_block
from acp.client.connection import ClientSideConnection
from acp.schema import (
    AcpMcpServer,
    AgentMessageChunk,
    AgentThoughtChunk,
    AllowedOutcome,
    ClientCapabilities,
    DeniedOutcome,
    FileSystemCapabilities,
    HttpHeader,
    HttpMcpServer,
    Implementation,
    McpServerStdio,
    PermissionOption,
    RequestPermissionResponse,
    SseMcpServer,
    TextContentBlock,
    ToolCallProgress,
    ToolCallStart,
    ToolCallUpdate,
)

from sevn.control.native import require_native_access, restricted_host
from sevn.domain.agents import AgentRecord
from sevn.domain.bots import BotRecord, BotService
from sevn.domain.session import open_session
from sevn.domain.workspace import placed
from sevn.log import redact_message, redact_string
from sevn.mcp_bridge.server import open_bridge
from sevn.protocol.hub import Hub
from sevn.runtime.base import PendingAnswer, SessionRef, TurnContext, requested_model
from sevn.runtime.errors import TurnError
from sevn.runtime.events import RuntimeEvent
from sevn.runtime.live_approvals import live_approval, release_live_approval
from sevn.runtime.procs import acp_agent_env, acp_command, configured_runtime_env
from sevn.skills.install import install_skills
from sevn.store.models import Agent
from sevn.tools.registry import TurnDeps


class _Client:
    def __init__(self, deps: TurnDeps, hub: Hub | None) -> None:
        self.deps = deps
        self.hub = hub
        self.session = ""
        self.turn: TurnContext | None = None
        self.events = asyncio.Queue[RuntimeEvent]()
        self.names: dict[str, str] = {}

    def on_connect(self, conn: object) -> None:
        pass

    def turn_deps(self) -> TurnDeps:
        turn = self.turn
        return TurnDeps(
            bot_id=self.deps.bot_id,
            agent_id=self.deps.agent_id,
            turn_id=(turn.turn_id or "") if turn is not None else "",
        )

    async def session_update(self, session_id: str, update: object, **_kwargs: object) -> None:
        if session_id != self.session or self.turn is None:
            return
        if isinstance(update, AgentMessageChunk | AgentThoughtChunk):
            if isinstance(update.content, TextContentBlock):
                kind = "text_delta" if isinstance(update, AgentMessageChunk) else "thinking_delta"
                self.events.put_nowait(
                    RuntimeEvent(kind=kind, text=redact_message(update.content.text))
                )
            return
        if isinstance(update, ToolCallStart):
            name = redact_string(update.title)
            self.names[update.tool_call_id] = name
            self.events.put_nowait(RuntimeEvent(kind="tool_call_started", name=name))
        if isinstance(update, ToolCallProgress) and update.status in {"completed", "failed"}:
            name = self.names.pop(update.tool_call_id, redact_string(update.title or "ACP tool"))
            self.events.put_nowait(
                RuntimeEvent(kind="tool_call_finished", name=name, ok=update.status == "completed")
            )

    async def request_permission(
        self,
        session_id: str,
        tool_call: ToolCallUpdate,
        options: list[PermissionOption],
        **_kwargs: object,
    ) -> RequestPermissionResponse:
        turn = self.turn
        if turn is None or session_id != self.session or await restricted_host():
            return RequestPermissionResponse(outcome=DeniedOutcome(outcome="cancelled"))
        name = redact_string(tool_call.title or "ACP tool")
        raw: object = tool_call.raw_input
        args = cast("dict[str, object]", raw) if isinstance(raw, dict) else {}
        async with live_approval(turn, self.hub, name, args) as (pending_id, future):
            self.events.put_nowait(
                RuntimeEvent(kind="permission_request", request_id=pending_id, tool=name)
            )
            decision = await future
        kind = (
            "allow_once" if decision == "approve" and not await restricted_host() else "reject_once"
        )
        option = next((item for item in options if item.kind == kind), None)
        if option is None:
            return RequestPermissionResponse(outcome=DeniedOutcome(outcome="cancelled"))
        return RequestPermissionResponse(
            outcome=AllowedOutcome(outcome="selected", option_id=option.option_id)
        )


@dataclass
class _Session:
    stack: AsyncExitStack
    connection: ClientSideConnection
    client: _Client
    redirect: str | None = None

    @property
    def ref(self) -> str:
        return self.client.session


class AcpRuntime:
    """One ACP client connection per active agent, backed by the SDK."""

    def __init__(self, *, hub: Hub | None = None, command: tuple[str, ...] | None = None) -> None:
        self._hub = hub
        self._command = command
        self._sessions: dict[str, _Session] = {}

    async def open(self, agent: AgentRecord) -> SessionRef:
        await require_native_access("ACP")
        current = self._sessions.get(agent.id)
        if current is not None:
            return SessionRef(agent.id, current.ref)
        bot = placed(await BotService().get(agent.bot_id), agent.id)
        if bot.access != "full" or bot.network != "on":
            raise TurnError(
                "ACP requires full access and network on; use Pydantic AI for restricted execution"
            )
        await install_skills(bot, agent.runtime)
        command = self._command or await acp_command(agent.runtime)
        if not command:
            raise TurnError("ACP agent executable is unavailable")

        async with AsyncExitStack() as stack:
            client = _Client(TurnDeps(bot_id=agent.bot_id, agent_id=agent.id), self._hub)
            bridge = await stack.enter_async_context(
                open_bridge(client.deps, current=client.turn_deps)
            )
            params: list[HttpMcpServer | SseMcpServer | AcpMcpServer | McpServerStdio] = [
                HttpMcpServer(
                    type="http",
                    name="sevn",
                    url=bridge.url,
                    headers=[HttpHeader(name="Authorization", value=f"Bearer {bridge.bearer}")],
                )
            ]
            env = await self._environment(agent.runtime, bot, agent.id, stack)
            connection, _ = await stack.enter_async_context(
                spawn_agent_process(
                    cast("Client", client),
                    command[0],
                    *command[1:],
                    env=env,
                    cwd=bot.workspace_path,
                    transport_kwargs={
                        "stderr": asyncio.subprocess.DEVNULL,
                        "limit": 4 * 1024 * 1024,
                    },
                )
            )
            async with asyncio.timeout(15):
                capabilities = await connection.initialize(
                    protocol_version=PROTOCOL_VERSION,
                    client_capabilities=ClientCapabilities(
                        fs=FileSystemCapabilities(read_text_file=False, write_text_file=False),
                        terminal=False,
                    ),
                    client_info=Implementation(name="sevn", version="0.1.0"),
                )
                if capabilities.protocol_version != PROTOCOL_VERSION:
                    raise TurnError("ACP agent uses an incompatible protocol version")
                if (
                    agent.runtime_session_ref
                    and capabilities.agent_capabilities is not None
                    and (capabilities.agent_capabilities.load_session)
                ):
                    await connection.load_session(
                        cwd=bot.workspace_path,
                        session_id=agent.runtime_session_ref,
                        mcp_servers=params,
                    )
                    client.session = agent.runtime_session_ref
                else:
                    created = await connection.new_session(
                        cwd=bot.workspace_path, mcp_servers=params
                    )
                    client.session = created.session_id
            async with open_session() as session:
                row = await session.get(Agent, agent.id)
                if row is not None and row.runtime == agent.runtime:
                    row.runtime_session_ref = client.session
                    await session.commit()
            self._sessions[agent.id] = _Session(stack.pop_all(), connection, client)
        return SessionRef(agent.id, client.session)

    async def _environment(
        self, name: str, bot: BotRecord, agent_id: str, stack: AsyncExitStack
    ) -> dict[str, str]:
        additions = await acp_agent_env(name, bot_id=bot.id, agent_id=agent_id)
        if name == "opencode":
            config = Path(await asyncio.to_thread(tempfile.mkdtemp, prefix="sevn-acp-"))
            stack.push_async_callback(asyncio.to_thread, shutil.rmtree, config, ignore_errors=True)
            data: dict[str, object] = {
                "permissions": [{"action": "*", "resource": "*", "effect": "ask"}],
                "experimental": {"continue_loop_on_deny": True},
            }
            model = requested_model.get() or bot.model
            if model.startswith("opencode:"):
                data["model"] = model.removeprefix("opencode:")
            await asyncio.to_thread(
                (config / "opencode.json").write_text, json.dumps(data), "utf-8"
            )
            additions.update(
                {
                    "OPENCODE_DISABLE_FILEWATCHER": "1",
                    "OPENCODE_FILEWATCHER_DISABLE": "1",
                    "OPENCODE_FAST_BOOT": "1",
                    "OPENCODE_DISABLE_PROJECT_CONFIG": "1",
                    "OPENCODE_CONFIG_DIR": str(config),
                }
            )
        return await configured_runtime_env(name, additions, bot_id=bot.id, agent_id=agent_id)

    async def run_turn(self, turn: TurnContext) -> AsyncIterator[RuntimeEvent]:
        await require_native_access("ACP")
        session = self._sessions.get(turn.agent.id)
        if session is None:
            raise TurnError("ACP session is not open")
        session.client.turn = turn
        prompt = turn.text
        if turn.bot is not None and turn.bot.instructions:
            prompt = f"Bot instructions:\n{turn.bot.instructions}\n\nRequest:\n{turn.text}"
        drive = asyncio.create_task(self._prompt(session, prompt))
        try:
            yield RuntimeEvent(kind="session_bound", session_ref=session.ref)
            while True:
                event = await session.client.events.get()
                yield event
                if event.kind in {"error", "turn_finished"}:
                    return
        finally:
            session.client.turn = None
            if not drive.done():
                drive.cancel()
            with suppress(asyncio.CancelledError):
                await drive
            await self.close(turn.agent.id)

    async def _prompt(self, session: _Session, text: str) -> None:
        try:
            prompt = text
            while True:
                result = await session.connection.prompt(session.ref, [text_block(prompt)])
                if session.redirect is None:
                    break
                prompt += f"\n\nUpdated instruction:\n{session.redirect}"
                session.redirect = None
            if result.stop_reason == "cancelled":
                event = RuntimeEvent(kind="error", code="interrupted")
            elif result.stop_reason == "max_turn_requests":
                event = RuntimeEvent(
                    kind="turn_finished", stop="quota", reason="ACP request limit reached"
                )
            else:
                event = RuntimeEvent(kind="turn_finished", model_messages=[])
        except (RequestError, ConnectionError, OSError) as exc:
            detail = redact_string(str(exc))
            if any(word in detail.lower() for word in ("quota", "rate limit", "usage limit")):
                event = RuntimeEvent(kind="turn_finished", stop="quota", reason=detail)
            else:
                event = RuntimeEvent(kind="error", code="acp_error")
        except Exception:  # noqa: BLE001 — release the turn when an invalid ACP frame aborts it
            event = RuntimeEvent(kind="error", code="acp_error")
        session.client.events.put_nowait(event)

    async def answer(self, pending_id: str, answer: PendingAnswer) -> None:
        release_live_approval(pending_id, answer.decision)

    async def steer(self, agent_id: str, text: str) -> bool:
        session = self._sessions.get(agent_id)
        if session is None or session.client.turn is None:
            return False
        session.redirect = text if session.redirect is None else f"{session.redirect}\n{text}"
        await session.connection.cancel(session.ref)
        return True

    async def interrupt(self, agent_id: str) -> None:
        session = self._sessions.get(agent_id)
        if session is not None and session.client.turn is not None:
            session.redirect = None
            await session.connection.cancel(session.ref)

    async def close(self, agent_id: str) -> None:
        session = self._sessions.pop(agent_id, None)
        if session is not None:
            await session.stack.aclose()
