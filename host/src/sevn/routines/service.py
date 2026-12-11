"""Routing and transactional queueing for routine executions."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime
from pathlib import Path

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from sevn.decisions.base import RouteDecision
from sevn.domain.agents import AgentService
from sevn.domain.bots import BotRecord
from sevn.domain.errors import DomainError
from sevn.domain.ids import new_id
from sevn.domain.routing import RoutedMessage, RouterContext, register_source_rule, route
from sevn.domain.workspace import make_scratch
from sevn.log import logger
from sevn.observability.spans import job_traceparent
from sevn.protocol.hub import Hub
from sevn.store.db import utcnow
from sevn.store.models import Agent, Bot, Job, Routine, RoutineRun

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
    workspace: Path | None = None


async def choose_target(
    routine: Routine,
    bot: BotRecord,
    instruction: str,
    *,
    source: str = "routine",
) -> str | None:
    """Resolve the source rule before the scheduling transaction writes anything."""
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
    if decision.target_agent_id == routine.continue_agent_id:
        return decision.target_agent_id
    return None


async def stage_job(
    session: AsyncSession,
    routine: Routine,
    selected_agent_id: str | None,
    *,
    job_id: str,
    instruction: str,
    origin: str,
    scheduled_for: datetime,
    attachments: list[object] | None = None,
) -> RoutineTarget:
    """Stage the lane, job, and history together before the worker can claim them."""
    bot = await session.get(Bot, routine.bot_id)
    if bot is None:
        raise DomainError("not_found", "bot not found")
    if bot.paused:
        raise DomainError("invalid_params", "bot is paused")
    existing = (
        await session.get(Agent, selected_agent_id) if selected_agent_id is not None else None
    )
    if existing is not None and existing.bot_id == bot.id and existing.status != "archived":
        target = RoutineTarget(existing.id, bot.id)
    else:
        agent = await AgentService().stage_spawn(
            session,
            bot,
            origin_job_id=job_id,
            title=routine.name,
            summary=routine.text[:_SUMMARY_LIMIT],
        )
        target = RoutineTarget(agent.id, bot.id, Path(bot.workspace_path))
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

    return target


async def announce_job(hub: Hub, job_id: str, routine_id: str, target: RoutineTarget) -> None:
    payload: dict[str, object] = {
        "job_id": job_id,
        "agent_id": target.agent_id,
        "bot_id": target.bot_id,
        "status": "queued",
    }
    from sevn.runtime.worker import current

    try:
        if target.workspace is not None:
            try:
                await make_scratch(target.workspace, target.agent_id)
            except OSError:
                logger.warning("could not prepare routine scratch directory")
        await hub.emit("job.queued", job_id, payload)
        await hub.emit("routine.run", routine_id, {**payload, "routine_id": routine_id})
    except Exception:  # noqa: BLE001 — publishing cannot undo a committed job
        logger.exception("could not announce committed routine job")
    finally:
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
