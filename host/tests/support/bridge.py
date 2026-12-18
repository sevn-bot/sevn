"""The sevn MCP bridge as a Codex or ACP agent reaches it (plan 0060 W4.R)."""

from __future__ import annotations

import json
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from dataclasses import dataclass
from typing import Any

from support.computer import ComputerHost


@dataclass
class BridgeClient:
    """One authenticated MCP session on the bridge of the host's running turn."""

    session: Any

    async def names(self) -> set[str]:
        return {tool.name for tool in (await self.session.list_tools()).tools}

    async def call(self, tool: str, args: dict[str, Any] | None = None) -> tuple[bool, Any]:
        """``(is_error, value)``; the value is parsed where the bridge sent JSON."""
        result = await self.session.call_tool(tool, args or {})
        text = result.content[0].text
        try:
            return bool(result.is_error), json.loads(text)
        except ValueError:
            return bool(result.is_error), text


@asynccontextmanager
async def bridge_client(host: ComputerHost) -> AsyncIterator[BridgeClient]:
    import httpx2
    from mcp import ClientSession
    from mcp.client.streamable_http import streamable_http_client
    from sevn.mcp_bridge.server import open_bridge
    from sevn.tools.registry import TurnDeps

    deps = TurnDeps(bot_id=host.bot.id, agent_id=host.agent.id, turn_id=host.turn_id)
    async with open_bridge(deps) as bridge:
        headers = {"Authorization": f"Bearer {bridge.bearer}"}
        async with (
            httpx2.AsyncClient(headers=headers, timeout=60) as http,
            streamable_http_client(bridge.url, http_client=http) as (read, write),
            ClientSession(read, write) as session,
        ):
            await session.initialize()
            yield BridgeClient(session)
