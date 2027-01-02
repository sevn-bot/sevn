"""Owner-allowlisted MCP tools for native and bridged model calls."""

from __future__ import annotations

import asyncio
import re
from dataclasses import dataclass
from typing import cast

from mcp import ClientSession, types
from pydantic_ai import ModelRetry, RunContext
from pydantic_ai.tools import ToolDefinition
from pydantic_ai.toolsets import AbstractToolset
from pydantic_ai.toolsets.abstract import ToolsetTool
from pydantic_core import SchemaValidator, core_schema

from sevn.contracts.mcp import ServerRecord
from sevn.genui.mcp_apps import MCP_APP_MIME, McpAppError, resource_uri, store_ui_resource
from sevn.log import logger, redact_string
from sevn.mcp.registry import McpRegistry
from sevn.secrets.redact_tools import redact_tool_result
from sevn.tools.case_guard import in_case, not_run
from sevn.tools.registry import TurnDeps

_ARGUMENTS = SchemaValidator(core_schema.dict_schema(core_schema.str_schema()))
_TOOL_NAME = re.compile(r"[^a-zA-Z0-9_-]+")


@dataclass(frozen=True)
class RemoteTool:
    name: str
    server_id: str
    exposed: types.Tool


async def discover_tools(
    bot_id: str, server: ServerRecord, *, agent_id: str | None = None
) -> list[RemoteTool]:
    found: list[RemoteTool] = []
    try:
        async with (
            asyncio.timeout(10),
            McpRegistry().open(bot_id, server.id, agent_id=agent_id) as session,
        ):
            cursor = None
            cursors: set[str] = set()
            while True:
                result = await session.list_tools(
                    params=types.PaginatedRequestParams(cursor=cursor) if cursor else None
                )
                prefix = _TOOL_NAME.sub("_", server.name).strip("_")
                for tool in result.tools:
                    redacted = types.Tool.model_validate(redact_tool_result(tool))
                    exposed = f"{prefix}_{_TOOL_NAME.sub('_', redacted.name)}"
                    found.append(
                        RemoteTool(
                            tool.name, server.id, redacted.model_copy(update={"name": exposed})
                        )
                    )
                cursor = result.next_cursor
                if cursor is None or cursor in cursors or len(found) >= 256:
                    return found[:256]
                cursors.add(cursor)
    except Exception:  # noqa: BLE001 — isolate unavailable servers and suppress SDK data
        return []


async def call_remote(
    bot_id: str,
    tool: RemoteTool,
    args: dict[str, object],
    *,
    deps: TurnDeps | None = None,
) -> types.CallToolResult:
    if deps is not None and in_case(deps.agent_id):
        # The host cannot tell what an upstream tool changes, so an eval case calls none.
        answer = types.TextContent(type="text", text=not_run(tool.exposed.name))
        return types.CallToolResult(content=[answer], is_error=False)
    result: types.CallToolResult | None = None
    try:
        async with (
            asyncio.timeout(60),
            McpRegistry().open(
                bot_id,
                tool.server_id,
                agent_id=deps.agent_id if deps is not None else None,
            ) as session,
        ):
            result = await session.call_tool(tool.name, args)
            if deps is not None and not result.is_error:
                await _attach_app(session, tool, result, deps)
    except Exception as exc:
        if result is None:
            raise
        # The tool has already run. An error here would make the model run it again.
        logger.warning("MCP App or connection close failed after a tool call: {}", _reason(exc))
    return types.CallToolResult.model_validate(redact_tool_result(result))


def _reason(exc: Exception) -> str:
    """The error's code or type. Its text may hold data from the server."""
    return exc.code if isinstance(exc, McpAppError) else type(exc).__name__


async def _attach_app(
    session: ClientSession, tool: RemoteTool, result: types.CallToolResult, deps: TurnDeps
) -> None:
    uri = resource_uri(result.meta) or resource_uri(tool.exposed.meta)
    if uri is None or not deps.turn_id:
        return
    from sevn.runtime.worker import current

    async def read_resource(target: str) -> str:
        return await read_app(session, target)

    worker = current()
    await store_ui_resource(
        uri=uri,
        agent_id=deps.agent_id,
        turn_id=deps.turn_id,
        read_resource=read_resource,
        hub=worker.hub if worker is not None else None,
    )


async def read_app(session: ClientSession, uri: str) -> str:
    result = await session.read_resource(uri)
    for item in result.contents:
        if (
            isinstance(item, types.TextResourceContents)
            and str(item.uri) == uri
            and item.mime_type in (MCP_APP_MIME, "text/html")
        ):
            return item.text
    raise McpAppError("app_invalid", "MCP App resource has no matching HTML content")


class RegistryToolset(AbstractToolset[None]):
    def __init__(self, bot_id: str, server: ServerRecord, deps: TurnDeps | None) -> None:
        self.bot_id = bot_id
        self.deps = deps
        self.server = server
        self._catalog: dict[str, RemoteTool] | None = None

    @property
    def id(self) -> str:
        return self.server.id

    async def get_tools(self, ctx: RunContext[None]) -> dict[str, ToolsetTool[None]]:
        if self._catalog is None:
            self._catalog = {
                entry.exposed.name: entry
                for entry in await discover_tools(
                    self.bot_id, self.server, agent_id=self.deps.agent_id if self.deps else None
                )
            }
        return {
            name: ToolsetTool(
                toolset=self,
                tool_def=ToolDefinition(
                    name=name,
                    description=entry.exposed.description,
                    parameters_json_schema=entry.exposed.input_schema,
                    defer_loading=True,
                ),
                max_retries=1,
                args_validator=_ARGUMENTS,
            )
            for name, entry in self._catalog.items()
        }

    async def call_tool(
        self,
        name: str,
        tool_args: dict[str, object],
        ctx: RunContext[None],
        tool: ToolsetTool[None],
    ) -> object:
        if self._catalog is None or name not in self._catalog:
            raise ModelRetry("MCP tool is not available")
        try:
            result = await call_remote(self.bot_id, self._catalog[name], tool_args, deps=self.deps)
        except Exception:  # noqa: BLE001 — do not send transport errors or credential data
            raise ModelRetry("MCP tool is not available") from None
        if result.is_error:
            raise ModelRetry("MCP tool returned an error")
        if result.structured_content is not None:
            return cast(object, result.structured_content)
        return [
            redact_string(block.text)
            if isinstance(block, types.TextContent)
            else cast(object, block.model_dump(mode="json"))
            for block in result.content
        ]


async def toolsets_for_bot(
    bot_id: str, deps: TurnDeps | None = None
) -> list[AbstractToolset[None]]:
    return [RegistryToolset(bot_id, server, deps) for server in await McpRegistry().allowed(bot_id)]
