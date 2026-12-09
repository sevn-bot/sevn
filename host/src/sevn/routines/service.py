"""Routing and transactional queueing for routine executions."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from sevn.decisions.base import RouteDecision
from sevn.domain.agents import AgentRecord, AgentService
from sevn.domain.bots import BotRecord
from sevn.domain.ids import new_id
from sevn.domain.routing import RoutedMessage, RouterContext, register_source_rule, route
from sevn.observability.spans import job_traceparent
from sevn.protocol.hub import Hub
from sevn.store.db import utcnow
from sevn.store.models import Job, Routine, RoutineRun

_SUMMARY_LIMIT = 200


def _routine_rule(message: RoutedMessage, _context: RouterContext) -> RouteDecision:
    continuing = message.agent_id is not None
    return RouteDecision(
        "follow_up" if continuing else "new_request", message.agent_id, 1.0, "rule"
    )


register_source_rule("routine", _routine_rule, order=0)


@dataclass(frozen=True)
class RoutineTarget:
    agent_id: str
    bot_id: str


async def choose_target(
    routine: Routine,
    bot: BotRecord,
    instruction: str,
    *,
    source: str = "routine",
) -> RoutineTarget:
    """Resolve the scheduled source rule and authorize its agent against the routine's bot."""
    decision = await route(
        RoutedMessage(
            text=instruction,
            author=source,
            created_at=utcnow(),
            source=source,
            new_agent=routine.continue_agent_id is None,
            reply_to=None,
            reply_to_agent_id=None,
            agent_id=routine.continue_agent_id,
            bot_id=bot.id,
        ),
        source,
    )
    target_id = decision.target_agent_id
    target: AgentRecord
    if target_id is not None and target_id == routine.continue_agent_id:
        target = await AgentService().get(target_id)
        if target.bot_id == bot.id and target.status != "archived":
            return RoutineTarget(target.id, bot.id)
    target = await AgentService().spawn(
        bot.id, title=routine.name, summary=routine.text[:_SUMMARY_LIMIT]
    )
    return RoutineTarget(target.id, bot.id)


async def stage_job(
    session: AsyncSession,
    routine: Routine,
    target: RoutineTarget,
    *,
    job_id: str,
    instruction: str,
    origin: str,
    scheduled_for: datetime,
    attachments: list[object] | None = None,
) -> None:
    """Stage both rows before the worker can claim the job."""
    session.add(
        Job(
            id=job_id,
            to_bot_id=target.bot_id,
            agent_id=target.agent_id,
            origin=origin,
            text=instruction,
            attachments=attachments or [],
            expects_reply=True,
            hop=0,
            status="queued",
            created_at=utcnow(),
            routine_id=routine.id,
            trace_parent=job_traceparent(),
        )
    )
    await session.flush()
    session.add(
        RoutineRun(
            id=new_id("rrn_"),
            routine_id=routine.id,
            job_id=job_id,
            agent_id=target.agent_id,
            scheduled_for=scheduled_for,
            status="queued",
        )
    )


async def announce_job(hub: Hub, job_id: str, routine_id: str, target: RoutineTarget) -> None:
    payload: dict[str, object] = {
        "job_id": job_id,
        "agent_id": target.agent_id,
        "bot_id": target.bot_id,
        "status": "queued",
    }
    await hub.emit("job.queued", job_id, payload)
    await hub.emit("routine.run", routine_id, {**payload, "routine_id": routine_id})
    from sevn.runtime.worker import current

    worker = current()
    if worker is not None:
        worker.kick(target.agent_id)


async def runs_for_routine(session: AsyncSession, routine_id: str, limit: int) -> list[RoutineRun]:
    rows = await session.scalars(
        select(RoutineRun)
        .where(RoutineRun.routine_id == routine_id)
        .order_by(RoutineRun.scheduled_for.desc(), RoutineRun.id.desc())
        .limit(limit)
    )
    return list(rows)
