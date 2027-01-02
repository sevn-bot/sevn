"""Transactional routine completion, costs, and failure events."""

from __future__ import annotations

from datetime import datetime

from sqlalchemy import exists, func, select, update
from sqlalchemy.ext.asyncio import AsyncSession

from sevn.decisions import jev
from sevn.runtime.usage import cost_of
from sevn.store.models import Event, Job, Routine, RoutineRun, Turn
from sevn.tools.routine import is_silent_reply


async def assess_silence(reply: str) -> bool:
    if is_silent_reply(reply):
        return True
    score = await jev.noul_score(
        "routine.silent", "The report contains a change worth notifying.", reply
    )
    return score is not None and score < 0.35


async def silence_allowed(session: AsyncSession, job_id: str) -> bool:
    return bool(
        await session.scalar(
            select(Routine.silent_allowed)
            .join(Job, Job.routine_id == Routine.id)
            .where(Job.id == job_id, Job.origin == "routine"),
        )
    )


async def start_run(session: AsyncSession, job_id: str, started_at: datetime) -> None:
    await session.execute(
        update(RoutineRun)
        .where(RoutineRun.job_id == job_id, RoutineRun.status == "queued")
        .values(status="running", started_at=started_at)
    )


async def wait_run(session: AsyncSession, job_ids: list[str], *, waiting: bool) -> None:
    previous, current = ("running", "waiting") if waiting else ("waiting", "running")
    await session.execute(
        update(RoutineRun)
        .where(RoutineRun.job_id.in_(job_ids), RoutineRun.status == previous)
        .values(status=current)
    )


async def finish_run(
    session: AsyncSession,
    job_id: str,
    *,
    status: str,
    when: datetime,
    error: dict[str, object] | None = None,
) -> list[Event]:
    run = await session.scalar(select(RoutineRun).where(RoutineRun.job_id == job_id))
    if run is None or run.status in {"done", "cancelled", "failed"}:
        return []
    routine = await session.get(Routine, run.routine_id)
    job = await session.get(Job, job_id)
    if routine is None or job is None:
        return []
    run.status = status
    run.silent = job.silent and job.origin == "routine"
    run.useful = status == "done" and not run.silent
    run.cost_usd = await _cost(session, job_id)
    run.error = error
    routine.last_run_at = when
    if run.useful:
        routine.last_useful_at = when
    if status != "failed":
        return []
    payload: dict[str, object] = {
        "routine_id": routine.id,
        "job_id": job_id,
        "bot_id": routine.bot_id,
        "agent_id": run.agent_id,
        "error": error,
    }
    events = [Event(type="routine.failed", entity=routine.id, payload=payload, created_at=when)]
    await session.flush()
    recent = await session.scalars(
        select(RoutineRun.status)
        .where(
            RoutineRun.routine_id == routine.id,
            RoutineRun.status.in_(("done", "failed", "cancelled")),
        )
        .order_by(RoutineRun.scheduled_for.desc(), RoutineRun.id.desc())
        .limit(4)
    )
    statuses = list(recent)
    if statuses[:3] == ["failed"] * 3 and statuses[3:] != ["failed"]:
        events.append(
            Event(type="routine.failing", entity=routine.id, payload=payload, created_at=when)
        )
    return events


async def _cost(session: AsyncSession, job_id: str) -> float | None:
    jobs = func.json_each(Turn.job_ids).table_valued("value")
    await session.flush()
    usage = await session.scalars(
        select(Turn.usage).where(exists(select(1).select_from(jobs).where(jobs.c.value == job_id)))
    )
    costs = [cost_of(row) for row in usage]
    if not costs or any(cost is None for cost in costs):
        return None
    return sum(cost for cost in costs if cost is not None)
