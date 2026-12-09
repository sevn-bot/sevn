"""Wait for a secret submission without passing its value to an agent."""

from __future__ import annotations

import asyncio
import time
from collections import deque
from dataclasses import dataclass
from typing import cast
from urllib.parse import urlsplit
from weakref import WeakKeyDictionary

from pydantic import BaseModel, ConfigDict, Field
from sqlalchemy import select, text
from sqlalchemy.ext.asyncio import AsyncSession

from sevn.contracts.errors import JsonObject, ProtocolError
from sevn.domain.agents import apply_lifecycle
from sevn.domain.ids import new_id
from sevn.domain.session import open_session
from sevn.genui.errors import SurfaceError
from sevn.genui.surfaces import stage_surface
from sevn.protocol.hub import Hub
from sevn.runtime.turn_store import pending_event
from sevn.secrets.backends import SecretBackend
from sevn.secrets.errors import SecretBackendReadOnly, SecretNotFound, SecretsUnavailable
from sevn.secrets.refs import (
    NAME_PATTERN,
    SecretKind,
    SecretScope,
    backend,
    delete_backend,
    find_ref,
    handle,
    owner_for,
    scoped_key,
)
from sevn.secrets.registry import register
from sevn.store.db import utcnow
from sevn.store.models import Agent, Event, PendingRequest, SecretRef, SecretRequest, Turn


class SecretPrompt(BaseModel):
    model_config = ConfigDict(extra="forbid")

    name: str = Field(max_length=180, pattern=NAME_PATTERN)
    label: str = Field(min_length=1, max_length=160)
    help: str | None = Field(default=None, max_length=500)
    help_url: str | None = Field(default=None, max_length=500)
    kind: SecretKind = "api_key"
    scope: SecretScope = "host"


class Receipt(BaseModel):
    model_config = ConfigDict(extra="forbid")

    request_id: str
    name: str
    status: str


@dataclass(frozen=True, slots=True)
class _Otp:
    agent_id: str
    value: str
    expires: float


_waiters: dict[str, asyncio.Future[str]] = {}
_otps: dict[str, _Otp] = {}
_attempts: WeakKeyDictionary[Hub, dict[str, deque[float]]] = WeakKeyDictionary()


def consume_otp(request_id: str, *, agent_id: str | None) -> str:
    now = time.monotonic()
    entry = _otps.get(request_id)
    if entry is None or entry.expires <= now or entry.agent_id != agent_id:
        raise ProtocolError("not_found", "one-time secret not found")
    return _otps.pop(request_id).value


def _limit(hub: Hub, owner: str) -> None:
    attempts = _attempts.setdefault(hub, {}).setdefault(owner, deque())
    now = time.monotonic()
    while attempts and attempts[0] <= now - 60:
        attempts.popleft()
    if len(attempts) >= 10:
        raise ProtocolError("rate_limited", "at most 10 secret submissions per minute")
    attempts.append(now)


def _validated_link(raw: str | None) -> str | None:
    if raw is None:
        return None
    try:
        url = urlsplit(raw)
        if url.scheme == "https" and url.hostname and url.username is None and url.password is None:
            return raw
    except ValueError:
        pass
    raise ProtocolError("invalid_params", "help_url must be an HTTPS provider page")


def _new_request(
    prompt: SecretPrompt,
    owner_id: str,
    *,
    agent_id: str | None = None,
    turn_id: str | None = None,
) -> SecretRequest:
    return SecretRequest(
        id=new_id("sr_"),
        name=prompt.name,
        label=prompt.label,
        help=prompt.help,
        help_url=_validated_link(prompt.help_url),
        kind=prompt.kind,
        scope=prompt.scope,
        owner_id=owner_id,
        agent_id=agent_id,
        turn_id=turn_id,
        status="pending",
        submit_op_id=None,
        created_at=utcnow(),
    )


def _messages(row: SecretRequest, *, start: bool) -> list[JsonObject]:
    component: JsonObject = {
        "id": "root",
        "component": "sevn.SecretField",
        "requestId": row.id,
        "name": row.name,
        "label": row.label,
        "status": row.status,
        "kind": row.kind,
        "scope": row.scope,
        "ownerId": row.owner_id,
    }
    if row.help:
        component["help"] = row.help
    if row.help_url:
        component["link"] = row.help_url
    messages: list[JsonObject] = []
    if start:
        messages.append(
            {
                "version": "v0.9",
                "createSurface": {
                    "surfaceId": row.id,
                    "catalogId": "https://sevn.bot/a2ui/catalog.json",
                },
            }
        )
    messages.append(
        {
            "version": "v0.9",
            "updateComponents": {
                "surfaceId": row.id,
                "components": [component],
            },
        }
    )
    return messages


async def request_secret(
    prompt: SecretPrompt,
    *,
    bot_id: str,
    agent_id: str,
    turn_id: str,
    hub: Hub | None,
) -> JsonObject:
    owner = owner_for(prompt.scope, bot_id=bot_id, agent_id=agent_id)
    row = _new_request(prompt, owner, agent_id=agent_id, turn_id=turn_id)
    future: asyncio.Future[str] = asyncio.get_running_loop().create_future()
    try:
        async with open_session() as session:
            await session.execute(text("BEGIN IMMEDIATE"))
            agent = await session.get(Agent, agent_id)
            turn = await session.get(Turn, turn_id)
            if agent is None or turn is None or turn.agent_id != agent_id or agent.bot_id != bot_id:
                raise ProtocolError("forbidden", "turn does not belong to this agent")
            now = utcnow()
            pending = PendingRequest(
                id=row.id,
                agent_id=agent_id,
                turn_id=turn_id,
                kind="secret_request",
                tool_call_id=None,
                payload={"name": row.name, "request_id": row.id},
                answer=None,
                status="waiting",
                created_at=now,
                resolved_at=None,
            )
            turn.status = "waiting"
            agent.status = "waiting"
            agent.last_activity_at = now
            apply_lifecycle(agent, "waiting", now)
            event = pending_event(pending)
            session.add_all((row, pending, event))
            _, surface_events = await stage_surface(
                session,
                surface_id=row.id,
                agent_id=agent_id,
                turn_id=turn_id,
                messages=_messages(row, start=True),
            )
            _waiters[row.id] = future
            await session.commit()
        if hub is not None:
            for item in (event, *surface_events):
                await hub.relay(item)
        result = await future
        return {"secret": result, "status": "saved"}
    except (SurfaceError, asyncio.CancelledError):
        await _abandon(row.id)
        raise
    finally:
        _waiters.pop(row.id, None)


async def _abandon(request_id: str) -> None:
    async with open_session() as session:
        row = await session.get(SecretRequest, request_id)
        pending = await session.get(PendingRequest, request_id)
        if row is not None and row.status == "pending":
            row.status = "cancelled"
        if pending is not None and pending.status == "waiting":
            pending.status = "cancelled"
            pending.resolved_at = utcnow()
        await session.commit()


async def begin_rotation(name: str, *, scope: SecretScope, owner_id: str | None) -> Receipt:
    owner = owner_id if owner_id else owner_for(scope, bot_id=None, agent_id=None)
    async with open_session() as session:
        ref = await find_ref(session, scope, owner, name)
        if ref is None and scope != "host":
            raise ProtocolError("not_found", "secret not found")
        kind = cast(SecretKind, ref.kind) if ref is not None else "api_key"
        row = _new_request(SecretPrompt(name=name, label=name, scope=scope, kind=kind), owner)
        session.add(row)
        await session.commit()
        return Receipt(request_id=row.id, name=row.name, status=row.status)


async def submit_secret(
    hub: Hub, *, requester: str, request_id: str, value: str, op_id: str
) -> Receipt:
    async with open_session() as session:
        await session.execute(text("BEGIN IMMEDIATE"))
        used = await session.scalar(
            select(SecretRequest).where(SecretRequest.submit_op_id == op_id)
        )
        if used is not None:
            if used.id != request_id:
                raise ProtocolError("op_mismatch", "op_id does not match the original call")
            return Receipt(request_id=used.id, name=used.name, status=used.status)
        _limit(hub, requester)
        row = await session.get(SecretRequest, request_id)
        if row is None:
            raise ProtocolError("not_found", "secret request not found")
        if row.status != "pending":
            raise ProtocolError("pending_resolved", "secret request is closed")
        if row.agent_id is not None and row.id not in _waiters:
            raise ProtocolError("pending_resolved", "secret request is closed")
        if row.kind == "oauth":
            raise ProtocolError("invalid_params", "open the provider sign-in page for this request")
        row.submit_op_id = op_id
        row.status = "saved"
        now = utcnow()
        if row.agent_id is not None and row.turn_id is not None:
            pending = await session.get(PendingRequest, request_id)
            turn = await session.get(Turn, row.turn_id)
            agent = await session.get(Agent, row.agent_id)
            if (
                pending is None
                or turn is None
                or agent is None
                or agent.status == "archived"
                or turn.status != "waiting"
            ):
                raise ProtocolError("pending_resolved", "secret request is closed")
            pending.status = "resolved"
            pending.answer = {"status": "saved"}
            pending.resolved_at = now
            turn.status = "running"
            agent.status = "running"
            agent.last_activity_at = now
            apply_lifecycle(agent, "running", now)
        receipt = Receipt(request_id=row.id, name=row.name, status=row.status)
        event = Event(
            type="secret.saved", entity=row.id, payload=receipt.model_dump(), created_at=now
        )
        session.add(event)
        surface_events: list[Event] = []
        if row.agent_id is not None and row.turn_id is not None:
            _, surface_events = await stage_surface(
                session,
                surface_id=row.id,
                agent_id=row.agent_id,
                turn_id=row.turn_id,
                messages=_messages(row, start=False),
            )
        await session.flush()
        if row.kind != "otp":
            ref = await find_ref(session, row.scope, row.owner_id, row.name)
            key = scoped_key(row.scope, row.owner_id, row.name)
            if ref is None:
                ref = SecretRef(
                    id=new_id("sec_"),
                    name=row.name,
                    scope=row.scope,
                    owner_id=row.owner_id,
                    kind=row.kind,
                    store_key=key,
                    created_by=requester,
                    used_by=[],
                    last_used_at=None,
                )
                session.add(ref)
            else:
                ref.kind = row.kind
            await session.flush()
            await _store_and_commit(session, key, value)
        else:
            if row.agent_id is None:
                raise ProtocolError("invalid_params", "one-time values require an active agent")
            await session.commit()
    if row.kind == "otp" and row.agent_id is not None:
        register("otp", value)
        _otps[row.id] = _Otp(row.agent_id, value, time.monotonic() + 60)
        asyncio.get_running_loop().call_later(60, _otps.pop, row.id, None)
        reference = f"otp://{row.id}"
    else:
        reference = handle(cast(SecretScope, row.scope), row.name)
    try:
        for item in (event, *surface_events):
            await hub.relay(item)
    finally:
        waiter = _waiters.get(row.id)
        if waiter is not None and not waiter.done():
            waiter.set_result(reference)
    return receipt


async def _store_and_commit(session: AsyncSession, key: str, value: str) -> None:
    store = await asyncio.to_thread(backend)
    previous = await asyncio.to_thread(_previous_value, store, key)
    write = asyncio.create_task(asyncio.to_thread(store.set, key, value))
    try:
        await asyncio.shield(write)
    except SecretBackendReadOnly:
        raise SecretsUnavailable("secret backend is read-only") from None
    except asyncio.CancelledError:
        await write
        await asyncio.to_thread(_restore, store, key, previous)
        raise
    try:
        await session.commit()
    except Exception:
        await asyncio.to_thread(_restore, store, key, previous)
        raise


def _previous_value(store: SecretBackend, key: str) -> str | None:
    try:
        return store.get(key)
    except SecretNotFound:
        return None


def _restore(store: SecretBackend, key: str, previous: str | None) -> None:
    if previous is None:
        delete_backend(store, key)
    else:
        store.set(key, previous)


async def remove_secret(name: str, *, scope: SecretScope, owner_id: str | None) -> None:
    owner = owner_id if owner_id else owner_for(scope, bot_id=None, agent_id=None)
    async with open_session() as session:
        await session.execute(text("BEGIN IMMEDIATE"))
        ref = await find_ref(session, scope, owner, name)
        if ref is None:
            raise ProtocolError("not_found", "secret not found")
        try:
            await asyncio.to_thread(lambda: delete_backend(backend(), ref.store_key))
        except SecretNotFound:
            pass
        await session.delete(ref)
        await session.commit()
