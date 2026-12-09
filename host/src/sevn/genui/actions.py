"""Route surface interactions to a waiting tool or to the owning agent."""

from __future__ import annotations

import asyncio
import json

from sqlalchemy import select, text

from sevn.api.errors import raise_protocol
from sevn.contracts.errors import JsonObject, ProtocolError
from sevn.contracts.methods import UiActionParams, UiActionResult
from sevn.domain.agents import apply_lifecycle
from sevn.domain.errors import DomainError
from sevn.domain.ids import new_id
from sevn.domain.session import open_session
from sevn.genui.bot_review import decide_review
from sevn.genui.errors import SurfaceError
from sevn.genui.surfaces import BOT_REVIEW_PREFIX
from sevn.genui.validate import contains_credentials
from sevn.protocol.errors import scope_allows
from sevn.protocol.hub import Hub
from sevn.protocol.registry import Ctx, method
from sevn.runtime.turn_store import pending_event
from sevn.store.db import utcnow
from sevn.store.models import Agent, Event, Job, PendingRequest, Turn, UiSurface

_waiters: dict[str, asyncio.Future[JsonObject]] = {}


async def can_view_bot(ctx: Ctx, _bot_id: str) -> bool:
    """Owner sessions can read and act on every bot served by this host."""
    return scope_allows(ctx.scope, "owner")


@method("ui.action", params=UiActionParams, result=UiActionResult, mutating=True, scope="owner")
async def ui_action(ctx: Ctx, params: UiActionParams) -> UiActionResult:
    encoded = json.dumps(params.data, separators=(",", ":"), ensure_ascii=False)
    if len(encoded.encode()) > 64 * 1024:
        raise ProtocolError("invalid_params", "action data exceeds the 64 KiB limit")
    if contains_credentials(params.data) or contains_credentials(params.action):
        raise ProtocolError("invalid_params", "credentials belong in a secret form")
    try:
        if params.surface_id.startswith(BOT_REVIEW_PREFIX):

            def response(seq: int) -> UiActionResult:
                return UiActionResult(surface_id=params.surface_id, job_id=None, seq=seq)

            seq = await decide_review(
                ctx,
                params.surface_id.removeprefix(BOT_REVIEW_PREFIX),
                params.action,
                lambda number: response(number).model_dump(mode="json"),
                surface_id=params.surface_id,
                data=params.data,
            )
            if seq is None:
                raise SurfaceError("not_found", "bot review not found")
            return response(seq)
        return await _apply_action(ctx, params, encoded)
    except DomainError as exc:
        raise_protocol(exc)
    except SurfaceError as exc:
        raise ProtocolError(exc.code, exc.message) from None


async def _apply_action(ctx: Ctx, params: UiActionParams, encoded: str) -> UiActionResult:
    waiter: asyncio.Future[JsonObject] | None = None
    job_id: str | None = None
    async with open_session() as session:
        await session.execute(text("BEGIN IMMEDIATE"))
        surface = await session.get(UiSurface, params.surface_id)
        agent = await session.get(Agent, surface.agent_id) if surface is not None else None
        if surface is None or agent is None:
            raise SurfaceError("not_found", "surface not found")
        if not await can_view_bot(ctx, agent.bot_id):
            raise SurfaceError("forbidden", "forbidden")
        if agent.status == "archived" or _is_closed(surface):
            raise SurfaceError("surface_closed", "surface is closed")
        pending = await session.scalar(
            select(PendingRequest)
            .where(PendingRequest.agent_id == agent.id, PendingRequest.status == "waiting")
            .where(PendingRequest.payload["surface_id"].as_string() == surface.id)
            .order_by(PendingRequest.created_at.desc())
            .limit(1)
        )
        now = utcnow()
        if pending is None:
            job_id = new_id("job_")
            session.add(
                Job(
                    id=job_id,
                    to_bot_id=agent.bot_id,
                    agent_id=agent.id,
                    origin="ui",
                    text=f"[ui:{params.action}] {encoded}",
                    attachments=[],
                    reply_to=None,
                    expects_reply=True,
                    hop=0,
                    status="queued",
                    created_at=now,
                )
            )
            event = Event(
                type="job.queued",
                entity=job_id,
                created_at=now,
                payload={
                    "job_id": job_id,
                    "agent_id": agent.id,
                    "bot_id": agent.bot_id,
                    "status": "queued",
                },
            )
        else:
            waiter = _waiters.get(pending.id)
            if waiter is None or waiter.done():
                raise SurfaceError("surface_closed", "the waiting tool is closed")
            turn = await session.get(Turn, pending.turn_id)
            if turn is None or turn.status != "waiting":
                raise SurfaceError("surface_closed", "the waiting turn is closed")
            pending.status = "resolved"
            pending.answer = dict(params.data)
            pending.resolved_at = now
            turn.status = "running"
            agent.status = "running"
            agent.last_activity_at = now
            apply_lifecycle(agent, "running", now)
            event = Event(
                type="pending.resolved",
                entity=pending.id,
                created_at=now,
                payload={
                    "pending_id": pending.id,
                    "turn_id": pending.turn_id,
                    "agent_id": agent.id,
                    "status": "resolved",
                },
            )
        session.add(event)
        await session.flush()
        result = UiActionResult(surface_id=surface.id, job_id=job_id, seq=event.seq)
        ctx.hub.stage_op_result(session, result.model_dump(mode="json"))
        await session.commit()
    try:
        await ctx.hub.relay(event)
    finally:
        if waiter is not None and not waiter.done():
            waiter.set_result(params.data)
    if job_id is not None:
        from sevn.runtime.worker import current

        worker = current()
        if worker is not None and worker.hub is ctx.hub:
            worker.kick(agent.id)
    return result


async def wait_for_surface_action(
    hub: Hub | None, *, surface_id: str, agent_id: str, turn_id: str, question: str
) -> JsonObject:
    pending_id = new_id("pend_")
    now = utcnow()
    future: asyncio.Future[JsonObject] = asyncio.get_running_loop().create_future()
    try:
        async with open_session() as session:
            await session.execute(text("BEGIN IMMEDIATE"))
            surface = await session.get(UiSurface, surface_id)
            agent = await session.get(Agent, agent_id)
            turn = await session.get(Turn, turn_id)
            if surface is None or agent is None or turn is None:
                raise SurfaceError("not_found", "surface or turn not found")
            if surface.agent_id != agent_id or turn.agent_id != agent_id:
                raise SurfaceError("forbidden", "surface and turn must belong to this agent")
            if agent.status == "archived" or _is_closed(surface):
                raise SurfaceError("surface_closed", "surface is closed")
            waiting = await session.scalar(
                select(PendingRequest.id)
                .where(PendingRequest.agent_id == agent_id, PendingRequest.status == "waiting")
                .where(PendingRequest.payload["surface_id"].as_string() == surface_id)
                .limit(1)
            )
            if waiting is not None:
                raise SurfaceError("pending_resolved", "a tool is already waiting for this surface")
            pending = PendingRequest(
                id=pending_id,
                turn_id=turn_id,
                agent_id=agent_id,
                kind="ui_action",
                tool_call_id=None,
                payload={"surface_id": surface_id, "text": question},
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
            session.add_all((pending, event))
            _waiters[pending_id] = future
            await session.commit()
        if hub is not None:
            await hub.relay(event)
        return await future
    finally:
        _waiters.pop(pending_id, None)


def _is_closed(surface: UiSurface) -> bool:
    return bool(surface.state and "deleteSurface" in surface.state[-1])
