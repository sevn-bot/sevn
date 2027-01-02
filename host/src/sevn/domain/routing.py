"""Message routing and source-rule registration (D3, D5, D19).

Plugins add rules here and do not edit this module's rule list.
"""

from __future__ import annotations

import json
from collections.abc import Callable
from dataclasses import dataclass, replace
from datetime import UTC, datetime
from typing import Any, cast

from sqlalchemy import CursorResult, select, update
from sqlalchemy.ext.asyncio import AsyncSession

from sevn.config import Settings
from sevn.decisions.base import RouteDecision
from sevn.decisions.log import last_decision_id, mark_corrected
from sevn.domain.agents import AgentRecord, AgentService, apply_lifecycle, lane_text
from sevn.domain.bots import BotRecord, BotService
from sevn.domain.errors import DomainError
from sevn.domain.ids import new_id
from sevn.domain.jobs import JobService, job_lock, park_job
from sevn.domain.session import open_session
from sevn.log import logger, redact_message
from sevn.observability.spans import job_span
from sevn.protocol.hub import Hub
from sevn.store.db import utcnow
from sevn.store.models import Agent as AgentRow
from sevn.store.models import DecisionLog, Message, RouteDecisionRow
from sevn.store.models import Job as JobRow
from sevn.store.models import PendingRequest as PendingRow
from sevn.store.models import Turn as TurnRow

_OPEN = ("running", "waiting", "idle")
_ENDED_JOBS = frozenset({"done", "failed", "cancelled"})
_QUEUED_ON_TARGET = frozenset({"follow_up", "steer", "queued_steer"})
_SLOT_HOLDERS = frozenset({"running", "waiting"})
_FRESH = frozenset({"new_request", "chit_chat"})


@dataclass(frozen=True, slots=True)
class RoutedMessage:
    """One message the decider chain can see. Persistence is a later wave."""

    text: str
    author: str
    created_at: datetime
    source: str
    new_agent: bool
    reply_to: str | None
    reply_to_agent_id: str | None
    agent_id: str | None
    bot_id: str = ""


@dataclass(frozen=True, slots=True)
class OpenAgent:
    """An agent the router may target."""

    id: str
    title: str
    summary: str
    status: str
    runtime: str = ""
    starting: bool = False


@dataclass(frozen=True, slots=True)
class PendingQuestion:
    """A question still waiting on one agent."""

    agent_id: str
    asked_at: datetime


@dataclass(frozen=True, slots=True)
class RouterContext:
    """Open lanes and recent user text for one routing decision."""

    bot_id: str
    open_agents: list[OpenAgent]
    pending_questions: list[PendingQuestion]
    recent_user_messages: dict[str, list[str]]
    runtime: str


type SourceRule = Callable[[RoutedMessage, RouterContext], RouteDecision | None]


@dataclass(frozen=True, slots=True)
class _RegisteredRule:
    source: str
    order: int
    seq: int
    rule: SourceRule


_rules: list[_RegisteredRule] = []
_seq = 0


def register_source_rule(source: str, rule: SourceRule, order: int) -> None:
    """Register a plugin rule for ``source``. Lower ``order`` runs first."""
    global _seq
    _seq += 1
    _rules.append(_RegisteredRule(source=source, order=order, seq=_seq, rule=rule))


def clear_source_rules() -> None:
    """Drop plugin rules. Tests use this so cases do not leak."""
    _rules.clear()


def source_rules(source: str) -> list[SourceRule]:
    """Plugin rules for ``source``, in order. Built-in rules are not included."""
    chosen = [item for item in _rules if item.source == source]
    chosen.sort(key=lambda item: (item.order, item.seq))
    return [item.rule for item in chosen]


async def route(message: RoutedMessage, source: str) -> RouteDecision:
    """Rules, then jev, then the gate and fallback chain (D3, D4)."""
    from sevn.decisions.registry import decide

    routed = RoutedMessage(
        text=message.text,
        author=message.author,
        created_at=message.created_at,
        source=source,
        new_agent=message.new_agent,
        reply_to=message.reply_to,
        reply_to_agent_id=message.reply_to_agent_id,
        agent_id=message.agent_id,
        bot_id=message.bot_id,
    )
    if routed.bot_id == "":
        raise DomainError("invalid_params", "bot_id is required")
    context = await _load_context(routed.bot_id)
    return await decide(routed, context)


async def deliver(
    message: RoutedMessage,
    source: str,
    *,
    job_id: str,
    hub: Hub,
) -> tuple[str, str]:
    """Route ``message`` and enqueue the job the decision asks for."""
    before = last_decision_id()
    decision = await route(message, source)
    after = last_decision_id()
    decision_id = after if after != before else None
    bot = await BotService().get(message.bot_id)
    agent, origin, consumed = await _act(message, decision, job_id)
    if decision.intent == "steer" or decision.delivery_policy == "steer":
        actual = (
            "follow_up"
            if decision.delivery_policy == "queue"
            else ("steer" if consumed else "queued_steer")
        )
        decision = replace(decision, intent=actual)
    job_status = "waiting" if decision.ask_user else ("done" if consumed else "queued")
    async with job_lock(job_id):
        await JobService().enqueue(
            job_id,
            bot.id,
            agent.id,
            message.text,
            origin=origin,
            route_decision_id=decision_id,
            status=job_status,
        )
        message_id, created = await _attach_user_message(
            job_id, agent, bot, message.text, decision, consumed=consumed, decision_id=decision_id
        )
        payload: dict[str, object] = {
            "job_id": job_id,
            "agent_id": agent.id,
            "bot_id": bot.id,
            "status": job_status,
        }
        held = job_status == "queued" and await _over_cap(bot.id, decision.intent, agent)
        if held:
            ahead = await _ahead(bot.id, job_id)
            payload["ahead"] = ahead
            payload["notice"] = f"queued: {ahead} ahead"
        # The open chat refreshes on message.created. A message that waits for the
        # user's choice, or behind the bot's cap, starts no turn, so nothing else
        # would show it (or its choice buttons) until a reload.
        await hub.emit("message.created", message_id, created)
        await hub.emit(
            "route.decided",
            message_id,
            {
                "message_id": message_id,
                "job_id": job_id,
                "agent_id": agent.id,
                "bot_id": bot.id,
                "intent": decision.intent,
                "path": decision.path,
            },
        )
        await hub.emit("job.queued", job_id, payload)
        logger.info("route decided {intent} via {path}", intent=decision.intent, path=decision.path)
    if not held and not consumed and not decision.ask_user:
        _start(agent.id)
    return job_id, agent.id


async def reroute(
    message_id: str,
    *,
    agent_id: str | None,
    start_new: bool,
    hub: Hub,
) -> tuple[str, str]:
    """Move a message's job, cancelling a running turn first (D7)."""
    job_id, bot_id, decision_id, job_status = await _job_for_message(message_id)
    if job_status in _ENDED_JOBS:
        # Moving an ended job would run the message (and its side effects) again.
        raise DomainError("invalid_params", "message already finished")
    if start_new:
        async with open_session() as session:
            job = await session.get(JobRow, job_id)
            if job is None:
                raise DomainError("not_found", "job not found")
            title, summary = lane_text(job.text)
        target = await AgentService().spawn(
            bot_id, origin_job_id=job_id, title=title, summary=summary
        )
    else:
        if agent_id is None:
            raise DomainError("invalid_params", "agent_id or new is required")
        target = await _agent_on_bot(bot_id, agent_id)
    # The move is a new root job span; the job's next turn joins that trace (D5).
    with job_span("user", job_id=job_id, bot_id=bot_id):
        await _requeue(job_id, target.id, start_new=start_new)
    # Requeueing cancelled any turn the job had, so its slot is free again. The
    # moved job then takes a slot like a new lane or a follow-up would in deliver.
    target = await AgentService().get(target.id)
    held = await _over_cap(bot_id, "new_request" if start_new else "follow_up", target)
    if not held:
        _start(target.id)
    await mark_corrected(decision_id, target.id)
    await hub.emit(
        "route.corrected",
        message_id,
        {"message_id": message_id, "job_id": job_id, "agent_id": target.id},
    )
    if held:
        # Left queued: the worker starts it when a slot frees (Worker._open_slots).
        ahead = await _ahead(bot_id, job_id)
        await hub.emit(
            "job.queued",
            job_id,
            {
                "job_id": job_id,
                "agent_id": target.id,
                "bot_id": bot_id,
                "status": "queued",
                "ahead": ahead,
                "notice": f"queued: {ahead} ahead",
            },
        )
    return job_id, target.id


async def _act(
    message: RoutedMessage, decision: RouteDecision, job_id: str
) -> tuple[AgentRecord, str, bool]:
    """Choose the lane. ``consumed`` means the message must not run as a job."""
    if decision.ask_user:
        agent = await _first_open(message.bot_id)
        if agent is None:
            agent = await _spawn(message, job_id)
        return agent, "user", False
    if decision.intent in _FRESH or decision.target_agent_id is None:
        agent = await _spawn(message, job_id)
        origin = "chit_chat" if decision.intent == "chit_chat" else "user"
        return agent, origin, False
    agent = await _agent_on_bot(message.bot_id, decision.target_agent_id)
    if decision.intent in {"follow_up", "steer"}:
        if decision.delivery_policy == "queue" or (
            decision.delivery_policy is None and decision.intent == "follow_up"
        ):
            return await AgentService().revive(agent.id), "user", False
        steered = await _steer(agent.id, message.text)
        if not steered:
            logger.info("steer queued for {runtime}", runtime=agent.runtime)
        return agent, "user", steered
    if decision.intent == "answer":
        await _resolve_answer(agent.id, message.text)
        return agent, "user", False
    if decision.intent == "cancel":
        await _cancel_agent(agent.id)
        return agent, "user", True
    return agent, "user", False


async def _over_cap(bot_id: str, intent: str, agent: AgentRecord) -> bool:
    """True when running this job would take a parallel slot the bot does not have.

    A new lane always needs a slot. A follow-up or a queued steer needs one
    only when its target is not already running or waiting.
    """
    if intent not in _FRESH and (intent not in _QUEUED_ON_TARGET or agent.status in _SLOT_HOLDERS):
        return False
    async with open_session() as session:
        lanes = await _admitted_lanes(session, bot_id)
    return agent.id not in lanes and len(lanes) >= Settings.load().bots.max_parallel_agents


async def _admitted_lanes(session: AsyncSession, bot_id: str) -> set[str]:
    """Count slot holders once, then fill remaining slots with oldest pending lanes."""
    active = set(
        await session.scalars(
            select(AgentRow.id).where(AgentRow.bot_id == bot_id, AgentRow.status.in_(_SLOT_HOLDERS))
        )
    )
    limit = Settings.load().bots.max_parallel_agents
    if len(active) >= limit:
        return active
    pending = await session.scalars(
        select(JobRow.agent_id)
        .where(
            JobRow.to_bot_id == bot_id,
            JobRow.status.in_(("queued", "started")),
            JobRow.agent_id.is_not(None),
        )
        .order_by((JobRow.status == "started").desc(), JobRow.created_at, JobRow.id)
    )
    for lane in pending:
        if len(active) >= limit:
            break
        if lane is not None:
            active.add(lane)
    return active


def _start(agent_id: str) -> None:
    """Wake the lane. The request replies now and the turn runs behind it."""
    from sevn.runtime.worker import current

    worker = current()
    if worker is None:
        return
    worker.kick(agent_id)


async def _steer(agent_id: str, text: str) -> bool:
    from sevn.runtime.worker import current

    worker = current()
    if worker is None:
        return False
    return await worker.steer(agent_id, text)


async def _requeue(job_id: str, agent_id: str, *, start_new: bool = False) -> None:
    from sevn.runtime.worker import current

    worker = current()
    if worker is not None:
        await worker.interrupt_and_requeue(job_id, agent_id, start_new=start_new)
        return
    await park_job(job_id, agent_id, start_new=start_new)


async def _cancel_agent(agent_id: str) -> None:
    from sevn.runtime.worker import current

    worker = current()
    if worker is not None:
        await worker.cancel_agent(agent_id)
    else:
        await AgentService().set_status(agent_id, "done")


async def answer_question(
    pending_id: str,
    *,
    option_id: str | None,
    text: str | None,
    hub: Hub,
) -> tuple[str, str, str]:
    """Answer a ``user.ask`` question from a card, without routing.

    The question closes like a chat answer does, and the answer is queued on
    the same lane as the user's next message. Returns ``(job_id, agent_id,
    turn_id)``.
    """
    async with open_session() as session:
        row = await session.get(PendingRow, pending_id)
        if row is None:
            raise DomainError("not_found", "pending request not found")
        if row.kind != "question":
            raise DomainError("invalid_params", "not a question")
        if row.status != "waiting":
            raise DomainError("pending_resolved", "pending request is resolved")
        agent_id = row.agent_id
        turn_id = row.turn_id
        answer_text, answer = _question_answer(row.payload, option_id=option_id, text=text)
    agent = await AgentService().get(agent_id)
    bot = await BotService().get(agent.bot_id)
    # Only one answer wins a card; a second client gets ``pending_resolved``
    # and queues nothing.
    if not await _claim_question(pending_id, agent_id, answer):
        raise DomainError("pending_resolved", "pending request is resolved")
    await _resume_answered(agent_id, {turn_id})
    job_id = new_id("job_")
    # A card answer is a new message: its own root job span (D5).
    with job_span("user", job_id=job_id, bot_id=bot.id, text=answer_text):
        await queue_on_lane(
            bot,
            agent,
            answer_text,
            origin="user",
            intent="answer",
            path="card",
            hub=hub,
            job_id=job_id,
        )
    return job_id, agent_id, turn_id


async def queue_on_lane(
    bot: BotRecord,
    agent: AgentRecord,
    text: str,
    *,
    origin: str,
    intent: str,
    path: str,
    hub: Hub,
    routine_id: str | None = None,
    job_id: str | None = None,
) -> str:
    """Queue ``text`` as the user's next message on ``agent``, without routing.

    The message gets the same chip a routed one would. The job starts now
    unless a new lane would go past the bot's parallel cap; then it waits
    like any held job. Returns the job id.
    """
    job_id = job_id if job_id is not None else new_id("job_")
    decision = RouteDecision(
        intent=intent,
        target_agent_id=agent.id,
        confidence=1.0,
        path=path,
    )
    await JobService().enqueue(
        job_id,
        bot.id,
        agent.id,
        text,
        origin=origin,
        route_decision_id=None,
        status="queued",
        routine_id=routine_id,
    )
    message_id, created = await _attach_user_message(job_id, agent, bot, text, decision)
    held = await _over_cap(bot.id, intent, agent)
    payload: dict[str, object] = {
        "job_id": job_id,
        "agent_id": agent.id,
        "bot_id": bot.id,
        "status": "queued",
    }
    if held:
        ahead = await _ahead(bot.id, job_id)
        payload["ahead"] = ahead
        payload["notice"] = f"queued: {ahead} ahead"
    await hub.emit("message.created", message_id, created)
    await hub.emit(
        "route.decided",
        message_id,
        {
            "message_id": message_id,
            "job_id": job_id,
            "agent_id": agent.id,
            "bot_id": bot.id,
            "intent": intent,
            "path": path,
        },
    )
    await hub.emit("job.queued", job_id, payload)
    if not held:
        _start(agent.id)
    return job_id


def _question_answer(
    payload: dict[str, object],
    *,
    option_id: str | None,
    text: str | None,
) -> tuple[str, dict[str, object]]:
    """The answer text and the stored answer. Exactly one of the two is given."""
    if (option_id is None) == (text is None):
        raise DomainError("invalid_params", "give option_id or text")
    if text is not None:
        cleaned = redact_message(text).strip()
        if cleaned == "":
            raise DomainError("invalid_params", "the answer is empty")
        return cleaned, {"text": cleaned}
    for option in _question_options(payload):
        if option.get("id") == option_id:
            label = redact_message(option.get("label", ""))
            return label, {"option_id": option_id, "text": label}
    raise DomainError("invalid_params", "unknown option")


def _question_options(payload: dict[str, object]) -> list[dict[str, str]]:
    raw = payload.get("options")
    if not isinstance(raw, list):
        return []
    found: list[dict[str, str]] = []
    for item in cast("list[object]", raw):
        if not isinstance(item, dict):
            continue
        body = cast("dict[object, object]", item)
        option_id = body.get("id")
        label = body.get("label")
        if isinstance(option_id, str) and isinstance(label, str):
            found.append({"id": option_id, "label": label})
    return found


async def _claim_question(pending_id: str, agent_id: str, answer: dict[str, object]) -> bool:
    """Resolve one question while it is still waiting. False when another answer won.

    The paused turn closes only once nothing that holds it is left, so the
    lane's other questions stay on their cards. The answer job is queued
    either way; the worker runs it once the turn is no longer waiting.
    """
    from sevn.runtime.turn_end import close_question_turns

    now = utcnow()
    async with open_session() as session:
        claimed = cast(
            "CursorResult[Any]",
            await session.execute(
                update(PendingRow)
                .where(PendingRow.id == pending_id)
                .where(PendingRow.status == "waiting")
                .values(status="resolved", answer=answer, resolved_at=now)
            ),
        )
        if claimed.rowcount != 1:
            await session.rollback()
            return False
        # close_question_turns leaves a turn alone while it still has a
        # blocking question or an approval to resume.
        await close_question_turns(session, agent_id, now)
        await session.flush()
        await _release_agent(session, agent_id, now)
        await session.commit()
    return True


async def _release_agent(session: AsyncSession, agent_id: str, now: datetime) -> None:
    """Set a waiting agent idle once none of its turns is still waiting."""
    agent = await session.get(AgentRow, agent_id)
    if agent is None or agent.status != "waiting":
        return
    still = await session.scalar(
        select(TurnRow.id)
        .where(TurnRow.agent_id == agent_id)
        .where(TurnRow.status == "waiting")
        .limit(1)
    )
    if still is not None:
        return
    agent.status = "idle"
    agent.last_activity_at = now
    apply_lifecycle(agent, "idle", now)


async def _resolve_answer(agent_id: str, text: str) -> None:
    from sevn.runtime.turn_end import close_question_turns

    now = utcnow()
    answer: dict[str, object] = {"text": text}
    async with open_session() as session:
        rows = list(
            await session.scalars(
                select(PendingRow)
                .where(PendingRow.agent_id == agent_id)
                .where(PendingRow.status == "waiting")
                .where(PendingRow.kind == "question")
            )
        )
        for row in rows:
            row.status = "resolved"
            row.answer = answer
            row.resolved_at = now
        turn_ids = {row.turn_id for row in rows}
        # Close the paused turn and its job. The answer is delivered as the
        # next user message by ``deliver``; leaving the turn waiting wedges
        # the agent because ``Worker._pump`` returns while a turn is waiting.
        await close_question_turns(session, agent_id, now)
        await session.flush()
        await _release_agent(session, agent_id, now)
        await session.commit()
    await _resume_answered(agent_id, turn_ids)


async def _resume_answered(agent_id: str, turn_ids: set[str]) -> None:
    """Resume a turn that paused on questions and approvals once nothing holds it."""
    from sevn.domain.pending import PendingService
    from sevn.runtime.base import ToolDecision
    from sevn.runtime.worker import current

    worker = current()
    if worker is None:
        return
    pending = PendingService()
    for turn_id in turn_ids:
        if not await pending.has_waiting(turn_id):
            pairs = await pending.decisions(turn_id)
            if pairs:
                worker.start_resume(
                    agent_id,
                    turn_id,
                    tuple(ToolDecision(tool_call_id=call_id, approved=ok) for call_id, ok in pairs),
                )


async def _agent_on_bot(bot_id: str, agent_id: str) -> AgentRecord:
    agent = await AgentService().get(agent_id)
    if agent.bot_id != bot_id:
        raise DomainError("not_found", "agent not found")
    return agent


async def _first_open(bot_id: str) -> AgentRecord | None:
    async with open_session() as session:
        agent_id = await session.scalar(
            select(AgentRow.id)
            .where(AgentRow.bot_id == bot_id)
            .where(AgentRow.status.in_(_OPEN))
            .order_by(AgentRow.created_at)
            .limit(1)
        )
    if agent_id is None:
        return None
    return await AgentService().get(agent_id)


async def _load_context(bot_id: str) -> RouterContext:
    bot = await BotService().get(bot_id)
    async with open_session() as session:
        agents = list(
            await session.scalars(
                select(AgentRow)
                .where(AgentRow.bot_id == bot_id)
                .where(AgentRow.status.in_(_OPEN))
                .order_by(AgentRow.created_at)
            )
        )
        agent_ids = [agent.id for agent in agents]
        admitted = await _admitted_lanes(session, bot_id)
        pending = await _questions(session, agent_ids)
        recent = await _recent(session, agent_ids)
    return RouterContext(
        bot_id=bot_id,
        open_agents=[
            OpenAgent(
                id=agent.id,
                title=agent.title,
                summary=agent.summary,
                status=agent.status,
                runtime=agent.runtime,
                starting=agent.status == "idle" and agent.id in admitted,
            )
            for agent in agents
        ],
        pending_questions=pending,
        recent_user_messages=recent,
        runtime=bot.runtime,
    )


async def _questions(session: AsyncSession, agent_ids: list[str]) -> list[PendingQuestion]:
    if len(agent_ids) == 0:
        return []
    rows = list(
        await session.scalars(
            select(PendingRow)
            .where(PendingRow.agent_id.in_(agent_ids))
            .where(PendingRow.status == "waiting")
            .where(PendingRow.kind == "question")
        )
    )
    return [PendingQuestion(agent_id=row.agent_id, asked_at=_aware(row.created_at)) for row in rows]


async def _recent(session: AsyncSession, agent_ids: list[str]) -> dict[str, list[str]]:
    recent: dict[str, list[str]] = {}
    for agent_id in agent_ids:
        rows = list(
            await session.scalars(
                select(Message)
                .where(Message.agent_id == agent_id)
                .where(Message.role == "user")
                .order_by(Message.created_at.desc())
                .limit(3)
            )
        )
        texts = [_part_text(row.parts) for row in reversed(rows)]
        recent[agent_id] = [text for text in texts if text != ""]
    return recent


async def _spawn(message: RoutedMessage, job_id: str) -> AgentRecord:
    title, summary = lane_text(message.text)
    return await AgentService().spawn(
        message.bot_id,
        origin_job_id=job_id,
        title=title,
        summary=summary,
    )


async def _attach_user_message(
    job_id: str,
    agent: AgentRecord,
    bot: BotRecord,
    text: str,
    decision: RouteDecision,
    *,
    consumed: bool = False,
    decision_id: str | None = None,
) -> tuple[str, dict[str, object]]:
    """Store the user message and its queued turn. Returns the id and its event payload."""
    now = utcnow()
    turn_id = new_id("turn_")
    message_id = new_id("msg_")
    parts = _message_parts(text, decision, agent.title)
    async with open_session() as session:
        session.add(
            TurnRow(
                id=turn_id,
                agent_id=agent.id,
                thread_id=agent.thread_id,
                job_ids=[job_id],
                status="done" if consumed else "queued",
                model=bot.model,
                usage={},
                model_messages=None,
                started_at=now,
                finished_at=now if consumed else None,
            )
        )
        await session.flush()
        session.add(
            Message(
                id=message_id,
                thread_id=agent.thread_id,
                turn_id=turn_id,
                agent_id=agent.id,
                role="user",
                author="user",
                parts=parts,
                created_at=now,
            )
        )
        if decision_id and decision.intent in {"steer", "queued_steer", "follow_up"}:
            log = await session.get(DecisionLog, decision_id)
            if log is not None:
                log.outcome = decision.intent
                log.answers = {**log.answers, "steer_injected": decision.intent == "steer"}
        session.add(RouteDecisionRow(id=new_id("rd_"), message_id=message_id, created_at=now))
        await session.commit()
    return message_id, {
        "message_id": message_id,
        "thread_id": agent.thread_id,
        "turn_id": turn_id,
        "agent_id": agent.id,
        "role": "user",
        "parts": parts,
    }


async def _job_for_message(message_id: str) -> tuple[str, str, str | None, str]:
    async with open_session() as session:
        message = await session.get(Message, message_id)
        if message is None:
            raise DomainError("not_found", "message not found")
        turn = await session.get(TurnRow, message.turn_id)
        if turn is None or len(turn.job_ids) == 0:
            raise DomainError("not_found", "job not found")
        job = await session.get(JobRow, turn.job_ids[0])
        if job is None:
            raise DomainError("not_found", "job not found")
        return job.id, job.to_bot_id, job.route_decision_id, job.status


async def _ahead(bot_id: str, job_id: str) -> int:
    async with open_session() as session:
        rows = list(
            await session.scalars(
                select(JobRow.id)
                .where(JobRow.to_bot_id == bot_id)
                .where(JobRow.status.in_(("queued", "started")))
                .where(JobRow.id != job_id)
            )
        )
    return len(rows)


def _aware(value: datetime) -> datetime:
    if value.tzinfo is None:
        return value.replace(tzinfo=UTC)
    return value


def _message_parts(text: str, decision: RouteDecision, title: str) -> list[dict[str, str]]:
    """Text plus the chip the chat reads from ``part.type``."""
    parts: list[dict[str, str]] = [{"type": "text", "text": text}]
    if decision.ask_user:
        choices = [
            {"label": label, "agent_id": target}
            for label, target in zip(decision.choices, decision.choice_targets, strict=False)
        ]
        parts.append({"type": "routing_ask", "choices": json.dumps(choices)})
        return parts
    parts.append({"type": "routing", "intent": decision.intent, "title": title})
    return parts


def _part_text(parts: list[object]) -> str:
    chunks: list[str] = []
    for part in parts:
        if not isinstance(part, dict):
            continue
        text = cast("dict[object, object]", part).get("text")
        if isinstance(text, str):
            chunks.append(text)
    return "\n".join(chunks)
