"""Per-agent turn pump and the host-wide running cap (D7)."""

from __future__ import annotations

import asyncio
from contextlib import suppress
from dataclasses import dataclass
from datetime import UTC

from sqlalchemy import select

from sevn.config import Settings
from sevn.contracts.kinds import RuntimeName
from sevn.domain.agents import AgentService, occupying, queued_agent_ids
from sevn.domain.bots import BotService
from sevn.domain.errors import DomainError
from sevn.domain.jobs import EVAL_ORIGIN, job_lock, park_job
from sevn.domain.session import open_session
from sevn.log import logger
from sevn.observability.spans import detached_context
from sevn.protocol.hub import Hub
from sevn.routines.outcomes import finish_run
from sevn.runtime.base import Runtime, ToolDecision
from sevn.runtime.procs import opencode_models
from sevn.runtime.runtimes.acp import AcpRuntime
from sevn.runtime.runtimes.claude import ClaudeRuntime, installed_client
from sevn.runtime.runtimes.codex import CodexRuntime
from sevn.runtime.runtimes.pydantic_ai import PydanticAIRuntime
from sevn.runtime.turn import RuntimeSelection, TurnRunner
from sevn.runtime.turn_end import cancel_persisted, record_turn_failure
from sevn.store.db import utcnow
from sevn.store.models import Agent as AgentRow
from sevn.store.models import Job as JobRow
from sevn.store.models import Turn as TurnRow


class _Board:
    """Partial text and cancel flags for turns this worker has opened."""

    def __init__(self) -> None:
        self._text: dict[str, str] = {}
        self._agent: dict[str, str] = {}
        self._cancelled: set[str] = set()
        self._tasks: dict[str, asyncio.Task[object]] = {}

    def open_turn(self, turn_id: str, agent_id: str) -> None:
        self._agent[turn_id] = agent_id
        self._text[turn_id] = ""
        task = asyncio.current_task()
        if task is not None:
            self._tasks[turn_id] = task

    def append(self, turn_id: str, text: str) -> None:
        self._text[turn_id] = self._text.get(turn_id, "") + text

    def text(self, turn_id: str) -> str:
        return self._text.get(turn_id, "")

    def cancel(self, turn_id: str) -> None:
        self._cancelled.add(turn_id)

    def cancelled(self, turn_id: str) -> bool:
        return turn_id in self._cancelled

    def agent_id(self, turn_id: str) -> str | None:
        return self._agent.get(turn_id)

    def task(self, turn_id: str) -> asyncio.Task[object] | None:
        return self._tasks.get(turn_id)

    def forget(self, turn_id: str) -> None:
        self._tasks.pop(turn_id, None)
        self._text.pop(turn_id, None)
        self._agent.pop(turn_id, None)
        self._cancelled.discard(turn_id)


@dataclass(frozen=True, slots=True)
class _Pin:
    runtime: RuntimeName | None
    model: str | None


class Worker:
    """Run queued jobs one turn at a time per agent, up to the host cap."""

    def __init__(self, hub: Hub, runtime: Runtime | None = None) -> None:
        self.hub = hub
        self._override = runtime
        self._pydantic = PydanticAIRuntime()
        self._claude = ClaudeRuntime(client=installed_client(), hub=hub)
        self._codex = CodexRuntime(hub=hub)
        self._acp = AcpRuntime(hub=hub)
        self._active_runtime: dict[str, Runtime] = {}
        self._slots = asyncio.Semaphore(_max_running_turns())
        self._locks: dict[str, asyncio.Lock] = {}
        self._tasks: dict[str, asyncio.Task[None]] = {}
        self._resumes: set[asyncio.Task[None]] = set()
        self._again: set[str] = set()
        self._admission = asyncio.Lock()
        self._lane_cancel = asyncio.Lock()
        self._cancelling_agents: set[str] = set()
        self._reserved: set[str] = set()
        self._board = _Board()
        self._pins: dict[str, _Pin] = {}
        self._closed = False

    @property
    def closed(self) -> bool:
        return self._closed

    async def cli_models(self) -> list[tuple[str, str, str]]:
        codex, opencode = await asyncio.gather(self._codex.list_models(), opencode_models())
        return [(identifier, "codex", name) for identifier, name in codex] + opencode

    async def steer(self, agent_id: str, text: str) -> bool:
        """Inject ``text`` into a running pydantic turn. Claude queues instead."""
        if self._override is not None:
            return False
        runtime = await self._choose(agent_id)
        if runtime is self._codex:
            return await self._codex.steer(agent_id, text)
        if runtime is self._acp:
            return await self._acp.steer(agent_id, text)
        if runtime is not self._pydantic:
            logger.info("steer queued; this runtime has no live enqueue")
            return False
        return self._pydantic.enqueue(agent_id, text)

    async def interrupt_and_requeue(
        self, job_id: str, agent_id: str, *, start_new: bool = False
    ) -> None:
        """Cancel the open turn for ``job_id`` and leave that job queued on ``agent_id``.

        A waiting turn is cancelled too, so its pending requests are resolved
        and the old agent is not left waiting on a job it no longer owns.
        """
        async with job_lock(job_id):
            async with open_session() as session:
                job = await session.get(JobRow, job_id)
                if job is None:
                    raise DomainError("not_found", "job not found")
                if job.status in {"done", "cancelled", "failed"}:
                    raise DomainError("invalid_params", "message already finished")
            turn_id = await _open_turn_for_job(job_id)
            if turn_id is not None:
                if await self._cancel(turn_id) != "cancelled":
                    raise DomainError("invalid_params", "message already finished")
            await park_job(job_id, agent_id, start_new=start_new)

    def pin(self, agent_id: str, *, runtime: RuntimeName | None, model: str | None) -> None:
        """Run this agent's turns on ``runtime`` / ``model`` instead of the bot's (eval cases).

        A pinned agent has no failover backup. ``unpin`` restores the bot's choice.
        Only a worker that pinned an agent claims its eval jobs, so a host on the
        same store leaves an eval runner's jobs alone, and that worker claims nothing
        else of the agent.
        """
        self._pins[agent_id] = _Pin(runtime, model)

    def unpin(self, agent_id: str) -> None:
        self._pins.pop(agent_id, None)

    def kick(self, agent_id: str) -> None:
        """Wake the agent's pump. Safe to call again while a turn is running."""
        if self._closed or agent_id in self._cancelling_agents:
            return
        self._again.add(agent_id)
        task = self._tasks.get(agent_id)
        if task is None or task.done():
            started = asyncio.create_task(self._pump(agent_id), context=detached_context())
            started.add_done_callback(_log_task)
            self._tasks[agent_id] = started

    async def settle(self, agent_id: str) -> None:
        """Let a kicked pump run until it finishes or blocks on the model."""
        task = self._tasks.get(agent_id)
        if task is None:
            return
        for _ in range(_SETTLE_TURNS):
            if task.done():
                return
            await _cede()

    def start_resume(
        self,
        agent_id: str,
        turn_id: str,
        decisions: tuple[ToolDecision, ...],
    ) -> None:
        """Continue an approved turn without holding the request that answered it."""
        if self._closed or agent_id in self._cancelling_agents:
            return
        task = asyncio.create_task(
            self.resume(agent_id, turn_id, decisions), context=detached_context()
        )
        self._resumes.add(task)
        task.add_done_callback(self._resumes.discard)

    async def aclose(self) -> None:
        """Stop pumps. Does not close the hub."""
        self._closed = True
        tasks = [task for task in (*self._tasks.values(), *self._resumes) if not task.done()]
        for task in tasks:
            task.cancel()
        for task in tasks:
            with suppress(asyncio.CancelledError):
                await task
        self._tasks.clear()
        self._resumes.clear()
        await self._codex.aclose()

    async def resume(
        self,
        agent_id: str,
        turn_id: str,
        decisions: tuple[ToolDecision, ...],
    ) -> None:
        try:
            async with self._lock(agent_id):
                if self._closed or agent_id in self._cancelling_agents:
                    return
                async with self._slots:
                    runtime = await self._choose(agent_id)
                    selection = None
                    if self._override is None:
                        async with open_session() as session:
                            stored = await session.get(TurnRow, turn_id)
                        if stored is not None and stored.runtime is not None:
                            name = stored.runtime
                            runtime = self._for_runtime(name)
                            selection = RuntimeSelection(
                                name, stored.model, runtime, transfer=False
                            )
                    self._active_runtime[agent_id] = runtime
                    runner = TurnRunner(self.hub, runtime, watch=self._board, selection=selection)
                    try:
                        await runner.resume(turn_id, decisions)
                    except Exception as exc:  # noqa: BLE001 — record the failure, then continue
                        logger.exception("turn failed")
                        await record_turn_failure(self.hub, exc, turn_id=turn_id)
                    finally:
                        self._active_runtime.pop(agent_id, None)
        finally:
            await self._release(agent_id)

    async def cancel_agent(self, agent_id: str) -> None:
        """Stop the lane and its queued follow-ups before marking it done."""
        async with self._lane_cancel:
            self._cancelling_agents.add(agent_id)
            try:
                async with open_session() as session:
                    jobs = list(
                        await session.scalars(
                            select(JobRow.id).where(
                                JobRow.agent_id == agent_id,
                                JobRow.status.in_(("queued", "started")),
                            )
                        )
                    )
                for job_id in jobs:
                    async with job_lock(job_id):
                        async with open_session() as session:
                            job = await session.get(JobRow, job_id)
                            if job is None or job.agent_id != agent_id:
                                continue
                            turns = list(
                                await session.scalars(
                                    select(TurnRow).where(
                                        TurnRow.agent_id == agent_id,
                                        TurnRow.status.in_(("queued", "running", "waiting")),
                                    )
                                )
                            )
                        for turn in turns:
                            if job_id in turn.job_ids:
                                await self._cancel(turn.id)
                        async with open_session() as session:
                            job = await session.get(JobRow, job_id)
                            if (
                                job is not None
                                and job.agent_id == agent_id
                                and job.status == "queued"
                            ):
                                finished_at = utcnow()
                                job.status = "cancelled"
                                job.finished_at = finished_at
                                if job.routine_id is not None:
                                    await finish_run(
                                        session, job.id, status="cancelled", when=finished_at
                                    )
                                await session.commit()
                await AgentService().set_status(agent_id, "done")
            finally:
                self._cancelling_agents.discard(agent_id)
            # Messages arriving after the cancellation snapshot are new work.
            await self._release(agent_id)

    async def cancel(self, turn_id: str) -> str:
        """Serialize cancellation with claiming and registering the turn."""
        async with open_session() as session:
            turn = await session.get(TurnRow, turn_id)
            if turn is None:
                raise DomainError("not_found", "turn not found")
            job_id = next(iter(turn.job_ids), None)
        if job_id is None:
            return await self._cancel(turn_id)
        async with job_lock(job_id):
            return await self._cancel(turn_id)

    async def _cancel(self, turn_id: str) -> str:
        """Stop live execution before releasing locks or waking queued work."""
        status = await _turn_status(turn_id)
        if status in {"done", "cancelled", "failed", "interrupted"}:
            return status
        live = self._board.agent_id(turn_id)
        task = self._board.task(turn_id)
        self._board.cancel(turn_id)
        if live is not None:
            runtime = await self._choose(live)
            if self._board.agent_id(turn_id) == live:
                await runtime.interrupt(live)
                if (
                    task is not None
                    and task is not asyncio.current_task()
                    and self._board.task(turn_id) is task
                ):
                    if not task.done() and not task.cancelling():
                        task.cancel()
                    with suppress(asyncio.CancelledError):
                        await task
        status = await cancel_persisted(self.hub, turn_id)
        if status == "cancelled" or live is not None:
            await self._release(live if live is not None else await _agent_for_turn(turn_id))
        return status

    async def snapshot(self, turn_id: str) -> tuple[str, str]:
        status = await _turn_status(turn_id)
        return self._board.text(turn_id), status

    def _lock(self, agent_id: str) -> asyncio.Lock:
        lock = self._locks.get(agent_id)
        if lock is None:
            lock = asyncio.Lock()
            self._locks[agent_id] = lock
        return lock

    async def _pump(self, agent_id: str) -> None:
        async with self._lock(agent_id):
            while not self._closed and agent_id not in self._cancelling_agents:
                self._again.discard(agent_id)
                if await _agent_is_waiting(agent_id):
                    if agent_id in self._again:
                        continue
                    return
                job_id = await _next_queued(agent_id, evals=agent_id in self._pins)
                if job_id is None:
                    if agent_id in self._again:
                        continue
                    return
                if not await self._reserve(agent_id):
                    if agent_id in self._again:
                        continue
                    return
                try:
                    async with self._slots:
                        stuck = await self._run(job_id, agent_id)
                finally:
                    self._reserved.discard(agent_id)
                if stuck:
                    logger.error("job stayed queued after its turn")
                    return
                await self._open_slots(agent_id)

    async def _reserve(self, agent_id: str) -> bool:
        """Serialize admission until the runner persists the running status."""
        async with self._admission:
            agent = await AgentService().get(agent_id)
            async with open_session() as session:
                active = set(
                    await session.scalars(
                        select(AgentRow.id).where(
                            AgentRow.bot_id == agent.bot_id,
                            AgentRow.status.in_(("running", "waiting")),
                        )
                    )
                )
                reserved = set(
                    await session.scalars(
                        select(AgentRow.id).where(
                            AgentRow.bot_id == agent.bot_id, AgentRow.id.in_(self._reserved)
                        )
                    )
                )
            if len((active | reserved) - {agent_id}) >= Settings.load().bots.max_parallel_agents:
                return False
            self._reserved.add(agent_id)
            return True

    async def _release(self, agent_id: str) -> None:
        """A turn outside the pump ended: wake this lane, then the lanes queued on its slot.

        The pump frees a slot itself after an ordinary job. A resumed approval, a
        cancelled waiting turn or an interrupted pump frees one without passing
        through it.
        """
        self.kick(agent_id)
        if self._closed:
            return
        try:
            await self._open_slots(agent_id)
        except Exception:  # noqa: BLE001 — a failed wake-up must not fail the resume or cancel
            logger.exception("could not wake queued lanes")

    async def _run(self, job_id: str, agent_id: str) -> bool:
        """Run one job. True means it is still queued and must not be retried in a loop."""
        try:
            selection, backup = await self._select_runtime(agent_id)
            runtime = self._override or selection.adapter
            self._active_runtime[agent_id] = runtime

            def use_runtime(runtime: Runtime) -> None:
                self._active_runtime[agent_id] = runtime

            runner = TurnRunner(
                self.hub,
                runtime,
                watch=self._board,
                selection=None if self._override is not None else selection,
                backup=None if self._override is not None else backup,
                on_runtime=use_runtime,
            )
            await runner.run(job_id, agent_id=agent_id)
        except Exception as exc:  # noqa: BLE001 — one failed turn must not stop the agent pump
            logger.exception("turn failed")
            await record_turn_failure(self.hub, exc, job_id=job_id)
            return await _job_queued(job_id)
        finally:
            self._active_runtime.pop(agent_id, None)
        return False

    async def _select_runtime(
        self, agent_id: str
    ) -> tuple[RuntimeSelection, RuntimeSelection | None]:
        agent = await AgentService().get(agent_id)
        bot = await BotService().get(agent.bot_id)
        pin = self._pins.get(agent_id)
        if pin is not None:
            name = pin.runtime or agent.runtime
            chosen = RuntimeSelection(
                name, pin.model or bot.model, self._for_runtime(name), transfer=False
            )
            return chosen, None
        async with open_session() as session:
            previous = await session.scalar(
                select(TurnRow.runtime)
                .where(
                    TurnRow.agent_id == agent_id,
                    TurnRow.finished_at.is_not(None),
                    # Skips turns that no runtime completed. A steering message has one of its
                    # own, newer than the turn it steered.
                    TurnRow.runtime.is_not(None),
                )
                .order_by(TurnRow.started_at.desc())
                .limit(1)
            )
            failed_over = await session.scalar(
                select(TurnRow.finished_at)
                .where(
                    TurnRow.agent_id == agent_id,
                    TurnRow.failover_from == agent.runtime,
                    TurnRow.finished_at.is_not(None),
                )
                .order_by(TurnRow.started_at.desc())
                .limit(1)
            )
        main = RuntimeSelection(
            agent.runtime,
            bot.model,
            self._for_runtime(agent.runtime),
            transfer=previous is not None and previous != agent.runtime,
        )
        if (
            bot.backup_runtime is None
            or bot.backup_model is None
            or bot.backup_runtime == agent.runtime
        ):
            return main, None
        fallback = RuntimeSelection(
            bot.backup_runtime, bot.backup_model, self._for_runtime(bot.backup_runtime)
        )
        if failed_over is not None:
            ended = (
                failed_over if failed_over.tzinfo is not None else failed_over.replace(tzinfo=UTC)
            )
            if utcnow() < ended + Settings.load().runtime.failover_cooldown:
                return fallback, None
        return main, fallback

    async def _open_slots(self, agent_id: str) -> None:
        """Start queued agents when a finished turn frees a per-bot slot."""
        agent = await AgentService().get(agent_id)
        limit = Settings.load().bots.max_parallel_agents
        active = await occupying(agent.bot_id)
        slots = limit - active
        if slots <= 0:
            return
        for other in await queued_agent_ids(agent.bot_id, eval_agents=self._pins.keys()):
            if other == agent_id or slots <= 0:
                continue
            candidate = await AgentService().get(other)
            if candidate.status in {"running", "waiting"} or other in self._reserved:
                continue
            self.kick(other)
            slots -= 1

    async def _choose(self, agent_id: str | None) -> Runtime:
        if self._override is not None:
            return self._override
        if agent_id is None:
            return self._pydantic
        active = self._active_runtime.get(agent_id)
        if active is not None:
            return active
        agent = await AgentService().get(agent_id)
        return self._for_runtime(agent.runtime)

    def _for_runtime(self, name: RuntimeName) -> Runtime:
        if name == "claude":
            return self._claude
        if name == "codex":
            return self._codex
        if name == "opencode" or name.startswith("acp:"):
            return self._acp
        return self._pydantic


_SETTLE_TURNS = 2000
_current: Worker | None = None


async def _cede() -> None:
    """Yield once without ``asyncio.sleep``, which hangs under a frozen clock."""
    loop = asyncio.get_running_loop()
    ready: asyncio.Future[None] = loop.create_future()
    loop.call_soon(ready.set_result, None)
    await ready


async def cancel_turn(hub: Hub, turn_id: str) -> str:
    """Cancel one turn, using the live worker when present and persisted paths otherwise."""
    worker = current()
    if worker is not None:
        return await worker.cancel(turn_id)
    async with open_session() as session:
        turn = await session.get(TurnRow, turn_id)
        if turn is None:
            raise DomainError("not_found", "turn not found")
        job_id = next(iter(turn.job_ids), None)
    if job_id is not None:
        async with job_lock(job_id):
            return await cancel_persisted(hub, turn_id)
    return await cancel_persisted(hub, turn_id)


def bind(hub: Hub) -> Worker:
    """Return the worker for ``hub``, replacing one that has been closed."""
    global _current
    if _current is not None and not _current.closed and _current.hub is hub:
        return _current
    _current = Worker(hub)
    return _current


def current() -> Worker | None:
    if _current is None or _current.closed:
        return None
    return _current


def _max_running_turns() -> int:
    return Settings.load().runtime.max_running_turns


def _log_task(task: asyncio.Task[None]) -> None:
    if task.cancelled():
        return
    exc = task.exception()
    if exc is not None:
        logger.opt(exception=exc).error("worker pump failed")


async def _agent_is_waiting(agent_id: str) -> bool:
    """True while this agent has a turn paused for approval."""
    async with open_session() as session:
        found = await session.scalar(
            select(TurnRow.id)
            .where(TurnRow.agent_id == agent_id)
            .where(TurnRow.status == "waiting")
            .limit(1)
        )
    return found is not None


async def _job_queued(job_id: str) -> bool:
    async with open_session() as session:
        status = await session.scalar(select(JobRow.status).where(JobRow.id == job_id))
    return status == "queued"


async def _next_queued(agent_id: str, *, evals: bool) -> str | None:
    """The agent's oldest queued job of the right kind.

    A worker that pinned the agent runs only its eval jobs; any other job of that agent
    (a user message routed to it) is left to an unpinned worker, which runs it with the
    bot's own runtime and model. Every other agent: everything but eval jobs.
    """
    query = (
        select(JobRow.id)
        .where(JobRow.agent_id == agent_id)
        .where(JobRow.status == "queued")
        .order_by(JobRow.created_at, JobRow.id)
        .limit(1)
    )
    if evals:
        query = query.where(JobRow.origin == EVAL_ORIGIN)
    else:
        query = query.where(JobRow.origin != EVAL_ORIGIN)
    async with open_session() as session:
        return await session.scalar(query)


async def _turn_status(turn_id: str) -> str:
    async with open_session() as session:
        row = await session.get(TurnRow, turn_id)
        if row is None:
            raise DomainError("not_found", "turn not found")
        return row.status


async def _open_turn_for_job(job_id: str) -> str | None:
    async with open_session() as session:
        rows = list(
            await session.scalars(select(TurnRow).where(TurnRow.status.in_(("running", "waiting"))))
        )
        for row in rows:
            if job_id in row.job_ids:
                return row.id
    return None


async def _agent_for_turn(turn_id: str) -> str:
    async with open_session() as session:
        row = await session.get(TurnRow, turn_id)
        if row is None:
            raise DomainError("not_found", "turn not found")
        return row.agent_id
