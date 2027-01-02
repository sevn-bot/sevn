"""Resolve scoped secret handles using only authenticated runtime context."""

from __future__ import annotations

import asyncio
import re
from datetime import datetime
from typing import Literal

from pydantic import BaseModel, ConfigDict
from sqlalchemy import Select, delete, select
from sqlalchemy.ext.asyncio import AsyncSession

from sevn.config import Settings
from sevn.contracts.errors import ProtocolError
from sevn.domain.session import open_session
from sevn.paths import Paths
from sevn.secrets.backends import SecretBackend, open_backend
from sevn.secrets.errors import SecretBackendReadOnly, SecretNotFound, SecretsUnavailable
from sevn.store.models import Agent, SecretRef, SecretRequest

SecretScope = Literal["host", "bot", "agent"]
SecretKind = Literal["api_key", "token", "password", "otp", "oauth"]
NAME_PATTERN = r"^[A-Za-z0-9][A-Za-z0-9_.-]*(?:/[A-Za-z0-9][A-Za-z0-9_.-]*)*$"
_name = re.compile(NAME_PATTERN)


class SecretMetadata(BaseModel):
    model_config = ConfigDict(extra="forbid")

    name: str
    scope: SecretScope
    owner_id: str
    kind: SecretKind
    used_by: list[str]
    last_used_at: datetime | None


def owner_for(scope: SecretScope, *, bot_id: str | None, agent_id: str | None) -> str:
    owner = {"host": "host", "bot": bot_id, "agent": agent_id}[scope]
    if not owner:
        raise ProtocolError("forbidden", "secret scope is unavailable")
    return owner


def handle(scope: SecretScope, name: str) -> str:
    return f"secret://{scope}/{name}"


def scoped_key(scope: str, owner: str, name: str) -> str:
    return f"{scope}/{owner}/{name}"


def parse_handle(reference: str) -> tuple[SecretScope, str]:
    prefix, _, path = reference.partition("://")
    scope, _, name = path.partition("/")
    if prefix != "secret" or scope not in ("host", "bot", "agent") or not _name.fullmatch(name):
        raise ProtocolError("invalid_params", "invalid secret reference")
    match scope:
        case "host":
            return "host", name
        case "bot":
            return "bot", name
        case _:
            return "agent", name


def backend() -> SecretBackend:
    return open_backend(Settings.load(), Paths.from_env())


async def find_ref(session: AsyncSession, scope: str, owner: str, name: str) -> SecretRef | None:
    return await session.scalar(
        select(SecretRef).where(
            SecretRef.scope == scope,
            SecretRef.owner_id == owner,
            SecretRef.name == name,
        )
    )


async def metadata() -> list[SecretMetadata]:
    async with open_session() as session:
        rows = await session.scalars(select(SecretRef).order_by(SecretRef.name, SecretRef.scope))
        return [SecretMetadata.model_validate(row, from_attributes=True) for row in rows]


def delete_backend(store: SecretBackend, key: str) -> None:
    try:
        store.delete(key)
    except SecretNotFound:
        pass
    except SecretBackendReadOnly:
        raise SecretsUnavailable("secret backend is read-only") from None


async def remove_agent_refs(session: AsyncSession, agent_id: str) -> None:
    await _remove_owned(session, "agent", [agent_id])


async def remove_bot_refs(session: AsyncSession, bot_id: str) -> None:
    """Delete the secrets of a bot and of its agents. Call it before the rows are deleted."""
    await _remove_owned(session, "bot", [bot_id])
    await _remove_owned(session, "agent", select(Agent.id).where(Agent.bot_id == bot_id))


async def _remove_owned(
    session: AsyncSession, scope: SecretScope, owners: list[str] | Select[str]
) -> None:
    # A rotation prompt names no agent, so nothing cascades to it. Answering it
    # later would store a secret for an owner that is gone.
    await session.execute(
        delete(SecretRequest).where(
            SecretRequest.scope == scope,
            SecretRequest.owner_id.in_(owners),
            SecretRequest.agent_id.is_(None),
        )
    )
    rows = list(
        await session.scalars(
            select(SecretRef).where(SecretRef.scope == scope, SecretRef.owner_id.in_(owners))
        )
    )
    if not rows:
        return
    store = await asyncio.to_thread(backend)
    for row in rows:
        await asyncio.to_thread(delete_backend, store, row.store_key)
        await session.delete(row)
