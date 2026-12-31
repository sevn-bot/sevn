"""TurnRunner: stream one job, coalesce ticks, and commit the turn (D4, D8)."""

from __future__ import annotations

import asyncio
import json
from collections import defaultdict, deque
from collections.abc import AsyncIterator, Callable
from dataclasses import dataclass, replace
from datetime import datetime
from typing import Protocol

from sqlalchemy import select, update
from sqlalchemy.ext.asyncio import AsyncSession

from sevn.computer.approvals import end_turn as end_computer_turn
from sevn.computer.policy import scrub_call, scrub_history
from sevn.contracts.events import (
    AGUI_TEXT_END,
    AGUI_TEXT_START,
    AGUI_TOOL_ARGS,
    AGUI_TOOL_END,
    AGUI_TOOL_START,
)
from sevn.contracts.kinds import RuntimeName
from sevn.control import profile
from sevn.decisions.base import DEFAULT_PROFILE, ContextProfile
from sevn.decisions.registry import begin_inbound, end_inbound, inbound_hits
from sevn.domain.agents import AgentRecord, AgentService
from sevn.domain.bots import BotRecord, BotService
from sevn.domain.ids import new_id
from sevn.domain.jobs import EVAL_ORIGIN, job_lock
from sevn.domain.pending import PendingService
from sevn.domain.session import open_session
from sevn.domain.workspace import drop_locks
from sevn.evals.online import maybe_sample
from sevn.log import logger, redact_string
from sevn.memory.context import capture_after_turn
from sevn.memory.recall import RecallReport
from sevn.memory.store import MemoryStore
from sevn.notify import publish_turn_notification
from sevn.observability.spans import ToolSpans, cli_tool_spans, turn_result, turn_span
from sevn.protocol.hub import Hub
from sevn.routines.outcomes import assess_silence, finish_run, silence_allowed, start_run, wait_run
from sevn.routines.webhooks import model_text
from sevn.runtime.activity import (
    context_sample,
    recall_sample,
    record_action,
    was_compacted,
)
from sevn.runtime.approvals import (
    auto_low,
    pending_row,
    question_message,
)
from sevn.runtime.base import (
    HistoryGap,
    Runtime,
    ToolDecision,
    TurnContext,
    requested_model,
)
from sevn.runtime.context_selection import select_history, starts_turn, turn_profile
from sevn.runtime.errors import QuotaStop, TurnError
from sevn.runtime.events import ApprovalCall, RuntimeEvent
from sevn.runtime.transfer import transfer_for
from sevn.runtime.turn_end import (
    failure_text,
    has_waiting_pending,
)
from sevn.runtime.turn_store import (
    agent_event,
    assistant_message,
    finish_job,
    has_user_message,
    job_event,
    message_event,
    pending_event,
    resolve_open_pendings,
    set_agent,
    text_parts,
    turn_event,
)
from sevn.runtime.usage import combine as combine_usage
from sevn.runtime.usage import interrupted_usage
from sevn.store.db import utcnow
from sevn.store.models import Agent as AgentRow
from sevn.store.models import DecisionLog, Event, Message
from sevn.store.models import Job as JobRow
from sevn.store.models import Turn as TurnRow
from sevn.tools.bots import complete_peer_job
from sevn.tools.case_guard import require_case_runtime
from sevn.tools.routine import mark_jobs_silent

_COMPACTED_TURNS = 2
"""Turns that compaction leaves whole: it keeps the last six messages of a request."""


class TurnWatch(Protocol):
    """In-memory partial text and cancel flag for the turn the worker is running."""

    def open_turn(self, turn_id: str, agent_id: str) -> None: ...

    def append(self, turn_id: str, text: str) -> None: ...

    def cancelled(self, turn_id: str) -> bool: ...

    def forget(self, turn_id: str) -> None: ...


@dataclass(frozen=True, slots=True)
class _Job:
    id: str
    bot_id: str
    agent_id: str
    text: str
    origin: str = "user"
    trace_parent: str | None = None
    profile: ContextProfile = DEFAULT_PROFILE
    routine_silence: bool = False


@dataclass(frozen=True, slots=True)
class _Outcome:
    text: str
    usage: dict[str, object]
    model_messages: list[object]
    approvals: tuple[ApprovalCall, ...]


@dataclass(frozen=True, slots=True)
class _Loaded:
    job: _Job
    agent: AgentRecord
    bot: BotRecord
    history: list[object]
    started: datetime
    status: str


@dataclass(frozen=True, slots=True)
class RuntimeSelection:
    name: RuntimeName
    model: str
    adapter: Runtime
    transfer: bool = True

    def apply(self, agent: AgentRecord, bot: BotRecord) -> tuple[AgentRecord, BotRecord]:
        updates: dict[str, object] = {"runtime": self.name}
        if self.transfer:
            updates.update(runtime_session_ref=None, runtime_transfer_pending=True)
        return agent.model_copy(update=updates), bot.model_copy(update={"model": self.model})


class TurnRunner:
    """Drive one runtime turn and persist it in a single end transaction."""

    def __init__(
        self,
        hub: Hub,
        runtime: Runtime,
        watch: TurnWatch | None = None,
        *,
        selection: RuntimeSelection | None = None,
        backup: RuntimeSelection | None = None,
        on_runtime: Callable[[Runtime], None] | None = None,
    ) -> None:
        self._hub = hub
        self._runtime = runtime
        self._watch = watch
        self._selection = selection
        self._backup = backup
        self._on_runtime = on_runtime

    async def run(self, job_id: str, *, agent_id: str | None = None) -> None:
        async with job_lock(job_id):
            job = await _mark_started(job_id, agent_id=agent_id)
            if job is None:
                logger.info("job cancelled before it started")
                return
            await self._hub.emit(
                "job.started",
                job.id,
                {"job_id": job.id, "agent_id": job.agent_id, "status": "started"},
            )
            agent = await AgentService().get(job.agent_id)
            bot = await BotService().get(job.bot_id)
            history = await _previous_messages(agent.id)
            if self._selection is not None:
                agent, bot = self._selection.apply(agent, bot)
            started = utcnow()
            stored = False
            existing = await _queued_turn_id(job.id)
            # Register the turn before its row is visible, so a cancel that reads the
            # row also finds the live turn and interrupts it.
            if existing is not None:
                turn_id = existing
                if self._watch is not None:
                    self._watch.open_turn(turn_id, agent.id)
                    await _promote_turn(turn_id, started, agent, bot)
                    stored = True
            else:
                turn_id = new_id("turn_")
                if self._watch is not None:
                    self._watch.open_turn(turn_id, agent.id)
                    await _insert_open_turn(turn_id, started, job, agent, bot)
                    stored = True
        await self._hub.emit(
            "turn.started",
            turn_id,
            {"turn_id": turn_id, "agent_id": agent.id, "status": "running"},
        )
        with logger.contextualize(bot_id=bot.id, agent_id=agent.id, turn_id=turn_id):
            logger.info("turn started")
            await self._finish(turn_id, started, job, agent, bot, history, None, stored=stored)
            logger.info("turn finished")

    async def resume(self, turn_id: str, decisions: tuple[ToolDecision, ...]) -> None:
        loaded = await _load_resume(turn_id)
        async with job_lock(loaded.job.id):
            loaded = await _load_resume(turn_id)
            if loaded.status not in {"waiting", "running"}:
                return
            await _mark_running(turn_id)
            if self._watch is not None:
                self._watch.open_turn(turn_id, loaded.agent.id)
        with logger.contextualize(
            bot_id=loaded.bot.id,
            agent_id=loaded.agent.id,
            turn_id=turn_id,
        ):
            logger.info("turn resumed")
            agent, bot = loaded.agent, loaded.bot
            if self._selection is not None:
                agent, bot = self._selection.apply(agent, bot)
            await self._finish(
                turn_id,
                loaded.started,
                loaded.job,
                agent,
                bot,
                loaded.history,
                decisions,
                stored=True,
            )
            logger.info("turn finished")

    async def _finish(
        self,
        turn_id: str,
        started: datetime,
        job: _Job,
        agent: AgentRecord,
        bot: BotRecord,
        history: list[object] | None,
        decisions: tuple[ToolDecision, ...] | None,
        *,
        stored: bool,
    ) -> None:
        # The turn joins the message's trace through the job row, never through the
        # context this task inherited, so a restart or another task keeps it (D5).
        with turn_span(
            job.trace_parent,
            turn_id=turn_id,
            job_id=job.id,
            agent_id=agent.id,
            bot_id=bot.id,
            runtime=agent.runtime,
            model=bot.model,
        ):
            await self._finish_turn(
                turn_id, started, job, agent, bot, history, decisions, stored=stored
            )

    async def _finish_turn(
        self,
        turn_id: str,
        started: datetime,
        job: _Job,
        agent: AgentRecord,
        bot: BotRecord,
        history: list[object] | None,
        decisions: tuple[ToolDecision, ...] | None,
        *,
        stored: bool,
    ) -> None:
        token = begin_inbound()
        profile_token = turn_profile.set(job.profile)
        try:
            if bot.access == "full":
                control = (await asyncio.to_thread(profile.effective)).profile
                if control.level == "restricted" and agent.runtime == "pydantic_ai":
                    bot = bot.model_copy(update={"access": "workspace"})
                    await self._hub.emit(
                        "turn.notice",
                        turn_id,
                        {
                            "turn_id": turn_id,
                            "agent_id": agent.id,
                            "code": "host_access_downgraded",
                            "message": "Restricted host profile: workspace access only.",
                        },
                    )
            await self._open(agent, bot)
            try:
                # Usage of the drives that finished, kept if a later one stops.
                spent: dict[str, object] = {}
                try:
                    try:
                        outcome = await self._drive(turn_id, agent, bot, job, history, decisions)
                    except QuotaStop as exc:
                        backup = self._backup
                        if backup is None or (
                            self._watch is not None and self._watch.cancelled(turn_id)
                        ):
                            raise
                        self._backup = None
                        await MemoryStore().rollback(turn_id)
                        await self._runtime.close(agent.id)
                        await self._record_failover(turn_id, agent, backup, exc)
                        agent, bot = backup.apply(agent, bot)
                        self._runtime = backup.adapter
                        if self._on_runtime is not None:
                            self._on_runtime(backup.adapter)
                        await self._open(agent, bot)
                        outcome = await self._drive(turn_id, agent, bot, job, None, None)
                        outcome = replace(
                            outcome, usage=combine_usage(exc.usage or {}, outcome.usage)
                        )
                    # Under ``auto`` a low-risk shell command does not need the user.
                    # Approve the whole batch only when every call is low risk; a
                    # mixed batch still asks so the risky call is visible.
                    while outcome.approvals and all(
                        auto_low(bot, call) for call in outcome.approvals
                    ):
                        auto = tuple(
                            ToolDecision(tool_call_id=call.tool_call_id, approved=True)
                            for call in outcome.approvals
                        )
                        # The approvals answer the calls on the latest response,
                        # so the next drive needs the history that ends with it.
                        spent = outcome.usage
                        try:
                            outcome = await self._drive(
                                turn_id, agent, bot, job, outcome.model_messages, auto
                            )
                        except TurnError as exc:
                            exc.usage = combine_usage(
                                spent, exc.usage if exc.usage is not None else interrupted_usage()
                            )
                            raise
                        # Each auto-approved drive is another model run of
                        # this turn; keep what the earlier runs used.
                        outcome = replace(outcome, usage=combine_usage(spent, outcome.usage))
                except asyncio.CancelledError:
                    if self._watch is not None and self._watch.cancelled(turn_id):
                        await MemoryStore().rollback(turn_id)
                        await self._persist_cancelled(
                            turn_id,
                            started,
                            job,
                            agent,
                            bot,
                            stored=stored,
                            usage=combine_usage(spent, interrupted_usage()),
                        )
                    raise
                noted = inbound_hits()
                # Before the check for waiting cards below: these cannot resume a turn.
                await end_computer_turn(turn_id)
                if self._watch is not None and self._watch.cancelled(turn_id):
                    await MemoryStore().rollback(turn_id)
                    await self._persist_cancelled(
                        turn_id, started, job, agent, bot, stored=stored, usage=outcome.usage
                    )
                    return
                if outcome.approvals or await PendingService().has_waiting(turn_id):
                    # A question marks the turn waiting before this final write.
                    # If cancelled now, finish the transaction before the worker
                    # persists cancellation; interrupting a SQLite statement can
                    # leave its writer lock held until the cursor is collected.
                    saving = asyncio.create_task(
                        self._persist_paused(
                            turn_id, started, job, agent, bot, outcome, stored=stored, noted=noted
                        )
                    )
                    cancelled = False
                    try:
                        while not saving.done():
                            try:
                                await asyncio.shield(saving)
                            except asyncio.CancelledError:
                                cancelled = True
                        saving.result()
                    except Exception:
                        if not cancelled:
                            raise
                        logger.exception("waiting turn persistence failed during cancellation")
                    if cancelled:
                        raise asyncio.CancelledError
                else:
                    await self._persist_done(
                        turn_id,
                        started,
                        job,
                        agent,
                        bot,
                        outcome,
                        stored=stored,
                        noted=noted,
                    )
            except Exception:
                await MemoryStore().rollback(turn_id)
                raise
            finally:
                await end_computer_turn(turn_id)
                await self._runtime.close(agent.id)
                if self._watch is not None:
                    self._watch.forget(turn_id)
        finally:
            turn_profile.reset(profile_token)
            end_inbound(token)

    async def _open(self, agent: AgentRecord, bot: BotRecord) -> None:
        require_case_runtime(agent.id, agent.runtime)
        token = requested_model.set(bot.model)
        try:
            await self._runtime.open(agent)
        finally:
            requested_model.reset(token)

    async def _record_failover(
        self, turn_id: str, agent: AgentRecord, backup: RuntimeSelection, error: QuotaStop
    ) -> None:
        payload = {
            "turn_id": turn_id,
            "agent_id": agent.id,
            "from": agent.runtime,
            "runtime": backup.name,
            "reason": error.message,
        }
        async with open_session() as session:
            row = await session.get(TurnRow, turn_id)
            if row is not None:
                row.failover_from = agent.runtime
                row.failover_reason = error.message
                row.runtime = backup.name
                row.model = backup.model
            event = Event(
                type="turn.failover", entity=turn_id, payload=payload, created_at=utcnow()
            )
            session.add(event)
            await session.commit()
        await self._hub.relay(event)

    async def _drive(
        self,
        turn_id: str,
        agent: AgentRecord,
        bot: BotRecord,
        job: _Job,
        history: list[object] | None,
        decisions: tuple[ToolDecision, ...] | None,
    ) -> _Outcome:
        selected = select_history(history, job.profile, resuming=decisions is not None)
        text = job.text
        if agent.runtime_transfer_pending and decisions is None:
            packet = await transfer_for(agent, bot)
            text = f"Runtime handoff\n{packet}\n\nCurrent request\n{job.text}"
            selected = None
        # A resumed turn sends no new prompt, and a handoff packet carries the older messages.
        gap = await _history_gap(agent.id, history, selected) if decisions is None else None
        reported = False

        async def sample(used: int | None, window: int | None, compacted: bool) -> None:
            nonlocal reported
            await context_sample(self._hub, bot.id, agent.id, turn_id, used, window, compacted)
            reported = True

        async def recalled(report: RecallReport) -> None:
            await recall_sample(self._hub, bot.id, agent.id, turn_id, report)

        context = TurnContext(
            agent=agent,
            bot=bot,
            job_id=job.id,
            text=text,
            turn_id=turn_id,
            message_history=selected,
            approvals=decisions,
            ephemeral=job.origin == "chit_chat",
            routine_silence=job.routine_silence,
            report_context=sample,
            query=job.text,
            report_recall=recalled,
            history_gap=gap,
        )
        parts: list[str] = []
        tool_calls: dict[str, deque[str]] = defaultdict(deque)
        finished: RuntimeEvent | None = None
        error_code: str | None = None
        error_usage: dict[str, object] | None = None
        calls: dict[str, RuntimeEvent] = {}
        async for event in _traced_tools(agent.runtime, agent.id, self._runtime.run_turn(context)):
            if event.kind == "text_delta" and event.text:
                if not parts and not job.routine_silence:
                    await self._hub.tick_now(
                        AGUI_TEXT_START, {"messageId": turn_id, "role": "assistant"}
                    )
                parts.append(event.text)
                if not job.routine_silence:
                    if self._watch is not None:
                        self._watch.append(turn_id, event.text)
                    self._hub.tick(
                        "turn.delta",
                        turn_id,
                        {"turn_id": turn_id, "agent_id": agent.id, "text": event.text},
                    )
            elif event.kind == "tool_call_started":
                name = event.name or event.tool or "tool"
                # Password text typed on screen stays out of ticks and stored steps.
                event.args = scrub_call(agent.id, name, event.args)
                tool_call_id = event.request_id or new_id("call_")
                tool_calls[name].append(tool_call_id)
                if event.name:
                    calls[event.request_id or event.name] = event
                await self._hub.tick_now(
                    AGUI_TOOL_START,
                    {
                        "toolCallId": tool_call_id,
                        "toolCallName": name,
                    },
                )
                if event.args:
                    await self._hub.tick_now(
                        AGUI_TOOL_ARGS,
                        {
                            "toolCallId": tool_call_id,
                            "delta": redact_string(json.dumps(event.args, ensure_ascii=False)),
                        },
                    )
            elif event.kind == "tool_call_finished":
                name = event.name or event.tool or "tool"
                queued = tool_calls.get(name)
                if queued:
                    tool_call_id = queued.popleft()
                    await self._hub.tick_now(AGUI_TOOL_END, {"toolCallId": tool_call_id})
                if event.name:
                    previous = calls.pop(event.request_id or event.name, None)
                    await record_action(self._hub, bot.id, agent.id, turn_id, event, previous)
            elif event.kind == "turn_finished":
                if not reported:
                    # CLI aggregate billing usage does not measure the occupied context window.
                    await sample(None, None, False)
                if event.stop == "quota":
                    raise QuotaStop(
                        redact_string(event.reason or "Runtime quota reached"), usage=event.usage
                    )
                finished = event
            elif event.kind == "error" and error_code is None:
                error_code = event.code if event.code else "error"
                error_usage = event.usage
        if parts and not job.routine_silence:
            await self._hub.flush_tick("turn.delta", turn_id)
            await self._hub.tick_now(AGUI_TEXT_END, {"messageId": turn_id})
        if (
            finished is not None
            and finished.stop == "completed"
            and finished.model_messages is None
        ):
            finished.model_messages = []
        if finished is None or finished.model_messages is None:
            if self._watch is not None and self._watch.cancelled(turn_id):
                stopped = error_usage if error_usage is not None else interrupted_usage()
                return _Outcome(text="", usage=stopped, model_messages=[], approvals=())
            if error_code is not None:
                # ``message`` can echo the prompt. Keep the code, store fixed text.
                logger.warning("runtime error {code}", code=error_code)
                raise TurnError(failure_text("".join(parts)), usage=error_usage)
            raise TurnError("turn produced no result")
        text = "".join(parts)
        if text == "" and finished.text:
            text = finished.text
        usage = finished.usage if finished.usage is not None else {}
        approvals = finished.approvals if finished.approvals is not None else ()
        messages = finished.model_messages
        if (
            history is not None
            and selected is not history
            and finished.new_message_count is not None
        ):
            # Keep the full archive, including attachments, for later full turns and resumes.
            new = messages[-finished.new_message_count :] if finished.new_message_count else []
            messages = [*history, *new]
        scrub_history(agent.id, messages, finished=not approvals)
        return _Outcome(
            text=text,
            usage=usage,
            model_messages=messages,
            approvals=approvals,
        )

    async def _persist_done(
        self,
        turn_id: str,
        started: datetime,
        job: _Job,
        agent: AgentRecord,
        bot: BotRecord,
        outcome: _Outcome,
        *,
        stored: bool,
        noted: list[str] | None = None,
    ) -> None:
        judged_silent = job.routine_silence and await assess_silence(outcome.text)
        finished_at = utcnow()
        async with open_session() as session:
            stored_status = await _status(session, turn_id)
            if stored_status == "cancelled":
                await MemoryStore().rollback(turn_id)
                return
            await MemoryStore().write(session, turn_id)
            if agent.runtime_transfer_pending:
                record = await session.get(AgentRow, agent.id)
                if record is not None and record.runtime == agent.runtime:
                    record.runtime_transfer_pending = False
            await _bind_turn(
                session,
                stored=stored,
                turn_id=turn_id,
                agent=agent,
                job=job,
                bot=bot,
                started=started,
                status="done",
                usage=outcome.usage,
                model_messages=outcome.model_messages,
                finished_at=finished_at,
            )
            if judged_silent:
                await mark_jobs_silent(session, [job.id])
            stored_job = await session.get(JobRow, job.id)
            hidden = job.routine_silence and stored_job is not None and stored_job.silent
            events: list[Event] = []
            if not await has_user_message(session, turn_id):
                user = _user_message(turn_id, started, job, agent)
                user.hidden = hidden
                session.add(user)
                if not hidden:
                    events.append(message_event(user))
            extra = [{"type": "injection", "text": item} for item in noted or []]
            assistant = assistant_message(
                turn_id,
                finished_at,
                agent,
                bot,
                outcome.text,
                extra=extra or None,
            )
            assistant.hidden = hidden
            session.add(assistant)
            if not hidden:
                events.append(message_event(assistant))
            await finish_job(session, job.id, "done", finished_at)
            events.extend(await finish_run(session, job.id, status="done", when=finished_at))
            agent_status = "done" if job.origin == "chit_chat" else "idle"
            await set_agent(session, agent.id, agent_status, finished_at)
            events.append(turn_event("turn.finished", turn_id, agent.id, "done"))
            events.append(job_event("job.done", job.id, agent.id, "done"))
            events.append(agent_event(agent.id, agent_status))
            for event in events:
                session.add(event)
            await drop_locks(session, agent.id)
            if stored_status != "done" and self._cancel_flagged(turn_id):
                # The worker flags a cancel, then waits for this task before storing
                # it. Committing now would leave a done turn, and the cancel lost.
                await session.rollback()
                await self._persist_cancelled(
                    turn_id, started, job, agent, bot, stored=stored, usage=outcome.usage
                )
                return
            await session.commit()
            if job.origin != EVAL_ORIGIN:
                maybe_sample(turn_id)
            await capture_after_turn(agent.id, job.text)
            for event in events:
                await self._hub.relay(event)
        await publish_turn_notification(
            self._hub,
            bot_id=bot.id,
            agent_id=agent.id,
            title=agent.title or bot.name,
            body=outcome.text,
            enabled=bot.notifications,
            silent=hidden,
        )
        await complete_peer_job(job.id, agent.id, bot.id, outcome.text)

    def _cancel_flagged(self, turn_id: str) -> bool:
        return self._watch is not None and self._watch.cancelled(turn_id)

    async def _persist_paused(
        self,
        turn_id: str,
        started: datetime,
        job: _Job,
        agent: AgentRecord,
        bot: BotRecord,
        outcome: _Outcome,
        *,
        stored: bool,
        noted: list[str],
    ) -> None:
        """Store a turn that paused, or finish it when its answer already arrived.

        The answer has usually marked such a turn ``done`` and committed its
        memory, so a cancel comes too late and the turn still gets its reply. The
        answer leaves a turn that also had an approval open; ``_persist_done``
        stores a cancel there.
        """
        if await self._persist_waiting(turn_id, started, job, agent, bot, outcome, stored=stored):
            return
        await self._persist_done(
            turn_id, started, job, agent, bot, outcome, stored=stored, noted=noted
        )

    async def _persist_waiting(
        self,
        turn_id: str,
        started: datetime,
        job: _Job,
        agent: AgentRecord,
        bot: BotRecord,
        outcome: _Outcome,
        *,
        stored: bool,
    ) -> bool:
        """Store the paused turn. False when its last question was answered meanwhile.

        Nothing would wake a turn stored as waiting after its answer, and the
        answer's own job would stay queued behind it.
        """
        async with open_session() as session:
            # Take SQLite's write lock before reading, so an answer lands either
            # before the check below or after this turn is stored.
            await session.execute(
                update(TurnRow).where(TurnRow.id == turn_id).values(status=TurnRow.status)
            )
            if await _is_cancelled(session, turn_id):
                return True
            if not outcome.approvals and not await has_waiting_pending(session, turn_id):
                return False
            await _bind_turn(
                session,
                stored=stored,
                turn_id=turn_id,
                agent=agent,
                job=job,
                bot=bot,
                started=started,
                status="waiting",
                usage=outcome.usage,
                model_messages=outcome.model_messages,
                finished_at=None,
            )
            events: list[Event] = []
            if not await has_user_message(session, turn_id):
                user = _user_message(turn_id, started, job, agent)
                session.add(user)
                events.append(message_event(user))
            for call in outcome.approvals:
                pending = pending_row(turn_id, agent.id, call)
                session.add(pending)
                events.append(pending_event(pending))
            asked = await question_message(session, turn_id, agent, bot, outcome.text)
            if asked is not None:
                session.add(asked)
                events.append(message_event(asked))
            if job.origin in {"routine", "routine_test", "webhook"}:
                await wait_run(session, [job.id], waiting=True)
            await set_agent(session, agent.id, "waiting", utcnow())
            events.append(turn_event("turn.waiting", turn_id, agent.id, "waiting"))
            events.append(agent_event(agent.id, "waiting"))
            for event in events:
                session.add(event)
            await session.commit()
            for event in events:
                await self._hub.relay(event)
        return True

    async def _persist_cancelled(
        self,
        turn_id: str,
        started: datetime,
        job: _Job,
        agent: AgentRecord,
        bot: BotRecord,
        *,
        stored: bool,
        usage: dict[str, object],
    ) -> None:
        finished_at = utcnow()
        async with open_session() as session:
            if await _is_cancelled(session, turn_id):
                return
            turn = await _bind_turn(
                session,
                stored=stored,
                turn_id=turn_id,
                agent=agent,
                job=job,
                bot=bot,
                started=started,
                status="cancelled",
                usage=usage,
                model_messages=None,
                finished_at=finished_at,
            )
            events: list[Event] = []
            if not await has_user_message(session, turn_id):
                user = _user_message(turn_id, started, job, agent)
                session.add(user)
                events.append(message_event(user))
            await finish_job(session, job.id, "cancelled", finished_at)
            events.extend(await finish_run(session, job.id, status="cancelled", when=finished_at))
            await set_agent(session, agent.id, "idle", finished_at)
            events.append(turn_event("turn.finished", turn_id, agent.id, "cancelled"))
            events.append(job_event("job.done", job.id, agent.id, "cancelled"))
            events.append(agent_event(agent.id, "idle"))
            events.extend(await resolve_open_pendings(session, turn, finished_at))
            for event in events:
                session.add(event)
            await drop_locks(session, agent.id)
            await session.commit()
            for event in events:
                await self._hub.relay(event)


async def _history_gap(
    agent_id: str, history: list[object] | None, selected: list[object] | None
) -> HistoryGap | None:
    """What this turn's request leaves out of the lane, or ``None`` when it is complete."""
    if not history or not selected:
        return None
    if len(selected) < len(history):
        return HistoryGap("trim", sum(1 for raw in selected if starts_turn(raw)))
    if await was_compacted(agent_id):
        return HistoryGap("compaction", _COMPACTED_TURNS)
    return None


def _traced_tools(
    runtime: str, agent_id: str, events: AsyncIterator[RuntimeEvent]
) -> AsyncIterator[RuntimeEvent]:
    """``events``, with ``tool.<name>`` spans opened from a CLI runtime's tool events.

    Pydantic AI turns and untraced turns get the runtime's stream itself.
    """
    tools = cli_tool_spans(runtime)
    if tools is None:
        return events
    return _with_tool_spans(tools, agent_id, events)


async def _with_tool_spans(
    tools: ToolSpans, agent_id: str, events: AsyncIterator[RuntimeEvent]
) -> AsyncIterator[RuntimeEvent]:
    try:
        async for event in events:
            if event.name and event.kind == "tool_call_started":
                tools.start(event.name, scrub_call(agent_id, event.name, event.args))
            elif event.name and event.kind == "tool_call_finished":
                tools.finish(event.name, ok=event.ok)
            yield event
    finally:
        tools.close()


def _user_message(turn_id: str, started: datetime, job: _Job, agent: AgentRecord) -> Message:
    return Message(
        id=new_id("msg_"),
        thread_id=agent.thread_id,
        turn_id=turn_id,
        agent_id=agent.id,
        role="user",
        author="bot" if job.origin == "bot" else "user",
        parts=text_parts(job.text),
        created_at=started,
    )


async def _mark_started(job_id: str, *, agent_id: str | None = None) -> _Job | None:
    """Atomically claim queued work, only for the lane that selected it."""
    async with open_session() as session:
        stmt = update(JobRow).where(JobRow.id == job_id, JobRow.status == "queued")
        if agent_id is not None:
            stmt = stmt.where(JobRow.agent_id == agent_id)
        row = await session.scalar(
            stmt.values(status="started", started_at=utcnow()).returning(JobRow)
        )
        if row is None:
            return None
        if row.agent_id is None:
            raise TurnError("job has no agent")
        routine_silence = row.origin == "routine" and await silence_allowed(session, job_id)
        if row.routine_id is not None and row.started_at is not None:
            await start_run(session, job_id, row.started_at)
        await session.commit()
        return _Job(
            id=row.id,
            bot_id=row.to_bot_id,
            agent_id=row.agent_id,
            text=model_text(row.text, row.attachments) if row.origin == "webhook" else row.text,
            origin=row.origin,
            trace_parent=row.trace_parent,
            profile=await _job_profile(session, row),
            routine_silence=routine_silence,
        )


async def _job_profile(session: AsyncSession, job: JobRow) -> ContextProfile:
    if job.route_decision_id:
        row = await session.get(DecisionLog, job.route_decision_id)
        if row is not None:
            return ContextProfile.model_validate(row.answers.get("context_profile") or {})
    return DEFAULT_PROFILE


async def _previous_messages(agent_id: str) -> list[object] | None:
    """History for a new turn. A waiting turn still ends on an open tool call."""
    async with open_session() as session:
        row = await session.scalar(
            select(TurnRow)
            .where(TurnRow.agent_id == agent_id)
            .where(TurnRow.status == "done")
            .where(TurnRow.model_messages.is_not(None))
            .order_by(TurnRow.started_at.desc())
            .limit(1)
        )
        if row is None or row.model_messages is None:
            return None
        return list(row.model_messages)


async def _insert_open_turn(
    turn_id: str,
    started: datetime,
    job: _Job,
    agent: AgentRecord,
    bot: BotRecord,
) -> None:
    async with open_session() as session:
        session.add(
            TurnRow(
                id=turn_id,
                agent_id=agent.id,
                thread_id=agent.thread_id,
                job_ids=[job.id],
                status="running",
                model=bot.model,
                usage={},
                model_messages=None,
                started_at=started,
                finished_at=None,
            )
        )
        await set_agent(session, agent.id, "running", started)
        await session.commit()


async def _mark_running(turn_id: str) -> None:
    async with open_session() as session:
        row = await session.get(TurnRow, turn_id)
        if row is None or row.status != "waiting":
            return
        row.status = "running"
        await wait_run(session, row.job_ids, waiting=False)
        await set_agent(session, row.agent_id, "running", utcnow())
        await session.commit()


async def _load_resume(turn_id: str) -> _Loaded:
    async with open_session() as session:
        turn = await session.get(TurnRow, turn_id)
        if turn is None or len(turn.job_ids) == 0:
            raise TurnError("turn not found")
        job_row = await session.get(JobRow, turn.job_ids[0])
        if job_row is None or job_row.agent_id is None:
            raise TurnError("job not found")
        history = list(turn.model_messages) if turn.model_messages is not None else []
        job = _Job(
            id=job_row.id,
            bot_id=job_row.to_bot_id,
            agent_id=job_row.agent_id,
            text=model_text(job_row.text, job_row.attachments)
            if job_row.origin == "webhook"
            else job_row.text,
            origin=job_row.origin,
            trace_parent=job_row.trace_parent,
            profile=await _job_profile(session, job_row),
            routine_silence=job_row.origin == "routine"
            and await silence_allowed(session, job_row.id),
        )
        agent_id = turn.agent_id
        bot_id = job_row.to_bot_id
        started = turn.started_at
        status = turn.status
    return _Loaded(
        job=job,
        agent=await AgentService().get(agent_id),
        bot=await BotService().get(bot_id),
        history=history,
        started=started,
        status=status,
    )


async def _bind_turn(
    session: AsyncSession,
    *,
    stored: bool,
    turn_id: str,
    agent: AgentRecord,
    job: _Job,
    bot: BotRecord,
    started: datetime,
    status: str,
    usage: dict[str, object],
    model_messages: list[object] | None,
    finished_at: datetime | None,
) -> TurnRow:
    if stored:
        row = await session.get(TurnRow, turn_id)
        if row is None:
            raise TurnError("turn not found")
        row.status = status
        row.model = bot.model
        row.runtime = agent.runtime
        # A resumed turn already stored the usage of its runs before the pause.
        row.usage = combine_usage(row.usage or {}, usage)
        row.model_messages = model_messages
        row.finished_at = finished_at
        turn_result(status=status, model=row.model, usage=row.usage)
        return row
    row = TurnRow(
        id=turn_id,
        agent_id=agent.id,
        thread_id=agent.thread_id,
        job_ids=[job.id],
        status=status,
        model=bot.model,
        runtime=agent.runtime,
        usage=usage,
        model_messages=model_messages,
        started_at=started,
        finished_at=finished_at,
    )
    session.add(row)
    await session.flush()
    turn_result(status=status, model=row.model, usage=row.usage)
    return row


async def _status(session: AsyncSession, turn_id: str) -> str | None:
    return await session.scalar(select(TurnRow.status).where(TurnRow.id == turn_id))


async def _is_cancelled(session: AsyncSession, turn_id: str) -> bool:
    return await _status(session, turn_id) == "cancelled"


async def _queued_turn_id(job_id: str) -> str | None:
    async with open_session() as session:
        rows = list(await session.scalars(select(TurnRow).where(TurnRow.status == "queued")))
        for row in rows:
            if job_id in row.job_ids:
                return row.id
    return None


async def _promote_turn(
    turn_id: str,
    started: datetime,
    agent: AgentRecord,
    bot: BotRecord,
) -> None:
    async with open_session() as session:
        row = await session.get(TurnRow, turn_id)
        if row is None:
            raise TurnError("turn not found")
        row.status = "running"
        row.agent_id = agent.id
        row.thread_id = agent.thread_id
        row.model = bot.model
        row.started_at = started
        messages = list(await session.scalars(select(Message).where(Message.turn_id == turn_id)))
        for message in messages:
            message.agent_id = agent.id
            message.thread_id = agent.thread_id
        await set_agent(session, agent.id, "running", started)
        await session.commit()
