"""Routines: a prompt a bot runs on a cron schedule (plan fleet-dashboards, phase 4).

Each run starts a fresh lane titled after the routine. A routine that missed
runs while the host was down runs once, then waits for its next slot. Daily
budgets pause routines with ``paused_reason="budget"``.
"""

from __future__ import annotations

from datetime import datetime, timedelta
from typing import Literal

from pydantic import BaseModel, ConfigDict
from sqlalchemy import select, update
from sqlalchemy.ext.asyncio import AsyncSession

from sevn.config import Settings
from sevn.domain.bots import BotService
from sevn.domain.errors import DomainError
from sevn.domain.ids import new_id, stable_id
from sevn.domain.jobs import job_lock
from sevn.domain.session import open_session
from sevn.domain.spend import day_start, spend_by_bot
from sevn.log import logger
from sevn.protocol.hub import Hub
from sevn.routines.schedule import (
    next_cron_run,
    occurrences,
    utc,
    validate_cron,
)
from sevn.routines.schedule import (
    timezone as parse_timezone,
)
from sevn.routines.service import announce_job, choose_target, stage_job
from sevn.store.db import utcnow
from sevn.store.models import Agent as AgentRow
from sevn.store.models import Bot as BotRow
from sevn.store.models import Job as JobRow
from sevn.store.models import Routine
from sevn.tools.routine import SILENT_MARKER

type RoutineStatus = Literal["active", "paused", "cancelled"]
type TriggerKind = Literal["cron", "interval", "once", "webhook"]
type MissedPolicy = Literal["run_once", "skip"]

_NAME_LIMIT = 80
_SILENT_HINT = (
    "\n\n(Scheduled run of the routine “{name}”. If nothing here needs the "
    "owner, call routine.no_update.)"
)
# Claude bots get no sevn tools, so they say it in the reply instead.
_SILENT_REPLY_HINT = (
    "\n\n(Scheduled run of the routine “{name}”. If nothing here needs the "
    "owner, start your reply with {marker}.)"
)


def _silent_hint(runtime: str, name: str) -> str:
    if runtime == "claude":
        return _SILENT_REPLY_HINT.format(name=name, marker=SILENT_MARKER)
    return _SILENT_HINT.format(name=name)


class RoutineRecord(BaseModel):
    """One routine as the protocol returns it."""

    model_config = ConfigDict(extra="forbid")

    id: str
    bot_id: str
    name: str
    schedule: str
    timezone: str
    text: str
    status: RoutineStatus
    paused_reason: str | None
    next_run: datetime | None
    last_run: datetime | None
    created_at: datetime
    updated_at: datetime
    trigger_kind: str = "cron"
    interval_s: int | None = None
    once_at: datetime | None = None
    missed_policy: str = "run_once"
    continue_agent_id: str | None = None
    silent_allowed: bool = True
    enabled: bool = True
    last_run_at: datetime | None = None
    last_useful_at: datetime | None = None
    route_id: str | None = None


class RoutineService:
    """Create, change, pause, resume and cancel routines."""

    async def create(
        self,
        bot_id: str,
        *,
        name: str,
        schedule: str = "",
        timezone: str,
        text: str,
        trigger_kind: TriggerKind = "cron",
        interval_s: int | None = None,
        once_at: datetime | None = None,
        missed_policy: MissedPolicy = "run_once",
        continue_agent_id: str | None = None,
        silent_allowed: bool = True,
        route_id: str | None = None,
    ) -> RoutineRecord:
        row = build_routine(
            bot_id,
            name=name,
            schedule=schedule,
            timezone=timezone,
            text=text,
            trigger_kind=trigger_kind,
            interval_s=interval_s,
            once_at=once_at,
            missed_policy=missed_policy,
            continue_agent_id=continue_agent_id,
            silent_allowed=silent_allowed,
            route_id=route_id,
        )
        async with open_session() as session:
            if await session.get(BotRow, bot_id) is None:
                raise DomainError("not_found", "bot not found")
            await _validate_agent(session, bot_id, continue_agent_id)
            session.add(row)
            await session.commit()
            return _record(row)

    async def list(
        self, bot_id: str | None = None, *, include_cancelled: bool = False
    ) -> list[RoutineRecord]:
        async with open_session() as session:
            stmt = select(Routine).order_by(Routine.created_at, Routine.id)
            if bot_id is not None:
                stmt = stmt.where(Routine.bot_id == bot_id)
            if not include_cancelled:
                stmt = stmt.where(Routine.status != "cancelled")
            return [_record(row) for row in await session.scalars(stmt)]

    async def update(
        self,
        routine_id: str,
        *,
        name: str | None = None,
        schedule: str | None = None,
        timezone: str | None = None,
        text: str | None = None,
        trigger_kind: TriggerKind | None = None,
        interval_s: int | None = None,
        once_at: datetime | None = None,
        missed_policy: MissedPolicy | None = None,
        continue_agent_id: str | None = None,
        clear_continue_agent: bool = False,
        silent_allowed: bool | None = None,
    ) -> RoutineRecord:
        async with open_session() as session:
            row = await _open(session, routine_id)
            if name is not None:
                row.name = _name(name)
            if text is not None:
                row.text = _text(text)
            if continue_agent_id is not None or clear_continue_agent:
                await _validate_agent(session, row.bot_id, continue_agent_id)
                row.continue_agent_id = continue_agent_id
            if missed_policy is not None:
                row.missed_policy = missed_policy
            if silent_allowed is not None:
                row.silent_allowed = silent_allowed
            now = utcnow()
            if any(
                value is not None
                for value in (schedule, timezone, trigger_kind, interval_s, once_at)
            ):
                if (
                    trigger_kind is not None
                    and trigger_kind != row.trigger_kind
                    and (trigger_kind == "webhook" or row.trigger_kind == "webhook")
                ):
                    raise DomainError("invalid_params", "create a webhook routine to issue its key")
                row.trigger_kind = trigger_kind or row.trigger_kind
                row.timezone = timezone if timezone is not None else row.timezone
                if interval_s is not None:
                    row.interval_s = interval_s
                if once_at is not None:
                    row.once_at = once_at
                row.schedule = _schedule(
                    row.trigger_kind,
                    schedule if schedule is not None else row.schedule,
                    row.timezone,
                    row.interval_s,
                    row.once_at,
                )
                if row.status == "active":
                    row.next_run = _first_slot(row, now)
            row.updated_at = now
            await session.commit()
            return _record(row)

    async def pause(self, routine_id: str, *, reason: str = "user") -> RoutineRecord:
        async with open_session() as session:
            row = await _open(session, routine_id)
            row.status = "paused"
            row.paused_reason = reason
            row.next_run = None
            row.updated_at = utcnow()
            await session.commit()
            return _record(row)

    async def resume(self, routine_id: str) -> RoutineRecord:
        """Start again from the next slot. Slots missed while paused do not run."""
        async with open_session() as session:
            row = await _open(session, routine_id)
            now = utcnow()
            if row.paused_reason == "budget":
                # The owner's call over the budget holds until the day ends.
                row.budget_resumed_at = now
            row.status = "active"
            row.paused_reason = None
            row.next_run = _first_slot(row, now)
            row.updated_at = now
            await session.commit()
            return _record(row)

    async def cancel(self, routine_id: str) -> RoutineRecord:
        async with open_session() as session:
            row = await _open(session, routine_id)
            row.status = "cancelled"
            row.paused_reason = None
            row.next_run = None
            row.updated_at = utcnow()
            await session.commit()
            return _record(row)


async def run_due(hub: Hub, *, now: datetime | None = None) -> list[str]:
    """Pause routines over budget, then run every due routine once.

    Returns the ids of the jobs queued. A routine whose bot is paused skips
    this slot. The next run is always the first slot after ``now``, so a long
    outage gives one catch-up run, not one per missed slot.
    """
    moment = now if now is not None else utcnow()
    await _apply_budgets(hub, moment)
    async with open_session() as session:
        due = list(
            await session.scalars(
                select(Routine)
                .where(Routine.status == "active")
                .where(Routine.next_run.is_not(None))
                .where(Routine.next_run <= moment)
                .order_by(Routine.next_run, Routine.id)
            )
        )
    jobs: list[str] = []
    for routine in due:
        try:
            job_id = await _run(hub, routine, moment)
        except Exception:  # noqa: BLE001 — one broken routine must not stop the others
            logger.exception("routine run failed")
            continue
        if job_id is not None:
            jobs.append(job_id)
    return jobs


async def _run(hub: Hub, routine: Routine, now: datetime) -> str | None:
    slot = routine.next_run
    if slot is None:
        return None
    since = utc(now) - utc(slot)
    chosen = occurrences(
        routine.trigger_kind,
        slot=slot,
        now=now,
        cron=routine.schedule,
        tz=routine.timezone,
        interval_s=routine.interval_s,
    )
    missed = since > timedelta(seconds=60)
    job_id = occurrence_job_id(routine.id, slot)
    target = None
    async with job_lock(job_id):
        bot = await BotService().get(routine.bot_id)
        instruction = routine.text
        if routine.silent_allowed:
            instruction += _silent_hint(bot.runtime, routine.name)
        async with open_session() as session:
            exists = await session.get(JobRow, job_id) is not None
        queue = not exists and not bot.paused and not (missed and routine.missed_policy == "skip")
        selected_agent_id = await choose_target(routine, bot, instruction) if queue else None
        async with open_session() as session:
            values: dict[str, object] = {
                "next_run": chosen.following,
                "updated_at": now,
            }
            if chosen.following is None:
                values.update(status="paused", paused_reason=None)
            if queue:
                values["last_run"] = now
            changed = await session.scalar(
                update(Routine)
                .where(
                    Routine.id == routine.id,
                    Routine.status == "active",
                    Routine.next_run == slot,
                    Routine.updated_at == routine.updated_at,
                )
                .values(**values)
                .returning(Routine.id)
            )
            if changed is None:
                return None
            if queue:
                target = await stage_job(
                    session,
                    routine,
                    selected_agent_id,
                    job_id=job_id,
                    instruction=instruction,
                    origin="routine",
                    scheduled_for=chosen.latest,
                )
            await session.commit()
    if missed:
        await hub.emit(
            "routine.missed",
            routine.id,
            {"routine_id": routine.id, "count": chosen.count},
        )
    if target is None:
        return None
    await announce_job(hub, job_id, routine.id, target)
    return job_id


def occurrence_job_id(routine_id: str, slot: datetime) -> str:
    """The one job id for a routine's persisted cursor, even when catching up."""
    return stable_id("job_", routine_id, utc(slot).isoformat())


async def test_run(hub: Hub, routine_id: str) -> str:
    """Run on demand without changing the schedule or applying silent policy."""
    async with open_session() as session:
        routine = await _open(session, routine_id)
    bot = await BotService().get(routine.bot_id)
    if bot.paused:
        raise DomainError("invalid_params", "bot is paused")
    selected_agent_id = await choose_target(routine, bot, routine.text)
    job_id = new_id("job_")
    async with open_session() as session:
        current_routine = await _open(session, routine_id)
        target = await stage_job(
            session,
            current_routine,
            selected_agent_id,
            job_id=job_id,
            instruction=routine.text,
            origin="routine_test",
            scheduled_for=utcnow(),
        )
        await session.commit()
    await announce_job(hub, job_id, routine_id, target)
    return job_id


async def _apply_budgets(hub: Hub, now: datetime) -> None:
    """Pause routines whose scope is over today's budget; resume them once it is not.

    A budget pause ends with its period: the first sweep of a new day, or a
    raised limit, starts the routine again from its next slot. A routine the
    owner resumed today stays running.
    """
    budgets = Settings.load().budgets
    start = day_start(now)
    async with open_session() as session:
        spent = await spend_by_bot(session, start)
        host_over = (
            budgets.daily_usd_host is not None and sum(spent.values()) >= budgets.daily_usd_host
        )
        per_bot = budgets.daily_usd_per_bot
        over = {bot for bot, value in spent.items() if per_bot is not None and value >= per_bot}
        rows = list(
            await session.scalars(
                select(Routine).where(
                    (Routine.status == "active")
                    | ((Routine.status == "paused") & (Routine.paused_reason == "budget"))
                )
            )
        )
        changed: list[Routine] = []
        for row in rows:
            in_breach = host_over or row.bot_id in over
            resumed = row.budget_resumed_at
            if resumed is not None and utc(resumed) >= start:
                in_breach = False
            if row.status == "active" and in_breach:
                row.status = "paused"
                row.paused_reason = "budget"
                row.next_run = None
            elif row.status == "paused" and not in_breach:
                row.status = "active"
                row.paused_reason = None
                row.next_run = _first_slot(row, now)
            else:
                continue
            row.updated_at = utcnow()
            changed.append(row)
        await session.commit()
    for row in changed:
        logger.info("routine {state} by budget", state=row.status)
        await hub.emit("routine.updated", row.id, routine_event(_record(row)))


def build_routine(
    bot_id: str,
    *,
    name: str,
    schedule: str,
    timezone: str,
    text: str,
    trigger_kind: TriggerKind = "cron",
    interval_s: int | None = None,
    once_at: datetime | None = None,
    missed_policy: MissedPolicy = "run_once",
    continue_agent_id: str | None = None,
    silent_allowed: bool = True,
    route_id: str | None = None,
) -> Routine:
    """Validate the trigger and stage the same typed row for both creation paths."""
    cleaned_name = _name(name)
    cleaned_text = _text(text)
    schedule = _schedule(trigger_kind, schedule, timezone, interval_s, once_at)
    now = utcnow()
    row = Routine(
        id=new_id("rtn_"),
        bot_id=bot_id,
        name=cleaned_name,
        schedule=schedule,
        trigger_kind=trigger_kind,
        interval_s=interval_s,
        once_at=once_at,
        missed_policy=missed_policy,
        continue_agent_id=continue_agent_id,
        silent_allowed=silent_allowed,
        route_id=route_id,
        timezone=timezone,
        text=cleaned_text,
        status="active",
        paused_reason=None,
        next_run=None,
        last_run=None,
        created_at=now,
        updated_at=now,
    )
    row.next_run = _first_slot(row, now)
    return row


def routine_event(record: RoutineRecord) -> dict[str, object]:
    return {
        "routine_id": record.id,
        "bot_id": record.bot_id,
        "status": record.status,
        "paused_reason": record.paused_reason,
    }


async def _open(session: AsyncSession, routine_id: str) -> Routine:
    row = await session.get(Routine, routine_id)
    if row is None:
        raise DomainError("not_found", "routine not found")
    if row.status == "cancelled":
        raise DomainError("invalid_params", "routine is cancelled")
    return row


def _schedule(
    kind: str,
    cron: str,
    tz: str,
    interval_s: int | None,
    once_at: datetime | None,
) -> str:
    try:
        parse_timezone(tz)
        if kind == "cron":
            return validate_cron(cron)
        if kind == "interval" and (interval_s is None or interval_s <= 0):
            raise ValueError("interval_s must be positive")
        if kind == "once" and (once_at is None or once_at.tzinfo is None):
            raise ValueError("once_at must be a timezone-aware datetime")
    except ValueError as exc:
        raise DomainError("invalid_params", f"schedule: {exc}") from None
    return ""


def _first_slot(row: Routine, now: datetime) -> datetime | None:
    if row.trigger_kind == "cron":
        return next_cron_run(row.schedule, row.timezone, now)
    if row.trigger_kind == "interval" and row.interval_s is not None:
        return now + timedelta(seconds=row.interval_s)
    if row.trigger_kind == "once" and row.once_at is not None and row.last_run is None:
        return utc(row.once_at)
    return None


async def _validate_agent(session: AsyncSession, bot_id: str, agent_id: str | None) -> None:
    if agent_id is not None:
        agent = await session.get(AgentRow, agent_id)
        if agent is None or agent.bot_id != bot_id or agent.status == "archived":
            raise DomainError(
                "invalid_params", "continue_agent_id must be an unarchived agent of the bot"
            )


def _name(raw: str) -> str:
    cleaned = " ".join(raw.split())
    if cleaned == "":
        raise DomainError("invalid_params", "name is empty")
    return cleaned[:_NAME_LIMIT]


def _text(raw: str) -> str:
    cleaned = raw.strip()
    if cleaned == "":
        raise DomainError("invalid_params", "text is empty")
    return cleaned


def _record(row: Routine) -> RoutineRecord:
    status: RoutineStatus = "active"
    if row.status == "paused":
        status = "paused"
    elif row.status == "cancelled":
        status = "cancelled"
    return RoutineRecord(
        id=row.id,
        bot_id=row.bot_id,
        name=row.name,
        schedule=row.schedule,
        timezone=row.timezone,
        text=row.text,
        status=status,
        paused_reason=row.paused_reason,
        next_run=row.next_run,
        last_run=row.last_run,
        created_at=row.created_at,
        updated_at=row.updated_at,
        trigger_kind=row.trigger_kind,
        interval_s=row.interval_s,
        once_at=row.once_at,
        missed_policy=row.missed_policy,
        continue_agent_id=row.continue_agent_id,
        silent_allowed=row.silent_allowed,
        enabled=row.status == "active",
        last_run_at=row.last_run_at,
        last_useful_at=row.last_useful_at,
        route_id=row.route_id,
    )
