"""Online scoring of finished turns and routing corrections (plan 0095 D4).

While ``decisions.evals_on`` is on, a finished (``done``) turn is sampled with
probability ``evals.sample_ratio``. A sampled turn is scored in the background,
within ``evals.max_online_per_hour`` online runs and ``evals.budget_usd_per_day``
of judge spend. Scoring never blocks or changes the turn: it runs in its own
task and session, and a failure is logged once and dropped.
"""

from __future__ import annotations

import asyncio
import json
import random
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from pathlib import Path
from weakref import WeakKeyDictionary

from pydantic_ai import capture_run_messages
from pydantic_ai.messages import ModelResponse
from pydantic_evals.evaluators import Evaluator, EvaluatorContext
from pydantic_evals.otel import SpanTreeRecordingError
from sqlalchemy import func, select

from sevn.config import Settings
from sevn.domain.ids import new_id
from sevn.domain.jobs import EVAL_ORIGIN
from sevn.domain.session import open_session
from sevn.evals.datasets import AgentInputs, AgentMetadata, DatasetError, bots_root, load_dataset
from sevn.evals.evaluators import AgentOutcome, LLMJudge
from sevn.evals.export import export_run
from sevn.evals.runlock import hold
from sevn.evals.scoring import (
    ScoreRow,
    bounded_evaluate,
    error_row,
    message_text,
    score_rows,
    summarise,
    trace_id_of,
    turn_tool_calls,
)
from sevn.log import logger
from sevn.observability.redact import scrub
from sevn.observability.spans import detached_context
from sevn.paths import Paths
from sevn.runtime.usage import cost_of, price_responses
from sevn.store.db import utcnow
from sevn.store.models import Agent as AgentRow
from sevn.store.models import EvalRun, EvalScore, Message
from sevn.store.models import Job as JobRow
from sevn.store.models import Turn as TurnRow

ONLINE_KIND = "online"
ONLINE_SUITE = "online"
DEFAULT_RUBRIC = "Did the reply address the request? Is it correct and complete?"
CORRECTION_LABEL = "routing_error"
_NO_TEXT = "(no text)"

type OnlineEvaluator = Evaluator[AgentInputs, object, AgentMetadata]

_rng = random.SystemRandom()
_tasks: set[asyncio.Task[None]] = set()
_scoring: WeakKeyDictionary[asyncio.AbstractEventLoop, asyncio.Lock] = WeakKeyDictionary()


@dataclass(frozen=True, slots=True)
class _Turn:
    """What the scorer reads of a finished turn, text already scrubbed."""

    turn_id: str
    bot_id: str
    runtime: str
    model: str
    request: str
    reply: str
    tool_calls: list[str]
    duration_s: float
    cost_usd: float | None
    trace_id: str | None


def maybe_sample(turn_id: str, *, rng: random.Random | None = None) -> asyncio.Task[None] | None:
    """Maybe score ``turn_id`` in the background. Never blocks or fails the caller.

    While evals are off this does nothing at all: no draw, no task. A sampled turn
    gets a task, outside the turn's span, that calls ``score_turn``; the hourly cap
    and the daily judge budget are checked there, against the store.
    """
    try:
        settings = Settings.load()
        if not settings.decisions.evals_on:
            return None
        ratio = settings.evals.sample_ratio
        if ratio <= 0.0 or (rng or _rng).random() >= ratio:
            return None
        task = asyncio.get_running_loop().create_task(_sampled(turn_id), context=detached_context())
    except Exception as exc:  # noqa: BLE001 — sampling must never fail the turn
        logger.warning("online eval sampling failed ({kind})", kind=type(exc).__name__)
        return None
    _tasks.add(task)
    task.add_done_callback(_tasks.discard)
    return task


async def drain() -> None:
    """Wait for every in-flight online scoring task of this event loop."""
    loop = asyncio.get_running_loop()
    while pending := [task for task in _tasks if task.get_loop() is loop and not task.done()]:
        await asyncio.gather(*pending, return_exceptions=True)


async def drain_for(seconds: float) -> None:
    """Shutdown: wait up to ``seconds`` for online scoring, then cancel what is left.

    A cancelled scoring task still closes its run as ``error``, with what it scored.
    """
    loop = asyncio.get_running_loop()
    pending = {task for task in _tasks if task.get_loop() is loop and not task.done()}
    if not pending:
        return
    _done, late = await asyncio.wait(pending, timeout=seconds)
    for task in late:
        task.cancel()
    if late:
        logger.info("online evals cancelled at shutdown: {count}", count=len(late))
        await asyncio.gather(*late, return_exceptions=True)


async def _sampled(turn_id: str) -> None:
    try:
        await score_turn(turn_id)
    except Exception as exc:  # noqa: BLE001 — a failed score is logged once and dropped
        logger.warning("online eval of a turn failed ({kind})", kind=type(exc).__name__)


async def score_turn(turn_id: str) -> None:
    """Score one finished turn into a ``kind = online`` run, within the caps.

    Only ``done`` turns of non-eval jobs are scored. Raises on failure; the
    sampling task logs it.
    """
    turn = await _read_turn(turn_id)
    if turn is None:
        return
    evaluators = await asyncio.to_thread(_online_evaluators, turn.bot_id)
    run_id = new_id("evr_")
    # One turn is scored at a time, from admission until its cost is stored: a turn
    # admitted meanwhile would otherwise see the budget before this judge's spend.
    lock = _scoring.setdefault(asyncio.get_running_loop(), asyncio.Lock())
    # The run lock is held from before the row exists until it is closed: a host starting
    # meanwhile leaves the run alone, and one left ``running`` by a killed host is closed then.
    async with lock:
        with hold(run_id):
            if not await _admit(turn, run_id):
                return
            rows: list[tuple[ScoreRow, float | None]] = []
            try:
                await _evaluate(turn, evaluators, rows)
            except BaseException:
                # Keep what was scored, so a paid judge call still counts against the budget.
                await asyncio.shield(_close(run_id, "error", rows))
                raise
            await _close(run_id, "done", rows)
    await export_run(run_id)


async def _read_turn(turn_id: str) -> _Turn | None:
    async with open_session() as session:
        turn = await session.get(TurnRow, turn_id)
        if turn is None or turn.status != "done" or not turn.job_ids:
            return None
        job = await session.get(JobRow, turn.job_ids[0])
        if job is None or job.origin == EVAL_ORIGIN:
            return None
        agent = await session.get(AgentRow, turn.agent_id)
        if agent is None:
            return None
        messages = list(
            await session.scalars(
                select(Message).where(Message.turn_id == turn_id).order_by(Message.created_at)
            )
        )
        tool_calls = await turn_tool_calls(session, turn)
    request = "\n".join(message_text(item.parts) for item in messages if item.role == "user")
    reply = "\n".join(message_text(item.parts) for item in messages if item.role == "assistant")
    duration = 0.0
    if turn.finished_at is not None:
        duration = max(0.0, (turn.finished_at - turn.started_at).total_seconds())
    return _Turn(
        turn_id=turn_id,
        bot_id=agent.bot_id,
        runtime=turn.runtime or agent.runtime,
        model=turn.model,
        request=scrub(request.strip() or job.text) or _NO_TEXT,
        reply=scrub(reply.strip()),
        tool_calls=tool_calls,
        duration_s=duration,
        cost_usd=cost_of(turn.usage),
        trace_id=trace_id_of(job.trace_parent),
    )


def _online_evaluators(bot_id: str) -> list[OnlineEvaluator]:
    """Dataset-level evaluators of the bot's ``online: true`` datasets, else the default judge."""
    folder = bots_root() / bot_id
    found: list[OnlineEvaluator] = []
    if folder.is_dir():
        for path in sorted(folder.glob("*.yaml")):
            try:
                dataset = load_dataset(path)
            except DatasetError as exc:
                logger.warning("skipped a bot dataset for online evals ({code})", code=exc.code)
                continue
            if dataset.online:
                found.extend(dataset.dataset.evaluators)
    return found or [LLMJudge(rubric=DEFAULT_RUBRIC)]


async def _admit(turn: _Turn, run_id: str) -> bool:
    """Open the run when the hourly cap and the daily judge budget allow it.

    The caller holds the scoring lock, so no other online run is being judged.
    """
    settings = Settings.load().evals
    now = utcnow()
    day = now.replace(hour=0, minute=0, second=0, microsecond=0)
    async with open_session() as session:
        recent = await session.scalar(
            select(func.count())
            .select_from(EvalRun)
            .where(EvalRun.kind == ONLINE_KIND, EvalRun.started_at >= now - timedelta(hours=1))
        )
        if (recent or 0) >= settings.max_online_per_hour:
            logger.info("online evals skipped a turn: hourly cap reached")
            return False
        spent = await session.scalar(
            select(func.coalesce(func.sum(EvalScore.cost_usd), 0.0))
            .join(EvalRun, EvalRun.id == EvalScore.run_id)
            .where(EvalRun.kind == ONLINE_KIND, EvalRun.started_at >= day)
        )
        if float(spent or 0.0) >= settings.budget_usd_per_day:
            logger.info("online evals skipped a turn: daily judge budget reached")
            return False
        session.add(
            EvalRun(
                id=run_id,
                kind=ONLINE_KIND,
                suite=ONLINE_SUITE,
                bot_id=turn.bot_id,
                runtime=turn.runtime,
                model=turn.model,
                started_at=now,
                finished_at=None,
                status="running",
                summary={
                    "cases": 1,
                    "passed": 0,
                    "failed": 0,
                    "errors": 0,
                    "skipped": 0,
                    "score": None,
                },
            )
        )
        await session.commit()
    return True


async def _evaluate(
    turn: _Turn, evaluators: list[OnlineEvaluator], rows: list[tuple[ScoreRow, float | None]]
) -> None:
    """Append one row per result to ``rows``, each with the judge cost of its evaluator.

    An evaluator that raises is an error row; the cost of what it called is kept.
    """
    outcome = AgentOutcome(
        text=turn.reply,
        tool_calls=turn.tool_calls,
        workspace=None,
        duration_s=turn.duration_s,
        cost_usd=turn.cost_usd,
    )
    ctx = EvaluatorContext[AgentInputs, object, AgentMetadata](
        name=turn.turn_id,
        inputs=AgentInputs(text=turn.request),
        metadata=AgentMetadata(),
        expected_output=None,
        output=outcome,
        duration=turn.duration_s,
        _span_tree=SpanTreeRecordingError("online evals do not record spans"),
        attributes={},
        metrics={},
    )
    for evaluator in evaluators:
        label = evaluator.get_default_evaluation_name()
        with capture_run_messages() as messages:
            try:
                output = await bounded_evaluate(evaluator, ctx)
            except Exception as exc:  # noqa: BLE001 — a broken evaluator is an error row
                logger.warning(
                    "online evaluator {label} failed ({kind})",
                    label=label,
                    kind=type(exc).__name__,
                )
                produced = [
                    error_row(
                        turn.turn_id, label, exc, turn_id=turn.turn_id, trace_id=turn.trace_id
                    )
                ]
            else:
                produced = score_rows(
                    turn.turn_id, label, output, turn_id=turn.turn_id, trace_id=turn.trace_id
                )
        cost, _source = price_responses(
            message for message in messages if isinstance(message, ModelResponse)
        )
        rows.extend((row, cost if index == 0 else None) for index, row in enumerate(produced))


async def _close(run_id: str, status: str, rows: list[tuple[ScoreRow, float | None]]) -> None:
    summary = summarise([[row for row, _cost in rows]])
    if status != "done":
        # The scores kept below are of an unfinished run: they add up to no verdict.
        summary.update(passed=0, failed=1, errors=0, skipped=0, score=None)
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
                cost_usd=cost,
                trace_id=row.trace_id,
            )
            for row, cost in rows
        )
        await session.commit()


# --- routing corrections ----------------------------------------------------------------


def corrections_path() -> Path:
    return Paths.from_env().home / "evals" / "datasets" / "routing" / "corrections.jsonl"


async def record_correction(
    decision_id: str | None,
    corrected_to: str,
    *,
    point: str | None = None,
    outcome: str | None = None,
    state: str | None = None,
) -> None:
    """Append a labelled routing case for the decision suite. Only while evals are on.

    Never raises: the decision log is corrected whatever happens here.
    """
    try:
        if decision_id is None or not Settings.load().decisions.evals_on:
            return
        case: dict[str, object] = {
            "decision_id": decision_id,
            "corrected_to": corrected_to,
            "label": CORRECTION_LABEL,
            "point": point,
            "outcome": outcome,
            "state": None if state is None else scrub(state),
            "recorded_at": datetime.now(UTC).isoformat(),
        }
        await asyncio.to_thread(_append, corrections_path(), json.dumps(case, sort_keys=True))
    except Exception as exc:  # noqa: BLE001 — a correction case must never fail the reroute
        logger.warning("routing correction case not written ({kind})", kind=type(exc).__name__)


def _append(path: Path, line: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("a", encoding="utf-8") as handle:
        handle.write(line + "\n")


__all__ = [
    "DEFAULT_RUBRIC",
    "corrections_path",
    "drain",
    "drain_for",
    "maybe_sample",
    "record_correction",
    "score_turn",
]
