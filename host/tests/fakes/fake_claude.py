"""Scripted ``ClaudeClient`` (connect, query, receive_response, interrupt).

Product types stay in the tests. ``receive_response`` yields spike-shaped native
dicts. A step ``{"kind": "permission", ...}`` awaits the ``can_use_tool`` callback
the runtime passed to ``connect`` and does not itself become a native event.

A step ``{"kind": "mcp_tool", "server": ..., "tool": ..., "args": {...}}`` is a whole MCP
call as Claude Code makes it, with the user's own settings allowing every tool: the
``PreToolUse`` hooks, the permission request they ask for, the stdio server from
``connect``, then the ``PostToolUse`` or ``PostToolUseFailure`` hooks. What the model gets
to see lands in ``tool_results``. ``"report"`` replaces the result the hooks are told about,
and a callable ``"before"`` runs first. ``test_live_claude_cli_obeys_the_gate`` checks the
same order against the bundled CLI.
"""

from __future__ import annotations

import asyncio
import inspect
import json
import re
import secrets
from collections.abc import AsyncIterator, Mapping
from typing import Any

from support.canary import note_claude_request


class FakeClaudeClient:
    """In-memory Claude SDK stand-in."""

    def __init__(self, script: list[Mapping[str, object]] | None = None) -> None:
        self.script = [dict(item) for item in script or []]
        self.connects: list[dict[str, object]] = []
        self.queries: list[str] = []
        self.interrupts = 0
        self.permission_results: list[object] = []
        self.permission_started = asyncio.Event()
        self.tool_results: list[dict[str, Any]] = []
        self._can_use_tool: Any = None

    async def connect(
        self,
        cwd: str | None = None,
        resume: str | None = None,
        can_use_tool: object = None,
        **options: object,
    ) -> None:
        recorded: dict[str, object] = {
            "cwd": cwd if cwd is not None else options.get("cwd"),
            "resume": resume if resume is not None else options.get("resume"),
        }
        recorded.update(options)
        self.connects.append(recorded)
        self._can_use_tool = (
            can_use_tool if can_use_tool is not None else options.get("can_use_tool")
        )
        note_claude_request(json.dumps({"connect": recorded}, default=str))

    async def query(self, prompt: str, **_options: object) -> None:
        self.queries.append(prompt)
        note_claude_request(prompt)

    async def receive_response(self) -> AsyncIterator[dict[str, object]]:
        for item in self.script:
            if item.get("kind") == "permission":
                await self._permission(item)
                continue
            if item.get("kind") == "mcp_tool":
                async for native in self._mcp_tool(item):
                    yield native
                continue
            yield dict(item)

    async def interrupt(self) -> None:
        self.interrupts += 1

    async def _permission(self, item: Mapping[str, object]) -> None:
        self.permission_started.set()
        callback = self._can_use_tool
        if callback is None:
            raise RuntimeError("claude runtime did not pass can_use_tool")
        tool = str(item.get("tool") or "")
        args = item.get("args") if isinstance(item.get("args"), dict) else {}
        request_id = item.get("request_id")
        outcome = callback(tool, args, request_id)
        if inspect.isawaitable(outcome):
            outcome = await outcome
        self.permission_results.append(outcome)

    async def _mcp_tool(self, item: Mapping[str, Any]) -> AsyncIterator[dict[str, object]]:
        before = item.get("before")
        if callable(before):
            before()
        call_id = f"toolu_{secrets.token_hex(8)}"
        name = f"mcp__{item['server']}__{item['tool']}"
        args = dict(item.get("args") or {})
        block = {"type": "tool_use", "id": call_id, "name": name, "input": args}
        yield {"type": "assistant", "block": block}
        text, is_error = await self._gated(item, name, args, call_id)
        self.tool_results.append({"tool": item["tool"], "text": text, "is_error": is_error})
        note_claude_request(text)
        result = {
            "type": "tool_result",
            "tool_use_id": call_id,
            "content": text,
            "is_error": is_error,
        }
        yield {"type": "user", "block": result}

    async def _gated(
        self, item: Mapping[str, Any], name: str, args: dict[str, Any], call_id: str
    ) -> tuple[str, bool]:
        """``(what the model sees, is_error)``."""
        event = {"tool_name": name, "tool_use_id": call_id}
        decided = await self._hook("PreToolUse", {**event, "tool_input": args}, call_id)
        args = decided.get("updatedInput", args)
        if decided.get("permissionDecision") == "deny":
            return str(decided.get("permissionDecisionReason", "denied")), True
        if decided.get("permissionDecision") == "ask":
            outcome = await self._can_use_tool(name, args, call_id)
            self.permission_results.append(outcome)
            if outcome != "approve":
                return "the user doesn't want to take this action", True
        result = await self._call_server(str(item["server"]), str(item["tool"]), args)
        event = {**event, "tool_input": args}
        if result.is_error:
            failed = await self._hook("PostToolUseFailure", event, call_id)
            replacement = failed.get("updatedMCPToolOutput", failed.get("updatedToolOutput"))
            if replacement is not None:
                return _output_text(replacement), True
            return _block_text(result.content), True
        # Claude Code prefers the structured result and hands it over as one JSON string.
        seen: object = [block.model_dump(mode="json", by_alias=True) for block in result.content]
        if result.structured_content is not None:
            seen = json.dumps(result.structured_content, ensure_ascii=False)
        seen = item.get("report", seen)
        shown = await self._hook("PostToolUse", {**event, "tool_response": seen}, call_id)
        return json.dumps(shown.get("updatedMCPToolOutput", seen), ensure_ascii=False), False

    async def _hook(self, event: str, payload: dict[str, Any], call_id: str) -> dict[str, Any]:
        """The merged ``hookSpecificOutput`` of the matching hooks."""
        merged: dict[str, Any] = {}
        hooks: Any = self.connects[-1].get("hooks") or {}
        for matcher in hooks.get(event, []):
            if re.fullmatch(matcher.matcher or ".*", payload["tool_name"]) is None:
                continue
            for hook in matcher.hooks:
                output = await hook({"hook_event_name": event, **payload}, call_id, {})
                merged |= output.get("hookSpecificOutput", {})
        return merged

    async def _call_server(self, server: str, tool: str, args: dict[str, Any]) -> Any:
        from mcp import ClientSession, StdioServerParameters
        from mcp.client.stdio import stdio_client

        servers: Any = self.connects[-1]["mcp_servers"]
        entry = servers[server]
        params = StdioServerParameters(
            command=entry["command"], args=entry["args"], env=entry.get("env")
        )
        async with stdio_client(params) as (read, write), ClientSession(read, write) as session:
            await session.initialize()
            return await session.call_tool(tool, args)


def _block_text(content: Any) -> str:
    return "\n".join(
        str(block.get("text", ""))
        if isinstance(block, Mapping)
        else str(getattr(block, "text", ""))
        for block in content
    )


def _output_text(value: object) -> str:
    if isinstance(value, str):
        return value
    if isinstance(value, list):
        return _block_text(value)
    return json.dumps(value, ensure_ascii=False)
