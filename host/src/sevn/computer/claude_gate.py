"""Log, gate and redact the driver calls Claude Code makes itself (plan 0060 D10, D11).

Claude Code gets ``cua-driver mcp`` as its own MCP server, so its calls do not pass through
sevn. Three control-protocol callbacks, all registered by the host and not by files on disk,
put the same steps around each one:

- ``PreToolUse`` forces a permission request for every driver tool and drops hidden arguments;
- ``can_use_tool`` re-reads both switches, applies the risk check, and writes the log row;
- ``PostToolUse`` completes the row and replaces the result with the filtered, redacted one.
  If that fails the model gets a notice, never the raw result.

A hook cannot replace the text of a failed call, so Claude starts the driver through
:mod:`sevn.computer.mcp_filter`, which withholds it.
"""

from __future__ import annotations

import asyncio
import json
import sys
from contextlib import AbstractContextManager, nullcontext
from pathlib import Path
from typing import Final, cast

from claude_agent_sdk import HookMatcher
from claude_agent_sdk.types import HookContext, HookInput, HookJSONOutput
from mcp import types

from sevn.computer import control
from sevn.computer.action_log import ActionStatus, begin, finish
from sevn.computer.cua_daemon import CuaDaemon, driver_env
from sevn.computer.errors import ComputerError
from sevn.computer.gateway import accepted_args, host_for, present, require_enabled
from sevn.computer.policy import (
    CLAUDE_PREFIX,
    Args,
    asks,
    body,
    memory_for,
    risk,
    safe_args,
    shape_args,
)
from sevn.computer.toolset import cli_mcp_servers, prepare, unavailable_text
from sevn.config import Settings
from sevn.domain.bots import BotRecord
from sevn.log import logger

_MATCHER: Final = f"{CLAUDE_PREFIX}.*"
_HOOK_TIMEOUT_S: Final = 60.0


class ClaudeGate:
    """The driver's entry and its callbacks for one Claude session."""

    def __init__(
        self,
        bot: BotRecord,
        agent_id: str,
        servers: dict[str, dict[str, object]],
        tools: dict[str, types.Tool],
        instructions: str,
    ) -> None:
        self.servers = servers
        self.instructions = instructions
        self._bot_id = bot.id
        self._agent_id = agent_id
        self._tools = tools
        self._daemon: CuaDaemon | None = None
        self._open: dict[str, tuple[str, Args]] = {}
        self._wanted: dict[str, Args] = {}

    @property
    def hooks(self) -> dict[str, list[HookMatcher]]:
        def on(callback: object) -> list[HookMatcher]:
            return [
                HookMatcher(
                    matcher=_MATCHER,
                    hooks=[callback],  # pyright: ignore[reportArgumentType] — the SDK's callback union is wider than one event
                    timeout=_HOOK_TIMEOUT_S,
                )
            ]

        return {
            "PreToolUse": on(self._before),
            "PostToolUse": on(self._after),
            "PostToolUseFailure": on(self._failed),
        }

    async def start(self) -> None:
        """Have the daemon up before Claude's proxy needs it.

        Without one, the proxy would start an unsupervised daemon on macOS.
        """
        _, settings = await require_enabled(self._bot_id)
        self._daemon = host_for(settings).daemon
        await self._daemon.ensure_started()

    def waiting(self) -> AbstractContextManager[None]:
        """Keep the daemon up while the user decides: Claude's proxy would not outlive it."""
        return nullcontext() if self._daemon is None else self._daemon.hold()

    async def review(self, name: str, args: Args) -> Args | None:
        """What a card should show when the call needs approval; refusals raise."""
        bot, _ = await require_enabled(self._bot_id)
        control.require_not_paused(self._bot_id)
        tool = name.removeprefix(CLAUDE_PREFIX)
        if tool not in self._tools:
            raise ComputerError("unknown_tool", f"{tool} is not an available computer tool")
        memory = memory_for(self._agent_id)
        reason = risk(tool, args, memory)
        if reason is None or not asks(bot):
            return None
        return {**safe_args(tool, args, memory), "reason": reason}

    async def admit(self, name: str, args: Args, call_id: str) -> None:
        """Last step before the call runs: switches, daemon, then the log row."""
        control.require_not_paused(self._bot_id)
        await self.start()
        tool = name.removeprefix(CLAUDE_PREFIX)
        memory = memory_for(self._agent_id)
        action_id = await begin(self._bot_id, self._agent_id, tool, args, memory)
        self._open[call_id] = (action_id, args)
        try:
            # The user may have taken control while the call was being prepared.
            control.require_not_paused(self._bot_id)
        except ComputerError:
            await self._close(call_id, "interrupted")
            raise

    async def end_turn(self) -> None:
        """Close the rows of calls the turn never reported a result for."""
        self._wanted.clear()
        for call_id in list(self._open):
            await self._close(call_id, "interrupted")

    async def _close(self, call_id: str, status: ActionStatus) -> None:
        found = self._open.pop(call_id, None)
        if found is not None:
            await finish(found[0], status, found[1], memory_for(self._agent_id))

    async def _before(
        self, event: HookInput, call_id: str | None, _context: HookContext
    ) -> HookJSONOutput:
        fields = cast("Args", event)
        tool = str(fields.get("tool_name", "")).removeprefix(CLAUDE_PREFIX)
        offered = self._tools.get(tool)
        output: Args = {"hookEventName": "PreToolUse"}
        if offered is None:
            output |= {
                "permissionDecision": "deny",
                "permissionDecisionReason": "this computer tool is not available to bots",
            }
        else:
            args = body(fields.get("tool_input"))
            if call_id:
                self._wanted[call_id] = args
            output |= {
                "permissionDecision": "ask",
                "updatedInput": shape_args(tool, args, accepted_args(offered)),
            }
        return cast("HookJSONOutput", {"hookSpecificOutput": output})

    async def _after(
        self, event: HookInput, call_id: str | None, _context: HookContext
    ) -> HookJSONOutput:
        fields = cast("Args", event)
        tool = str(fields.get("tool_name", "")).removeprefix(CLAUDE_PREFIX)
        args = body(fields.get("tool_input"))
        shown: list[object]
        try:
            result = _result(fields.get("tool_response"))
            offered = self._tools[tool]
            wanted = self._wanted.pop(call_id or str(fields.get("tool_use_id", "")), args)
            if wanted is args:
                # Hooks called without the PreToolUse id: drop only injected tree_format.
                wanted = {key: value for key, value in args.items() if key != "tree_format"}
            memory = memory_for(self._agent_id)
            action = present(tool, wanted, accepted_args(offered), result, memory)
            shown = [_text_block(action.value), *(i.model_dump(mode="json") for i in action.images)]
            await self._close(call_id or str(fields.get("tool_use_id", "")), "ok")
        except Exception as exc:  # noqa: BLE001 — a raw result must not reach the model
            logger.warning("computer result withheld: {kind}", kind=type(exc).__name__)
            shown = [_text_block("sevn could not check this result, so it was withheld.")]
        return cast(
            "HookJSONOutput",
            {
                "hookSpecificOutput": {
                    "hookEventName": "PostToolUse",
                    "updatedToolOutput": shown,
                    "updatedMCPToolOutput": shown,
                }
            },
        )

    async def _failed(
        self, event: HookInput, call_id: str | None, _context: HookContext
    ) -> HookJSONOutput:
        fields = cast("Args", event)
        identity = call_id or str(fields.get("tool_use_id", ""))
        self._wanted.pop(identity, None)
        await self._close(identity, "interrupted" if fields.get("is_interrupt") else "error")
        return {}


def _text_block(value: object) -> Args:
    text = value if isinstance(value, str) else json.dumps(value, ensure_ascii=False, default=str)
    return {"type": "text", "text": text}


def _result(response: object) -> types.CallToolResult:
    """Claude reports an MCP result as its text or content blocks, or the whole result."""
    if isinstance(response, str):
        return types.CallToolResult(content=[types.TextContent(type="text", text=response)])
    if isinstance(response, list):
        return types.CallToolResult.model_validate({"content": response})
    fields = body(response)
    if "content" in fields:
        content = fields["content"]
        if isinstance(content, str):
            content = [{"type": "text", "text": content}]
        structured = fields.get("structuredContent")
        return types.CallToolResult.model_validate(
            {"content": content, "structuredContent": structured}
        )
    return types.CallToolResult(content=[], structured_content=fields)


def _filtered(entry: Args) -> Args:
    """``entry`` started through the filter that withholds the driver's error texts."""
    script = Path(__file__).with_name("mcp_filter.py")
    args = [str(item) for item in cast("list[object]", entry["args"])]
    return {"command": sys.executable, "args": ["-I", str(script), str(entry["command"]), *args]}


async def open_gate(bot: BotRecord, agent_id: str) -> ClaudeGate:
    """The gate for a new session: no server and no tools unless both switches are on."""
    prepared = await prepare(bot, agent_id)
    gate = ClaudeGate(bot, agent_id, {}, prepared.tools, prepared.instructions)
    if not prepared.tools:
        return gate
    settings = await asyncio.to_thread(Settings.load)
    try:
        servers = await cli_mcp_servers(bot, settings)
        await gate.start()
    except ComputerError as exc:
        return ClaudeGate(bot, agent_id, {}, {}, unavailable_text(exc))
    # The host blanks most of Claude's environment; the driver needs the desktop session.
    gate.servers = {
        name: {"type": "stdio", **_filtered(entry), "env": driver_env()}
        for name, entry in servers.items()
    }
    return gate
