"""Bot provisioning and decisions made on a proposed profile."""

from collections.abc import Awaitable, Callable
from datetime import timedelta

from pydantic import BaseModel, Field
from sqlalchemy import func, select, text
from sqlalchemy.ext.asyncio import AsyncSession

from sevn.config import BotsSettings, Settings
from sevn.contracts.kinds import AccessName, NetworkFlag, RuntimeName
from sevn.domain.agents import AgentService, lane_text, spawn_agent_row
from sevn.domain.bots import BotRecord, BotService
from sevn.domain.errors import DomainError
from sevn.domain.ids import new_id
from sevn.domain.routines import build_routine
from sevn.domain.session import open_session
from sevn.genui.surfaces import BOT_REVIEW_PREFIX, stage_surface
from sevn.memory.store import MemoryStore
from sevn.secrets.redact_tools import redact_tool_result
from sevn.skills.library import SkillLibrary
from sevn.store.db import utcnow
from sevn.store.models import Bot, BotSkill, Event, Job, Message, PendingRequest, Turn
from sevn.tools.registry import TurnDeps

_ACCESS = {"isolated": 0, "workspace": 1, "full": 2}


class SeedRoutine(BaseModel):
    name: str
    schedule: str
    text: str
    timezone: str = "UTC"


class BotProposal(BaseModel):
    name: str = Field(min_length=1, max_length=200)
    title: str = ""
    scope: str = ""
    instructions: str = ""
    runtime: RuntimeName | None = None
    model: str | None = None
    access: AccessName | None = None
    network: NetworkFlag | None = None
    computer_use: bool = False
    folder_id: str | None = None
    first_task: str | None = None
    skills: list[str] = Field(default_factory=list)
    routines: list[SeedRoutine] = Field(default_factory=list[SeedRoutine])
    seed_memories: list[str] = Field(default_factory=list)


class ProposedCreation(BaseModel):
    pending_id: str
    profile: BotProposal


async def caller(deps: TurnDeps) -> BotRecord:
    agent = await AgentService().get(deps.agent_id)
    if agent.bot_id != deps.bot_id:
        raise DomainError("forbidden", "agent cannot manage bots for this creator")
    return await BotService().get(deps.bot_id)


def _check_access(creator: Bot | BotRecord, proposal: BotProposal) -> None:
    if (
        (proposal.access is not None and _ACCESS[proposal.access] > _ACCESS[creator.access])
        or (proposal.network == "on" and creator.network != "on")
        or proposal.computer_use
    ):
        raise DomainError("access_widening", "requested access exceeds the creator's access")


async def _check_creation(session: AsyncSession, creator: Bot, limits: BotsSettings) -> None:
    if not creator.can_create_bots or creator.paused:
        raise DomainError("forbidden", "bot cannot create other bots")
    if creator.creation_depth >= limits.max_creation_depth:
        raise DomainError("creation_depth_limit", "bot creation depth limit reached")
    count = await session.scalar(select(func.count(Bot.id)))
    if count is not None and count >= limits.max_count:
        raise DomainError("bot_count_limit", "host bot count limit reached")
    recent = await session.scalar(
        select(func.count(Bot.id)).where(
            Bot.created_by == creator.id, Bot.created_at >= utcnow() - timedelta(hours=1)
        )
    )
    if recent is not None and recent >= limits.creations_per_hour:
        raise DomainError("rate_limited", "bot creation rate limit reached")


async def _check(
    session: AsyncSession, bot_id: str, proposal: BotProposal, limits: BotsSettings
) -> Bot:
    creator = await session.get(Bot, bot_id)
    if creator is None:
        raise DomainError("not_found", "creator bot not found")
    _check_access(creator, proposal)
    await _check_creation(session, creator, limits)
    return creator


async def _create_request(
    deps: TurnDeps, proposal: BotProposal, source_message_id: str | None, limits: BotsSettings
) -> ProposedCreation:
    from sevn.genui.bot_review import review_messages
    from sevn.runtime.worker import current

    request_id = new_id("pending_")
    surface_id = BOT_REVIEW_PREFIX + request_id
    async with open_session() as session:
        await session.execute(text("BEGIN IMMEDIATE"))
        await _check(session, deps.bot_id, proposal, limits)
        turn = await session.get(Turn, deps.turn_id)
        if turn is None or turn.agent_id != deps.agent_id:
            raise DomainError("invalid_params", "bot creation requires the creator's active turn")
        profile = proposal.model_dump(mode="json")
        session.add(
            PendingRequest(
                id=request_id,
                turn_id=deps.turn_id,
                agent_id=deps.agent_id,
                kind="approval",
                payload={
                    "name": "bot.create",
                    "args": profile,
                    "profile": profile,
                    "creator_id": deps.bot_id,
                    "surface_id": surface_id,
                    "source_message_id": source_message_id,
                },
                status="waiting",
                created_at=utcnow(),
            )
        )
        _, events = await stage_surface(
            session,
            surface_id=surface_id,
            agent_id=deps.agent_id,
            turn_id=deps.turn_id,
            messages=review_messages(surface_id, profile),
        )
        event = Event(
            type="pending.created",
            entity=request_id,
            created_at=utcnow(),
            payload={
                "pending_id": request_id,
                "agent_id": deps.agent_id,
                "turn_id": deps.turn_id,
                "kind": "approval",
                "name": "bot.create",
                "args": profile,
            },
        )
        session.add(event)
        events.append(event)
        await session.commit()
    worker = current()
    if worker is not None:
        for update in events:
            await worker.hub.relay(update)
    return ProposedCreation(pending_id=request_id, profile=proposal)


async def create_bot(
    deps: TurnDeps,
    proposal: BotProposal,
    source_message_id: str | None = None,
    *,
    pending_id: str | None = None,
    publish_review: Callable[[], Awaitable[None]] | None = None,
    finish: Callable[[AsyncSession, PendingRequest], Awaitable[None]] | None = None,
) -> BotRecord | ProposedCreation:
    from sevn.runtime.worker import current

    creator = await caller(deps)
    limits = Settings.load().bots
    _check_access(creator, proposal)
    proposal = BotProposal.model_validate(redact_tool_result(proposal))
    skills = await resolve_setup_skills(creator, proposal.skills, include_workspace=False)
    if creator.approval_policy == "ask" and pending_id is None:
        return await _create_request(deps, proposal, source_message_id, limits)
    job: Job | None = None
    event: Event | None = None

    async def prepare(session: AsyncSession, row: Bot) -> None:
        nonlocal event, job
        parent = await _check(session, deps.bot_id, proposal, limits)
        if pending_id is None and parent.approval_policy == "ask":
            raise DomainError("forbidden", "creator now requires approval")
        if pending_id is not None:
            pending = await session.get(PendingRequest, pending_id)
            if pending is None or pending.status != "waiting":
                raise DomainError("pending_resolved", "pending request is resolved")
            pending.status = "resolved"
            pending.answer = {"decision": "approve", "bot_id": row.id}
            pending.resolved_at = utcnow()
            if finish is not None:
                await finish(session, pending)
        row.runtime = proposal.runtime or parent.runtime
        row.model = proposal.model or parent.model
        row.effort = parent.effort
        row.access = proposal.access or parent.access
        row.approval_policy = parent.approval_policy
        row.network = proposal.network or parent.network
        row.creation_depth = parent.creation_depth + 1
        row.created_by_agent_id = deps.agent_id
        row.created_from_message_id = source_message_id or await session.scalar(
            select(Message.id)
            .where(Message.turn_id == deps.turn_id, Message.role == "user")
            .order_by(Message.created_at.desc(), Message.id.desc())
            .limit(1)
        )
        event = Event(
            type="bot.updated",
            entity=row.id,
            payload={
                "bot_id": row.id,
                "name": row.name,
                "created_by": parent.id,
                "paused": False,
            },
            created_at=utcnow(),
        )
        session.add_all((row, event))
        if skills or proposal.routines or proposal.seed_memories:
            await session.flush()
            await apply_bot_setup(session, row.id, skills, proposal.routines)
            await MemoryStore().seed(session, row.id, proposal.seed_memories)
        if proposal.first_task:
            from sevn.tools.bots import new_peer_job

            await session.flush()
            title, summary = lane_text(proposal.first_task)
            agent = await spawn_agent_row(session, row, title=title, summary=summary)
            job = new_peer_job(row.id, agent.id, proposal.first_task)
            agent.origin_job_id = job.id
            session.add(job)

    child = await BotService().create(
        proposal.name,
        title=proposal.title,
        scope=proposal.scope,
        instructions=proposal.instructions,
        runtime=proposal.runtime or creator.runtime,
        model=proposal.model or creator.model,
        effort=creator.effort,
        access=proposal.access or creator.access,
        approval_policy=creator.approval_policy,
        network=proposal.network or creator.network,
        folder_id=proposal.folder_id,
        created_by=creator.id,
        prepare=prepare,
    )
    if publish_review is not None:
        await publish_review()
    worker = current()
    if worker is not None and event is not None:
        await worker.hub.relay(event)
    if job is not None:
        from sevn.tools.bots import notify_peer_job

        await notify_peer_job(job)
    return child


async def resolve_setup_skills(
    bot: BotRecord,
    names: list[str],
    *,
    include_workspace: bool,
) -> set[str]:
    if not names:
        return set()
    allowed = {
        entry.spec.name
        for entry in await SkillLibrary().entries(bot)
        if entry.problem is None and (include_workspace or entry.source != "workspace")
    }
    requested = set(names)
    if invalid := requested - allowed:
        raise DomainError("not_found", f"skill is unavailable: {', '.join(sorted(invalid))}")
    return requested


async def apply_bot_setup(
    session: AsyncSession,
    bot_id: str,
    skills: set[str],
    routines: list[SeedRoutine],
) -> None:
    for name in sorted(skills):
        skill = await session.get(BotSkill, (bot_id, name))
        if skill is None:
            session.add(BotSkill(bot_id=bot_id, name=name, enabled=True))
        else:
            skill.enabled = True
    session.add_all(
        build_routine(
            bot_id, name=item.name, schedule=item.schedule, timezone=item.timezone, text=item.text
        )
        for item in routines
    )


async def answer_creation(
    pending_id: str,
    decision: str,
    *,
    edits: dict[str, object],
    publish_review: Callable[[], Awaitable[None]],
    finish: Callable[[AsyncSession, PendingRequest], Awaitable[None]],
) -> bool:
    """Apply an owner decision on an independent bot proposal."""
    async with open_session() as session:
        await session.execute(text("BEGIN IMMEDIATE"))
        pending = await session.get(PendingRequest, pending_id)
        if pending is None or not isinstance(creator := pending.payload.get("creator_id"), str):
            return False
        if pending.kind != "approval" or pending.payload.get("name") != "bot.create":
            return False
        if pending.status != "waiting":
            raise DomainError("pending_resolved", "pending request is resolved")
        if decision == "deny":
            pending.status = "resolved"
            pending.answer = {"decision": "deny"}
            pending.resolved_at = utcnow()
            await finish(session, pending)
            await session.commit()
            await publish_review()
            return True
        deps = TurnDeps(bot_id=creator, agent_id=pending.agent_id, turn_id=pending.turn_id)
        source = pending.payload.get("source_message_id")
        original = BotProposal.model_validate(pending.payload["profile"])
        proposal = BotProposal.model_validate(original.model_dump() | edits)
    await create_bot(
        deps,
        proposal,
        source if isinstance(source, str) else None,
        pending_id=pending_id,
        publish_review=publish_review,
        finish=finish,
    )
    return True
