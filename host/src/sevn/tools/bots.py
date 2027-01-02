"""Route peer requests and combine their replies on the requesting agent."""

from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Protocol

from sqlalchemy import select, text, update
from sqlalchemy.ext.asyncio import AsyncSession

from sevn.config import Settings
from sevn.contracts.kinds import AccessName, NetworkFlag, RuntimeName
from sevn.decisions.base import RouteDecision
from sevn.decisions.log import last_decision_id
from sevn.domain.agents import AgentService
from sevn.domain.bots import BotRecord, BotService
from sevn.domain.errors import DomainError
from sevn.domain.ids import new_id
from sevn.domain.routing import RoutedMessage, RouterContext, register_source_rule, route
from sevn.domain.session import open_session
from sevn.log import logger, redact_message, redact_string
from sevn.observability.spans import job_traceparent
from sevn.secrets.redact_tools import redact_tool_result
from sevn.store.db import utcnow
from sevn.store.models import Agent, Bot, Job, Turn
from sevn.tools.bot_profiles import (
    BotProposal,
    ProposedCreation,
    SeedRoutine,
    apply_bot_setup,
    caller,
    create_bot,
    resolve_setup_skills,
)
from sevn.tools.registry import TurnDeps, register_toolset

_HOP_LIMIT = 8
_HELD = "bot_reply_held"
type Group = tuple[str, str]


@dataclass(frozen=True)
class PeerJob:
    id: str
    to_bot_id: str
    agent_id: str


class _Clock(Protocol):
    def call_later(self, delay: float, callback: Callable[[], Awaitable[None]]) -> object: ...


_clock: _Clock | None = None
_timers: dict[Group, asyncio.TimerHandle | None] = {}


def set_fanout_clock(clock: _Clock | None) -> None:
    global _clock
    for handle in _timers.values():
        if handle is not None:
            handle.cancel()
    _timers.clear()
    _clock = clock


def _reply_rule(message: RoutedMessage, _context: RouterContext | None) -> RouteDecision | None:
    if message.reply_to_agent_id:
        return RouteDecision("follow_up", message.reply_to_agent_id, 1.0, "rule:bot_reply")
    return None


register_source_rule("bot", _reply_rule, 0)


async def _parent(session: AsyncSession, deps: TurnDeps, parent_job_id: str | None) -> Job:
    if parent_job_id is None:
        turn = await session.get(Turn, deps.turn_id)
        if turn is None or turn.agent_id != deps.agent_id or not turn.job_ids:
            raise DomainError("invalid_params", "bot message has no active sender job")
        parent_job_id = turn.job_ids[0]
    parent = await session.get(Job, parent_job_id)
    if parent is None or parent.agent_id != deps.agent_id or parent.to_bot_id != deps.bot_id:
        raise DomainError("not_found", "sender job not found")
    return parent


def new_peer_job(
    bot_id: str,
    agent_id: str,
    body: str,
    *,
    origin: str = "bot",
    root: str | None = None,
    reply_agent: str | None = None,
    reply_to: str | None = None,
    expects_reply: bool = False,
    hop: int = 0,
    decision_id: str | None = None,
) -> Job:
    return Job(
        id=new_id("job_"),
        to_bot_id=bot_id,
        agent_id=agent_id,
        route_decision_id=decision_id,
        origin=origin,
        text=redact_message(body),
        attachments=[],
        reply_to=reply_to,
        expects_reply=expects_reply,
        hop=hop,
        root_job_id=root,
        reply_to_agent_id=reply_agent,
        status="waiting" if origin == _HELD else "queued",
        created_at=utcnow(),
        trace_parent=job_traceparent(),
    )


def _result(row: Job) -> PeerJob:
    if row.agent_id is None:
        raise DomainError("invalid_params", "peer job has no receiving agent")
    return PeerJob(row.id, row.to_bot_id, row.agent_id)


async def notify_peer_job(row: Job) -> None:
    from sevn.runtime.worker import current

    worker = current()
    if worker is not None and row.agent_id is not None:
        await worker.hub.emit(
            "job.queued",
            row.id,
            {
                "job_id": row.id,
                "agent_id": row.agent_id,
                "bot_id": row.to_bot_id,
                "status": "queued",
            },
        )
        worker.kick(row.agent_id)


def _delay(started: datetime) -> float:
    actual = started if started.tzinfo is not None else started.replace(tzinfo=UTC)
    return max(0, Settings.load().bots.fanout_timeout_seconds - (utcnow() - actual).total_seconds())


def _schedule(group: Group, delay: float) -> None:
    if group in _timers:
        return

    async def expire() -> None:
        _timers.pop(group, None)
        await _deliver_group(group, expired=True)

    def start() -> None:
        task = asyncio.create_task(expire())
        task.add_done_callback(_report_failure)

    if _clock is not None:
        _clock.call_later(Settings.load().bots.fanout_timeout_seconds, expire)
        _timers[group] = None
    else:
        _timers[group] = asyncio.get_running_loop().call_later(delay, start)


def _report_failure(task: asyncio.Task[None]) -> None:
    if not task.cancelled() and task.exception() is not None:
        logger.error("bot reply delivery failed")


async def bot_message(
    deps: TurnDeps,
    *,
    to_bot_id: str,
    text: str,
    expects_reply: bool = True,
    reply_to: str | None = None,
    parent_job_id: str | None = None,
) -> PeerJob:
    if to_bot_id == deps.bot_id:
        raise DomainError("sender_loop", "cannot deliver a bot task to its sender")
    if not text.strip():
        raise DomainError("invalid_params", "bot message text is required")
    if reply_to is not None:
        return await _reply(deps, to_bot_id, text, reply_to)

    async with open_session() as session:
        parent = await _parent(session, deps, parent_job_id)
        hop = parent.hop + 1
        if hop > _HOP_LIMIT:
            raise DomainError("hop_limit", "bot message hop limit reached")
        root = parent.id

    bot = await BotService().get(to_bot_id)
    body = redact_message(text)
    routed = RoutedMessage(
        text=body,
        author=deps.bot_id,
        created_at=utcnow(),
        source="bot",
        new_agent=False,
        reply_to=None,
        reply_to_agent_id=None,
        agent_id=None,
        bot_id=bot.id,
    )
    before = last_decision_id()
    decision = await route(routed, "bot")
    decision_id = last_decision_id()
    agents = AgentService()
    target = await agents.get(decision.target_agent_id) if decision.target_agent_id else None
    if target is None or target.bot_id != bot.id or target.status in {"done", "archived"}:
        target = await agents.spawn(bot.id, title=body[:60])
    row = new_peer_job(
        bot.id,
        target.id,
        body,
        root=root,
        reply_agent=deps.agent_id if expects_reply else None,
        expects_reply=expects_reply,
        hop=hop,
        decision_id=decision_id if decision_id != before else None,
    )
    async with open_session() as session:
        session.add(row)
        await session.commit()
    if expects_reply:
        _schedule((root, deps.agent_id), _delay(row.created_at))
    await notify_peer_job(row)
    return _result(row)


async def _reply(deps: TurnDeps, bot_id: str, body: str, request_id: str) -> PeerJob:
    async with open_session() as session:
        await session.execute(text("BEGIN IMMEDIATE"))
        request = await session.get(Job, request_id)
        if (
            request is None
            or request.origin != "bot"
            or request.agent_id != deps.agent_id
            or request.to_bot_id != deps.bot_id
            or not request.expects_reply
            or request.reply_to_agent_id is None
            or request.root_job_id is None
        ):
            raise DomainError("not_found", "reply request not found")
        receiver = await session.get(Agent, request.reply_to_agent_id)
        if receiver is None or receiver.bot_id != bot_id:
            raise DomainError("not_found", "reply recipient not found")
        turn = await session.get(Turn, deps.turn_id) if deps.turn_id else None
        active = (
            await session.get(Job, turn.job_ids[0])
            if turn is not None and turn.agent_id == deps.agent_id and turn.job_ids
            else None
        )
        hop = max(request.hop, active.hop if active is not None else 0) + 1
        if hop > _HOP_LIMIT:
            raise DomainError("hop_limit", "bot message hop limit reached")
        group = (request.root_job_id, receiver.id)
        prior = await session.scalar(
            select(Job).where(Job.origin == _HELD, Job.reply_to == request.id)
        )
        if prior is not None:
            return _result(prior)
        held = new_peer_job(
            bot_id,
            receiver.id,
            _format_reply(body),
            origin=_HELD,
            root=group[0],
            reply_agent=receiver.id,
            reply_to=request.id,
            hop=hop,
        )
        session.add(held)
        await session.commit()
    await _deliver_group(group)
    return _result(held)


def _format_reply(body: str) -> str:
    fields = ("Outcome", "Result", "Proof", "Needs")
    result = body.strip()
    if not result.splitlines()[0].startswith(tuple(f"{field}:" for field in fields)):
        result = f"Outcome: {result}"
    for field in fields:
        if not any(line.startswith(f"{field}:") for line in result.splitlines()):
            result += f"\n{field}:"
    return result


async def _deliver_group(group: Group, *, expired: bool = False) -> None:
    root, receiver = group
    async with open_session() as session:
        await session.execute(text("BEGIN IMMEDIATE"))
        records = list(
            await session.scalars(
                select(Job)
                .where(Job.root_job_id == root, Job.reply_to_agent_id == receiver)
                .order_by(Job.created_at, Job.id)
            )
        )
        held = [row for row in records if row.origin == _HELD and row.status == "waiting"]
        if not held:
            return
        delivered = any(row.origin == "bot" and row.reply_to == root for row in records)
        if delivered:
            for row in held:
                row.status = "done"
                row.finished_at = utcnow()
            await session.commit()
            return
        asks = [row for row in records if row.origin == "bot" and row.expects_reply]
        pending = {row.id for row in asks}
        expired = expired or any(_delay(row.created_at) == 0 for row in asks)
        received = {row.reply_to for row in held}
        parent = await session.get(Job, root)
        if not expired and (
            pending - received or (parent is not None and parent.status == "started")
        ):
            return
        receiver_row = await session.get(Agent, receiver)
        if receiver_row is None:
            return
        body = "\n\n".join(row.text for row in held)
        decision = _reply_rule(
            RoutedMessage(
                text=body,
                author="bot",
                created_at=utcnow(),
                source="bot",
                new_agent=False,
                reply_to=root,
                reply_to_agent_id=receiver,
                agent_id=None,
                bot_id=receiver_row.bot_id,
            ),
            None,
        )
        if decision is None or decision.target_agent_id is None:
            return
        result = new_peer_job(
            receiver_row.bot_id,
            decision.target_agent_id,
            body,
            root=root,
            reply_agent=receiver,
            reply_to=root,
            hop=max(row.hop for row in held),
        )
        session.add(result)
        for row in held:
            row.status = "done"
            row.finished_at = utcnow()
        await session.commit()
    handle = _timers.pop(group, None)
    if handle is not None:
        handle.cancel()
    await notify_peer_job(result)


async def settle_peer_replies(job_id: str, agent_id: str) -> None:
    await _deliver_group((job_id, agent_id))


async def complete_peer_job(job_id: str, agent_id: str, bot_id: str, output: str) -> None:
    await settle_peer_replies(job_id, agent_id)
    if not output.strip():
        return
    async with open_session() as session:
        job = await session.get(Job, job_id)
        if (
            job is None
            or job.origin != "bot"
            or not job.expects_reply
            or job.reply_to_agent_id is None
        ):
            return
        sender = await session.get(Agent, job.reply_to_agent_id)
        if sender is None:
            return
        recipient = sender.bot_id
    try:
        await bot_message(
            TurnDeps(bot_id=bot_id, agent_id=agent_id),
            to_bot_id=recipient,
            text=output,
            reply_to=job_id,
        )
    except DomainError as exc:
        logger.info("bot reply not delivered: {}", exc.code)


async def recover_peer_replies() -> None:
    async with open_session() as session:
        rows = list(
            await session.scalars(
                select(Job)
                .where(Job.origin == _HELD, Job.status == "waiting")
                .order_by(Job.created_at, Job.id)
            )
        )
        for row in rows:
            if row.root_job_id is not None and row.reply_to_agent_id is not None:
                request = await session.get(Job, row.reply_to) if row.reply_to else None
                started = request.created_at if request is not None else row.created_at
                _schedule((row.root_job_id, row.reply_to_agent_id), _delay(started))


def _bot_tools(deps: TurnDeps) -> dict[str, object]:
    async def message(
        to_bot_id: str, text: str, expects_reply: bool = True, reply_to: str | None = None
    ) -> dict[str, str]:
        """Send a peer task or reply. Finish the current turn after sending peer messages."""
        try:
            sent = await bot_message(
                deps,
                to_bot_id=to_bot_id,
                text=text,
                expects_reply=expects_reply,
                reply_to=reply_to,
            )
        except DomainError as exc:
            return {"error": exc.code, "message": str(exc)}
        return {"job_id": sent.id, "agent_id": sent.agent_id}

    return {"bot.message": message}


register_toolset("bot_messages", _bot_tools, {"bot.message"})


async def bot_create(
    deps: TurnDeps,
    *,
    name: str,
    title: str = "",
    scope: str = "",
    instructions: str = "",
    runtime: RuntimeName | None = None,
    model: str | None = None,
    access: AccessName | None = None,
    network: NetworkFlag | None = None,
    computer_use: bool = False,
    folder_id: str | None = None,
    first_task: str | None = None,
    skills: list[str] | None = None,
    routines: list[SeedRoutine] | None = None,
    seed_memories: list[str] | None = None,
    source_message_id: str | None = None,
) -> BotRecord | ProposedCreation:
    """Create a bot, or propose it for the owner to review."""
    return await create_bot(
        deps,
        BotProposal(
            name=name,
            title=title,
            scope=scope,
            instructions=instructions,
            runtime=runtime,
            model=model,
            access=access,
            network=network,
            computer_use=computer_use,
            folder_id=folder_id,
            first_task=first_task,
            skills=skills or [],
            routines=routines or [],
            seed_memories=seed_memories or [],
        ),
        source_message_id,
    )


async def _managed_bot(deps: TurnDeps, bot_id: str) -> BotRecord:
    creator = await caller(deps)
    bot = await BotService().get(bot_id)
    if creator.id != bot.created_by:
        raise DomainError("not_creator", "bot can only manage bots it created")
    return bot


async def bot_retire(deps: TurnDeps, *, bot_id: str) -> BotRecord:
    from sevn.runtime.worker import current

    await _managed_bot(deps, bot_id)
    child, changed = await BotService().update(bot_id, paused=True, fields={"paused"})
    worker = current()
    if worker is not None and changed:
        await worker.hub.emit("bot.updated", bot_id, {"bot_id": bot_id, **changed})
    for agent in await AgentService().list(bot_id):
        if worker is not None:
            await worker.cancel_agent(agent.id)
        await AgentService().set_status(agent.id, "archived")
    async with open_session() as session:
        await session.execute(
            update(Job)
            .where(
                Job.to_bot_id == bot_id,
                Job.status.in_(("queued", "waiting")),
            )
            .values(status="cancelled")
        )
        await session.commit()
    return child


def _profile(record: BotRecord) -> dict[str, object]:
    return record.model_dump(mode="json", exclude={"workspace_path"})


def _bot_admin_tools(deps: TurnDeps) -> dict[str, object]:
    async def create(
        name: str,
        title: str = "",
        scope: str = "",
        instructions: str = "",
        runtime: RuntimeName | None = None,
        model: str | None = None,
        access: AccessName | None = None,
        network: NetworkFlag | None = None,
        computer_use: bool = False,
        folder_id: str | None = None,
        first_task: str | None = None,
        skills: list[str] | None = None,
        routines: list[SeedRoutine] | None = None,
        seed_memories: list[str] | None = None,
    ) -> dict[str, object]:
        """Create a child bot with these defaults or propose it for owner approval."""
        result = await bot_create(
            deps,
            name=name,
            title=title,
            scope=scope,
            instructions=instructions,
            runtime=runtime,
            model=model,
            access=access,
            network=network,
            computer_use=computer_use,
            folder_id=folder_id,
            first_task=first_task,
            skills=skills,
            routines=routines,
            seed_memories=seed_memories,
        )
        return _profile(result) if isinstance(result, BotRecord) else result.model_dump(mode="json")

    async def get(bot_id: str) -> dict[str, object]:
        """Show a bot that you created."""
        return _profile(await _managed_bot(deps, bot_id))

    async def list_bots() -> list[dict[str, object]]:
        """List the bots you created."""
        creator = await caller(deps)
        return [_profile(bot) for bot in await BotService().list() if bot.created_by == creator.id]

    async def update_bot(
        bot_id: str,
        name: str | None = None,
        title: str | None = None,
        scope: str | None = None,
        instructions: str | None = None,
        model: str | None = None,
        skills: list[str] | None = None,
        routines: list[SeedRoutine] | None = None,
    ) -> dict[str, object]:
        """Update the profile of a bot you created."""
        from sevn.runtime.worker import current

        child = await _managed_bot(deps, bot_id)
        wanted = await resolve_setup_skills(child, skills or [], include_workspace=True)
        schedules = [
            SeedRoutine.model_validate(redact_tool_result(item)) for item in routines or []
        ]

        async def setup(session: AsyncSession, row: Bot) -> None:
            if row.created_by != deps.bot_id:
                raise DomainError("not_creator", "bot can only manage bots it created")
            await apply_bot_setup(session, row.id, wanted, schedules)

        fields = {
            key: redact_string(value)
            for key, value in {
                "name": name,
                "title": title,
                "scope": scope,
                "instructions": instructions,
                "model": model,
            }.items()
            if value is not None
        }
        record, changed = await BotService().update(
            bot_id,
            fields=set(fields),
            name=fields.get("name"),
            title=fields.get("title"),
            scope=fields.get("scope"),
            instructions=fields.get("instructions"),
            model=fields.get("model"),
            prepare=setup if wanted or schedules else None,
        )
        worker = current()
        if worker is not None and changed:
            await worker.hub.emit("bot.updated", bot_id, {"bot_id": bot_id, **changed})
        return _profile(record)

    async def retire(bot_id: str) -> dict[str, object]:
        """Stop and archive a bot you created. Its workspace is preserved."""
        return _profile(await bot_retire(deps, bot_id=bot_id))

    return {
        "bot.create": create,
        "bot.get": get,
        "bot.list": list_bots,
        "bot.update": update_bot,
        "bot.retire": retire,
    }


register_toolset(
    "bot_provisioning",
    _bot_admin_tools,
    {"bot.create", "bot.get", "bot.list", "bot.update", "bot.retire"},
)
