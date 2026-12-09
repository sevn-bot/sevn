"""Expand secret references only at trusted runtime and MCP boundaries."""

from __future__ import annotations

import asyncio
from collections.abc import Mapping

from sqlalchemy import text

from sevn.contracts.errors import ProtocolError
from sevn.domain.session import open_session
from sevn.secrets.errors import SecretNotFound
from sevn.secrets.refs import backend, find_ref, owner_for, parse_handle
from sevn.store.db import utcnow


async def resolve_env(
    values: Mapping[str, str],
    *,
    bot_id: str | None,
    agent_id: str | None,
) -> dict[str, str]:
    """Resolve scoped references for a subprocess environment."""
    return await _resolve_mapping(values, bot_id=bot_id, agent_id=agent_id)


async def resolve_headers(
    values: Mapping[str, str],
    *,
    bot_id: str | None,
    agent_id: str | None,
) -> dict[str, str]:
    """Resolve scoped references for authenticated MCP requests."""
    return await _resolve_mapping(values, bot_id=bot_id, agent_id=agent_id)


async def _resolve_mapping(
    values: Mapping[str, str],
    *,
    bot_id: str | None,
    agent_id: str | None,
) -> dict[str, str]:
    return {
        key: await resolve_ref(value, bot_id=bot_id, agent_id=agent_id)
        if value.startswith(("secret://", "otp://"))
        else value
        for key, value in values.items()
    }


async def resolve_ref(reference: str, *, bot_id: str | None, agent_id: str | None) -> str:
    if reference.startswith("otp://"):
        from sevn.secrets.requests import consume_otp

        return consume_otp(reference.removeprefix("otp://"), agent_id=agent_id)
    scope, name = parse_handle(reference)
    owner = owner_for(scope, bot_id=bot_id, agent_id=agent_id)
    async with open_session() as session:
        await session.execute(text("BEGIN IMMEDIATE"))
        row = await find_ref(session, scope, owner, name)
        if row is None:
            raise ProtocolError("not_found", "secret not found")
        try:
            value = await asyncio.to_thread(lambda: backend().get(row.store_key))
        except SecretNotFound:
            raise ProtocolError("not_found", "secret not found") from None
        if bot_id is not None and bot_id not in row.used_by:
            row.used_by = [*row.used_by, bot_id]
        row.last_used_at = utcnow()
        await session.commit()
    return value
