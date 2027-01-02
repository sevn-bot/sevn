"""A single change-aware routine scheduler per host."""

from __future__ import annotations

import asyncio
from datetime import datetime, timedelta
from typing import Protocol
from weakref import WeakValueDictionary

from sqlalchemy import func, select

from sevn.domain.session import open_session
from sevn.domain.spend import day_start
from sevn.log import logger
from sevn.protocol.hub import Hub
from sevn.routines.schedule import utc
from sevn.store.db import utcnow
from sevn.store.models import Agent, Event, Job, Routine, RoutineRun, Turn

# ``sevn routine create`` writes from its own process and a new bot's first routines are stored
# without ``wake``, so the scheduler also looks at the database this often.
POLL_S = 30.0

_SCHEDULERS: WeakValueDictionary[Hub, Scheduler] = WeakValueDictionary()


class Clock(Protocol):
    def now(self) -> datetime: ...

    async def wait_until(self, deadline: datetime | None, changed: asyncio.Event) -> None: ...


class SystemClock:
    def now(self) -> datetime:
        return utcnow()

    async def wait_until(self, deadline: datetime | None, changed: asyncio.Event) -> None:
        delay = POLL_S
        if deadline is not None:
            delay = min(delay, max(0, (utc(deadline) - utcnow()).total_seconds()))
        try:
            async with asyncio.timeout(delay):
                await changed.wait()
        except TimeoutError:
            pass


class Scheduler:
    """Advance the database cursor before sleeping, with mutation wakeups and a slow poll."""

    def __init__(self, hub: Hub, *, clock: Clock | None = None) -> None:
        self.hub = hub
        self.clock = clock or SystemClock()
        self.changed = asyncio.Event()
        _SCHEDULERS[hub] = self

    async def run(self) -> None:
        from sevn.domain.routines import run_due

        while True:
            self.changed.clear()
            now = self.clock.now()
            try:
                await run_due(self.hub, now=now)
                deadline = await _next(now)
            except Exception:  # noqa: BLE001 — transient database failures must not stop the clock
                logger.exception("routine scheduler tick failed")
                deadline = now + timedelta(seconds=30)
            await self.clock.wait_until(deadline, self.changed)


def wake(hub: Hub) -> None:
    if (scheduler := _SCHEDULERS.get(hub)) is not None:
        scheduler.changed.set()


async def _next(now: datetime) -> datetime | None:
    async with open_session() as session:
        upcoming = await session.scalar(
            select(func.min(Routine.next_run)).where(Routine.status == "active")
        )
        paused = await session.scalar(
            select(Routine.id)
            .where(Routine.status == "paused", Routine.paused_reason == "budget")
            .limit(1)
        )
    if upcoming is not None:
        deadline = utc(upcoming)
        if deadline <= now:
            return now + timedelta(seconds=30)
        if paused is None:
            return deadline
        return min(deadline, day_start(now) + timedelta(days=1))
    return day_start(now) + timedelta(days=1) if paused is not None else None


async def recover_interrupted(hub: Hub) -> None:
    from sevn.routines.outcomes import finish_run
    from sevn.runtime.turn_store import agent_event, job_event, resolve_open_pendings, turn_event

    events: list[Event] = []
    async with open_session() as session:
        running = list(
            await session.scalars(select(RoutineRun).where(RoutineRun.status == "running"))
        )
        for run in running:
            when = utcnow()
            job = await session.get(Job, run.job_id)
            if job is not None and job.status in {"running", "started", "queued", "waiting"}:
                job.status = "failed"
                job.finished_at = when
                events.append(job_event("job.done", job.id, run.agent_id, "failed"))
            turns = list(
                await session.scalars(
                    select(Turn).where(Turn.agent_id == run.agent_id, Turn.status == "running")
                )
            )
            for turn in turns:
                if run.job_id not in turn.job_ids:
                    continue
                turn.status = "failed"
                turn.finished_at = when
                events.append(turn_event("turn.finished", turn.id, run.agent_id, "failed"))
                events.extend(await resolve_open_pendings(session, turn, when))
            agent = await session.get(Agent, run.agent_id)
            if agent is not None and agent.status == "running":
                agent.status = "idle"
                agent.last_activity_at = when
                events.append(agent_event(agent.id, "idle"))
            events.extend(
                await finish_run(
                    session,
                    run.job_id,
                    status="failed",
                    when=when,
                    error={"code": "interrupted", "message": "Host stopped during the routine"},
                )
            )
        session.add_all(events)
        await session.commit()
    for event in events:
        await hub.relay(event)
