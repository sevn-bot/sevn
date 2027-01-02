"""Startup sweep for turns that died mid-run (D7, D8)."""

from __future__ import annotations

import asyncio
from dataclasses import dataclass
from datetime import datetime

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from sevn.domain.agents import apply_lifecycle
from sevn.domain.ids import new_id
from sevn.domain.jobs import EVAL_ORIGIN
from sevn.domain.pending import latest_response_tool_call_ids
from sevn.domain.session import open_session
from sevn.domain.workspace import drop_locks
from sevn.evals import runlock
from sevn.log import logger
from sevn.runtime.base import ToolDecision
from sevn.secrets.refs import remove_agent_refs
from sevn.store.db import utcnow
from sevn.store.models import Agent as AgentRow
from sevn.store.models import EvalRun, Event, Message
from sevn.store.models import Job as JobRow
from sevn.store.models import PendingRequest as PendingRow
from sevn.store.models import Turn as TurnRow

_RESEND = "This Claude turn was interrupted. Resend your message."


@dataclass(frozen=True, slots=True)
class AnsweredTurn:
    """A waiting turn whose approvals were saved before the process stopped."""

    agent_id: str
    turn_id: str
    decisions: tuple[ToolDecision, ...]


@dataclass(frozen=True, slots=True)
class Recovery:
    """Work the startup path must pick up after ``recover``."""

    kick: tuple[str, ...]
    resume: tuple[AnsweredTurn, ...]


async def recover() -> Recovery:
    """Requeue ``started`` jobs whose turn has no committed result.

    A ``waiting`` turn that still has an open approval stays waiting, and so
    does its job. A ``waiting`` turn whose approvals are already saved, or a
    ``running`` turn that was resuming from them, is returned in ``resume``;
    the caller continues it. Leaving that job
    ``started`` would wedge the agent. A committed ``model_messages`` value
    is a result, including an empty list. A Claude turn that was blocked on
    ``can_use_tool`` only holds that wait in memory, so a restart marks the
    turn ``interrupted`` and asks the user to resend.

    The crashed attempt's running turn is marked ``failed`` so the retry is
    not a second running turn for the same job. A turn already stored as
    ``cancelled`` is left cancelled and its job is not queued again. ``kick``
    lists agents that own a queued job; the caller starts a pump for each of
    them.

    Eval jobs still queued or started are cancelled first when their runner is gone:
    its pins died with its process, and no other worker may run them (plan 0095 D3).
    A runner still alive (another process holding its run lock) keeps its jobs, and
    an offline run left ``running`` by a runner that is gone is marked ``error``.
    """
    answered: list[AnsweredTurn] = []
    async with open_session() as session:
        await _cancel_orphaned_evals(session)
        jobs = list(await session.scalars(select(JobRow).where(JobRow.status == "started")))
        if len(jobs) > 0:
            turns = list(await session.scalars(select(TurnRow)))
            pendings = list(await session.scalars(select(PendingRow)))
            abandoned = {
                row.turn_id
                for row in pendings
                if row.status == "waiting" and row.kind in {"ui_action", "secret_request"}
            }
            for row in pendings:
                if (
                    row.turn_id in abandoned
                    and row.kind in {"ui_action", "secret_request"}
                    and row.status == "waiting"
                ):
                    row.status = "cancelled"
                    row.resolved_at = utcnow()
            waiting_ids = {row.turn_id for row in pendings if row.status == "waiting"}
            now = utcnow()
            for job in jobs:
                related = [turn for turn in turns if job.id in turn.job_ids]
                if await _interrupt_claude(session, job, related, pendings, waiting_ids):
                    continue
                ready = _answered_turns(related, pendings)
                if len(ready) > 0:
                    answered.extend(ready)
                    continue
                for turn in related:
                    if turn.status == "waiting" and turn.id in abandoned - waiting_ids:
                        # A surface tool's in-process waiter cannot survive a restart.
                        turn.status = "running"
                if any(turn.status == "waiting" for turn in related):
                    continue
                if len(related) > 0 and all(turn.status == "cancelled" for turn in related):
                    job.status = "cancelled"
                    job.finished_at = now
                    await _idle_crashed_agent(session, turns, job.agent_id, now)
                    logger.info("kept cancelled job {job_id}", job_id=job.id)
                    continue
                if any(turn.model_messages is not None for turn in related):
                    continue
                _close_crashed_turns(session, related, now)
                await _preserve_retry_message(session, job, related, now)
                job.status = "queued"
                job.started_at = None
                await _idle_crashed_agent(session, turns, job.agent_id, now)
                logger.info("requeued crashed job {job_id}", job_id=job.id)
            await session.commit()
    return Recovery(kick=tuple(await _queued_agent_ids()), resume=tuple(answered))


async def _cancel_orphaned_evals(session: AsyncSession) -> None:
    """Close eval runs, offline or online, whose runner stopped, and cancel their open jobs."""
    now = utcnow()
    open_statuses = ("queued", "started")
    # Note the open rows first, then read the live locks: a run or job written after the
    # snapshot would otherwise look orphaned while its runner is alive.
    running_ids = set(await session.scalars(select(EvalRun.id).where(EvalRun.status == "running")))
    open_job_ids = set(
        await session.scalars(
            select(JobRow.id).where(JobRow.origin == EVAL_ORIGIN, JobRow.status.in_(open_statuses))
        )
    )
    # End the read so the rows below are read fresh: a runner that finished between the
    # snapshot and the lock check has released its lock but must keep its result.
    await session.commit()
    live_runs, live_jobs = await asyncio.to_thread(runlock.live)
    dead_runs = running_ids - live_runs
    dead_jobs = open_job_ids - live_jobs
    if dead_runs:
        stale = await session.scalars(
            select(EvalRun).where(EvalRun.id.in_(dead_runs), EvalRun.status == "running")
        )
        for run in stale:
            run.status = "error"
            run.finished_at = now
            logger.info("closed a {kind} eval run its runner left open", kind=run.kind)
    jobs = (
        list(
            await session.scalars(
                select(JobRow).where(JobRow.id.in_(dead_jobs), JobRow.status.in_(open_statuses))
            )
        )
        if dead_jobs
        else []
    )
    if len(jobs) == 0:
        await session.commit()
        return
    open_turns = list(
        await session.scalars(
            select(TurnRow).where(TurnRow.status.in_(("queued", "running", "waiting")))
        )
    )
    for job in jobs:
        for turn in open_turns:
            if job.id not in turn.job_ids:
                continue
            turn.status = "cancelled"
            turn.finished_at = now
            pendings = await session.scalars(
                select(PendingRow).where(
                    PendingRow.turn_id == turn.id, PendingRow.status == "waiting"
                )
            )
            for pending in pendings:
                pending.status = "cancelled"
                pending.resolved_at = now
            session.add(
                _status_event(
                    "turn.finished",
                    turn.id,
                    {"turn_id": turn.id, "agent_id": turn.agent_id, "status": "cancelled"},
                    now,
                )
            )
        job.status = "cancelled"
        job.finished_at = now
        session.add(
            _status_event(
                "job.done",
                job.id,
                {"job_id": job.id, "agent_id": job.agent_id, "status": "cancelled"},
                now,
            )
        )
        agent = None if job.agent_id is None else await session.get(AgentRow, job.agent_id)
        if agent is not None and agent.status not in {"done", "archived"}:
            # A case agent is single-use: close it as ``AgentService.set_status`` would.
            agent.status = "done"
            agent.last_activity_at = now
            apply_lifecycle(agent, "done", now)
            await remove_agent_refs(session, agent.id)
            await drop_locks(session, agent.id)
        logger.info("cancelled orphaned eval job {job_id}", job_id=job.id)
    await session.commit()


def _close_crashed_turns(session: AsyncSession, related: list[TurnRow], now: datetime) -> None:
    """Close the crashed attempt so the retry is the only running turn."""
    for turn in related:
        if turn.status != "running":
            continue
        turn.status = "failed"
        turn.finished_at = now
        session.add(_turn_finished(turn.id, turn.agent_id, now))


async def _preserve_retry_message(
    session: AsyncSession, job: JobRow, related: list[TurnRow], now: datetime
) -> None:
    """Move the original message onto the queued retry, retaining its id and time."""
    failed = [turn for turn in related if turn.status == "failed"]
    messages = list(
        await session.scalars(
            select(Message).where(
                Message.turn_id.in_([turn.id for turn in failed]), Message.role == "user"
            )
        )
    )
    if not messages:
        return
    source = failed[-1]
    retry = TurnRow(
        id=new_id("turn_"),
        agent_id=source.agent_id,
        thread_id=source.thread_id,
        job_ids=[job.id],
        status="queued",
        model=source.model,
        usage={},
        model_messages=None,
        started_at=now,
        finished_at=None,
    )
    session.add(retry)
    await session.flush()
    for message in messages:
        message.turn_id = retry.id
        session.add(_message_event(message, now))


async def _idle_crashed_agent(
    session: AsyncSession,
    turns: list[TurnRow],
    agent_id: str | None,
    now: datetime,
) -> None:
    if agent_id is None:
        return
    if any(turn.agent_id == agent_id and turn.status in {"running", "waiting"} for turn in turns):
        return
    agent = await session.get(AgentRow, agent_id)
    if agent is None or agent.status != "running":
        return
    agent.status = "idle"
    agent.last_activity_at = now
    session.add(_agent_updated(agent_id, now))


def _turn_finished(turn_id: str, agent_id: str, now: datetime) -> Event:
    payload: dict[str, object] = {
        "turn_id": turn_id,
        "agent_id": agent_id,
        "status": "failed",
    }
    return Event(type="turn.finished", entity=turn_id, payload=payload, created_at=now)


def _agent_updated(agent_id: str, now: datetime) -> Event:
    payload: dict[str, object] = {"agent_id": agent_id, "status": "idle"}
    return Event(type="agent.updated", entity=agent_id, payload=payload, created_at=now)


def _answered_turns(related: list[TurnRow], pendings: list[PendingRow]) -> list[AnsweredTurn]:
    """Turns with every approval already saved, and none still open.

    A ``waiting`` turn whose answers landed before the stop, and a ``running``
    turn the stop hit while it resumed. Resuming marks the turn ``running`` but
    keeps its approval checkpoint in ``model_messages``. That checkpoint is not
    a committed result, so the turn is resumed again from it.
    """
    if any(turn.status == "waiting" and _open_pending(turn.id, pendings) for turn in related):
        return []
    ready: list[AnsweredTurn] = []
    for turn in related:
        if turn.status not in {"waiting", "running"} or turn.model_messages is None:
            continue
        decisions = _saved_decisions(turn.id, pendings, turn.model_messages)
        if len(decisions) == 0:
            continue
        ready.append(AnsweredTurn(agent_id=turn.agent_id, turn_id=turn.id, decisions=decisions))
    return ready


def _open_pending(turn_id: str, pendings: list[PendingRow]) -> bool:
    return any(row.turn_id == turn_id and row.status == "waiting" for row in pendings)


def _saved_decisions(
    turn_id: str,
    pendings: list[PendingRow],
    messages: object,
) -> tuple[ToolDecision, ...]:
    """Resolved approvals that are tool calls on the latest model response."""
    current = latest_response_tool_call_ids(messages)
    chosen: list[ToolDecision] = []
    for row in pendings:
        if row.turn_id != turn_id or row.tool_call_id is None or row.status != "resolved":
            continue
        if current is not None and row.tool_call_id not in current:
            continue
        approved = row.answer is not None and row.answer.get("decision") == "approve"
        chosen.append(ToolDecision(tool_call_id=row.tool_call_id, approved=approved))
    return tuple(chosen)


async def _queued_agent_ids() -> list[str]:
    async with open_session() as session:
        found = await session.scalars(
            select(JobRow.agent_id)
            .where(JobRow.status == "queued")
            .where(JobRow.agent_id.is_not(None))
            .distinct()
        )
    return [agent_id for agent_id in found if isinstance(agent_id, str)]


async def _interrupt_claude(
    session: AsyncSession,
    job: JobRow,
    related: list[TurnRow],
    pendings: list[PendingRow],
    waiting_ids: set[str],
) -> bool:
    """Mark a Claude turn that cannot be resumed. The caller commits."""
    agent_id = job.agent_id
    if agent_id is None:
        return False
    agent = await session.get(AgentRow, agent_id)
    if agent is None or agent.runtime != "claude":
        return False
    stalled = [
        turn for turn in related if turn.status in {"waiting", "running"} or turn.id in waiting_ids
    ]
    if len(stalled) == 0:
        return False
    now = utcnow()
    for turn in stalled:
        turn.status = "interrupted"
        turn.finished_at = now
        message = _resend_message(turn, job.to_bot_id, now)
        session.add(message)
        session.add(_message_event(message, now))
        session.add(
            _status_event(
                "turn.finished",
                turn.id,
                {"turn_id": turn.id, "agent_id": agent_id, "status": "interrupted"},
                now,
            )
        )
        for pending in pendings:
            if pending.turn_id != turn.id or pending.status != "waiting":
                continue
            pending.status = "resolved"
            pending.answer = {"decision": "interrupted"}
            pending.resolved_at = now
            session.add(
                _status_event(
                    "pending.resolved",
                    pending.id,
                    {
                        "pending_id": pending.id,
                        "turn_id": pending.turn_id,
                        "agent_id": pending.agent_id,
                        "status": "resolved",
                    },
                    now,
                )
            )
    job.status = "cancelled"
    job.finished_at = now
    session.add(
        _status_event(
            "job.done",
            job.id,
            {"job_id": job.id, "agent_id": agent_id, "status": "cancelled"},
            now,
        )
    )
    agent.status = "idle"
    agent.last_activity_at = now
    return True


def _resend_message(turn: TurnRow, bot_id: str, now: datetime) -> Message:
    parts: list[object] = [{"type": "text", "text": _RESEND}]
    return Message(
        id=new_id("msg_"),
        thread_id=turn.thread_id,
        turn_id=turn.id,
        agent_id=turn.agent_id,
        role="assistant",
        author=bot_id,
        parts=parts,
        created_at=now,
    )


def _status_event(
    event_type: str,
    entity: str,
    payload: dict[str, object],
    now: datetime,
) -> Event:
    return Event(type=event_type, entity=entity, payload=payload, created_at=now)


def _message_event(message: Message, now: datetime) -> Event:
    payload: dict[str, object] = {
        "message_id": message.id,
        "thread_id": message.thread_id,
        "turn_id": message.turn_id,
        "agent_id": message.agent_id,
        "role": message.role,
        "parts": message.parts,
    }
    return Event(type="message.created", entity=message.id, payload=payload, created_at=now)
