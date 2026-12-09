"""Persist configuration and resolve credentials at the MCP session boundary."""

from __future__ import annotations

import asyncio
import os
from collections.abc import AsyncGenerator, Mapping
from contextlib import asynccontextmanager
from urllib.parse import urlsplit

import httpx
import httpx2
from mcp import ClientSession, StdioServerParameters
from mcp.client.stdio import stdio_client
from mcp.client.streamable_http import streamable_http_client
from pydantic import ValidationError
from sqlalchemy import select
from sqlalchemy.dialects.sqlite import insert
from sqlalchemy.exc import IntegrityError

from sevn.config import Settings
from sevn.contracts.errors import ProtocolError
from sevn.contracts.mcp import ServerConfig, ServerRecord
from sevn.domain.ids import new_id
from sevn.domain.session import open_session
from sevn.paths import Paths
from sevn.secrets.backends import open_backend
from sevn.secrets.inject import resolve_ref
from sevn.secrets.registry import register
from sevn.store.db import utcnow
from sevn.store.models import Bot, BotMcpServer, McpServer


def _record(row: McpServer, *, allowed: bool = False) -> ServerRecord:
    return ServerRecord.model_validate(row).model_copy(
        update={"allowed": allowed, "signed_in": bool(row.oauth_refs)}
    )


def validate_server(config: ServerConfig) -> None:
    if config.transport == "stdio":
        if not config.command or config.url or config.header_refs or config.auth == "oauth":
            raise ProtocolError("invalid_params", "invalid stdio server configuration")
    else:
        if not config.url or config.command or config.args or config.env_refs:
            raise ProtocolError("invalid_params", "invalid HTTP server configuration")
        valid_endpoint(config.url)
    refs = {**config.env_refs, **config.header_refs}
    if refs and config.auth != "secret_refs":
        raise ProtocolError("invalid_params", "server references require secret_refs auth")
    if any(
        not name or not ref.startswith("secret://") or len(ref) == 9 for name, ref in refs.items()
    ):
        raise ProtocolError("invalid_params", "credentials must be secret references")


def valid_endpoint(url: str) -> None:
    try:
        split = urlsplit(url)
        host = split.hostname
    except ValueError:
        raise ProtocolError("invalid_params", "invalid MCP endpoint") from None
    loopback = host in {"127.0.0.1", "::1", "localhost"}
    if (
        not host
        or split.username
        or split.password
        or split.fragment
        or (split.scheme != "https" and not (loopback and split.scheme == "http"))
    ):
        raise ProtocolError("invalid_params", "MCP endpoints require HTTPS or local HTTP")


async def resolve_refs(
    refs: Mapping[str, str], *, bot_id: str | None = None, agent_id: str | None = None
) -> dict[str, str]:
    scoped = {
        key: ref
        for key, ref in refs.items()
        if ref.startswith(("secret://host/", "secret://bot/", "secret://agent/"))
    }

    def load() -> dict[str, str]:
        backend = open_backend(Settings.load(), Paths.from_env())
        values: dict[str, str] = {}
        for key, ref in refs.items():
            if key in scoped:
                continue
            name = ref.removeprefix("secret://")
            value = backend.get(name)
            register(name, value)
            values[key] = value
        return values

    if not refs:
        return {}
    legacy = await asyncio.to_thread(load)
    return legacy | {
        key: await resolve_ref(ref, bot_id=bot_id, agent_id=agent_id) for key, ref in scoped.items()
    }


def oauth_http_client() -> httpx.AsyncClient:
    return httpx.AsyncClient(follow_redirects=False, trust_env=False, timeout=15)


class McpRegistry:
    async def get(self, server_id: str) -> ServerRecord:
        async with open_session() as session:
            row = await session.get(McpServer, server_id)
            if row is None:
                raise ProtocolError("not_found", "MCP server not found")
            return _record(row)

    async def list(self, bot_id: str | None = None) -> list[ServerRecord]:
        async with open_session() as session:
            servers = await session.scalars(select(McpServer).order_by(McpServer.name))
            allows: set[str] = (
                set(
                    await session.scalars(
                        select(BotMcpServer.server_id).where(
                            BotMcpServer.bot_id == bot_id, BotMcpServer.enabled.is_(True)
                        )
                    )
                )
                if bot_id is not None
                else set()
            )
            return [_record(server, allowed=server.id in allows) for server in servers]

    async def add(self, config: ServerConfig) -> ServerRecord:
        validate_server(config)
        server = McpServer(id=new_id("mcp_"), created_at=utcnow(), **config.model_dump())
        async with open_session() as session:
            session.add(server)
            try:
                await session.commit()
            except IntegrityError:
                raise ProtocolError("invalid_params", "MCP server name already exists") from None
            return _record(server)

    async def update(self, server_id: str, changes: Mapping[str, object]) -> ServerRecord:
        async with open_session() as session:
            server = await session.get(McpServer, server_id)
            if server is None:
                raise ProtocolError("not_found", "MCP server not found")
            current = ServerConfig.model_validate(
                _record(server).model_dump(include=set(ServerConfig.model_fields))
            )
            try:
                desired = ServerConfig.model_validate(current.model_dump() | dict(changes))
            except ValidationError:
                raise ProtocolError("invalid_params", "invalid MCP server configuration") from None
            validate_server(desired)
            if desired.auth != current.auth or desired.url != current.url:
                server.oauth_refs = None
            for key, value in desired.model_dump().items():
                setattr(server, key, value)
            try:
                await session.commit()
            except IntegrityError:
                raise ProtocolError("invalid_params", "MCP server name already exists") from None
            return _record(server)

    async def remove(self, server_id: str) -> None:
        async with open_session() as session:
            server = await session.get(McpServer, server_id)
            if server is None:
                raise ProtocolError("not_found", "MCP server not found")
            await session.delete(server)
            await session.commit()

    async def set_allowed(self, bot_id: str, server_id: str, enabled: bool) -> None:
        async with open_session() as session:
            if await session.get(Bot, bot_id) is None:
                raise ProtocolError("not_found", "bot not found")
            if await session.get(McpServer, server_id) is None:
                raise ProtocolError("not_found", "MCP server not found")
            statement = insert(BotMcpServer).values(
                bot_id=bot_id, server_id=server_id, enabled=enabled
            )
            await session.execute(
                statement.on_conflict_do_update(
                    index_elements=[BotMcpServer.bot_id, BotMcpServer.server_id],
                    set_={"enabled": enabled},
                )
            )
            await session.commit()

    async def allowed(self, bot_id: str) -> list[ServerRecord]:
        async with open_session() as session:
            rows = await session.scalars(
                select(McpServer)
                .join(BotMcpServer)
                .where(
                    BotMcpServer.bot_id == bot_id,
                    BotMcpServer.enabled.is_(True),
                    McpServer.enabled.is_(True),
                )
                .order_by(McpServer.name)
            )
            return [_record(row, allowed=True) for row in rows]

    async def cli_config(self, bot_id: str) -> dict[str, ServerRecord]:
        """Return permitted upstreams for the host bridge, without resolving credentials."""
        return {server.name: server for server in await self.allowed(bot_id)}

    async def _http_headers(
        self, server: ServerRecord, *, bot_id: str | None = None, agent_id: str | None = None
    ) -> dict[str, str]:
        headers = await resolve_refs(server.header_refs, bot_id=bot_id, agent_id=agent_id)
        if server.auth == "oauth":
            from sevn.mcp.oauth import access_token

            headers["Authorization"] = f"Bearer {await access_token(server)}"
        return headers

    @asynccontextmanager
    async def open(
        self, bot_id: str | None, server_id: str, *, agent_id: str | None = None
    ) -> AsyncGenerator[ClientSession]:
        if bot_id is None:
            server = await self.get(server_id)
        else:
            server = next((row for row in await self.allowed(bot_id) if row.id == server_id), None)
        if server is None or not server.enabled:
            raise ProtocolError("forbidden", "MCP server is unavailable")
        async with self.connect(server, bot_id=bot_id, agent_id=agent_id) as session:
            yield session

    @asynccontextmanager
    async def connect(
        self, server: ServerRecord, *, bot_id: str | None = None, agent_id: str | None = None
    ) -> AsyncGenerator[ClientSession]:
        if server.command is not None:
            params = StdioServerParameters(
                command=server.command,
                args=server.args,
                env=await resolve_refs(server.env_refs, bot_id=bot_id, agent_id=agent_id),
            )
            with await asyncio.to_thread(open, os.devnull, "w", encoding="utf-8") as devnull:
                async with stdio_client(params, errlog=devnull) as (read, write):
                    async with ClientSession(read, write) as session:
                        await session.initialize()
                        yield session
            return
        if server.url is None:
            raise ProtocolError("invalid_params", "MCP server has no endpoint")
        headers = await self._http_headers(server, bot_id=bot_id, agent_id=agent_id)
        async with (
            httpx2.AsyncClient(headers=headers, trust_env=False) as http,
            streamable_http_client(server.url, http_client=http) as (read, write),
            ClientSession(read, write) as session,
        ):
            await session.initialize()
            yield session
