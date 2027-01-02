"""Share caller-bound sevn tools through HTTP and Claude's in-process transport."""

from __future__ import annotations

import asyncio
import base64
import inspect
import json
import socket
from collections.abc import AsyncGenerator, Callable
from contextlib import asynccontextmanager, contextmanager
from dataclasses import dataclass, field
from typing import cast

import uvicorn
from claude_agent_sdk.types import McpSdkServerConfig
from mcp import types
from mcp.server.context import ServerRequestContext
from mcp.server.lowlevel import Server
from pydantic_ai import Tool
from pydantic_ai.messages import BinaryContent

from sevn.computer.bridge import bridged_tools, call_bridged, is_computer_tool
from sevn.contracts.errors import ProtocolError
from sevn.domain.agents import AgentService
from sevn.domain.bots import BotRecord, BotService
from sevn.domain.errors import DomainError
from sevn.log import redact_string
from sevn.mcp.registry import McpRegistry
from sevn.mcp.toolsets import RemoteTool, call_remote, discover_tools
from sevn.mcp_bridge.auth import SessionBearer
from sevn.secrets.redact_tools import redact_tool_result
from sevn.tools.registry import TurnDeps, register_feature_tools, tool_functions, toolsets_for


@dataclass(frozen=True)
class BoundBridge:
    url: str
    bearer: str = field(repr=False)


class _BridgeListener(uvicorn.Server):
    @contextmanager
    def capture_signals(self):
        yield


def _result(value: object, *, error: bool = False) -> types.CallToolResult:
    if isinstance(value, BinaryContent):
        return types.CallToolResult(
            content=[
                types.ImageContent(
                    type="image",
                    data=base64.b64encode(value.data).decode("ascii"),
                    mime_type=value.media_type,
                )
            ],
            is_error=error,
        )
    redacted = redact_tool_result(value)
    text = (
        redacted
        if isinstance(redacted, str)
        else json.dumps(redacted, ensure_ascii=False, default=lambda item: redact_string(str(item)))
    )
    return types.CallToolResult(content=[types.TextContent(type="text", text=text)], is_error=error)


def _computer_result(content: list[object], *, error: bool) -> types.CallToolResult:
    """A computer action's value as text, then its images. Both are already redacted."""
    value, *images = content
    result = _result(value, error=error)
    blocks = [block for block in images if isinstance(block, types.ImageContent)]
    return types.CallToolResult(content=[*result.content, *blocks], is_error=error)


def server_for(
    bot: BotRecord, current: Callable[[], TurnDeps], *, computer: bool = True
) -> Server[object]:
    """The sevn tools for one bot. ``computer=False`` leaves the driver's tools out."""
    register_feature_tools()
    remote: dict[str, RemoteTool] = {}

    async def live_bot() -> BotRecord:
        try:
            return await BotService().get(bot.id)
        except DomainError:
            return bot

    async def tools() -> dict[str, Tool[None]]:
        deps = current()
        current_bot = await live_bot()
        return {
            name: Tool(fn, name=name, takes_ctx=False)
            for item in toolsets_for(current_bot)
            if item.name != "core"
            for name, fn in tool_functions(item.factory(deps))
            if name not in item.contextual
        }

    async def list_tools(
        _ctx: ServerRequestContext[object], _params: types.PaginatedRequestParams | None
    ) -> types.ListToolsResult:
        offered_tools = await tools()
        local = [
            types.Tool(
                name=name,
                description=tool.description,
                input_schema=tool.function_schema.json_schema,
            )
            for name, tool in offered_tools.items()
        ]
        if computer:
            local += await bridged_tools(current())
        names = {tool.name for tool in local}
        offered: dict[str, RemoteTool] = {}
        for entry in (await McpRegistry().cli_config(bot.id)).values():
            for item in await discover_tools(bot.id, entry, agent_id=current().agent_id):
                if item.exposed.name not in names:
                    offered.setdefault(item.exposed.name, item)
        remote.clear()
        remote.update(offered)
        return types.ListToolsResult(tools=[*local, *(item.exposed for item in offered.values())])

    async def call_tool(
        _ctx: ServerRequestContext[object], params: types.CallToolRequestParams
    ) -> types.CallToolResult:
        selected = (await tools()).get(params.name)
        if selected is None:
            remote_tool = remote.get(params.name)
            if remote_tool is not None:
                try:
                    return await call_remote(
                        bot.id, remote_tool, params.arguments or {}, deps=current()
                    )
                except Exception:  # noqa: BLE001 — no upstream credential data crosses the bridge
                    return _result("MCP tool is not available", error=True)
            if computer and is_computer_tool(params.name):
                content, failed = await call_bridged(current(), params.name, params.arguments or {})
                return _computer_result(content, error=failed)
            return _result("Unknown sevn tool", error=True)
        try:
            arguments = cast(
                "dict[str, object]",
                selected.function_schema.validator.validate_python(params.arguments or {}),
            )
            fn = cast("Callable[..., object]", selected.function)
            value: object = (
                await fn(**arguments)
                if inspect.iscoroutinefunction(fn)
                else await asyncio.to_thread(fn, **arguments)
            )
        except Exception as exc:  # noqa: BLE001 — no unsanitized trace over the wire
            return _result(str(exc), error=True)
        return _result(value)

    return Server("sevn", on_list_tools=list_tools, on_call_tool=call_tool)


def sdk_bridge(bot: BotRecord, current: Callable[[], TurnDeps]) -> McpSdkServerConfig:
    """Claude's copy. Claude reaches the driver through its own, gated entry instead."""
    return {"type": "sdk", "name": "sevn", "instance": server_for(bot, current, computer=False)}


@asynccontextmanager
async def open_bridge(
    deps: TurnDeps, *, current: Callable[[], TurnDeps] | None = None
) -> AsyncGenerator[BoundBridge]:
    agent = await AgentService().get(deps.agent_id)
    if agent.bot_id != deps.bot_id:
        raise ProtocolError("forbidden", "MCP bridge requires the calling bot and agent")
    bot = await BotService().get(deps.bot_id)
    bearer = SessionBearer()
    app = server_for(bot, current if current is not None else lambda: deps).streamable_http_app(
        host="127.0.0.1", json_response=True, stateless_http=True
    )
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as listener:
        listener.bind(("127.0.0.1", 0))
        port = listener.getsockname()[1]
        server = _BridgeListener(
            uvicorn.Config(
                bearer.guard(app),
                host="127.0.0.1",
                port=port,
                log_config=None,
                access_log=False,
                proxy_headers=False,
                timeout_graceful_shutdown=2,
            )
        )
        task = asyncio.create_task(server.serve(sockets=[listener]))
        try:
            async with asyncio.timeout(5):
                while not server.started:
                    if task.done():
                        await task
                        raise RuntimeError("MCP bridge did not start")
                    await asyncio.sleep(0.01)
            yield BoundBridge(url=f"http://127.0.0.1:{port}/mcp", bearer=bearer.value)
        finally:
            bearer.close()
            server.should_exit = True
            await task
