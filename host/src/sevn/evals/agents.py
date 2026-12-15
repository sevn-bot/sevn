"""Offline agent eval runner (plan 0095 D3, convention 12).

Each case of a dataset runs as one job on a fresh, throwaway agent of the bot, through
the normal worker pipeline (the router is bypassed: the case is a new request). The
case agent works in its own scratch workspace, ``$SEVN_HOME/evals/work/<run_id>/<case>``,
with the case's ``setup.files`` written first. Tool approvals are answered by the
runner: approved only for tools the case lists in ``allow_tools``, denied otherwise.
A case past its ``timeout_s`` is cancelled and scored as a ``timeout`` failure.

The run is stored as an ``eval_runs`` row (``kind = offline``) with one ``eval_scores``
row per case and evaluator result, and reported through ``sevn.evals.report``.
"""

from __future__ import annotations

import asyncio
import re
import shutil
from collections.abc import AsyncGenerator, Mapping, Sequence
from contextlib import asynccontextmanager
from dataclasses import dataclass
from pathlib import Path
from typing import cast

from pydantic import TypeAdapter, ValidationError
from pydantic_evals import Case
from pydantic_evals.evaluators import EvaluationReason, Evaluator, EvaluatorContext
from pydantic_evals.evaluators.evaluator import EvaluatorOutput
from pydantic_evals.otel import SpanTreeRecordingError
from sqlalchemy import select

from sevn.config import Settings
from sevn.contracts.kinds import RuntimeName
from sevn.domain.agents import AgentService
from sevn.domain.bots import BotRecord, BotService
from sevn.domain.errors import DomainError
from sevn.domain.ids import new_id
from sevn.domain.jobs import EVAL_ORIGIN
from sevn.domain.session import open_session
from sevn.domain.workspace import pin_workspace, unpin_workspace
from sevn.evals.datasets import DEFAULT_TIMEOUT_S, AgentDataset, AgentInputs, AgentMetadata
from sevn.evals.errors import EvalsError
from sevn.evals.evaluators import AgentOutcome
from sevn.evals.report import write_report
from sevn.log import logger
from sevn.observability.redact import scrub
from sevn.observability.spans import job_span, job_traceparent
from sevn.paths import Paths
from sevn.protocol.hub import Hub
from sevn.runtime.answers import answer_approval
from sevn.runtime.usage import cost_of
from sevn.runtime.worker import Worker, bind, current
from sevn.store.db import upgrade, utcnow
from sevn.store.models import Bot as BotRow
from sevn.store.models import EvalRun, EvalScore, Message, PendingRequest
from sevn.store.models import Event as EventRow
from sevn.store.models import Job as JobRow
from sevn.store.models import Turn as TurnRow
from sevn.store.oplog import OpLog
from sevn.store.outbox import Outbox

MIN_CONCURRENCY = 1
MAX_CONCURRENCY = 4
DEFAULT_CONCURRENCY = 2
TIMEOUT_EVALUATOR = "timeout"
TURN_EVALUATOR = "turn"

type AgentCase = Case[AgentInputs, object, AgentMetadata]
type AnyEvaluator = Evaluator[AgentInputs, object, AgentMetadata]

_POLL_S = 0.05
_ENDED = frozenset({"done", "failed", "cancelled", "interrupted"})
_UNSAFE = re.compile(r"[^A-Za-z0-9._-]+")
_RUNTIMES: TypeAdapter[RuntimeName] = TypeAdapter(RuntimeName)
# Tool steps a CLI runtime reports, by the kind ``record_action`` gives them.
_STEP_TOOLS = {"command": "shell", "file.read": "file.read", "file.saved": "file.write"}


@dataclass(frozen=True, slots=True)
class ScoreRow:
    """One evaluator result for one case, as stored in ``eval_scores``."""

    case: str
    evaluator: str
    score: float | None
    passed: bool | None
    reason: str
    turn_id: str | None
    trace_id: str | None


@dataclass(frozen=True, slots=True)
class RunResult:
    """A finished offline run: its id, how many cases failed, and its rows."""

    run_id: str
    suite: str
    failed: int
    summary: dict[str, object]
    scores: tuple[ScoreRow, ...]
    report: tuple[Path, Path]


@dataclass(frozen=True, slots=True)
class _Facts:
    status: str
    turn_id: str | None
    trace_id: str | None
    text: str
    tool_calls: list[str]
    cost_usd: float | None


def work_root() -> Path:
    return Paths.from_env().home / "evals" / "work"


@asynccontextmanager
async def local_worker() -> AsyncGenerator[Worker]:
    """Open the host store, a hub and a worker in this process (the CLI has no host).

    The worker is bound for ``run`` while the block runs and closed on exit.
    """
    url = f"sqlite+aiosqlite:///{Paths.from_env().db}"
    await upgrade(url)
    worker = bind(Hub(Outbox(url), OpLog(url)))
    try:
        yield worker
    finally:
        await worker.aclose()


async def run(
    dataset: AgentDataset,
    bot_id: str,
    *,
    runtime: str | None = None,
    model: str | None = None,
    concurrency: int = DEFAULT_CONCURRENCY,
    keep: bool = False,
) -> RunResult:
    """Run every case of ``dataset`` on ``bot_id`` and store the scores and the report.

    Uses the process's bound worker (``sevn.runtime.worker.bind``). Raises ``EvalsError``
    before anything is written when the arguments, the bot or the worker are unusable.
    """
    if not MIN_CONCURRENCY <= concurrency <= MAX_CONCURRENCY:
        raise EvalsError(
            f"concurrency must be between {MIN_CONCURRENCY} and {MAX_CONCURRENCY}, "
            f"got {concurrency}"
        )
    pinned_runtime = _runtime(runtime)
    if model is not None and model.strip() == "":
        raise EvalsError("model must not be empty")
    worker = current()
    if worker is None:
        raise EvalsError("no worker is running")
    bot = await _bot(bot_id)
    lanes = min(concurrency, max(1, Settings.load().bots.max_parallel_agents))
    run_id = new_id("evr_")
    await _open_run(run_id, dataset.name, bot, pinned_runtime or bot.runtime, model or bot.model)
    root = work_root() / run_id
    cases = list(dataset.dataset.cases)
    shared = list(dataset.dataset.evaluators)
    try:
        gate = asyncio.Semaphore(lanes)

        async def one(index: int, case: AgentCase) -> list[ScoreRow]:
            async with gate:
                return await _run_case(
                    worker, bot, root, _case_name(case, index), case, shared, pinned_runtime, model
                )

        async with asyncio.TaskGroup() as group:
            tasks = [group.create_task(one(index, case)) for index, case in enumerate(cases)]
        per_case = [task.result() for task in tasks]
    except BaseException:
        await asyncio.shield(_close_run(run_id, "error", _summary([])))
        raise
    finally:
        if not keep:
            await asyncio.to_thread(shutil.rmtree, root, True)
    summary = _summary(per_case)
    await _close_run(run_id, "done", summary, [row for rows in per_case for row in rows])
    report = await write_report(run_id)
    failed = _int(summary["failed"])
    logger.info("offline eval run finished: {failed} failed", failed=failed)
    return RunResult(
        run_id=run_id,
        suite=dataset.name,
        failed=failed,
        summary=summary,
        scores=tuple(row for rows in per_case for row in rows),
        report=report,
    )


def _runtime(name: str | None) -> RuntimeName | None:
    if name is None:
        return None
    try:
        return _RUNTIMES.validate_python(name)
    except ValidationError as exc:
        raise EvalsError(f"unknown runtime: {name}") from exc


async def _bot(bot_id: str) -> BotRecord:
    try:
        bot = await BotService().get(bot_id)
    except DomainError as exc:
        raise EvalsError(f"unknown bot: {bot_id}") from exc
    if bot.paused:
        raise EvalsError(f"bot {bot_id} is paused")
    return bot


def _case_name(case: AgentCase, index: int) -> str:
    return case.name or f"case_{index + 1}"


# --- one case -------------------------------------------------------------------------


async def _run_case(
    worker: Worker,
    bot: BotRecord,
    root: Path,
    name: str,
    case: AgentCase,
    shared: Sequence[AnyEvaluator],
    runtime: RuntimeName | None,
    model: str | None,
) -> list[ScoreRow]:
    inputs = case.inputs
    folder = root / _folder_name(name)
    await asyncio.to_thread(_prepare, folder, inputs.setup.files)
    timeout = case.metadata.timeout_s if case.metadata is not None else DEFAULT_TIMEOUT_S
    loop = asyncio.get_running_loop()
    started = loop.time()
    job_id, agent_id = await _enqueue(worker, bot, name, inputs, folder, runtime, model)
    try:
        try:
            async with asyncio.timeout(timeout):
                await _until_ended(worker.hub, job_id, agent_id, frozenset(inputs.allow_tools))
        except TimeoutError:
            await worker.cancel_agent(agent_id)
            facts = await _facts(job_id)
            reason = f"no reply within {timeout}s; the turn was cancelled"
            return [_row(name, TIMEOUT_EVALUATOR, facts, passed=False, reason=reason)]
        duration = loop.time() - started
    finally:
        await asyncio.shield(_close_case(worker, job_id, agent_id))
    facts = await _facts(job_id)
    if facts.status != "done":
        reason = f"the turn ended {facts.status}"
        return [_row(name, TURN_EVALUATOR, facts, passed=False, reason=reason)]
    outcome = AgentOutcome(
        text=facts.text,
        tool_calls=facts.tool_calls,
        workspace=folder,
        duration_s=duration,
        cost_usd=facts.cost_usd,
    )
    return await _evaluate(name, case, shared, outcome, facts)


def _folder_name(name: str) -> str:
    cleaned = _UNSAFE.sub("_", name).strip("._")
    return cleaned or "case"


def _prepare(folder: Path, files: Mapping[str, str]) -> None:
    folder.mkdir(parents=True, exist_ok=False)
    for relative, content in files.items():
        target = folder / relative
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(content, encoding="utf-8")


def _request(inputs: AgentInputs) -> str:
    if not inputs.attachments:
        return inputs.text
    listed = "\n".join(f"- {item}" for item in inputs.attachments)
    return f"{inputs.text}\n\nAttached files (in your workspace):\n{listed}"


async def _enqueue(
    worker: Worker,
    bot: BotRecord,
    name: str,
    inputs: AgentInputs,
    folder: Path,
    runtime: RuntimeName | None,
    model: str | None,
) -> tuple[str, str]:
    """Stage a throwaway agent and its job, pinned to the case workspace, and start it."""
    job_id = new_id("job_")
    text = _request(inputs)
    agent_id: str | None = None
    try:
        with job_span(EVAL_ORIGIN, job_id=job_id, bot_id=bot.id, text=text):
            async with open_session() as session:
                row = await session.get(BotRow, bot.id)
                if row is None:
                    raise EvalsError(f"unknown bot: {bot.id}")
                agent = await AgentService().stage_spawn(
                    session, row, origin_job_id=job_id, title=f"Eval: {name}", summary=text[:200]
                )
                agent_id = agent.id
                pin_workspace(agent_id, folder)
                worker.pin(agent_id, runtime=runtime, model=model)
                session.add(
                    JobRow(
                        id=job_id,
                        to_bot_id=bot.id,
                        agent_id=agent_id,
                        origin=EVAL_ORIGIN,
                        text=text,
                        attachments=[],
                        expects_reply=True,
                        hop=0,
                        status="queued",
                        created_at=utcnow(),
                        trace_parent=job_traceparent(),
                    )
                )
                await session.commit()
    except BaseException:
        if agent_id is not None:
            worker.unpin(agent_id)
            unpin_workspace(agent_id)
        raise
    try:
        await worker.hub.emit(
            "job.queued",
            job_id,
            {"job_id": job_id, "agent_id": agent_id, "bot_id": bot.id, "status": "queued"},
        )
        worker.kick(agent_id)
    except BaseException:
        await asyncio.shield(_close_case(worker, job_id, agent_id))
        raise
    return job_id, agent_id


async def _until_ended(hub: Hub, job_id: str, agent_id: str, allowed: frozenset[str]) -> None:
    """Answer this agent's approvals until its job ends (convention 12)."""
    while True:
        async with open_session() as session:
            status = await session.scalar(select(JobRow.status).where(JobRow.id == job_id))
            waiting = list(
                await session.scalars(
                    select(PendingRequest)
                    .where(PendingRequest.agent_id == agent_id)
                    .where(PendingRequest.kind == "approval")
                    .where(PendingRequest.status == "waiting")
                    .order_by(PendingRequest.created_at)
                )
            )
        for pending in waiting:
            tool = pending.payload.get("name")
            decision = "approve" if isinstance(tool, str) and tool in allowed else "deny"
            try:
                await answer_approval(hub, pending.id, decision)
            except DomainError as exc:
                logger.warning("eval approval was not answered ({code})", code=exc.code)
        if status is None or status in _ENDED:
            return
        await asyncio.sleep(_POLL_S)


async def _close_case(worker: Worker, job_id: str, agent_id: str) -> None:
    """Leave no eval job behind: end the case's job, then unpin and close its agent.

    Runs on every exit, including errors and interrupts. A job still queued or started
    is cancelled, so no worker can claim it after the pins are gone.
    """
    try:
        if await _job_status(job_id) not in _ENDED:
            try:
                await worker.cancel_agent(agent_id)
            finally:
                await _cancel_job(job_id)
    finally:
        worker.unpin(agent_id)
        unpin_workspace(agent_id)
        await _retire(agent_id)


async def _job_status(job_id: str) -> str | None:
    async with open_session() as session:
        return await session.scalar(select(JobRow.status).where(JobRow.id == job_id))


async def _cancel_job(job_id: str) -> None:
    """Cancel the job if cancelling its agent left it open (a started job with no live turn)."""
    async with open_session() as session:
        job = await session.get(JobRow, job_id)
        if job is None or job.status in _ENDED:
            return
        job.status = "cancelled"
        job.finished_at = utcnow()
        await session.commit()
    logger.warning("closed an eval job its agent left open")


async def _retire(agent_id: str) -> None:
    """A case agent is single-use: close it so it never takes another message."""
    try:
        agent = await AgentService().get(agent_id)
        if agent.status not in {"done", "archived"}:
            await AgentService().set_status(agent_id, "done")
    except DomainError as exc:
        logger.warning("could not close an eval agent ({code})", code=exc.code)


async def _facts(job_id: str) -> _Facts:
    """The case turn's reply, tool names, cost and trace, read back from the store."""
    async with open_session() as session:
        job = await session.get(JobRow, job_id)
        if job is None:
            return _Facts("missing", None, None, "", [], None)
        trace_id = _trace_id(job.trace_parent)
        candidates = await session.scalars(
            select(TurnRow).where(TurnRow.agent_id == job.agent_id).order_by(TurnRow.started_at)
        )
        turns = [turn for turn in candidates if job_id in turn.job_ids]
        if not turns:
            return _Facts(job.status, None, trace_id, "", [], None)
        turn = turns[-1]
        replies = await session.scalars(
            select(Message)
            .where(Message.turn_id == turn.id, Message.role == "assistant")
            .order_by(Message.created_at)
        )
        text = "\n".join(_text(message.parts) for message in replies).strip()
        tools = _model_tool_calls(turn.model_messages)
        if tools is None:
            steps = await session.scalars(
                select(EventRow.payload).where(
                    EventRow.type == "turn.step", EventRow.entity == turn.id
                )
            )
            tools = [_step_tool(payload) for payload in steps]
        return _Facts(job.status, turn.id, trace_id, text, tools, cost_of(turn.usage))


def _trace_id(traceparent: str | None) -> str | None:
    """The 32-hex trace id of a W3C ``traceparent``."""
    if traceparent is None:
        return None
    parts = traceparent.split("-")
    if len(parts) != 4 or len(parts[1]) != 32:
        return None
    return parts[1]


def _text(parts: list[object]) -> str:
    found: list[str] = []
    for part in parts:
        if isinstance(part, Mapping):
            item = cast("Mapping[str, object]", part)
            text = item.get("text")
            if item.get("type") == "text" and isinstance(text, str):
                found.append(text)
    return "".join(found)


def _model_tool_calls(messages: list[object] | None) -> list[str] | None:
    """Tool names from Pydantic AI history, or ``None`` when the runtime keeps none."""
    if not messages:
        return None
    names: list[str] = []
    for message in messages:
        if not isinstance(message, Mapping):
            continue
        item = cast("Mapping[str, object]", message)
        parts = item.get("parts")
        if item.get("kind") != "response" or not isinstance(parts, list):
            continue
        for part in cast("list[object]", parts):
            if isinstance(part, Mapping):
                call = cast("Mapping[str, object]", part)
                name = call.get("tool_name")
                if call.get("part_kind") == "tool-call" and isinstance(name, str):
                    names.append(name)
    return names


def _step_tool(payload: Mapping[str, object]) -> str:
    kind = payload.get("kind")
    if isinstance(kind, str) and kind in _STEP_TOOLS:
        return _STEP_TOOLS[kind]
    name = payload.get("name")
    return name if isinstance(name, str) else "tool"


# --- scoring --------------------------------------------------------------------------


async def _evaluate(
    name: str,
    case: AgentCase,
    shared: Sequence[AnyEvaluator],
    outcome: AgentOutcome,
    facts: _Facts,
) -> list[ScoreRow]:
    ctx = EvaluatorContext[AgentInputs, object, AgentMetadata](
        name=name,
        inputs=case.inputs,
        metadata=case.metadata,
        expected_output=case.expected_output,
        output=outcome,
        duration=outcome.duration_s,
        _span_tree=SpanTreeRecordingError("eval cases do not record spans"),
        attributes={},
        metrics={},
    )
    rows: list[ScoreRow] = []
    for evaluator in (*case.evaluators, *shared):
        label = evaluator.get_default_evaluation_name()
        try:
            output = await evaluator.evaluate_async(ctx)
        except Exception as exc:  # noqa: BLE001 — one broken evaluator fails its row, not the run
            logger.warning(
                "evaluator {label} failed ({kind})", label=label, kind=type(exc).__name__
            )
            reason = f"evaluator failed: {type(exc).__name__}"
            rows.append(_row(name, label, facts, passed=False, reason=reason))
            continue
        rows.extend(_rows(name, label, output, facts))
    return rows


def _rows(name: str, label: str, output: EvaluatorOutput, facts: _Facts) -> list[ScoreRow]:
    if isinstance(output, Mapping):
        return [_result(name, key, value, facts) for key, value in output.items()]
    return [_result(name, label, output, facts)]


def _result(
    name: str, label: str, value: EvaluationReason | bool | int | float | str, facts: _Facts
) -> ScoreRow:
    reason = ""
    if isinstance(value, EvaluationReason):
        reason = value.reason or ""
        value = value.value
    if isinstance(value, bool):
        return _row(name, label, facts, passed=value, reason=reason)
    if isinstance(value, int | float):
        return _row(name, label, facts, score=float(value), reason=reason)
    return _row(name, label, facts, reason=reason or value)


def _row(
    name: str,
    label: str,
    facts: _Facts,
    *,
    passed: bool | None = None,
    score: float | None = None,
    reason: str = "",
) -> ScoreRow:
    return ScoreRow(
        case=name,
        evaluator=label,
        score=score,
        passed=passed,
        reason=scrub(reason),
        turn_id=facts.turn_id,
        trace_id=facts.trace_id,
    )


def _summary(per_case: Sequence[Sequence[ScoreRow]]) -> dict[str, object]:
    """D5 summary: cases, passed, failed (any failed row), and the mean of scored values."""
    failed = sum(1 for rows in per_case if any(row.passed is False for row in rows))
    values: list[float] = []
    for rows in per_case:
        for row in rows:
            if row.passed is not None:
                values.append(1.0 if row.passed else 0.0)
            elif row.score is not None and 0.0 <= row.score <= 1.0:
                values.append(row.score)
    return {
        "cases": len(per_case),
        "passed": len(per_case) - failed,
        "failed": failed,
        "score": sum(values) / len(values) if values else None,
    }


def _int(value: object) -> int:
    return value if isinstance(value, int) else 0


# --- store ------------------------------------------------------------------------------


async def _open_run(run_id: str, suite: str, bot: BotRecord, runtime: str, model: str) -> None:
    async with open_session() as session:
        session.add(
            EvalRun(
                id=run_id,
                kind="offline",
                suite=suite,
                bot_id=bot.id,
                runtime=runtime,
                model=model,
                started_at=utcnow(),
                finished_at=None,
                status="running",
                summary=_summary([]),
            )
        )
        await session.commit()


async def _close_run(
    run_id: str,
    status: str,
    summary: dict[str, object],
    rows: Sequence[ScoreRow] = (),
) -> None:
    async with open_session() as session:
        run = await session.get(EvalRun, run_id)
        if run is None:
            return
        run.status = status
        run.finished_at = utcnow()
        run.summary = summary
        session.add_all(
            EvalScore(
                id=new_id("evs_"),
                run_id=run_id,
                case=row.case,
                turn_id=row.turn_id,
                evaluator=row.evaluator,
                score=row.score,
                passed=row.passed,
                reason=row.reason,
                cost_usd=None,
                trace_id=row.trace_id,
            )
            for row in rows
        )
        await session.commit()


__all__ = [
    "DEFAULT_CONCURRENCY",
    "EVAL_ORIGIN",
    "MAX_CONCURRENCY",
    "MIN_CONCURRENCY",
    "RunResult",
    "ScoreRow",
    "local_worker",
    "run",
    "work_root",
]
