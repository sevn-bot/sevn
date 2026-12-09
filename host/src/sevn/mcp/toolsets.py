"""Owner-allowlisted MCP tools for native and bridged model calls."""

from __future__ import annotations

import asyncio
import re
from dataclasses import dataclass
from typing import cast

from mcp import types
from pydantic_ai import ModelRetry, RunContext
from pydantic_ai.tools import ToolDefinition
from pydantic_ai.toolsets import AbstractToolset
from pydantic_ai.toolsets.abstract import ToolsetTool
from pydantic_core import SchemaValidator, core_schema

from sevn.contracts.mcp import ServerRecord
from sevn.log import redact_string
from sevn.mcp.registry import McpRegistry
from sevn.secrets.redact_tools import redact_tool_result

_ARGUMENTS = SchemaValidator(core_schema.dict_schema(core_schema.str_schema()))
_TOOL_NAME = re.compile(r"[^a-zA-Z0-9_-]+")


@dataclass(frozen=True)
class RemoteTool:
    name: str
    server_id: str
    exposed: types.Tool


async def discover_tools(bot_id: str, server: ServerRecord) -> list[RemoteTool]:
    found: list[RemoteTool] = []
    try:
        async with asyncio.timeout(10), McpRegistry().open(bot_id, server.id) as session:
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
    bot_id: str, tool: RemoteTool, args: dict[str, object]
) -> types.CallToolResult:
    async with asyncio.timeout(60), McpRegistry().open(bot_id, tool.server_id) as session:
        result = await session.call_tool(tool.name, args)
        return types.CallToolResult.model_validate(redact_tool_result(result))


class RegistryToolset(AbstractToolset[None]):
    def __init__(self, bot_id: str, server: ServerRecord) -> None:
        self.bot_id = bot_id
        self.server = server
        self._catalog: dict[str, RemoteTool] | None = None

    @property
    def id(self) -> str:
        return self.server.id

    async def get_tools(self, ctx: RunContext[None]) -> dict[str, ToolsetTool[None]]:
        if self._catalog is None:
            self._catalog = {
                entry.exposed.name: entry
                for entry in await discover_tools(self.bot_id, self.server)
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
            result = await call_remote(self.bot_id, self._catalog[name], tool_args)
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


async def toolsets_for_bot(bot_id: str) -> list[AbstractToolset[None]]:
    return [RegistryToolset(bot_id, server) for server in await McpRegistry().allowed(bot_id)]
